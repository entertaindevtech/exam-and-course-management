"""Persistent file storage behind one small interface.

Everything the platform must keep as a file goes through :func:`get_store`:

* ``uploads/<job_id>/<name>``: original uploaded question papers (untrusted; never served back);
* ``assets/<exam_id>/<img_…|page_…>.png``: images extracted from documents and rendered page previews
  (re-encoded by Pillow before they are stored), including question diagrams;
* ``materials/…``: study materials (reserved for a later phase).

Providers, chosen with ``EXAMFORGE_STORAGE_BACKEND``:

``local`` (default)
    Files under ``EXAMFORGE_STORAGE_DIR`` (default: the ``EXAMFORGE_DATA`` folder, so existing files keep their
    paths). Persistent only if that folder is on a persistent disk.
``s3``
    Any S3-compatible object store (AWS S3, Cloudflare R2, Backblaze B2, MinIO…): ``EXAMFORGE_S3_BUCKET``, optional
    ``EXAMFORGE_S3_PREFIX``, ``EXAMFORGE_S3_ENDPOINT_URL`` and ``EXAMFORGE_S3_REGION``. Credentials are read by boto3
    from its standard sources (``AWS_ACCESS_KEY_ID``/``AWS_SECRET_ACCESS_KEY``, an instance role…); this code never
    contains or logs them.

Keys are validated (no absolute paths, no ``..``, a fixed character set), so a key can never escape the store.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path
from typing import Optional, Protocol

log = logging.getLogger("examforge")

KEY_RE = re.compile(r"^(?:[A-Za-z0-9_\-][A-Za-z0-9_.\- ]{0,150}/){1,4}[A-Za-z0-9_\-][A-Za-z0-9_.\- ]{0,150}$")


class StorageError(Exception):
    """The configured store is unusable (misconfiguration or provider failure)."""


def check_key(key: str) -> str:
    if not KEY_RE.match(key or "") or ".." in key or "\\" in key:
        raise ValueError(f"invalid storage key: {key!r}")
    return key


class FileStore(Protocol):
    name: str

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None: ...
    def get(self, key: str) -> Optional[bytes]: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> None: ...
    def describe(self) -> dict: ...


class LocalFileStore:
    name = "local"

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        p = (self.root / check_key(key)).resolve()
        if self.root not in p.parents:
            raise ValueError(f"invalid storage key: {key!r}")
        return p

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        p = self.path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".{threading.get_ident()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)  # readers never see a half-written file

    def get(self, key: str) -> Optional[bytes]:
        p = self.path(key)
        try:
            return p.read_bytes()
        except FileNotFoundError:
            return None

    def exists(self, key: str) -> bool:
        return self.path(key).is_file()

    def delete(self, key: str) -> None:
        try:
            self.path(key).unlink()
        except FileNotFoundError:
            pass

    def describe(self) -> dict:
        return {"backend": "local", "persistent": "only if this folder is on a persistent disk"}


class S3FileStore:
    name = "s3"

    def __init__(self, bucket: str, prefix: str = "", client=None, endpoint_url: Optional[str] = None,
                 region: Optional[str] = None):
        if not bucket:
            raise StorageError("EXAMFORGE_STORAGE_BACKEND=s3 needs EXAMFORGE_S3_BUCKET.")
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        if client is None:
            try:
                import boto3  # type: ignore
            except ImportError as e:  # pragma: no cover - depends on the deployment
                raise StorageError("EXAMFORGE_STORAGE_BACKEND=s3 needs the boto3 package (pip install boto3).") from e
            client = boto3.client("s3", endpoint_url=endpoint_url or None, region_name=region or None)
        self.client = client

    def _k(self, key: str) -> str:
        return self.prefix + check_key(key)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.client.put_object(Bucket=self.bucket, Key=self._k(key), Body=data, ContentType=content_type)

    def get(self, key: str) -> Optional[bytes]:
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=self._k(key))
        except Exception as e:  # botocore raises ClientError with a NoSuchKey/404 code
            code = getattr(e, "response", {}).get("Error", {}).get("Code") if hasattr(e, "response") else None
            if code in ("NoSuchKey", "404", "NotFound") or type(e).__name__ == "NoSuchKey":
                return None
            raise
        return obj["Body"].read()

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._k(key))
            return True
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code") if hasattr(e, "response") else None
            if code in ("NoSuchKey", "404", "NotFound"):
                return False
            raise

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._k(key))

    def describe(self) -> dict:
        return {"backend": "s3", "bucket": self.bucket, "persistent": True}


_store: Optional[FileStore] = None
_lock = threading.Lock()


def build_store_from_env() -> FileStore:
    backend = (os.environ.get("EXAMFORGE_STORAGE_BACKEND") or "local").strip().lower()
    if backend == "local":
        from .storage import ROOT

        return LocalFileStore(Path(os.environ.get("EXAMFORGE_STORAGE_DIR") or ROOT))
    if backend == "s3":
        return S3FileStore(os.environ.get("EXAMFORGE_S3_BUCKET", "").strip(), os.environ.get("EXAMFORGE_S3_PREFIX", ""),
                           endpoint_url=os.environ.get("EXAMFORGE_S3_ENDPOINT_URL"),
                           region=os.environ.get("EXAMFORGE_S3_REGION"))
    raise StorageError(f"Unknown EXAMFORGE_STORAGE_BACKEND '{backend}' (use 'local' or 's3').")


def get_store() -> FileStore:
    global _store
    if _store is None:
        with _lock:
            if _store is None:
                _store = build_store_from_env()
                log.info("file storage: %s", _store.describe())
    return _store


def set_store(store: Optional[FileStore]) -> None:
    """Replace the store (tests; or None to re-read the environment on next use)."""
    global _store
    with _lock:
        _store = store
