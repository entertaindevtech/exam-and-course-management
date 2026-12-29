# Phase 1 — Core Platform Foundation

This phase adds accounts, server-side sessions, role-based access control, a migrated database and a file-storage layer to the existing ingestion and examination engine. The ingestion pipeline, the question/exam model (`backend/app/schema.py`), generation, the student exam screen and grading are unchanged in behaviour.

Out of scope (not built): course/category management, the question bank and manual MCQ dashboard, the student learning dashboard, subscriptions, purchases, payments, platform fees and settlement, OCR improvements, monitoring and analytics.

## 1. Repository assessment (before this phase)

- **No authentication.** Every API was public: upload, import jobs, exam list/read/edit/delete/summary/generate, papers, submission and assets.
- **JSON files** under `EXAMFORGE_DATA` (`exams/`, `generated/`, `attempts/`, `jobs/`) were the only storage, written without transactions or constraints.
- Attempts recorded client-reported times and were not linked to any person.
- The Render blueprint uses the free plan, whose disk is wiped at every restart and deploy, so all data was lost each time.

## 2. Roles and accounts

| Role | Who | How the account is created |
|---|---|---|
| `PLATFORM_ADMIN_TEACHER` | the one administrator/teacher: one account, one dashboard (there are no separate admin and teacher roles) | command line only: `python backend/manage.py create-admin --email … --name …` |
| `STUDENT` | learners | self-registration on the sign-in screen (`POST /api/auth/register`) |

- The database itself allows only one `PLATFORM_ADMIN_TEACHER` (partial unique index `uq_users_single_admin`), so a second one cannot be created by mistake or through the API.
- Public registration always creates a `STUDENT`. Any `role` field sent with the request is ignored.
- `manage.py set-password --email …` resets a password and ends every session of that account.
- Passwords are read without echo, or from standard input with `--password-stdin`. They are never accepted as arguments or environment variables.

## 3. Authentication and sessions (`backend/app/auth.py`, `backend/app/security.py`)

- **Password hashing:** Argon2id (argon2-cffi), with the OWASP minimum parameters (19 MiB, t=2, p=1), sized for a 512 MB host.
  - The parameters are stored inside each hash. If they are raised later, each password is re-hashed at its owner's next login.
  - Plaintext passwords are never stored or logged, and never returned by any endpoint.
- **Password rules:** 10–128 characters; not the e-mail address; not trivially repetitive.
- **Login:**
  - Every failure gives one generic message.
  - Unknown e-mail addresses still cost a full hash verification, so accounts cannot be probed by response timing.
  - Deactivated accounts cannot sign in.
- **Sessions:**
  - A 256-bit random token is sent in the `examforge_session` cookie: `HttpOnly`, `SameSite=Strict`, `Path=/`, and `Secure` over HTTPS (`EXAMFORGE_COOKIE_SECURE`).
  - The server stores only the token's SHA-256, so a database leak reveals no usable session.
  - JavaScript cannot read the token, and it never appears in a response body.
- **Session expiry and invalidation:** a session ends on any of these:
  - logout (revoked on the server);
  - `EXAMFORGE_SESSION_IDLE_MINUTES` without use (default 120);
  - `EXAMFORGE_SESSION_HOURS` after sign-in (default 12);
  - a password change (all *other* sessions of the account);
  - an administrative password reset (all sessions);
  - deactivation of the account.

  Every login issues a fresh token and revokes the one the browser already had, which prevents session fixation.
- **CSRF:**
  - Every state-changing request (POST/PUT/PATCH/DELETE) with a session must carry the session's CSRF token in `X-CSRF-Token`. The page gets the token from `GET /api/auth/me`, and other sites cannot read it.
  - In addition, cross-site requests (judged by `Origin` / `Sec-Fetch-Site`) to `/api/*` are refused before any processing, login and registration included.
- **Rate limiting** (in memory, one process). Requests over a limit get `429` with `Retry-After`:

  | Action | Limit |
  |---|---|
  | Failed logins per address + account | 5 per 15 min |
  | Failed logins per address | 20 per 15 min |
  | Failed logins per account | 30 per 15 min |
  | Registrations per address | 5 per hour |
  | Password changes per user | 5 per 15 min |

