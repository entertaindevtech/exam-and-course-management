"""Password hashing, credential validation, opaque tokens and login rate limiting."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import deque
from typing import Optional

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# Argon2id with the OWASP-recommended minimum (19 MiB, 2 iterations, 1 lane): strong, yet small enough that a login
# never competes with OCR for the 512 MB of a small host. Stored hashes carry their parameters, so raising these later
# re-hashes each password at its owner's next successful login (see needs_rehash).
_hasher = PasswordHasher(time_cost=2, memory_cost=19 * 1024, parallelism=1, hash_len=32, salt_len=16)
# verified against when the e-mail address is unknown, so a login costs the same either way (no account probing by timing)
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(24))

PASSWORD_MIN = 10
PASSWORD_MAX = 128  # bounds the hashing work an attacker can request
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")


class CredentialError(ValueError):
    """Input that cannot be accepted as an e-mail address, name or password (message is safe to show)."""


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: Optional[str], password: str) -> bool:
    try:
        return _hasher.verify(stored_hash or _DUMMY_HASH, password) and stored_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return True


def normalise_email(email: str) -> str:
    e = (email or "").strip().lower()
    if len(e) > 254 or not EMAIL_RE.match(e):
        raise CredentialError("Enter a valid e-mail address.")
    return e


def check_display_name(name: str) -> str:
    n = re.sub(r"\s+", " ", (name or "").strip())
    if not 1 <= len(n) <= 120:
        raise CredentialError("Enter your name (up to 120 characters).")
    if any(ord(c) < 32 or c in "<>" for c in n):
        raise CredentialError("The name contains characters that are not allowed.")
    return n


def check_new_password(password: str, email: str = "") -> str:
    if not isinstance(password, str) or len(password) < PASSWORD_MIN:
        raise CredentialError(f"Use a password of at least {PASSWORD_MIN} characters.")
    if len(password) > PASSWORD_MAX:
        raise CredentialError(f"Use a password of at most {PASSWORD_MAX} characters.")
    if not password.strip():
        raise CredentialError("The password cannot be only spaces.")
    if email and password.strip().lower() == email.strip().lower():
        raise CredentialError("The password must not be your e-mail address.")
    if len(set(password)) < 4:
        raise CredentialError("Choose a less predictable password.")
    return password


def new_token() -> str:
    """256 bits from the OS CSPRNG, URL-safe."""
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    """What is stored for a session token: a database leak does not reveal usable tokens."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def same_secret(a: str, b: str) -> bool:
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


class RateLimiter:
    """Sliding-window counter per key, in memory (the application runs as one process).

    ``hit`` records an event; ``blocked`` says whether the key already reached ``limit`` events in ``window``
    seconds and, if so, how many seconds until it may try again."""

    def __init__(self, limit: int, window: float):
        self.limit = limit
        self.window = window
        self._events: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque:
        q = self._events.setdefault(key, deque())
        while q and q[0] <= now - self.window:
            q.popleft()
        return q

    def blocked(self, key: str) -> Optional[int]:
        now = time.monotonic()
        with self._lock:
            q = self._prune(key, now)
            if len(q) >= self.limit:
                return max(1, int(q[0] + self.window - now) + 1)
            if not q:
                self._events.pop(key, None)
        return None

    def hit(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._prune(key, now).append(now)
            if len(self._events) > 50_000:  # bound memory under a flood of distinct keys
                for k in list(self._events)[:10_000]:
                    self._events.pop(k, None)

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
