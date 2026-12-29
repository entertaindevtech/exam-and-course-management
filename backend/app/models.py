"""Relational tables (SQLAlchemy ORM).

The examination content model stays the Pydantic ``Exam`` in ``schema.py``: a draft is stored whole as a JSON
document, so the importers, editor, validator and generator keep working on exactly the same model. The columns
beside the document (owner, status, counts, times) are what the platform needs to query, own and protect it.

The schema itself is created by the Alembic migrations in ``backend/migrations``; keep the two in step.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ROLE_ADMIN = "PLATFORM_ADMIN_TEACHER"
ROLE_STUDENT = "STUDENT"
ROLES = (ROLE_ADMIN, ROLE_STUDENT)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(f"role IN ('{ROLE_ADMIN}', '{ROLE_STUDENT}')", name="ck_users_role"),
        # the platform has exactly one administrator/teacher account
        Index("uq_users_single_admin", "role", unique=True,
              sqlite_where=text(f"role = '{ROLE_ADMIN}'"), postgresql_where=text(f"role = '{ROLE_ADMIN}'")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)  # random UUID, never sequential
    email: Mapped[str] = mapped_column(String(254), nullable=False, unique=True)  # stored lower-cased
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)  # argon2id; never the password
    role: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    password_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class AuthSession(Base):
    """A login session. The browser holds a random token; only its SHA-256 digest is stored here."""

    __tablename__ = "auth_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    ip: Mapped[Optional[str]] = mapped_column(String(64))
    user_agent: Mapped[Optional[str]] = mapped_column(String(200))


class ExamRecord(Base):
    """An editable examination draft. ``document`` is the full ``schema.Exam`` as JSON."""

    __tablename__ = "exams"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # exam_xxxxxxxxxx (existing id format)
    title: Mapped[Optional[str]] = mapped_column(String(300))
    subject: Mapped[Optional[str]] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    question_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source_filename: Mapped[Optional[str]] = mapped_column(String(300))
    source_format: Mapped[Optional[str]] = mapped_column(String(32))
    document: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_by: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class PaperRecord(Base):
    """A generated (frozen) student paper. ``answer_key`` is kept apart and never sent to a student."""

    __tablename__ = "papers"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # paper_xxxxxxxxxx
    exam_id: Mapped[Optional[str]] = mapped_column(ForeignKey("exams.id", ondelete="SET NULL"), index=True)
    title: Mapped[Optional[str]] = mapped_column(String(300))
    paper: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    answer_key: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_by: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    # Publication: a generated paper is a teacher preview until it is explicitly published. Students can list, open,
    # submit and see images of published papers only. NULL = not published (the default, also for older papers).
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), index=True)
    published_by: Mapped[Optional[str]] = mapped_column(String(36))  # audit: id of the publishing user (no FK, see 0002)


class Attempt(Base):
    """One student's attempt at a paper.

    Today an attempt is created when the paper is submitted. The ``state``/``started_at``/``deadline_at`` columns are
    there so later phases can open the attempt on the server first (server-held timer, autosave, event log) without
    changing this table's identity or ownership rules."""

    __tablename__ = "attempts"
    __table_args__ = (
        CheckConstraint("state IN ('in_progress', 'submitted', 'abandoned')", name="ck_attempts_state"),
        Index("ix_attempts_student_paper", "student_id", "paper_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # att_xxxxxxxxxx
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id", ondelete="RESTRICT"), nullable=False, index=True)
    # NULL only for attempts imported from the earlier file storage, which had no accounts
    student_id: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="submitted")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))  # server clock
    deadline_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))  # server clock
    client_started_at: Mapped[Optional[str]] = mapped_column(String(40))  # as reported by the browser (untrusted)
    client_time_taken_s: Mapped[Optional[int]] = mapped_column(Integer)  # as reported by the browser (untrusted)
    score: Mapped[Optional[float]] = mapped_column(Float)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ImportJob(Base):
    """Status of one document import, readable after a server restart."""

    __tablename__ = "import_jobs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # job_xxxxxxxxxx
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_by: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StoredFile(Base):
    """Register of files kept in the file store (uploaded papers now; study materials later)."""

    __tablename__ = "stored_files"
    __table_args__ = (
        CheckConstraint("kind IN ('question_paper_upload', 'study_material')", name="ck_stored_files_kind"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False, unique=True)
    original_name: Mapped[str] = mapped_column(String(300), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    job_id: Mapped[Optional[str]] = mapped_column(String(32), index=True)
    uploaded_by: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