Endpoints:

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/auth/register` | create a student account and sign in |
| POST | `/api/auth/login` | sign in |
| POST | `/api/auth/logout` | end the current session |
| GET | `/api/auth/me` | current user (`id, email, display_name, role`) and CSRF token |
| POST | `/api/auth/password` | change own password (current password required) |

## 4. Authorization (server-side, `backend/app/main.py`)

Authorization is enforced by FastAPI dependencies (`require_user`, `require_admin`) on the server. The frontend only mirrors it.

| Endpoint | Before | Now |
|---|---|---|
| `GET /api/health` | public | public (hosting health check) |
| `POST /api/upload`, `GET /api/jobs/{id}` | public | administrator/teacher |
| `GET/PUT/DELETE /api/exams/{id}`, `GET /api/exams`, `GET /api/exams/{id}/summary`, `POST /api/exams/{id}/generate` | public | administrator/teacher |
| `GET /api/papers/{id}` (student view, no answer key) | public | administrator/teacher: any paper (preview). Student: **published papers only**; an unpublished or unknown id gives the same 404 |
| `POST /api/papers/{id}/submit` | public | administrator/teacher: any paper (preview). Student: **published papers only** (otherwise 404, nothing recorded). The attempt is recorded for the *session's* user (a `student_id` in the body is ignored) |
| `GET /api/assets/{exam}/{name}` | public | administrator/teacher: all; student: only an `img_…` image that appears in a **published** paper. Page previews (`page_N.png`) are administrator-only because they can show the answer key |
| `GET /api/papers` (new) | — | student: published papers only, without questions or keys. Administrator/teacher: every generated paper with `published` / `published_at` |
| `POST /api/papers/{id}/publish`, `/unpublish` (new) | — | administrator/teacher only (CSRF-protected) |
| `GET /api/attempts` (new) | — | a student sees only their own attempts; the administrator/teacher sees all |
| `GET /api/attempts/{id}` (new) | — | owner or administrator/teacher; for anyone else **404**, so attempt ids cannot be probed |

Students therefore cannot:

- use any administrator function;
- create, edit, delete or generate examinations (questions included);
- change any examination setting (the only "access policies" that exist today);
- read or change another student's attempts or results.

Attempts have no update or delete endpoint at all. Every request is checked by the automated tests in `tests/test_phase1_platform.py`.

### Publication of examinations (Phase 1 follow-up)

The first Phase 1 commit let every signed-in student see the latest generated paper of each draft, and open, submit or fetch the images of *any* generated paper whose id they knew. That was wrong, because generating a paper is the teacher's preview step (`Exam.status = "generated"` only means "a paper exists"), not a decision to release it.

Publication is now an explicit, server-enforced state of a generated paper (`papers.published_at`, `papers.published_by`; migration `0002`):

- **Generating never publishes.** A new paper is visible only to the administrator/teacher until it is published with `POST /api/papers/{id}/publish` (the *Publish to students* button in the preview, or *Publish* on the *Publish papers & see attempts* page).
- **One published paper per draft.** Publishing a paper withdraws any other published paper of the same draft in the same transaction, so regenerating never silently changes what students see.
- **Withdrawal:** `POST /api/papers/{id}/unpublish` hides the paper again. Deleting a draft also withdraws its papers.
- **Students** can list, open, submit and see the images of published papers only. For an unpublished paper every student endpoint answers exactly like a non-existent id (404 "Paper not found"), so ids cannot be probed. Student requests never include the answer key, which lives in its own column; there is no student-facing endpoint that returns it.
- **Existing attempts** stay readable by their owner (and the administrator/teacher) after a paper is withdrawn; nobody else can read them (404).
- **The administrator/teacher** can still preview, submit and inspect unpublished papers and edit drafts.
- **Existing data:** papers created before this change, and papers brought in with `import-legacy`, are **not** published. The teacher publishes the ones that should be available.

A student never receives answer keys.

## 5. Database (`backend/app/db.py`, `backend/app/models.py`, `backend/migrations/`)

- **Access layer:** SQLAlchemy 2. Every statement is parameterised and no SQL is built from strings.
- **Transactions:** short, one per `session_scope()`; committed on success, rolled back on error.
- **Connection:** `EXAMFORGE_DATABASE_URL`, or `DATABASE_URL` (which platforms set; `postgres://` is accepted).
  - Without either, the app uses SQLite at `EXAMFORGE_DATA/examforge.db`, with foreign keys, WAL and a busy timeout enabled. This suits development and tests.
  - **Production should use PostgreSQL**, driver `psycopg[binary]`, which is in `requirements.txt`.
