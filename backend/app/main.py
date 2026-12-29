"""Saptaveda examination platform — HTTP API and static frontend.

Access control (enforced here, on the server):

* public: ``/api/health``, ``/api/auth/register|login|logout|me``, the static frontend;
* administrator/teacher only: uploads and import jobs, examination drafts (list, read, edit, delete, summary,
  generate), page previews, the attempt list of every student;
* administrator/teacher only, also: publishing and withdrawing generated papers. A generated paper is a preview until
  it is published explicitly;
* students: listing, reading (without the answer key), submitting and seeing the images of **published** papers only,
  and **their own** attempts. An unpublished paper or someone else's attempt is reported as 404, exactly as if it
  did not exist.
"""
from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import auth, db, generator, pipeline, resources, storage
from .auth import Principal, require_admin, require_user
from .filestore import get_store
from .importers import ocr, pdf_importer
from .richtext import _tex_to_mathml
from .schema import QUESTION_TYPES, Exam
from .validation import REVIEW_STATUSES, exam_stats, validate_exam

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
log = logging.getLogger("examforge")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.engine()  # connect and apply pending migrations before serving
    get_store()
    _warn_about_legacy_files()
    yield


app = FastAPI(title="Saptaveda examination platform", lifespan=lifespan)
app.include_router(auth.router)
ADMIN = [Depends(require_admin)]

