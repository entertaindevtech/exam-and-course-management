"""Accounts, login sessions and role-based access control.

Roles
    ``PLATFORM_ADMIN_TEACHER``: the one administrator/teacher account (created from the command line, never by
    public registration; the database allows only one). ``STUDENT``: self-registered learners.

Sessions
    Server-side sessions. At login the server creates a 256-bit random token, sends it in an ``HttpOnly``,
    ``SameSite=Strict`` cookie (``Secure`` over HTTPS) and stores only its SHA-256 digest. Sessions end at logout,
    after ``EXAMFORGE_SESSION_IDLE_MINUTES`` without use, after ``EXAMFORGE_SESSION_HOURS`` in total, when the
    password is changed (other sessions) or when the account is deactivated. A new token is issued at every login, so
    a token planted before login (session fixation) is useless.

CSRF
    Every state-changing request (POST/PUT/PATCH/DELETE) with a session must carry the session's CSRF token in the
    ``X-CSRF-Token`` header (the page receives it from ``/api/auth/me``; another site cannot read it). Requests whose
    ``Origin``/``Sec-Fetch-Site`` show another site are refused outright (``main.py``).

Authorization is enforced here, on the server, by FastAPI dependencies; the frontend only mirrors it.
"""
from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from . import security
from .db import session_scope
from .models import ROLE_ADMIN, ROLE_STUDENT, AuthSession, User
from .storage import as_utc, utcnow

log = logging.getLogger("examforge.auth")

COOKIE = "examforge_session"
CSRF_HEADER = "x-csrf-token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name) or default)
    except ValueError:
        v = default
    return max(lo, min(hi, v))


SESSION_HOURS = _int_env("EXAMFORGE_SESSION_HOURS", 12, 1, 24 * 30)
IDLE_MINUTES = _int_env("EXAMFORGE_SESSION_IDLE_MINUTES", 120, 5, 24 * 60 * 30)
TOUCH_SECONDS = 60  # last_seen_at is written at most once a minute per session

# brute-force and abuse limits (per process)
LOGIN_FAILS_PER_ACCOUNT_IP = security.RateLimiter(5, 15 * 60)
LOGIN_FAILS_PER_IP = security.RateLimiter(20, 15 * 60)
LOGIN_FAILS_PER_ACCOUNT = security.RateLimiter(30, 15 * 60)
REGISTRATIONS_PER_IP = security.RateLimiter(5, 60 * 60)
PASSWORD_CHANGES_PER_USER = security.RateLimiter(5, 15 * 60)


class AuthError(Exception):
    def __init__(self, status: int, message: str, retry_after: Optional[int] = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


@dataclass(frozen=True)
class Principal:
    id: str
    email: str
    display_name: str
    role: str
    session_hash: str
    csrf_token: str

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    def public(self) -> dict:
        return {"id": self.id, "email": self.email, "display_name": self.display_name, "role": self.role}


# --------------------------------------------------------------- services --
def _user_dict(u: User) -> dict:
    return {"id": u.id, "email": u.email, "display_name": u.display_name, "role": u.role}


def create_user(email: str, password: str, display_name: str, role: str = ROLE_STUDENT) -> dict:
    email = security.normalise_email(email)
    display_name = security.check_display_name(display_name)
    security.check_new_password(password, email)
    if role not in (ROLE_ADMIN, ROLE_STUDENT):
        raise ValueError("unknown role")
    now = utcnow()
    u = User(id=str(uuid.uuid4()), email=email, display_name=display_name, password_hash=security.hash_password(password),
             role=role, is_active=True, created_at=now, updated_at=now, password_changed_at=now)
    try:
        with session_scope() as s:
            if role == ROLE_ADMIN and s.scalar(select(User.id).where(User.role == ROLE_ADMIN)):
                raise security.CredentialError("The administrator/teacher account already exists. There can be only one.")
            s.add(u)
            s.flush()
    except IntegrityError:
        if role == ROLE_ADMIN:
            raise security.CredentialError("The administrator/teacher account already exists. There can be only one.")
        raise security.CredentialError("An account with this e-mail address already exists. Sign in instead.")
    return _user_dict(u)


def set_password(email: str, new_password: str) -> None:
    """Administrative reset (command line): sets the password and ends every session of the account."""
    email = security.normalise_email(email)
    security.check_new_password(new_password, email)
    now = utcnow()
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == email))
        if u is None:
            raise security.CredentialError("No account has this e-mail address.")
        u.password_hash = security.hash_password(new_password)
        u.password_changed_at = now
        u.updated_at = now
        s.execute(update(AuthSession).where(AuthSession.user_id == u.id, AuthSession.revoked_at.is_(None)).values(revoked_at=now))