- **Migrations:** Alembic revisions `0001_core_platform_foundation` and `0002_paper_publication`. They are applied automatically at start-up, or manually with `python backend/manage.py migrate`.
  - `0002` adds nullable columns with plain `ADD COLUMN` (no table rebuild), so it upgrades a database that already holds papers and attempts. It is tested on SQLite with foreign keys on, including the downgrade.

| Table | Contents | Constraints / indexes |
|---|---|---|
| `users` | id (UUID), email (unique, lower-case), display name, Argon2id hash, role, active flag, timestamps | `ck_users_role`, `uq_users_email`, `uq_users_single_admin` (partial unique), `ix_users_role` |
| `auth_sessions` | SHA-256 of token, user, CSRF token, created/last seen/expires/revoked, IP, user agent | FK → users (cascade), `ix_auth_sessions_user`, `ix_auth_sessions_expires` |
| `exams` | the editable draft as the existing `Exam` JSON document, plus list columns (title, subject, status, question count, source) | FK created_by → users (set null), `ix_exams_updated` |
| `papers` | generated student paper JSON and its answer key, held in a **separate column** that is never sent to students; `published_at` (NULL = not published) and `published_by` (id of the publishing user, audit only) | FK exam → exams (set null), `ix_papers_exam`, `ix_papers_published_at` |
| `attempts` | student, paper, state (`in_progress`/`submitted`/`abandoned`), started/deadline/submitted times, client times, score, full result | FK paper (restrict), FK student (cascade), `ck_attempts_state`, `ix_attempts_student_paper`, `ix_attempts_paper` |
| `import_jobs` | status and progress of each upload | `ix_import_jobs_created` |
| `stored_files` | register of uploaded files: storage key, original name, size, SHA-256, uploader, job | `uq_stored_files_key`, `ck_stored_files_kind` |

- **Model reuse:** the question/exam model is not duplicated. Drafts and papers are stored as the same Pydantic JSON documents as before, so the editor, validator, generator and grader are unchanged.
- **Groundwork for later phases:** `attempts` already has the columns that server-side attempts, timers and autosave need (`state`, `started_at`, `deadline_at`). Event logging can add a table that references `attempts.id`.

### Migrating the earlier JSON files

Nothing is discarded:

1. While `EXAMFORGE_DATA/exams`, `generated` or `attempts` still contain JSON files, the server logs a warning at start-up.
2. `python backend/manage.py import-legacy --dry-run` shows what would be imported.
3. `python backend/manage.py import-legacy` copies the records into the database:
   - it is idempotent, so records already present are skipped;
   - unreadable files are reported by name, never silently dropped;
   - the source files are not modified or deleted.
4. Legacy attempts had no accounts, so they are imported without a student. Only the administrator/teacher can see them.
   - Imported papers are not published.
5. Old `jobs/*.json` files are transient progress records and are not imported.

## 6. File storage (`backend/app/filestore.py`)

All persistent files go through one interface (`put`, `get`, `exists`, `delete`):

| Key | Contents |
|---|---|
| `uploads/<job_id>/<name>` | original uploaded papers; untrusted and never served back; registered in `stored_files` with size and SHA-256 |
| `assets/<exam_id>/img_….png`, `page_N.png` | extracted images and page previews (re-encoded by Pillow), served through `/api/assets` with the rules above |
| `materials/…` | reserved for study materials (later phase) |

- **Key validation:** a fixed character set, 2–5 levels deep, with no `..`, backslashes or absolute paths, so a key can never escape the store.

| `EXAMFORGE_STORAGE_BACKEND` | Behaviour |
|---|---|
| `local` (default) | files under `EXAMFORGE_STORAGE_DIR`, by default `EXAMFORGE_DATA`, so existing files keep their paths. Persistent **only** on a persistent disk |
| `s3` | any S3-compatible store (AWS S3, Cloudflare R2, Backblaze B2, MinIO). Settings: `EXAMFORGE_S3_BUCKET`, plus optional `EXAMFORGE_S3_PREFIX`, `EXAMFORGE_S3_ENDPOINT_URL` and `EXAMFORGE_S3_REGION`. Credentials come from boto3's standard sources (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, an instance role). Requires `boto3`, which is commented in `requirements.txt` |

