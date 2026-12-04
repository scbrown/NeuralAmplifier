"""Verified, opt-in cold storage for quiescent run directories.

Off the decision path: a storage failure keeps the local source intact. The manifest
addresses an immutable snapshot; ETags and user-supplied metadata are not proof.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import stat
import tempfile
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

LOCK = ".na-run.lock"
RECEIPT = "run-offload.json"


class OffloadError(ValueError):
    """No local deletion is safe."""


@contextmanager
def run_lock(root: Path) -> Iterator[None]:
    """Shared by the service and offloader; never wait on a live run."""
    import fcntl

    if root.is_symlink() or not root.is_dir():
        raise OffloadError(f"not a real run directory: {root}")
    fd = os.open(root / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OffloadError(f"run is active or already offloading: {root}") from exc
        yield
    finally:
        os.close(fd)


def _digest(stream: Any) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    while block := stream.read(1024 * 1024):
        size += len(block)
        digest.update(block)
    return size, digest.hexdigest()


def _signature(path: Path) -> tuple[int, int, int, int]:
    info = path.lstat()
    return info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns


def _files(root: Path) -> list[Path]:
    files = []
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode) or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise OffloadError(f"symlink or special file in run: {path}")
        if stat.S_ISREG(mode) and path.name not in {LOCK, RECEIPT}:
            files.append(path)
    return files


def _keep(files: list[Path]) -> set[Path]:
    """Keep dashboard records, strategy/state and the last 100 inputs per log."""
    keep = {p for p in files if p.name == "token" or p.name == "decisions.jsonl"}
    hashes = set()
    for path in files:
        if path.name == "decisions.jsonl":
            with path.open() as stream:
                for line in deque(stream, maxlen=100):
                    record = json.loads(line)
                    hashes.add(str(record.get("world_view_hash", "")).replace(":", "-"))
        name = path.name.lower()
        if name.endswith(".json") and ("plan" in name or "state" in name):
            keep.add(path)
    keep.update(p for p in files if p.suffix == ".json" and p.stem in hashes)
    return keep


def _client() -> Any:
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:
        raise OffloadError("install neural-amplifier[storage] to use an S3 run sink") from exc
    return boto3.client(
        "s3",
        endpoint_url=os.environ.get("AWS_ENDPOINT_URL_S3") or os.environ.get("AWS_ENDPOINT_URL"),
        config=Config(connect_timeout=10, read_timeout=60, retries={"max_attempts": 2}),
    )


class _FileClient:
    """Filesystem implementation of the upload/read-back operations used below."""

    def __init__(self, base: Path) -> None:
        self.base = base

    def _path(self, key: str) -> Path:
        path = self.base
        for part in Path(key).parts:
            path = path / part
            if path.is_symlink():
                raise OffloadError(f"symlink in archive destination: {path}")
        return path

    def _write(self, key: str, stream: Any) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".upload-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                shutil.copyfileobj(stream, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def upload_file(self, filename: str, bucket: str, key: str) -> None:
        with open(filename, "rb") as stream:
            self._write(key, stream)

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        import io

        self._write(Key, io.BytesIO(Body))

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        return {"Body": self._path(Key).open("rb")}


def offload(
    root: Path,
    sink: str | None = None,
    *,
    older_than: float = 0,
    dry_run: bool = False,
    client: Any = None,
) -> dict[str, Any]:
    """Copy, read back every byte, then prune a stopped run. Age is in days.

    Existing callers that don't set NA_RUN_SINK do nothing, including no mkdir.
    Callers must stop all external writers first; the lock coordinates our own
    service and CLI, and a second inventory catches changes during upload.
    """
    sink = sink if sink is not None else os.environ.get("NA_RUN_SINK", "")
    if not sink:
        return {"status": "disabled"}
    url = urlsplit(sink)
    target = None
    if url.scheme == "file" and not url.netloc and not url.query and not url.fragment:
        target = Path(unquote(url.path))
        if not target.is_absolute():
            raise OffloadError("file:// target must be an absolute path")
        target = target.resolve()
        if target.is_relative_to(root.resolve()):
            raise OffloadError("file:// target must be outside the run root")
    elif url.scheme != "s3" or not url.netloc or url.query or url.fragment or url.username:
        raise OffloadError("NA_RUN_SINK must be s3://bucket/prefix or file:///<absolute-path>")
    if not math.isfinite(older_than) or older_than < 0:
        raise OffloadError("older-than must be finite nonnegative days")
    with run_lock(root):
        if (root / RECEIPT).exists():
            return {"status": "already-offloaded", "run": root.name}
        files = _files(root)
        if not any(p.name == "decisions.jsonl" for p in files):
            raise OffloadError(f"not a recorded run (no decisions.jsonl): {root}")
        if any(p.stat().st_mtime > time.time() - older_than * 86400 for p in files):
            return {"status": "too-recent", "run": root.name}
        keep = _keep(files)
        # Seat credentials remain local and never enter the archive.
        archive = [p for p in files if p.name != "token"]
        entries = []
        signatures = {}
        for path in files:
            signatures[path] = _signature(path)
        for path in archive:
            with path.open("rb") as stream:
                size, digest = _digest(stream)
            entries.append(
                {"path": path.relative_to(root).as_posix(), "size": size, "sha256": digest}
            )
        manifest = json.dumps({"version": 1, "files": entries}, sort_keys=True).encode()
        digest = hashlib.sha256(manifest).hexdigest()
        prefix = "/".join(
            filter(None, [url.path.strip("/") if target is None else "", root.name, digest])
        )
        if target is not None:
            destination = (target / prefix).resolve()
            if destination.is_relative_to(root.resolve()):
                raise OffloadError("file:// archive must be outside the run root")
        report = {
            "status": "dry-run" if dry_run else "verified",
            "manifest": (
                (target / prefix / "manifest.json").as_uri()
                if target is not None
                else f"s3://{url.netloc}/{prefix}/manifest.json"
            ),
            "sha256": digest,
            "files": len(entries),
            "remove_bytes": sum(p.stat().st_size for p in archive if p not in keep),
        }
        if dry_run:
            return report
        s3 = (
            _FileClient(target)
            if target is not None
            else (client if client is not None else _client())
        )
        for path, entry in zip(archive, entries, strict=True):
            key = f"{prefix}/files/{entry['path']}"
            s3.upload_file(str(path), url.netloc, key)
            response = s3.get_object(Bucket=url.netloc, Key=key)
            body = response["Body"]
            try:
                actual = _digest(body)
            finally:
                body.close()
            if actual != (entry["size"], entry["sha256"]):
                raise OffloadError(f"remote content verification failed: {entry['path']}")
        key = f"{prefix}/manifest.json"
        s3.put_object(Bucket=url.netloc, Key=key, Body=manifest, ContentType="application/json")
        response = s3.get_object(Bucket=url.netloc, Key=key)
        body = response["Body"]
        try:
            if _digest(body) != (len(manifest), digest):
                raise OffloadError("remote manifest verification failed")
        finally:
            body.close()
        if _files(root) != files or any(_signature(p) != signatures[p] for p in files):
            raise OffloadError("run changed during offload; local files retained")
        # Rehash before the first unlink. Never delete a changed local source.
        for path, entry in zip(archive, entries, strict=True):
            with path.open("rb") as stream:
                if _digest(stream) != (entry["size"], entry["sha256"]):
                    raise OffloadError("run changed during offload; local files retained")
        # Write the recovery pointer BEFORE pruning; an interrupted prune is safe.
        receipt = root / RECEIPT
        temporary = root / ".run-offload.tmp"
        with temporary.open("w") as stream:
            stream.write(json.dumps(report, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(receipt)
        directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        for path in archive:
            if path not in keep:
                path.unlink()
        for directory in sorted(root.rglob("*"), reverse=True):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        return report