def _start_session(s, user: User, ip: str, user_agent: str) -> tuple[str, str]:
    token = security.new_token()
    csrf = security.new_token()
    now = utcnow()
    s.add(AuthSession(token_hash=security.token_digest(token), user_id=user.id, csrf_token=csrf, created_at=now,
                      last_seen_at=now, expires_at=now + timedelta(hours=SESSION_HOURS), ip=ip[:64] or None,
                      user_agent=(user_agent or "")[:200] or None))
    # housekeeping: drop sessions that ended more than a day ago
    s.execute(delete(AuthSession).where(AuthSession.expires_at < now - timedelta(days=1)))
    return token, csrf


def login(email: str, password: str, ip: str, user_agent: str = "", old_token: Optional[str] = None) -> tuple[dict, str, str]:
    """Returns (user, session token, csrf token). Every failure gives the same message."""
    try:
        email_n = security.normalise_email(email)
    except security.CredentialError:
        email_n = (email or "").strip().lower()[:254]
    keys = ((LOGIN_FAILS_PER_ACCOUNT_IP, f"{ip}|{email_n}"), (LOGIN_FAILS_PER_IP, ip), (LOGIN_FAILS_PER_ACCOUNT, email_n))
    for lim, key in keys:
        wait = lim.blocked(key)
        if wait:
            raise AuthError(429, "Too many failed sign-in attempts. Wait a few minutes and try again.", retry_after=wait)
    if not isinstance(password, str) or len(password) > security.PASSWORD_MAX:
        password = ""
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == email_n))
        ok = security.verify_password(u.password_hash if u else None, password) and bool(u and u.is_active)
        if not ok:
            for lim, key in keys:
                lim.hit(key)
            log.info("failed sign-in from %s", ip)
            raise AuthError(401, "The e-mail address or password is incorrect.")
        if security.needs_rehash(u.password_hash):
            u.password_hash = security.hash_password(password)
        u.last_login_at = utcnow()
        if old_token:  # never keep a session id that existed before this login
            s.execute(update(AuthSession).where(AuthSession.token_hash == security.token_digest(old_token))
                      .values(revoked_at=utcnow()))
        token, csrf = _start_session(s, u, ip, user_agent)
        user = _user_dict(u)
    LOGIN_FAILS_PER_ACCOUNT_IP.reset(f"{ip}|{email_n}")
    return user, token, csrf


def register_student(email: str, password: str, display_name: str, ip: str, user_agent: str = "") -> tuple[dict, str, str]:
    wait = REGISTRATIONS_PER_IP.blocked(ip)
    if wait:
        raise AuthError(429, "Too many accounts were created from this network. Try again later.", retry_after=wait)
    REGISTRATIONS_PER_IP.hit(ip)
    user = create_user(email, password, display_name, ROLE_STUDENT)
    with session_scope() as s:
        u = s.get(User, user["id"])
        token, csrf = _start_session(s, u, ip, user_agent)
    return user, token, csrf


def resolve(token: Optional[str]) -> Optional[Principal]:
    """The signed-in user for a session token, or None if the session is unknown, ended or expired."""
    if not token or len(token) > 200:
        return None
    digest = security.token_digest(token)
    now = utcnow()
    with session_scope() as s:
        row = s.execute(select(AuthSession, User).join(User, User.id == AuthSession.user_id)
                        .where(AuthSession.token_hash == digest)).first()
        if row is None:
            return None
        sess, user = row
        if (sess.revoked_at is not None or as_utc(sess.expires_at) <= now or not user.is_active
                or as_utc(sess.last_seen_at) <= now - timedelta(minutes=IDLE_MINUTES)
                or as_utc(sess.created_at) < as_utc(user.password_changed_at)):
            return None
        if (now - as_utc(sess.last_seen_at)).total_seconds() > TOUCH_SECONDS:
            sess.last_seen_at = now
        return Principal(user.id, user.email, user.display_name, user.role, digest, sess.csrf_token)


def logout(principal: Principal) -> None:
    with session_scope() as s:
        s.execute(update(AuthSession).where(AuthSession.token_hash == principal.session_hash).values(revoked_at=utcnow()))