CSP = ("default-src 'self'; img-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def _cross_site(request: Request) -> bool:
    """A state-changing request sent by another site (checked before any session or CSRF token is looked at)."""
    site = request.headers.get("sec-fetch-site")
    if site and site not in ("same-origin", "none"):
        return True
    origin = request.headers.get("origin")
    if origin:
        if origin == "null":
            return True
        host = request.headers.get("host", "")
        return urlsplit(origin).netloc.lower() != host.lower()
    return False


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if request.method in UNSAFE and request.url.path.startswith("/api/") and _cross_site(request):
        resp = JSONResponse({"detail": "Cross-site requests are not allowed."}, status_code=403)
    else:
        resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    if request.url.scheme == "https":
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith("/api/") or request.url.path.endswith((".js", ".css", ".html", "/")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _warn_about_legacy_files() -> None:
    """Records from the file-based version are never discarded; say so if they have not been imported yet."""
    legacy = [d for d in (storage.EXAMS, storage.GENERATED, storage.ATTEMPTS) if d.is_dir() and any(d.glob("*.json"))]
    if legacy:
        log.warning("Examination records from the earlier file storage were found in %s. They are kept as they are. "
                    "Run 'python backend/manage.py import-legacy' to copy them into the database.",
                    ", ".join(str(d) for d in legacy))


def _stamp_content_reviews(exam: Exam, old: Exam) -> None:
    """The extraction findings are the server's: an edited draft cannot drop them (which would bypass the review gate).
    A teacher's content-review decision is kept with the time the server first saw it."""
    from .schema import now_iso

    prev = {q.id: q for q in old.questions}
    for q in exam.questions:
        o = prev.get(q.id)
        if o is not None:
            q.metadata["extraction_issues"] = o.metadata.get("extraction_issues", [])
        review = q.metadata.get("content_review")
        if review is None:
            continue
        if not isinstance(review, dict) or review.get("status") not in REVIEW_STATUSES:
            q.metadata.pop("content_review", None)  # anything else is not a decision
            continue
        before = (o.metadata.get("content_review") or {}) if o is not None else {}
        same = isinstance(before, dict) and before.get("status") == review["status"] and before.get("at")
        q.metadata["content_review"] = {"status": review["status"], "at": before["at"] if same else now_iso(), "by": "teacher"}


def _exam_or_404(exam_id: str) -> Exam:
    try:
        return storage.load_exam(exam_id)
    except KeyError:
        raise HTTPException(404, "Examination not found")


def _with_stats(exam: Exam) -> dict:
    d = exam.model_dump()
    d["stats"] = exam_stats(exam)
    return d


def _user_id(request: Request) -> str | None:
    p = getattr(request.state, "principal", None)
    return p.id if p else None


@app.get("/api/health")
def health():
    # engine_available() must not load the OCR models: Render calls this endpoint every few seconds
    try:
        with db.engine().connect():
            pass
        database = {"ok": True, "dialect": db.dialect()}
    except Exception:
        log.exception("database health check failed")
        database = {"ok": False}
    return {"ok": database["ok"], "database": database, "storage": get_store().name,
            "ocr_engine": ocr.engine_available(), "tex_to_mathml": _tex_to_mathml is not None,
            "max_upload_mb": pipeline.MAX_BYTES // 1_000_000, "formats": sorted(set(pipeline.EXTENSIONS)),
            "question_types": QUESTION_TYPES, "memory": resources.snapshot(),
            "limits": {"pdf_pages": pdf_importer.MAX_PAGES, "ocr_pages": pdf_importer.MAX_OCR_PAGES,
                       "process_seconds": pipeline.MAX_SECONDS, "workers": pipeline.WORKERS}}


# ------------------------------------------------- administrator/teacher --
@app.post("/api/upload", dependencies=ADMIN)
async def upload(request: Request, files: list[UploadFile] = File(...)):
    if len(files) > 10:
        raise HTTPException(400, "Upload at most 10 files at a time.")
    jobs = []
    for f in files:
        data = await f.read(pipeline.MAX_BYTES + 1)
        try:
            job = pipeline.submit(f.filename or "upload", data, uploaded_by=_user_id(request))
        except pipeline.QueueFullError as e:
            if not jobs:
                raise HTTPException(503, str(e))
            break
        jobs.append(job.to_dict())
    return {"jobs": jobs}


@app.get("/api/jobs/{job_id}", dependencies=ADMIN)
def job(job_id: str):
    j = pipeline.get_job(job_id)
    if not j:
        raise HTTPException(404, "Job not found")
    return j


@app.get("/api/exams", dependencies=ADMIN)
def exams():
    return {"exams": storage.list_exams()}


@app.get("/api/exams/{exam_id}", dependencies=ADMIN)
def get_exam(exam_id: str):
    return _with_stats(_exam_or_404(exam_id))


@app.put("/api/exams/{exam_id}", dependencies=ADMIN)
def put_exam(exam_id: str, exam: Exam = Body(...)):
    old = _exam_or_404(exam_id)
    if exam.id != exam_id:
        raise HTTPException(400, "Examination id mismatch")
    exam.import_report = old.import_report  # the import report is not editable
    exam.created_at = old.created_at
    _stamp_content_reviews(exam, old)
    validate_exam(exam)
    storage.save_exam(exam)
    return _with_stats(exam)


@app.delete("/api/exams/{exam_id}", dependencies=ADMIN)
def del_exam(exam_id: str):
    _exam_or_404(exam_id)
    storage.delete_exam(exam_id)
    return {"ok": True}


@app.get("/api/exams/{exam_id}/summary", dependencies=ADMIN)
def summary(exam_id: str):
    exam = _exam_or_404(exam_id)
    validate_exam(exam)
    return {"exam_id": exam.id, "title": exam.title, "report": exam.import_report.model_dump() if exam.import_report else None,
            "stats": exam_stats(exam), "sections": [s.model_dump() for s in exam.sections], "languages": exam.languages}


@app.post("/api/exams/{exam_id}/generate", dependencies=ADMIN)
def generate(exam_id: str, request: Request = None):  # type: ignore[assignment]
    exam = _exam_or_404(exam_id)
    validate_exam(exam)
    try:
        paper = generator.generate(exam, created_by=_user_id(request) if request is not None else None)
    except generator.ReviewRequiredError as e:
        # 409: the draft is fine to keep editing, but it is not in a state that may be published
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    exam.status = "generated"
    storage.save_exam(exam)
    return paper


# ---------------------------------------------------- any signed-in user --
def _paper_for(paper_id: str, p: Principal) -> dict:
    """The stored paper if this user may use it. A generated paper is the teacher's preview until it is published:
    to a student an unpublished paper is reported exactly like a missing one, so ids cannot be probed."""
    stored = storage.load_paper(paper_id)
    if not stored or (not p.is_admin and not stored["published"]):
        raise HTTPException(404, "Paper not found")
    return stored


@app.get("/api/papers")
def papers(p: Principal = Depends(require_user)):
    """Students: the papers the teacher published (no questions or keys). Administrator/teacher: every generated
    paper with its publication state."""
    return {"papers": storage.list_papers(published_only=not p.is_admin)}


@app.get("/api/papers/{paper_id}")
def paper(paper_id: str, p: Principal = Depends(require_user)):
    stored = _paper_for(paper_id, p)
    return {**stored["paper"], "published": stored["published"]}  # the answer key is never sent


@app.post("/api/papers/{paper_id}/publish", dependencies=ADMIN)
def publish(paper_id: str, request: Request):
    """Make this paper available to students (it replaces any earlier published paper of the same draft)."""
    if not storage.set_paper_published(paper_id, True, by=_user_id(request)):
        raise HTTPException(404, "Paper not found")
    return {"paper_id": paper_id, "published": True}


@app.post("/api/papers/{paper_id}/unpublish", dependencies=ADMIN)
def unpublish(paper_id: str):
    """Withdraw a paper from students. Attempts already submitted stay with their owners."""
    if not storage.set_paper_published(paper_id, False):
        raise HTTPException(404, "Paper not found")
    return {"paper_id": paper_id, "published": False}


@app.post("/api/papers/{paper_id}/submit")
def submit(paper_id: str, body: dict = Body(...), p: Principal = Depends(require_user)):
    _paper_for(paper_id, p)  # students can only submit published papers; the teacher can submit a preview
    if not isinstance(body, dict):
        raise HTTPException(400, "Invalid submission.")
    responses = body.get("responses") or {}
    if not isinstance(responses, dict) or len(responses) > 5000:
        raise HTTPException(400, "Invalid submission.")
    started_at = body.get("started_at")
    time_taken = body.get("time_taken_s")
    try:
        return generator.grade(paper_id, responses, started_at if isinstance(started_at, str) else None,
                               time_taken if isinstance(time_taken, (int, float)) else None, student_id=p.id)
    except KeyError:
        raise HTTPException(404, "Paper not found")
    except (ValueError, TypeError, IndexError, AttributeError):
        raise HTTPException(400, "The submission does not match this paper.")


@app.get("/api/attempts")
def attempts(paper_id: str | None = None, p: Principal = Depends(require_user)):
    """A student sees only their own attempts; the administrator/teacher sees every attempt."""
    return {"attempts": storage.list_attempts(student_id=p.id, paper_id=paper_id, all_students=p.is_admin)}


@app.get("/api/attempts/{attempt_id}")
def attempt(attempt_id: str, p: Principal = Depends(require_user)):
    a = storage.load_attempt(attempt_id)
    # someone else's attempt is reported exactly like a missing one, so ids cannot be probed
    if a is None or (not p.is_admin and a["student_id"] != p.id):
        raise HTTPException(404, "Attempt not found")
    result = a["result"]
    if not p.is_admin:
        stored = storage.load_paper(result.get("paper_id", ""))
        if stored and not stored["paper"].get("show_results", True):
            result = {k: v for k, v in result.items() if k != "details"}
    return result


ASSET_NAME = re.compile(r"^(?:img_[0-9a-f]{10}|page_\d{1,4})\.png$")  # extracted images and rendered page previews


@app.get("/api/assets/{exam_id}/{name}")
def asset(exam_id: str, name: str, p: Principal = Depends(require_user)):
    try:
        storage.safe_id(exam_id)
    except KeyError:
        raise HTTPException(404)
    if not ASSET_NAME.match(name):
        raise HTTPException(404)
    if not p.is_admin:
        # students see only images shown in a generated paper; never page previews (they can show the answer key)
        if name.startswith("page_") or not storage.exam_has_public_asset(exam_id, name):
            raise HTTPException(404)
    data = get_store().get(f"assets/{exam_id}/{name}")
    if data is None:
        raise HTTPException(404)
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    logging.getLogger("examforge").exception("unhandled error on %s", request.url.path)
    return JSONResponse({"detail": "Internal error. The details were logged on the server."}, status_code=500)


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


app.mount("/static", StaticFiles(directory=FRONTEND), name="static")
