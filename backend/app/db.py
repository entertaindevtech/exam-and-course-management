"""Database engine, sessions and migrations.

One relational database holds users, login sessions, examination drafts, generated papers (with their answer keys),
student attempts, import jobs and the register of stored files.

* The connection comes from ``EXAMFORGE_DATABASE_URL`` (or ``DATABASE_URL``, which hosting platforms set). Without it,
  a SQLite file under ``EXAMFORGE_DATA`` is used, which is fine for local development and tests. A SQLite file on a
  host whose disk is wiped at every deploy does **not** keep data: use PostgreSQL (or a persistent disk) there.
* The schema is created and upgraded by Alembic migrations (``backend/migrations``), applied automatically the first
  time the database is used, so every environment runs the same schema.
* All access goes through SQLAlchemy (parameterised statements; no SQL is built from strings), in short
  transactions opened with :func:`session_scope`.
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

log = logging.getLogger("examforge")

BACKEND_DIR = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = BACKEND_DIR / "migrations"

_engine: Optional[Engine] = None
_factory: Optional[sessionmaker] = None
_lock = threading.Lock()


def database_url() -> str:
    url = (os.environ.get("EXAMFORGE_DATABASE_URL") or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        from .storage import ROOT  # the data folder (EXAMFORGE_DATA)

        ROOT.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{(ROOT / 'examforge.db').as_posix()}"
    # platforms hand out "postgres://…"; SQLAlchemy needs the dialect and driver spelled out
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def dialect() -> str:
    return engine().dialect.name


def _make_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30}, future=True)

        @event.listens_for(eng, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")  # SQLite ignores foreign keys unless asked
            cur.execute("PRAGMA journal_mode=WAL")  # readers do not block the writer
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        return eng
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5, future=True)


def engine() -> Engine:
    """The process-wide engine; the schema is migrated to the latest version on first use."""
    global _engine, _factory
    if _engine is not None:
        return _engine
    with _lock:
        if _engine is None:
            url = database_url()
            eng = _make_engine(url)
            migrate(eng)
            _factory = sessionmaker(bind=eng, expire_on_commit=False, future=True)
            _engine = eng
            log.info("database ready (%s)", eng.dialect.name)
    return _engine


def migrate(eng: Engine) -> None:
    """Apply every pending Alembic migration (idempotent)."""
    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    with eng.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")


def reset_for_tests() -> None:
    """Forget the engine so the next use reconnects (tests that simulate a server restart)."""
    global _engine, _factory
    with _lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None
        _factory = None


@contextmanager
def session_scope() -> Iterator[Session]:
    """One transaction: committed when the block succeeds, rolled back when it raises."""
    engine()
    assert _factory is not None
    s: Session = _factory()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
