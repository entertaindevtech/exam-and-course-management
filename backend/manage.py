"""Administration commands.

    python backend/manage.py migrate                      apply database migrations
    python backend/manage.py create-admin --email E --name N
                                                          create the one administrator/teacher account
    python backend/manage.py set-password --email E       reset a password (ends that account's sessions)
    python backend/manage.py import-legacy [--dry-run]    copy exams/papers/attempts from the earlier JSON files
    python backend/manage.py sync-files [--dry-run]       copy local uploads/assets into the configured file store

Passwords are read from the terminal without echo, or from standard input with --password-stdin (for automation).
They are never accepted as command-line arguments or environment variables, which end up in shell history and logs.
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    pw = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != pw:
        raise SystemExit("The passwords do not match.")
    return pw


def cmd_migrate(_a) -> None:
    from app import db

    db.engine()
    print(f"Database is at the latest schema ({db.dialect()}).")


def cmd_create_admin(a) -> None:
    from app import auth, security
    from app.models import ROLE_ADMIN

    try:
        u = auth.create_user(a.email, _read_password(a.password_stdin), a.name, ROLE_ADMIN)
    except security.CredentialError as e:
        raise SystemExit(str(e))
    print(f"Administrator/teacher account created for {u['email']}.")


def cmd_set_password(a) -> None:
    from app import auth, security

    try:
        auth.set_password(a.email, _read_password(a.password_stdin))
    except security.CredentialError as e:
        raise SystemExit(str(e))
    print("Password changed; every session of this account has been ended.")


def cmd_import_legacy(a) -> None:
    """Copy records from EXAMFORGE_DATA/{exams,generated,attempts}/*.json. Idempotent; source files are never changed."""
    from app import storage
    from app.db import session_scope
    from app.models import Attempt, ExamRecord, PaperRecord
    from app.schema import Exam

    counts = {"exams": [0, 0, 0], "papers": [0, 0, 0], "attempts": [0, 0, 0]}  # imported, already present, unreadable

    def files(d: Path):
        return sorted(d.glob("*.json")) if d.is_dir() else []

    for p in files(storage.EXAMS):
        try:
            exam = Exam.model_validate_json(p.read_text(encoding="utf-8"))
            storage.safe_id(exam.id)
        except Exception as e:
            counts["exams"][2] += 1
            print(f"  skipped unreadable draft {p.name}: {type(e).__name__}")
            continue
        with session_scope() as s:
            present = s.get(ExamRecord, exam.id) is not None
        if present:
            counts["exams"][1] += 1
            continue
        if not a.dry_run:
            updated = exam.updated_at
            storage.save_exam(exam)
            with session_scope() as s:  # keep the original edit time
                row = s.get(ExamRecord, exam.id)
                row.updated_at = storage.parse_iso(updated) or row.updated_at
        counts["exams"][0] += 1

    for p in files(storage.GENERATED):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            paper, key = d["paper"], d["key"]
            pid = storage.safe_id(paper["paper_id"])
        except Exception as e:
            counts["papers"][2] += 1
            print(f"  skipped unreadable paper {p.name}: {type(e).__name__}")
            continue
        with session_scope() as s:
            present = s.get(PaperRecord, pid) is not None
        if present:
            counts["papers"][1] += 1
            continue
        if not a.dry_run:
            storage.save_paper(paper, key)
            with session_scope() as s:
                row = s.get(PaperRecord, pid)
                row.created_at = storage.parse_iso(paper.get("generated_at")) or row.created_at
        counts["papers"][0] += 1

    for p in files(storage.ATTEMPTS):
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
            aid = storage.safe_id(r["attempt_id"])
            storage.safe_id(r["paper_id"])
        except Exception as e:
            counts["attempts"][2] += 1
            print(f"  skipped unreadable attempt {p.name}: {type(e).__name__}")
            continue
        with session_scope() as s:
            present = s.get(Attempt, aid) is not None
            paper_known = s.get(PaperRecord, r["paper_id"]) is not None
        if present:
            counts["attempts"][1] += 1
            continue
        if not paper_known and not a.dry_run:
            counts["attempts"][2] += 1
            print(f"  skipped attempt {p.name}: its paper {r['paper_id']} is not in the database")
            continue
        if not a.dry_run:
            storage.save_attempt(r, student_id=None)  # the file storage had no accounts: visible to the teacher only
        counts["attempts"][0] += 1

    verb = "would import" if a.dry_run else "imported"
    for k, (n, have, bad) in counts.items():
        print(f"{k}: {verb} {n}, already in the database {have}, not importable {bad}")
    print("The JSON files were not modified or deleted.")
    if counts["papers"][0]:
        print("Imported papers are NOT published: students see a paper only after the teacher publishes it.")


def cmd_sync_files(a) -> None:
    """Copy EXAMFORGE_DATA/uploads and /assets into the configured store (useful after switching to S3)."""
    from app import storage
    from app.filestore import LocalFileStore, get_store

    store = get_store()
    if isinstance(store, LocalFileStore) and store.root == storage.ROOT.resolve():
        print("The file store is the local data folder itself; there is nothing to copy.")
        return
    n = skipped = 0
    for base in (storage.UPLOADS, storage.ASSETS):
        if not base.is_dir():
            continue
        for f in base.rglob("*"):
            if not f.is_file() or f.name.endswith(".tmp"):
                continue
            key = f.relative_to(storage.ROOT).as_posix()
            try:
                if store.exists(key):
                    skipped += 1
                    continue
                if not a.dry_run:
                    store.put(key, f.read_bytes(), "image/png" if f.suffix == ".png" else "application/octet-stream")
                n += 1
            except ValueError:
                skipped += 1
                print(f"  skipped {key}: not a valid storage key")
    print(f"{'would copy' if a.dry_run else 'copied'} {n} file(s); {skipped} already present or skipped. Local files were kept.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    p = sub.add_parser("create-admin")
    p.add_argument("--email", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--password-stdin", action="store_true")
    p.set_defaults(fn=cmd_create_admin)
    p = sub.add_parser("set-password")
    p.add_argument("--email", required=True)
    p.add_argument("--password-stdin", action="store_true")
    p.set_defaults(fn=cmd_set_password)
    p = sub.add_parser("import-legacy")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_import_legacy)
    p = sub.add_parser("sync-files")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_sync_files)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
