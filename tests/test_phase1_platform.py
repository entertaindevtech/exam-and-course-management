"""Phase 1 — core platform foundation: accounts, sessions, role checks, student isolation, persistence.

Run:  .venv\\Scripts\\python.exe -m pytest -q tests/test_phase1_platform.py
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("EXAMFORGE_DATA", tempfile.mkdtemp(prefix="examforge-test-"))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402
from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app import auth, db, filestore, main, pipeline, security, storage  # noqa: E402
from app.models import ROLE_ADMIN, ROLE_STUDENT, Attempt, AuthSession, StoredFile, User  # noqa: E402
from app.schema import Answer, Asset, Exam, Option, Question, Section  # noqa: E402
from app.validation import validate_exam  # noqa: E402

PASSWORD = "correct horse battery 7"
ADMIN_EMAIL = "teacher-phase1@example.test"


def _clear_limits():
    for lim in (auth.LOGIN_FAILS_PER_ACCOUNT_IP, auth.LOGIN_FAILS_PER_IP, auth.LOGIN_FAILS_PER_ACCOUNT,
                auth.REGISTRATIONS_PER_IP, auth.PASSWORD_CHANGES_PER_USER):
        lim.clear()


@pytest.fixture(autouse=True)
def fresh_limits():
    _clear_limits()
    yield
    _clear_limits()


@pytest.fixture(scope="module")
def admin_account():
    with db.session_scope() as s:
        existing = s.scalar(select(User).where(User.role == ROLE_ADMIN))
        if existing is not None:
            assert existing.email == ADMIN_EMAIL, "another test created the administrator account"
            return {"email": existing.email}
    return auth.create_user(ADMIN_EMAIL, PASSWORD, "Teacher", ROLE_ADMIN)


def client() -> TestClient:
    return TestClient(main.app)


def csrf_of(c: TestClient) -> dict:
    return {"X-CSRF-Token": c.get("/api/auth/me").json()["csrf_token"]}


_n = [0]


def new_student(name: str = "Student") -> tuple[TestClient, dict]:
    _n[0] += 1
    c = client()
    email = f"student{_n[0]}-{time.time_ns()}@example.test"
    r = c.post("/api/auth/register", json={"email": email, "password": PASSWORD, "display_name": f"{name} {_n[0]}"})
    assert r.status_code == 200, r.text
    _clear_limits()  # registrations per address are limited; the tests create many accounts from one address
    return c, {**r.json()["user"], "password": PASSWORD}


def admin_client(admin_account) -> TestClient:
    c = client()
    r = c.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": PASSWORD})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["role"] == ROLE_ADMIN
    return c


def make_exam(with_image: bool = False) -> Exam:
    sec = Section(title="Part A")
    o1, o2 = Option(label="a", text="4"), Option(label="b", text="5")
    q1 = Question(number="1", type="mcq_single", text="2 + 2 = ?", marks=2, section_id=sec.id, options=[o1, o2],
                  answer=Answer(status="extracted", option_ids=[o1.id]))
    q2 = Question(number="2", type="short_answer", text="Explain addition.", marks=3, section_id=sec.id)
    ex = Exam(title="Phase 1 compatibility exam", subject="Maths", sections=[sec], questions=[q1, q2])
    if with_image:
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "white").save(buf, "PNG")
        filestore.get_store().put(f"assets/{ex.id}/img_0123456789.png", buf.getvalue(), "image/png")
        filestore.get_store().put(f"assets/{ex.id}/img_9876543210.png", buf.getvalue(), "image/png")  # not in the paper
        filestore.get_store().put(f"assets/{ex.id}/page_1.png", buf.getvalue(), "image/png")
        q1.assets = [Asset(id="img_0123456789", url=f"/api/assets/{ex.id}/img_0123456789.png")]
    validate_exam(ex)
    storage.save_exam(ex)
    return ex


# ------------------------------------------------------------------ passwords --
def test_passwords_are_hashed_with_argon2id_and_never_stored_or_returned():
    c, user = new_student()
    with db.session_scope() as s:
        row = s.get(User, user["id"])
        assert row.password_hash.startswith("$argon2id$")
        assert PASSWORD not in row.password_hash
        assert row.role == ROLE_STUDENT
    me = c.get("/api/auth/me").text
    assert "password" not in me and "argon2" not in me and PASSWORD not in me
    assert set(c.get("/api/auth/me").json()["user"]) == {"id", "email", "display_name", "role"}
    assert security.verify_password(security.hash_password("x" * 12), "x" * 12)
    assert not security.verify_password(security.hash_password("x" * 12), "y" * 12)
    assert not security.verify_password(None, "anything")  # unknown account: still costs a verification


def test_registration_validates_input_and_rejects_duplicates():
    c = client()
    bad = [({"email": "not-an-email", "password": PASSWORD, "display_name": "A"}, 400),
           ({"email": "short@example.test", "password": "short", "display_name": "A"}, 400),
           ({"email": "name@example.test", "password": PASSWORD, "display_name": "<script>"}, 400),
           ({"email": "x@example.test"}, 422)]
    for body, code in bad:
        assert c.post("/api/auth/register", json=body).status_code == code, body
    _, user = new_student()
    r = client().post("/api/auth/register", json={"email": user["email"].upper(), "password": PASSWORD, "display_name": "Again"})
    assert r.status_code == 400 and "already exists" in r.json()["detail"]


def test_public_registration_can_never_create_the_administrator():
    c = client()
    r = c.post("/api/auth/register", json={"email": f"sneaky{time.time_ns()}@example.test", "password": PASSWORD,
                                           "display_name": "Sneaky", "role": ROLE_ADMIN})
    assert r.status_code == 200 and r.json()["user"]["role"] == ROLE_STUDENT
    assert c.get("/api/exams").status_code == 403


def test_only_one_administrator_account_can_exist(admin_account):
    with pytest.raises(security.CredentialError):
        auth.create_user("second-admin@example.test", PASSWORD, "Second", ROLE_ADMIN)
    # also enforced by the database itself (partial unique index), not only by the code path above
    now = storage.utcnow()
    with pytest.raises(IntegrityError):
        with db.session_scope() as s:
            s.add(User(id="00000000-0000-4000-8000-000000000001", email="third@example.test", display_name="T",
                       password_hash=security.hash_password(PASSWORD), role=ROLE_ADMIN, is_active=True,
                       created_at=now, updated_at=now, password_changed_at=now))


# ------------------------------------------------------------- login sessions --
def test_login_sets_a_hardened_cookie_and_stores_only_a_token_digest(admin_account):
    c = client()
    r = c.post("/api/auth/login", json={"email": ADMIN_EMAIL.upper(), "password": PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict") and "Path=/" in cookie
    token = c.cookies.get(auth.COOKIE)
    assert token and token not in r.text  # the token is never in a response body
    with db.session_scope() as s:
        assert s.get(AuthSession, token) is None
        assert s.get(AuthSession, security.token_digest(token)) is not None


def test_failed_login_is_generic_and_rate_limited(admin_account):
    c = client()
    wrong = c.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": "wrong password 1"})
    unknown = c.post("/api/auth/login", json={"email": "nobody@example.test", "password": "wrong password 1"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()  # no hint whether the account exists
    for _ in range(5):
        r = c.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": "wrong password 1"})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    # while blocked, even the right password is refused
    assert c.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": PASSWORD}).status_code == 429


def test_logout_invalidates_the_session_on_the_server(admin_account):
    c = admin_client(admin_account)
    token = c.cookies.get(auth.COOKIE)
    assert c.post("/api/auth/logout", headers=csrf_of(c)).status_code == 200
    replay = client()
    replay.cookies.set(auth.COOKIE, token)  # a copied cookie must not work after logout
    assert replay.get("/api/auth/me").status_code == 401
    assert replay.get("/api/exams").status_code == 401


def test_expired_and_idle_sessions_are_refused():
    c, user = new_student()
    digest = security.token_digest(c.cookies.get(auth.COOKIE))
    assert c.get("/api/auth/me").status_code == 200
    with db.session_scope() as s:
        s.get(AuthSession, digest).last_seen_at = storage.utcnow() - timedelta(minutes=auth.IDLE_MINUTES + 1)
    assert c.get("/api/auth/me").status_code == 401
    c2, _ = new_student()
    digest2 = security.token_digest(c2.cookies.get(auth.COOKIE))
    with db.session_scope() as s:
        s.get(AuthSession, digest2).expires_at = storage.utcnow() - timedelta(seconds=1)
    assert c2.get("/api/papers").status_code == 401


def test_new_login_replaces_a_preexisting_session_token(admin_account):
    c = admin_client(admin_account)
    first = c.cookies.get(auth.COOKIE)
    r = c.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": PASSWORD})
    assert r.status_code == 200 and c.cookies.get(auth.COOKIE) != first
    old = client()
    old.cookies.set(auth.COOKIE, first)
    assert old.get("/api/auth/me").status_code == 401


def test_password_change_ends_other_sessions_and_keeps_this_one():
    c1, user = new_student()
    c2 = client()
    assert c2.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD}).status_code == 200
    bad = c1.post("/api/auth/password", json={"current_password": "not it at all", "new_password": "another pass 99"}, headers=csrf_of(c1))
    assert bad.status_code == 400
    r = c1.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "another pass 99"}, headers=csrf_of(c1))
    assert r.status_code == 200
    assert c1.get("/api/auth/me").status_code == 200
    assert c2.get("/api/auth/me").status_code == 401
    assert client().post("/api/auth/login", json={"email": user["email"], "password": PASSWORD}).status_code == 401
    assert client().post("/api/auth/login", json={"email": user["email"], "password": "another pass 99"}).status_code == 200


def test_deactivated_account_loses_access():
    c, user = new_student()
    with db.session_scope() as s:
        s.get(User, user["id"]).is_active = False
    assert c.get("/api/auth/me").status_code == 401
    assert client().post("/api/auth/login", json={"email": user["email"], "password": PASSWORD}).status_code == 401


# ---------------------------------------------------------------------- CSRF --
def test_state_changing_requests_need_the_csrf_token_and_same_origin(admin_account):
    c = admin_client(admin_account)
    ex = make_exam()
    assert c.post(f"/api/exams/{ex.id}/generate").status_code == 403
    assert c.delete(f"/api/exams/{ex.id}", headers={"X-CSRF-Token": "forged"}).status_code == 403
    assert c.post(f"/api/exams/{ex.id}/generate", headers={**csrf_of(c), "Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": PASSWORD},
                  headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post(f"/api/exams/{ex.id}/generate", headers={**csrf_of(c), "Origin": "http://testserver"}).status_code == 200


# ---------------------------------------------------------------------- RBAC --
ADMIN_ROUTES = [("get", "/api/exams"), ("get", "/api/exams/{exam}"), ("put", "/api/exams/{exam}"),
                ("delete", "/api/exams/{exam}"), ("get", "/api/exams/{exam}/summary"),
                ("post", "/api/exams/{exam}/generate"), ("get", "/api/jobs/job_0123456789"), ("post", "/api/upload")]


def _call(c: TestClient, method: str, path: str, exam: Exam):
    url = path.format(exam=exam.id)
    kw: dict = {"headers": csrf_of(c)} if method != "get" and c.cookies.get(auth.COOKIE) else {}
    if method == "put":
        kw["json"] = json.loads(exam.model_dump_json())
    if method == "post" and url == "/api/upload":
        kw["files"] = {"files": ("x.md", b"1. What? (a) x (b) y", "text/markdown")}
    return getattr(c, method)(url, **kw)


def test_every_existing_endpoint_except_health_requires_sign_in():
    ex = make_exam()
    anon = client()
    assert anon.get("/api/health").status_code == 200
    for method, path in ADMIN_ROUTES + [("get", "/api/papers"), ("get", "/api/papers/paper_0123456789"),
                                        ("post", "/api/papers/paper_0123456789/submit"), ("get", "/api/attempts"),
                                        ("get", "/api/attempts/att_0123456789"), ("get", f"/api/assets/{ex.id}/page_1.png")]:
        kw = {"json": {}} if method == "post" and "submit" in path else {}
        r = getattr(anon, method)(path.format(exam=ex.id), **kw) if kw else _call(anon, method, path, ex)
        assert r.status_code == 401, (method, path, r.status_code)
    storage.load_exam(ex.id)  # nothing was changed or deleted


def test_students_cannot_use_administrator_functions():
    ex = make_exam()
    c, _ = new_student()
    for method, path in ADMIN_ROUTES:
        r = _call(c, method, path, ex)
        assert r.status_code == 403, (method, path, r.status_code)
    assert storage.load_exam(ex.id).title == ex.title  # not edited, not deleted, not generated
    assert storage.load_exam(ex.id).status == "draft"


def test_administrator_can_use_the_whole_workflow(admin_account):
    c = admin_client(admin_account)
    ex = make_exam()
    assert any(e["id"] == ex.id for e in c.get("/api/exams").json()["exams"])
    body = c.get(f"/api/exams/{ex.id}").json()
    body.pop("stats", None)
    body["title"] = "Edited by the teacher"
    r = c.put(f"/api/exams/{ex.id}", json=body, headers=csrf_of(c))
    assert r.status_code == 200 and storage.load_exam(ex.id).title == "Edited by the teacher"
    assert c.get(f"/api/exams/{ex.id}/summary").status_code == 200
    paper = c.post(f"/api/exams/{ex.id}/generate", headers=csrf_of(c)).json()
    assert paper["paper_id"].startswith("paper_")
    assert c.delete(f"/api/exams/{ex.id}", headers=csrf_of(c)).status_code == 200


# ------------------------------------------- exam workflow and student isolation --
def _generated(admin_account, with_image=False):
    """Generated by the teacher, not published (a preview)."""
    a = admin_client(admin_account)
    ex = make_exam(with_image)
    paper = a.post(f"/api/exams/{ex.id}/generate", headers=csrf_of(a)).json()
    return a, ex, paper


def _published(admin_account, with_image=False):
    a, ex, paper = _generated(admin_account, with_image)
    r = a.post(f"/api/papers/{paper['paper_id']}/publish", headers=csrf_of(a))
    assert r.status_code == 200 and r.json()["published"] is True
    return a, ex, paper


def test_exam_render_submit_and_grade_still_work_for_a_student(admin_account):
    _, ex, paper = _published(admin_account)
    c, user = new_student()
    assert any(p["paper_id"] == paper["paper_id"] for p in c.get("/api/papers").json()["papers"])
    shown = c.get(f"/api/papers/{paper['paper_id']}")
    assert shown.status_code == 200
    q1 = next(q for q in shown.json()["questions"] if q["number"] == "1")
    assert "answer" not in q1 and "key" not in shown.json()  # the student view carries no answer key
    right = next(o["id"] for o in q1["options"] if o["text"] == "4")
    res = c.post(f"/api/papers/{paper['paper_id']}/submit", headers=csrf_of(c),
                 json={"responses": {q1["id"]: right}, "time_taken_s": 30, "student_id": "someone-else"}).json()
    assert res["score"] == 2 and res["pending_max"] == 3
    with db.session_scope() as s:
        row = s.get(Attempt, res["attempt_id"])
        assert row.student_id == user["id"]  # taken from the session, never from the request body
        assert row.state == "submitted"
    assert c.get(f"/api/attempts/{res['attempt_id']}").json()["score"] == 2
    bad = c.post(f"/api/papers/{paper['paper_id']}/submit", headers=csrf_of(c), json={"responses": ["not", "a", "dict"]})
    assert bad.status_code == 400
    assert c.post("/api/papers/paper_0000000000/submit", headers=csrf_of(c), json={"responses": {}}).status_code == 404


def test_students_cannot_see_each_others_attempts(admin_account):
    a, _, paper = _published(admin_account)
    alice, alice_u = new_student("Alice")
    bob, bob_u = new_student("Bob")
    att = alice.post(f"/api/papers/{paper['paper_id']}/submit", headers=csrf_of(alice), json={"responses": {}}).json()["attempt_id"]
    # Bob: the attempt does not exist for him (404, not 403), and it is not in his list
    assert bob.get(f"/api/attempts/{att}").status_code == 404
    assert all(x["attempt_id"] != att for x in bob.get("/api/attempts").json()["attempts"])
    assert bob.get("/api/attempts", params={"paper_id": paper["paper_id"]}).json()["attempts"] == []
    mine = alice.get("/api/attempts").json()["attempts"]
    assert [x["attempt_id"] for x in mine] == [att] and "student_id" not in mine[0]
    # the administrator/teacher sees every student's attempt
    everyone = a.get("/api/attempts", params={"paper_id": paper["paper_id"]}).json()["attempts"]
    assert any(x["attempt_id"] == att and x["student_id"] == alice_u["id"] for x in everyone)
    assert a.get(f"/api/attempts/{att}").status_code == 200
    # attempts cannot be changed through the API by anyone
    assert bob.put(f"/api/attempts/{att}", headers=csrf_of(bob), json={"score": 99}).status_code == 405
    assert bob.delete(f"/api/attempts/{att}", headers=csrf_of(bob)).status_code == 405


def test_student_image_access_is_limited_to_images_in_published_papers(admin_account):
    a, ex, paper = _published(admin_account, with_image=True)
    c, _ = new_student()
    assert c.get(f"/api/assets/{ex.id}/img_0123456789.png").status_code == 200
    assert c.get(f"/api/assets/{ex.id}/img_9876543210.png").status_code == 404  # extracted, but not in any paper
    assert c.get(f"/api/assets/{ex.id}/page_1.png").status_code == 404  # page previews may show the answer key
    for path in (f"/api/assets/{ex.id}/..%2F..%2Fexamforge.db", f"/api/assets/{ex.id}/x.png", "/api/assets/..%2F/img_0123456789.png"):
        assert c.get(path).status_code == 404
    assert a.get(f"/api/assets/{ex.id}/page_1.png").status_code == 200
    r = a.get(f"/api/assets/{ex.id}/img_9876543210.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.headers["x-content-type-options"] == "nosniff"


def test_injection_style_input_is_treated_as_data(admin_account):
    c, _ = new_student()
    for probe in ("' OR '1'='1", "att_0123456789' OR 1=1 --", "att_x; DROP TABLE users"):
        assert c.get(f"/api/attempts/{probe}").status_code == 404
    r = client().post("/api/auth/login", json={"email": "' OR 1=1 --", "password": "' OR '1'='1"})
    assert r.status_code == 401
    with db.session_scope() as s:
        assert s.execute(text("SELECT COUNT(*) FROM users")).scalar() >= 1


# ------------------------------------------------------- publication of papers --
def _student_ids(c: TestClient) -> set[str]:
    return {p["paper_id"] for p in c.get("/api/papers").json()["papers"]}


def test_drafts_and_unpublished_papers_are_not_listed_for_students(admin_account):
    a = admin_client(admin_account)
    ex = make_exam()  # a draft: never generated
    c, _ = new_student()
    assert all(p["exam_id"] != ex.id for p in c.get("/api/papers").json()["papers"])
    paper = a.post(f"/api/exams/{ex.id}/generate", headers=csrf_of(a)).json()
    assert paper["paper_id"] not in _student_ids(c)  # generated is not published
    listed = {p["paper_id"]: p for p in a.get("/api/papers").json()["papers"]}
    assert listed[paper["paper_id"]]["published"] is False  # the teacher sees it, marked unpublished
    assert all(p["published"] for p in c.get("/api/papers").json()["papers"])


def test_unpublished_papers_cannot_be_opened_submitted_or_have_images_fetched(admin_account):
    a, ex, paper = _generated(admin_account, with_image=True)
    pid = paper["paper_id"]
    c, _ = new_student()
    missing = c.get("/api/papers/paper_0000000000")
    r = c.get(f"/api/papers/{pid}")
    assert r.status_code == 404 and r.json() == missing.json()  # indistinguishable from a paper that does not exist
    assert c.post(f"/api/papers/{pid}/submit", headers=csrf_of(c), json={"responses": {}}).status_code == 404
    assert c.get(f"/api/assets/{ex.id}/img_0123456789.png").status_code == 404
    with db.session_scope() as s:
        assert s.scalar(select(Attempt.id).where(Attempt.paper_id == pid)) is None  # nothing was recorded
    # students cannot publish it themselves
    assert c.post(f"/api/papers/{pid}/publish", headers=csrf_of(c)).status_code == 403
    assert c.get(f"/api/papers/{pid}").status_code == 404


def test_published_papers_are_available_and_withdrawal_keeps_owners_results(admin_account):
    a, ex, paper = _published(admin_account, with_image=True)
    pid = paper["paper_id"]
    c, _ = new_student()
    other, _ = new_student()
    assert pid in _student_ids(c)
    assert c.get(f"/api/papers/{pid}").json()["published"] is True
    assert c.get(f"/api/assets/{ex.id}/img_0123456789.png").status_code == 200
    att = c.post(f"/api/papers/{pid}/submit", headers=csrf_of(c), json={"responses": {}}).json()["attempt_id"]
    assert a.post(f"/api/papers/{pid}/unpublish", headers=csrf_of(a)).json()["published"] is False
    assert pid not in _student_ids(c)
    assert c.get(f"/api/papers/{pid}").status_code == 404
    assert c.post(f"/api/papers/{pid}/submit", headers=csrf_of(c), json={"responses": {}}).status_code == 404
    assert c.get(f"/api/assets/{ex.id}/img_0123456789.png").status_code == 404
    # the submitted attempt stays with its owner, and only its owner
    assert c.get(f"/api/attempts/{att}").status_code == 200
    assert [x["attempt_id"] for x in c.get("/api/attempts").json()["attempts"]] == [att]
    assert other.get(f"/api/attempts/{att}").status_code == 404


def test_student_paper_never_contains_the_answer_key(admin_account):
    a, ex, paper = _published(admin_account)
    c, _ = new_student()
    doc = c.get(f"/api/papers/{paper['paper_id']}").json()
    key = storage.load_paper(paper["paper_id"])["key"]
    assert key  # there is a key on the server ...
    text_ = json.dumps(doc)
    for field in ("answer_key", '"key"', '"answer"', "model_answer", '"correct"'):
        assert field not in text_, field
    right = storage.load_exam(ex.id).questions[0].answer.option_ids[0]
    q1 = next(q for q in doc["questions"] if q["number"] == "1")
    assert right in [o["id"] for o in q1["options"]]  # ... the option is shown, but nothing marks it as correct
    assert set(q1) & {"answer", "key", "explanation"} == set()


def test_teacher_can_preview_and_submit_unpublished_papers(admin_account):
    a, ex, paper = _generated(admin_account, with_image=True)
    pid = paper["paper_id"]
    r = a.get(f"/api/papers/{pid}")
    assert r.status_code == 200 and r.json()["published"] is False
    assert a.get(f"/api/assets/{ex.id}/img_0123456789.png").status_code == 200
    assert a.post(f"/api/papers/{pid}/submit", headers=csrf_of(a), json={"responses": {}}).status_code == 200
    assert a.get(f"/api/exams/{ex.id}").status_code == 200  # editing still works


def test_publishing_a_new_version_replaces_the_previous_one(admin_account):
    a, ex, first = _published(admin_account)
    second = a.post(f"/api/exams/{ex.id}/generate", headers=csrf_of(a)).json()
    c, _ = new_student()
    assert first["paper_id"] in _student_ids(c) and second["paper_id"] not in _student_ids(c)  # regenerating alone changes nothing
    a.post(f"/api/papers/{second['paper_id']}/publish", headers=csrf_of(a))
    ids = _student_ids(c)
    assert second["paper_id"] in ids and first["paper_id"] not in ids
    assert a.post("/api/papers/paper_0000000000/publish", headers=csrf_of(a)).status_code == 404


def test_deleting_a_draft_withdraws_its_papers(admin_account):
    a, ex, paper = _published(admin_account)
    c, _ = new_student()
    assert paper["paper_id"] in _student_ids(c)
    assert a.delete(f"/api/exams/{ex.id}", headers=csrf_of(a)).status_code == 200
    assert paper["paper_id"] not in _student_ids(c)
    assert c.get(f"/api/papers/{paper['paper_id']}").status_code == 404


def test_upgrading_an_existing_database_leaves_existing_papers_unpublished(tmp_path):
    """Papers created before the publication migration are not assumed to be published."""
    code = (
        "from alembic import command\n"
        "from alembic.config import Config\n"
        "from sqlalchemy import create_engine, event, text\n"
        "from app import db\n"
        f"eng = create_engine('sqlite:///{(tmp_path / 'old.db').as_posix()}')\n"
        # foreign keys enforced, as the application runs SQLite
        "event.listen(eng, 'connect', lambda c, r: c.execute('PRAGMA foreign_keys=ON'))\n"
        "def run(fn, rev):\n"
        "    cfg = Config(); cfg.set_main_option('script_location', str(db.MIGRATIONS_DIR))\n"
        "    with eng.begin() as conn:\n"
        "        cfg.attributes['connection'] = conn; fn(cfg, rev)\n"
        "up = lambda rev: run(command.upgrade, rev)\n"
        "down = lambda rev: run(command.downgrade, rev)\n"
        "up('0001')\n"
        "with eng.begin() as conn:\n"
        "    conn.execute(text(\"INSERT INTO papers (id, title, paper, answer_key, created_at) VALUES "
        "('paper_0123456789', 't', '{}', '{}', '2026-01-01 00:00:00')\"))\n"
        # an attempt referencing the paper: a table rebuild of papers would fail on it
        "    conn.execute(text(\"INSERT INTO attempts (id, paper_id, state, result, created_at) VALUES "
        "('att_0123456789', 'paper_0123456789', 'submitted', '{}', '2026-01-01 00:00:00')\"))\n"
        "up('head')\n"
        "with eng.connect() as conn:\n"
        "    print(conn.execute(text(\"SELECT published_at IS NULL FROM papers WHERE id='paper_0123456789'\")).scalar())\n"
        "    print(conn.execute(text('SELECT version_num FROM alembic_version')).scalar())\n"
        "    print(conn.execute(text('SELECT COUNT(*) FROM attempts')).scalar())\n"
        "down('0001')\n"
        "with eng.connect() as conn:\n"
        "    print(conn.execute(text('SELECT version_num FROM alembic_version')).scalar())\n")
    assert _run(code, tmp_path).split() == ["1", "0002", "1", "0001"]


# ---------------------------------------------------------------- file storage --
def test_local_file_store_persists_and_refuses_unsafe_keys(tmp_path):
    a = filestore.LocalFileStore(tmp_path)
    a.put("uploads/job_0123456789/paper.pdf", b"%PDF-1.4 data")
    b = filestore.LocalFileStore(tmp_path)  # a new instance, as after a restart
    assert b.get("uploads/job_0123456789/paper.pdf") == b"%PDF-1.4 data"
    assert b.exists("uploads/job_0123456789/paper.pdf")
    assert b.get("uploads/job_0123456789/missing.pdf") is None
    for key in ("../secret", "/etc/passwd", "uploads/../../x", "uploads\\x", "C:/Windows/x", "onlyonelevel", ""):
        with pytest.raises(ValueError):
            b.put(key, b"x")
    b.delete("uploads/job_0123456789/paper.pdf")
    assert not b.exists("uploads/job_0123456789/paper.pdf")


class _StubS3:
    """In-memory stand-in for a boto3 S3 client (no network, no credentials)."""

    class _NoSuchKey(Exception):
        response = {"Error": {"Code": "NoSuchKey"}}

    def __init__(self):
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}

    def put_object(self, Bucket, Key, Body, ContentType):  # noqa: N803 - boto3 argument names
        self.objects[(Bucket, Key)] = (Body, ContentType)

    def get_object(self, Bucket, Key):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            raise self._NoSuchKey()
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)][0])}

    def head_object(self, Bucket, Key):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            e = self._NoSuchKey()
            e.response = {"Error": {"Code": "404"}}
            raise e
        return {}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.objects.pop((Bucket, Key), None)


def test_s3_store_uses_the_bucket_and_prefix():
    stub = _StubS3()
    s3 = filestore.S3FileStore("bucket", "examforge/", client=stub)
    s3.put("assets/exam_0123456789/img_0123456789.png", b"png", "image/png")
    assert ("bucket", "examforge/assets/exam_0123456789/img_0123456789.png") in stub.objects
    assert s3.get("assets/exam_0123456789/img_0123456789.png") == b"png"
    assert s3.get("assets/exam_0123456789/none.png") is None
    assert s3.exists("assets/exam_0123456789/img_0123456789.png") and not s3.exists("assets/exam_0123456789/none.png")
    with pytest.raises(ValueError):
        s3.put("../escape", b"x")
    with pytest.raises(filestore.StorageError):
        filestore.S3FileStore("", client=stub)


def test_uploads_and_extracted_images_go_through_the_configured_store(admin_account):
    """The importer writes to whatever store is configured (here an S3 stub), and the asset route serves from it."""
    stub = _StubS3()
    previous = filestore.get_store()
    filestore.set_store(filestore.S3FileStore("bucket", "", client=stub))
    try:
        pdf = _one_page_pdf_with_image()
        job = pipeline.submit("Paper with figure.pdf", pdf, uploaded_by=None)
        t0 = time.time()
        while job.status in ("queued", "running"):
            time.sleep(0.05)
            assert time.time() - t0 < 120
        assert job.status == "done", job.error
        keys = {k for (_, k) in stub.objects}
        assert f"uploads/{job.id}/Paper with figure.pdf" in keys
        assert any(k.startswith(f"assets/{job.exam_id}/img_") for k in keys)
        with db.session_scope() as s:
            rec = s.scalar(select(StoredFile).where(StoredFile.job_id == job.id))
            assert rec.kind == "question_paper_upload" and rec.size_bytes == len(pdf) and len(rec.sha256) == 64
        a = admin_client(admin_account)
        img = next(k for k in keys if k.startswith(f"assets/{job.exam_id}/img_"))
        assert a.get("/api/" + img).content == stub.objects[("bucket", img)][0]
    finally:
        filestore.set_store(previous)


def _one_page_pdf_with_image() -> bytes:
    import pymupdf as fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "1. Look at the figure below and name the shape. (2 marks)", fontsize=11)
    buf = io.BytesIO()
    im = Image.new("RGB", (120, 120), "white")
    for x in range(20, 100):
        for y in (20, 99):
            im.putpixel((x, y), (0, 0, 0))
            im.putpixel((y, x), (0, 0, 0))
    im.save(buf, "PNG")
    page.insert_image(fitz.Rect(72, 90, 192, 210), stream=buf.getvalue())
    page.insert_text((72, 240), "2. State Ohm's law. (2 marks)", fontsize=11)
    return doc.tobytes()


# -------------------------------------------------------- persistence (restart) --
def _run(code: str, data_dir: Path, stdin: str | None = None) -> str:
    env = {**os.environ, "EXAMFORGE_DATA": str(data_dir), "PYTHONIOENCODING": "utf-8"}
    env.pop("EXAMFORGE_DATABASE_URL", None)
    env.pop("DATABASE_URL", None)
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT / "backend"), env=env, input=stdin,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _manage(args: list[str], data_dir: Path, stdin: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "EXAMFORGE_DATA": str(data_dir), "PYTHONIOENCODING": "utf-8"}
    env.pop("EXAMFORGE_DATABASE_URL", None)
    env.pop("DATABASE_URL", None)
    return subprocess.run([sys.executable, str(ROOT / "backend" / "manage.py"), *args], env=env, input=stdin,
                          capture_output=True, text=True, timeout=120)


def test_accounts_exams_papers_and_attempts_survive_a_restart(tmp_path):
    """Written by one process, read by a second one: nothing depends on process memory."""
    write = (
        "from app import auth, generator, storage\n"
        "from app.schema import Exam, Question, Section, Option, Answer\n"
        "sec = Section(title='A'); o = Option(label='a', text='yes')\n"
        "ex = Exam(title='Persisted', sections=[sec], questions=[Question(number='1', type='mcq_single', text='Q?', marks=1,"
        " section_id=sec.id, options=[o, Option(label='b', text='no')], answer=Answer(status='extracted', option_ids=[o.id]))])\n"
        "storage.save_exam(ex)\n"
        "u = auth.create_user('restart@example.test', 'correct horse battery 7', 'R')\n"
        "p = generator.generate(storage.load_exam(ex.id))\n"
        "r = generator.grade(p['paper_id'], {p['questions'][0]['id']: p['questions'][0]['options'][0]['id']}, student_id=u['id'])\n"
        "print(ex.id, p['paper_id'], r['attempt_id'], u['id'])\n")
    exam_id, paper_id, attempt_id, user_id = _run(write, tmp_path).split()
    read = (
        "from app import auth, storage\n"
        f"print(storage.load_exam('{exam_id}').title)\n"
        f"print(storage.load_paper('{paper_id}') is not None)\n"
        f"a = storage.load_attempt('{attempt_id}'); print(a['student_id'] == '{user_id}', a['result']['score'])\n"
        "u, tok, csrf = auth.login('restart@example.test', 'correct horse battery 7', '127.0.0.1')\n"
        "print(u['id'] == auth.resolve(tok).id)\n")
    assert _run(read, tmp_path).split() == ["Persisted", "True", "True", "1.0", "True"]
    assert (tmp_path / "examforge.db").is_file()


def test_manage_creates_the_single_admin_without_echoing_the_password(tmp_path):
    r = _manage(["create-admin", "--email", "Owner@Example.test", "--name", "Owner", "--password-stdin"], tmp_path, PASSWORD + "\n")
    assert r.returncode == 0, r.stderr
    assert PASSWORD not in r.stdout + r.stderr
    again = _manage(["create-admin", "--email", "other@example.test", "--name", "Other", "--password-stdin"], tmp_path, PASSWORD + "\n")
    assert again.returncode != 0 and "only one" in (again.stdout + again.stderr)
    out = _run("from app import auth\nu, t, c = auth.login('owner@example.test', 'correct horse battery 7', 'x')\nprint(u['role'])\n", tmp_path)
    assert out.strip() == ROLE_ADMIN


def test_legacy_json_records_are_imported_without_being_discarded(tmp_path):
    """Exams, papers and attempts written by the file-based version are copied in; the files stay as they were."""
    seed = (
        "import json\n"
        "from pathlib import Path\n"
        "from app import generator, storage\n"
        "from app.schema import Exam, Question, Section, Option, Answer\n"
        "sec = Section(title='A'); o = Option(label='a', text='yes')\n"
        "ex = Exam(title='Legacy draft', sections=[sec], questions=[Question(number='1', type='mcq_single', text='Q?', marks=1,"
        " section_id=sec.id, options=[o, Option(label='b', text='no')], answer=Answer(status='extracted', option_ids=[o.id]))])\n"
        "for d in (storage.EXAMS, storage.GENERATED, storage.ATTEMPTS): d.mkdir(parents=True, exist_ok=True)\n"
        "(storage.EXAMS / f'{ex.id}.json').write_text(ex.model_dump_json(), encoding='utf-8')\n"
        "p = generator.generate(ex)\n"  # writes the paper to the database of this scratch folder ...
        "stored = storage.load_paper(p['paper_id'])\n"
        "(storage.GENERATED / f\"{p['paper_id']}.json\").write_text(json.dumps(stored), encoding='utf-8')\n"
        "r = generator.grade(p['paper_id'], {})\n"
        "(storage.ATTEMPTS / f\"{r['attempt_id']}.json\").write_text(json.dumps(r), encoding='utf-8')\n"
        "(storage.EXAMS / 'broken.json').write_text('{not json', encoding='utf-8')\n"
        "print(ex.id, p['paper_id'], r['attempt_id'])\n")
    src = tmp_path / "src"
    exam_id, paper_id, attempt_id = _run(seed, src).split()
    legacy = tmp_path / "legacy"  # ... so the files are copied to a folder whose database has never seen them
    import shutil

    for d in ("exams", "generated", "attempts"):
        shutil.copytree(src / d, legacy / d)
    before = {p.name: p.read_bytes() for p in legacy.rglob("*.json")}
    dry = _manage(["import-legacy", "--dry-run"], legacy)
    assert dry.returncode == 0 and "would import 1" in dry.stdout
    first = _manage(["import-legacy"], legacy)
    assert first.returncode == 0, first.stderr
    assert "exams: imported 1" in first.stdout and "papers: imported 1" in first.stdout and "attempts: imported 1" in first.stdout
    assert "not importable 1" in first.stdout  # the broken file is reported, not silently dropped
    second = _manage(["import-legacy"], legacy)
    assert "exams: imported 0, already in the database 1" in second.stdout  # idempotent
    assert {p.name: p.read_bytes() for p in legacy.rglob("*.json")} == before  # source files untouched
    out = _run(f"from app import storage\nprint(storage.load_exam('{exam_id}').title)\n"
               f"print(storage.load_paper('{paper_id}')['key'] is not None)\n"
               f"print(storage.load_attempt('{attempt_id}')['student_id'])\n", legacy)
    assert out.split() == ["Legacy", "draft", "True", "None"]
