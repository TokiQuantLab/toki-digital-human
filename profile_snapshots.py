"""Content-checked reuse of immutable per-job inputs, never the editable profile.

The index holds a job id, not another copy of the media. It is just a hint:
an archived job, a stale index or a filesystem without hard links falls back
to an exclusive copy. Callers hold ProfileStore.lock.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import uuid


_ID = re.compile(r"[0-9a-f]{32}")
KINDS = {"voices": ("voice_id", "reference_audio", "_reference.wav"),
         "avatars": ("avatar_id", "input_video", "_template.mp4")}


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024
            or path.resolve(strict=True) != path):
        raise ValueError("Not a local regular file")
    return info


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def digest(path: Path) -> str:
    before = _stamp(_regular(path))
    value = hashlib.sha256()
    with path.open("rb") as reader:
        if _stamp(os.fstat(reader.fileno())) != before:
            raise ValueError("File changed before reading")
        for block in iter(lambda: reader.read(1024 ** 2), b""):
            value.update(block)
    if _stamp(_regular(path)) != before:
        raise ValueError("File changed while reading")
    return value.hexdigest()


def _index(root: Path, kind: str, profile_id: str) -> Path:
    if kind not in KINDS or not _ID.fullmatch(profile_id):
        raise ValueError("Invalid profile identity")
    directory = root / ".snapshot-index-v1"
    directory.mkdir(exist_ok=True)
    if directory.resolve(strict=True) != directory or directory.is_symlink():
        raise ValueError("Unsafe index directory")
    return directory / f"{kind}-{profile_id}"


def remember(root: Path, kind: str, profile_id: str, job_id: str) -> None:
    """Best effort. Losing this hint cannot lose any media."""
    try:
        if not _ID.fullmatch(job_id):
            return
        entry = _index(root, kind, profile_id)
        temp = entry.with_name(f".{uuid.uuid4().hex}.tmp")
        with temp.open("x", encoding="ascii") as out:
            out.write(job_id)
        try:
            temp.replace(entry)
        finally:
            temp.unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError):
        pass


def _reuse(source: Path, destination: Path, kind: str, profile_id: str) -> bool:
    try:
        hint = _index(destination.parent, kind, profile_id)
        if _regular(hint).st_size != 32:
            return False
        previous = hint.read_text(encoding="ascii")
        if not _ID.fullmatch(previous):
            return False
        candidate = destination.parent / (previous + KINDS[kind][2])
        prior = _regular(candidate)
        original = _regular(source)
        if (not original.st_size or original.st_size != prior.st_size
                or os.path.samestat(prior, original) or original.st_nlink != 1):
            return False
        if digest(candidate) != digest(source) or _stamp(_regular(candidate)) != _stamp(prior):
            return False
        os.link(candidate, destination, follow_symlinks=False)
    except (OSError, ValueError, RuntimeError, NotImplementedError):
        return False
    try:
        if (_stamp(_regular(destination)) == _stamp(prior)
                and _stamp(_regular(source)) == _stamp(original)):
            return True
    except (OSError, ValueError, RuntimeError):
        pass
    destination.unlink(missing_ok=True)
    return False


def snapshot(source: Path, destination: Path, kind: str, profile_id: str) -> None:
    suffix = KINDS[kind][2]
    job_id = destination.name[:32]
    eligible = (bool(_ID.fullmatch(job_id)) and destination.name == job_id + suffix
                and destination.is_absolute() and source.is_absolute())
    if eligible and _reuse(source, destination, kind, profile_id):
        return
    # Only remove a file created here, never a pre-existing collision.
    with source.open("rb") as reader:
        writer = destination.open("xb")
        try:
            with writer:
                shutil.copyfileobj(reader, writer)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
    if eligible:
        remember(destination.parent, kind, profile_id, job_id)
