"""Alembic environment. Migrations run inside the application (``app.db.migrate``), which passes its connection in."""
from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine

config = context.config


def run() -> None:
    conn = config.attributes.get("connection")
    if conn is None:  # run from the alembic command line: connect with the application's settings
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.db import database_url

        with create_engine(database_url()).begin() as c:
            context.configure(connection=c, render_as_batch=True)
            with context.begin_transaction():
                context.run_migrations()
        return
    context.configure(connection=conn, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


run()
