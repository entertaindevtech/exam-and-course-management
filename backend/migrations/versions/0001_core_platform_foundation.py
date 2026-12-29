"""Core platform foundation: users, sessions, exams, papers, attempts, import jobs, stored files.

Revision ID: 0001
Revises:
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

ADMIN = "PLATFORM_ADMIN_TEACHER"
STUDENT = "STUDENT"
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("display_name", sa.String(120), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.Column("password_changed_at", TS, nullable=False),
        sa.Column("last_login_at", TS),
        sa.CheckConstraint(f"role IN ('{ADMIN}', '{STUDENT}')", name="ck_users_role"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )
    op.create_index("ix_users_role", "users", ["role"])
    # exactly one administrator/teacher account (partial unique index; SQLite and PostgreSQL both support it)
    op.create_index("uq_users_single_admin", "users", ["role"], unique=True,
                    sqlite_where=sa.text(f"role = '{ADMIN}'"), postgresql_where=sa.text(f"role = '{ADMIN}'"))

    op.create_table(
        "auth_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("csrf_token", sa.String(64), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("last_seen_at", TS, nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("revoked_at", TS),
        sa.Column("ip", sa.String(64)),
        sa.Column("user_agent", sa.String(200)),
    )
    op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])
    op.create_index("ix_auth_sessions_expires_at", "auth_sessions", ["expires_at"])

    op.create_table(
        "exams",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("title", sa.String(300)),
        sa.Column("subject", sa.String(120)),
        sa.Column("status", sa.String(32), nullable=False, server_default="draft"),
        sa.Column("question_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_filename", sa.String(300)),
        sa.Column("source_format", sa.String(32)),
        sa.Column("document", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_exams_created_by", "exams", ["created_by"])
    op.create_index("ix_exams_updated_at", "exams", ["updated_at"])

    op.create_table(
        "papers",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("exam_id", sa.String(32), sa.ForeignKey("exams.id", ondelete="SET NULL")),
        sa.Column("title", sa.String(300)),
        sa.Column("paper", sa.JSON(), nullable=False),
        sa.Column("answer_key", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("ix_papers_exam_id", "papers", ["exam_id"])
    op.create_index("ix_papers_created_at", "papers", ["created_at"])

    op.create_table(
        "attempts",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("paper_id", sa.String(32), sa.ForeignKey("papers.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("student_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("state", sa.String(16), nullable=False, server_default="submitted"),
        sa.Column("started_at", TS),
        sa.Column("deadline_at", TS),
        sa.Column("submitted_at", TS),
        sa.Column("client_started_at", sa.String(40)),
        sa.Column("client_time_taken_s", sa.Integer()),
        sa.Column("score", sa.Float()),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.CheckConstraint("state IN ('in_progress', 'submitted', 'abandoned')", name="ck_attempts_state"),
    )
    op.create_index("ix_attempts_paper_id", "attempts", ["paper_id"])
    op.create_index("ix_attempts_student_id", "attempts", ["student_id"])
    op.create_index("ix_attempts_student_paper", "attempts", ["student_id", "paper_id"])

    op.create_table(
        "import_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_import_jobs_created_by", "import_jobs", ["created_by"])

    op.create_table(
        "stored_files",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("storage_key", sa.String(500), nullable=False),
        sa.Column("original_name", sa.String(300), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(32)),
        sa.Column("uploaded_by", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False),
        sa.CheckConstraint("kind IN ('question_paper_upload', 'study_material')", name="ck_stored_files_kind"),
        sa.UniqueConstraint("storage_key", name="uq_stored_files_storage_key"),
    )
    op.create_index("ix_stored_files_kind", "stored_files", ["kind"])
    op.create_index("ix_stored_files_job_id", "stored_files", ["job_id"])


def downgrade() -> None:
    for t in ("stored_files", "import_jobs", "attempts", "papers", "exams", "auth_sessions", "users"):
        op.drop_table(t)