def change_password(principal: Principal, current: str, new: str) -> None:
    wait = PASSWORD_CHANGES_PER_USER.blocked(principal.id)
    if wait:
        raise AuthError(429, "Too many attempts. Wait a few minutes and try again.", retry_after=wait)
    PASSWORD_CHANGES_PER_USER.hit(principal.id)
    security.check_new_password(new, principal.email)
    now = utcnow()
    with session_scope() as s:
        u = s.get(User, principal.id)
        if u is None or not security.verify_password(u.password_hash, current if isinstance(current, str) else ""):
            raise AuthError(400, "The current password is incorrect.")
        u.password_hash = security.hash_password(new)
        u.password_changed_at = now
        u.updated_at = now
        # every other session of this account ends; this one stays signed in
        s.execute(update(AuthSession).where(AuthSession.user_id == u.id, AuthSession.token_hash != principal.session_hash,
                                            AuthSession.revoked_at.is_(None)).values(revoked_at=now))
        s.execute(update(AuthSession).where(AuthSession.token_hash == principal.session_hash).values(created_at=now))


# ---------------------------------------------------------- dependencies --
def client_ip(request: Request) -> str:
    return (request.client.host if request.client else "") or "unknown"


def _cookie_secure(request: Request) -> bool:
    mode = (os.environ.get("EXAMFORGE_COOKIE_SECURE") or "auto").strip().lower()
    if mode in ("1", "true", "yes"):
        return True
    if mode in ("0", "false", "no"):
        return False
    return request.url.scheme == "https"


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(COOKIE, token, max_age=SESSION_HOURS * 3600, httponly=True, secure=_cookie_secure(request),
                        samesite="strict", path="/")


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(COOKIE, path="/", httponly=True, secure=_cookie_secure(request), samesite="strict")


def current_principal(request: Request) -> Optional[Principal]:
    if not hasattr(request.state, "principal"):
        request.state.principal = resolve(request.cookies.get(COOKIE))
    return request.state.principal


def require_user(request: Request) -> Principal:
    p = current_principal(request)
    if p is None:
        raise HTTPException(401, "Sign in to continue.")
    if request.method not in SAFE_METHODS and not security.same_secret(request.headers.get(CSRF_HEADER, ""), p.csrf_token):
        raise HTTPException(403, "The request could not be verified. Reload the page and try again.")
    return p


def require_admin(p: Principal = Depends(require_user)) -> Principal:
    if not p.is_admin:
        raise HTTPException(403, "Only the administrator/teacher can do this.")
    return p


def require_student(p: Principal = Depends(require_user)) -> Principal:
    if p.role != ROLE_STUDENT:
        raise HTTPException(403, "This is available to student accounts only.")
    return p


# ----------------------------------------------------------------- routes --
router = APIRouter(prefix="/api/auth", tags=["auth"])


class RegisterBody(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)
    display_name: str = Field(max_length=200)


class LoginBody(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)


class PasswordBody(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


def _fail(e: AuthError) -> HTTPException:
    return HTTPException(e.status, e.message, headers={"Retry-After": str(e.retry_after)} if e.retry_after else None)


@router.post("/register")
def register(request: Request, response: Response, body: RegisterBody = Body(...)):
    """Public registration creates **student** accounts only."""
    try:
        user, token, csrf = register_student(body.email, body.password, body.display_name, client_ip(request),
                                             request.headers.get("user-agent", ""))
    except security.CredentialError as e:
        raise HTTPException(400, str(e))
    except AuthError as e:
        raise _fail(e)
    set_session_cookie(response, request, token)
    return {"user": user, "csrf_token": csrf}


@router.post("/login")
def do_login(request: Request, response: Response, body: LoginBody = Body(...)):
    try:
        user, token, csrf = login(body.email, body.password, client_ip(request), request.headers.get("user-agent", ""),
                                  old_token=request.cookies.get(COOKIE))
    except AuthError as e:
        raise _fail(e)
    set_session_cookie(response, request, token)
    return {"user": user, "csrf_token": csrf}


@router.post("/logout")
def do_logout(request: Request, response: Response):
    p = current_principal(request)
    if p is not None:
        if not security.same_secret(request.headers.get(CSRF_HEADER, ""), p.csrf_token):
            raise HTTPException(403, "The request could not be verified. Reload the page and try again.")
        logout(p)
    clear_session_cookie(response, request)
    return {"ok": True}


@router.get("/me")
def me(request: Request):
    p = current_principal(request)
    if p is None:
        raise HTTPException(401, "Sign in to continue.")
    return {"user": p.public(), "csrf_token": p.csrf_token}


@router.post("/password")
def password(body: PasswordBody = Body(...), p: Principal = Depends(require_user)):
    try:
        change_password(p, body.current_password, body.new_password)
    except security.CredentialError as e:
        raise HTTPException(400, str(e))
    except AuthError as e:
        raise _fail(e)
    return {"ok": True}
