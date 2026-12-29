"""Examination data storage.

Drafts, generated papers (with their separate answer keys) and student attempts are rows in the database
(``app.db``/``app.models``); files (uploaded originals, extracted images, page previews) go through the file store
(``app.filestore``). The functions below keep the interface the rest of the application already used, so the
importers, generator and API did not need to change shape.

Earlier versions kept these records as JSON files under ``EXAMFORGE_DATA/{exams,generated,attempts}``. Those files
are left untouched; ``python backend/manage.py import-legacy`` copies them into the database (see
``docs/PHASE1_CORE_PLATFORM_FOUNDATION.md``).
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import delete, select, update

from .schema import Exam, now_iso

ROOT = Path(os.environ.get("EXAMFORGE_DATA", Path(__file__).resolve().parents[2] / "data"))
# locations used by the local file store (files keep the paths they had before the database was introduced)
UPLOADS = ROOT / "uploads"  # original documents (untrusted, never served)
ASSETS = ROOT / "assets"  # re-encoded images extracted from documents
# legacy JSON record folders (read only by the legacy import)
EXAMS = ROOT / "exams"
GENERATED = ROOT / "generated"
ATTEMPTS = ROOT / "attempts"

ROOT.mkdir(parents=True, exist_ok=True)

SAFE_ID = re.compile(r"^[a-z]+_[0-9a-f]{10}$")


def safe_id(x: str) -> str:
    if not SAFE_ID.match(x or ""):
        raise KeyError(x)
    return x


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite returns naive datetimes; every stored time is UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return as_utc(datetime.fromisoformat(str(s).replace("Z", "+00:00")))
    except ValueError:
        return None


def _session():
    from .db import session_scope

    return session_scope()


# ------------------------------------------------------------------ exams --
def save_exam(exam: Exam, created_by: Optional[str] = None) -> Exam:
    from .models import ExamRecord

    exam.updated_at = now_iso()
    doc = exam.model_dump(mode="json")
    rep = exam.import_report
    now = utcnow()
    with _session() as s:
        row = s.get(ExamRecord, safe_id(exam.id))
        if row is None:
            row = ExamRecord(id=exam.id, created_at=parse_iso(exam.created_at) or now, created_by=created_by)
            s.add(row)
        row.title = (exam.title or "")[:300]
        row.subject = (exam.subject or "")[:120] or None
        row.status = exam.status or "draft"
        row.question_count = len(exam.questions)
        row.source_filename = (rep.filename[:300] if rep and rep.filename else None)
        row.source_format = rep.format if rep else None
        row.document = doc
        row.updated_at = now
    return exam


def load_exam(exam_id: str) -> Exam:
    from .models import ExamRecord

    with _session() as s:
        row = s.get(ExamRecord, safe_id(exam_id))
        if row is None:
            raise KeyError(exam_id)
        return Exam.model_validate(row.document)


def list_exams() -> list[dict]:
    from .models import ExamRecord

    cols = (ExamRecord.id, ExamRecord.title, ExamRecord.subject, ExamRecord.status, ExamRecord.question_count,
            ExamRecord.updated_at, ExamRecord.source_filename, ExamRecord.source_format)
    with _session() as s:
        rows = s.execute(select(*cols).order_by(ExamRecord.updated_at.desc())).all()
    return [{"id": r.id, "title": r.title, "subject": r.subject, "status": r.status, "questions": r.question_count,
             "updated_at": as_utc(r.updated_at).isoformat(timespec="seconds"), "source": r.source_filename,
             "format": r.source_format} for r in rows]


def delete_exam(exam_id: str) -> None:
    """Delete a draft. Papers generated from it (and the attempts on them) are kept, but they are withdrawn from
    students and lose the link to the draft."""
    from .models import ExamRecord, PaperRecord

    eid = safe_id(exam_id)
    with _session() as s:
        s.execute(update(PaperRecord).where(PaperRecord.exam_id == eid).values(published_at=None, published_by=None))
        s.execute(delete(ExamRecord).where(ExamRecord.id == eid))


# ----------------------------------------------------------------- papers --
def save_paper(paper: dict, key: dict, created_by: Optional[str] = None) -> None:
    from .models import ExamRecord, PaperRecord

    with _session() as s:
        exam_id = paper.get("exam_id")
        if exam_id and s.get(ExamRecord, exam_id) is None:
            exam_id = None  # generated from a draft that is not in the database (tests calling generate() directly)
        s.add(PaperRecord(id=safe_id(paper["paper_id"]), exam_id=exam_id, title=(paper.get("title") or "")[:300],
                          paper=paper, answer_key=key, created_by=created_by, created_at=utcnow()))


def load_paper(paper_id: str) -> Optional[dict]:
    """``{"paper": …, "key": …, "published": bool}`` or None. The key must never be sent to a student."""
    from .models import PaperRecord

    try:
        pid = safe_id(paper_id)
    except KeyError:
        return None
    with _session() as s:
        row = s.get(PaperRecord, pid)
        if row is None:
            return None
        return {"paper": row.paper, "key": row.answer_key, "published": row.published_at is not None}


def list_papers(published_only: bool = True) -> list[dict]:
    """Candidate-safe listing of generated papers (no questions, no keys), newest first.

    ``published_only`` (the student view) returns only papers the teacher published explicitly; the
    administrator/teacher view lists every generated paper with its publication state."""
    from .models import PaperRecord

    q = (select(PaperRecord.id, PaperRecord.exam_id, PaperRecord.paper, PaperRecord.created_at, PaperRecord.published_at)
         .order_by(PaperRecord.created_at.desc()))
    if published_only:
        q = q.where(PaperRecord.published_at.is_not(None))
    with _session() as s:
        rows = s.execute(q).all()
    out = []
    for r in rows:
        p = r.paper
        out.append({"paper_id": r.id, "exam_id": r.exam_id, "title": p.get("title"), "subject": p.get("subject"),
                    "duration_minutes": p.get("duration_minutes"), "total_marks": p.get("total_marks"),
                    "questions": len(p.get("questions") or []), "generated_at": as_utc(r.created_at).isoformat(timespec="seconds"),
                    "published": r.published_at is not None,
                    "published_at": as_utc(r.published_at).isoformat(timespec="seconds") if r.published_at else None})
    return out


def set_paper_published(paper_id: str, published: bool, by: Optional[str] = None) -> bool:
    """Publish or withdraw a paper; False if it does not exist.

    Publishing makes this paper the one students see for its examination: any other published paper generated from
    the same draft is withdrawn in the same transaction. Attempts already made on a withdrawn paper are kept."""
    from .models import PaperRecord

    try:
        pid = safe_id(paper_id)
    except KeyError:
        return False
    with _session() as s:
        row = s.get(PaperRecord, pid)
        if row is None:
            return False
        if not published:
            row.published_at = None
            row.published_by = None
            return True
        if row.exam_id:
            s.execute(update(PaperRecord).where(PaperRecord.exam_id == row.exam_id, PaperRecord.id != pid,
                                                PaperRecord.published_at.is_not(None))
                      .values(published_at=None, published_by=None))
        if row.published_at is None:
            row.published_at = utcnow()
            row.published_by = by
        return True


def exam_has_public_asset(exam_id: str, name: str) -> bool:
    """True if a *published* paper of this exam shows the image ``name`` to candidates."""
    from .models import PaperRecord

    url = f"/api/assets/{safe_id(exam_id)}/{name}"
    with _session() as s:
        for (paper,) in s.execute(select(PaperRecord.paper).where(PaperRecord.exam_id == exam_id,
                                                                  PaperRecord.published_at.is_not(None))):
            for q in paper.get("questions") or []:
                if any(a.get("url") == url for a in q.get("assets") or []):
                    return True
                for part in q.get("parts") or []:
                    if any(a.get("url") == url for a in part.get("assets") or []):
                        return True
            for psg in paper.get("passages") or []:
                if any(a.get("url") == url for a in psg.get("assets") or []):
                    return True
    return False


# --------------------------------------------------------------- attempts --
def save_attempt(result: dict, student_id: Optional[str] = None) -> None:
    from .models import Attempt

    now = utcnow()
    tt = result.get("time_taken_s")
    with _session() as s:
        s.add(Attempt(id=safe_id(result["attempt_id"]), paper_id=result["paper_id"], student_id=student_id,
                      state="submitted", submitted_at=parse_iso(result.get("submitted_at")) or now,
                      client_started_at=(str(result.get("started_at"))[:40] if result.get("started_at") else None),
                      client_time_taken_s=int(tt) if isinstance(tt, (int, float)) and 0 <= tt < 10 ** 8 else None,
                      score=result.get("score"), result=result, created_at=now))


def load_attempt(attempt_id: str) -> Optional[dict]:
    """``{"student_id": …, "result": …}`` or None."""
    from .models import Attempt

    try:
        aid = safe_id(attempt_id)
    except KeyError:
        return None
    with _session() as s:
        row = s.get(Attempt, aid)
        if row is None:
            return None
        return {"student_id": row.student_id, "result": row.result}


def list_attempts(student_id: Optional[str] = None, paper_id: Optional[str] = None, all_students: bool = False) -> list[dict]:
    """Attempt summaries. Without ``all_students`` only ``student_id``'s own attempts are returned."""
    from .models import Attempt, PaperRecord, User

    q = (select(Attempt.id, Attempt.paper_id, Attempt.student_id, Attempt.state, Attempt.score, Attempt.submitted_at,
                Attempt.result, PaperRecord.title, User.display_name)
         .join(PaperRecord, PaperRecord.id == Attempt.paper_id)
         .outerjoin(User, User.id == Attempt.student_id)
         .order_by(Attempt.submitted_at.desc()))
    if not all_students:
        if not student_id:
            return []
        q = q.where(Attempt.student_id == student_id)
    if paper_id:
        q = q.where(Attempt.paper_id == paper_id)
    with _session() as s:
        rows = s.execute(q.limit(500)).all()
    return [{"attempt_id": r.id, "paper_id": r.paper_id, "title": r.title, "state": r.state, "score": r.score,
             "total_marks": (r.result or {}).get("total_marks"), "auto_max": (r.result or {}).get("auto_max"), "pending_max": (r.result or {}).get("pending_max"),
             "submitted_at": as_utc(r.submitted_at).isoformat(timespec="seconds") if r.submitted_at else None,
             **({"student_id": r.student_id, "student_name": r.display_name} if all_students else {})} for r in rows]


# ------------------------------------------------------------ import jobs --
def save_job(job_id: str, status: str, payload: dict, created_by: Optional[str] = None) -> None:
    from .models import ImportJob

    now = utcnow()
    with _session() as s:
        row = s.get(ImportJob, safe_id(job_id))
        if row is None:
            s.add(ImportJob(id=job_id, status=status, payload=payload, created_by=created_by, created_at=now, updated_at=now))
        else:
            row.status = status
            row.payload = payload
            row.updated_at = now


def load_job(job_id: str) -> Optional[dict]:
    from .models import ImportJob

    try:
        jid = safe_id(job_id)
    except KeyError:
        return None
    with _session() as s:
        row = s.get(ImportJob, jid)
        return dict(row.payload) if row is not None else None
