"""Explicit publication of generated papers.

A generated paper is the teacher's preview; students may only see papers published explicitly. Existing papers are
left unpublished (no paper is assumed to be published).

Plain ADD/DROP COLUMN on purpose: SQLite's table-rebuild ("batch") mode would have to drop and recreate ``papers``,
which foreign keys from ``attempts`` forbid once attempts exist. ``published_by`` is therefore an audit column holding
the publishing user's id, without a foreign-key constraint.

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("papers", sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("papers", sa.Column("published_by", sa.String(36), nullable=True))
    op.create_index("ix_papers_published_at", "papers", ["published_at"])


def downgrade() -> None:
    op.drop_index("ix_papers_published_at", table_name="papers")
    op.drop_column("papers", "published_by")
    op.drop_column("papers", "published_at")