- **Not configured:** no external storage service is set up in this repository, and no credentials exist for one. The S3 adapter is tested against an in-memory stub client, not a live bucket.
- **Moving existing files:** `python backend/manage.py sync-files` copies local `uploads/` and `assets/` into the configured store and keeps the local copies.

## 7. Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` / `EXAMFORGE_DATABASE_URL` | SQLite in `EXAMFORGE_DATA` | database connection; **set to PostgreSQL in production** |
| `EXAMFORGE_STORAGE_BACKEND` | `local` | `local` or `s3` |
| `EXAMFORGE_STORAGE_DIR` | `EXAMFORGE_DATA` | root folder of the local store |
| `EXAMFORGE_S3_BUCKET`, `EXAMFORGE_S3_PREFIX`, `EXAMFORGE_S3_ENDPOINT_URL`, `EXAMFORGE_S3_REGION` | — | S3-compatible storage |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | — | S3 credentials (set as secrets in the hosting dashboard, never in files) |
| `EXAMFORGE_SESSION_HOURS` | `12` | absolute session lifetime (1–720) |
| `EXAMFORGE_SESSION_IDLE_MINUTES` | `120` | idle timeout (5–43200) |
| `EXAMFORGE_COOKIE_SECURE` | `auto` | `true`/`false`/`auto` (auto = Secure when the request is HTTPS); `render.yaml` sets `true` |

No secret has a default and none is committed.

**Render:** `render.yaml` contains a commented `DATABASE_URL` block (from a Render PostgreSQL database) and notes for S3. Neither is configured yet. Until they are, the free plan still loses data at every restart.

## 8. Frontend

- Sign-in and student-registration screens.
- A *Sign out* control and the signed-in name in the top bar.
- **Administrator/teacher:** the existing six-step workflow, plus *Publish papers & see attempts*:
  - every generated paper with a *Published* / *Not published* badge and *Publish* / *Withdraw* buttons;
  - every student's submissions.
  - The exam preview's top bar also has a *Publish to students* / *Published · withdraw* toggle.
- **Student:** a minimal home screen listing published examinations and their own results. The exam screen shows the student's name instead of "Preview mode", and its results lead back to that home screen.
- An expired session returns the user to the sign-in screen.
- Signing out clears the tab's session storage.

## 9. Tests

`tests/test_phase1_platform.py` has 33 tests:

- **Accounts and passwords:**
  - Argon2id hashing; no hash or password in any response;
  - registration validation and duplicates;
  - public registration cannot create an administrator;
  - the single-administrator rule, at both the code and database level.
- **Sessions:**
  - hardened cookie and token digest;
  - generic, rate-limited login failure;
  - logout invalidation and replay of the old cookie;
  - idle and absolute expiry;
  - token replacement at login;
  - password change ending other sessions;
  - deactivated accounts.
- **CSRF:** missing or forged token; cross-origin requests.
- **Authorization and isolation:**
  - anonymous access refused on every endpoint except health;
  - students refused on every administrator endpoint;
  - the administrator's full workflow;
  - render → submit → grade for a student, with no answer key sent and `student_id` taken from the session;
  - student-to-student isolation (404, not in lists);
  - attempts immutable;
  - image and page-preview rules;
  - injection-style input treated as data.
- **Publication** (follow-up):
  - drafts and unpublished papers absent from student listings;
  - unpublished papers give 404 to students on open, submit and image requests, identical to an unknown id, and nothing is recorded;
  - students cannot publish;
  - published papers are available; withdrawal hides them again, while the owner (only) keeps the attempt;
  - no answer key in the student paper;
  - the teacher can preview and submit unpublished papers;
  - a newer published version replaces the older one, and regenerating alone changes nothing;
  - deleting a draft withdraws its papers;
  - upgrading a database with existing papers and attempts leaves them unpublished, and the downgrade works.
  - The Phase 1 tests that let a student take a paper now publish it first through the API, which is the new rule; their assertions are unchanged.
- **Storage and persistence:**
  - the local store, including unsafe keys;
  - the S3 adapter, against a stub;
  - the upload → extraction → asset serving path through a non-local store, with the `stored_files` record checked;
  - accounts, drafts, papers and attempts written by one process and read by another (restart);
  - `manage.py create-admin`;
  - the legacy JSON import: dry run, import, idempotence, broken file reported, source files untouched.

The existing regression suite (101 tests) runs unchanged. The full suite has 134 tests.
