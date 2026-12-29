"""Reclaim only expendable HeyGem scratch. No history/output deletion API."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time

from job_media_clear import JOB_ID, identity, remove_media


PROJECT = Path(__file__).resolve().parent
INPUT = re.compile(r"_(?:template(?:_h264)?\.mp4|(?:renderer_context|input|final|calibrated)\.wav)")
SDK = re.compile(r"(?:[-_](?:r|out|result))?\.mp4")
HEX = re.compile(r"[a-f0-9]{64}")
_failure_lock = threading.Lock()
_log = logging.getLogger("digital-human.storage")


def locations():
    home = Path(os.environ.get("DIGITAL_HUMAN_HOME", str(Path.home()/"DigitalHumanData"))).resolve()
    key = hashlib.sha256(str(home).encode()).hexdigest()[:16]
    scratch = Path(os.environ.get("DIGITAL_HUMAN_RENDER_TEMP", home / "scratch/heygem"))
    recovery = Path(os.environ.get("DIGITAL_HUMAN_JOB_RECOVERY", home / "scratch/recovery"))
    return scratch, home / "data/face2face/temp", home / "logs/jobs", recovery


def renderer_stopped():
    try:
        state = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.State.Status}}", "digital-human-local-heygem"],
            text=True, stderr=subprocess.DEVNULL, timeout=4)
        return state.strip() in {"exited", "created"}
    except (OSError, subprocess.SubprocessError):
        return False


def _directory(path):
    return path.is_dir() and not path.is_symlink() and path.resolve(strict=True) == path


def _sha(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 ** 2), b""):
            value.update(block)
    return value.hexdigest()


def discard_copy(source, canonical, expected, apply):
    """Return reclaimable bytes only for an unchanged, single-link scratch copy."""
    info = identity(source)
    if (not info or not HEX.fullmatch(expected) or canonical.resolve(strict=True) != canonical
            or not canonical.is_file() or source.samefile(canonical)):
        return None
    before = canonical.stat()
    if (info[2] != before.st_size or not before.st_size
            or _sha(source) != expected or _sha(canonical) != expected):
        return None
    after = canonical.stat()
    if (not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != after.st_size):
        return None
    if apply:
        remove_media(source, info)
    return info[2]


def _summary():
    return {"files": 0, "bytes": 0, "skipped": 0, "deferred": False}


def reclaim_frames(scratch, key, *, apply, deadline=None):
    """No recursive deletion. Only numeric frames immediately below png or avi."""
    stats = _summary()
    if not JOB_ID.fullmatch(key) or not _directory(scratch):
        return stats
    parent = scratch / key
    if not _directory(parent):
        return stats
    for kind in ("png", "avi"):
        path = parent / kind
        if not _directory(path):
            continue
        with os.scandir(path) as files:
            for entry in files:
                if deadline is not None and time.monotonic() >= deadline:
                    stats["deferred"] = True
                    return stats
                if not re.fullmatch(r"[0-9]+\." + kind, entry.name, re.I):
                    continue
                try:
                    frame = path / entry.name
                    info = identity(frame)
                    if not info:
                        stats["skipped"] += 1
                        continue
                    if apply:
                        remove_media(frame, info)
                    stats["files"] += 1
                    stats["bytes"] += info[2]
                except (OSError, RuntimeError):
                    stats["skipped"] += 1
        if apply:
            _empty_dir(path)
    if apply:
        _empty_dir(parent)
    return stats


def _empty_dir(path):
    try:
        if _directory(path):
            path.rmdir()  # fails closed on anything unrecognized
    except OSError:
        pass


def _receipt(jobs, recovery, key):
    # A secondary record may supersede the primary after a disk-full error.
    # Wait for the app to resolve it instead of acting on stale state.
    filename = key + ".json"
    if (recovery / filename).exists() or (recovery / (filename + ".tmp")).exists():
        return None
    path = jobs / filename
    if (not path.is_file() or (jobs / (filename + ".tmp")).exists()
            or not identity(path) or path.stat().st_size > 32 * 1024 ** 2):
        return None
    job = json.loads(path.read_text(encoding="utf8"))
    if (job.get("id") != key or job.get("status") not in ("completed", "failed")
            or not isinstance(job.get("render_storage"), dict)):
        return None
    return job


def _copies(job, scratch, temp):
    key = job["id"]
    for item in job["render_storage"].get("staged_inputs", []):
        name = item["name"]
        if name.startswith(key) and INPUT.fullmatch(name[32:]):
            yield scratch / name, temp / name, item["sha256"]
    sdk = job.get("render_sdk_copy") or {}
    name = sdk.get("scratch_name") or ""
    target = temp / (key + "_sdk.mp4")
    if (name.startswith(key) and SDK.fullmatch(name[32:]) and sdk.get("verified_copy") is True
            and job.get("sdk_video") == str(target)):
        yield scratch / name, target, sdk["sha256"]


def recover(scratch, temp, jobs, recovery, *, apply=False, exclude=(), only=None, budget=10):
    """Called before work starts. Never enumerate user media for deletion."""
    result = _summary()
    deadline = time.monotonic() + budget
    if not _directory(scratch):
        return result
    if (not all(_directory(p) for p in (temp, jobs)) or scratch == temp or scratch == jobs
            or scratch.is_relative_to(temp) or temp.is_relative_to(scratch)
            or (recovery.exists() and not _directory(recovery))):
        result["deferred"] = True
        return result
    keys = {path.name[:32] for path in scratch.iterdir() if JOB_ID.fullmatch(path.name[:32])}
    keys.difference_update(exclude)
    if only is not None:
        keys.intersection_update(only)
    if not keys:
        return result
    if not renderer_stopped():
        result["deferred"] = True
        return result
    for key in sorted(keys):
        if time.monotonic() >= deadline:
            result["deferred"] = True
            break
        try:
            job = _receipt(jobs, recovery, key)
            if (job is None or job["render_storage"].get("scratch_path") != str(scratch)
                    or job["render_storage"].get("delivery_path") != str(temp)):
                result["skipped"] += 1
                continue
            for source, canonical, sha in _copies(job, scratch, temp):
                if not source.exists():
                    continue
                try:
                    size = discard_copy(source, canonical, sha, apply)
                except (OSError, ValueError, RuntimeError):
                    size = None
                if size is None:
                    result["skipped"] += 1
                else:
                    result["files"] += 1
                    result["bytes"] += size
            frames = reclaim_frames(scratch, key, apply=apply, deadline=deadline)
            for field in ("bytes", "files", "skipped"):
                result[field] += frames[field]
            if frames["deferred"]:
                result["deferred"] = True
                break
        except (AttributeError, KeyError, OSError, ValueError, TypeError, RuntimeError):
            result["skipped"] += 1
    return result


def after_failure(job, receipt, recovery):
    """The receipt must be durable before touching any failed render.

    Never wait on Docker or scan frames while the API holds the state lock.
    One worker at a time. A skipped pass is retried at boot or next render.
    """
    if (job.get("status") != "failed" or not job.get("render_storage")
            or not JOB_ID.fullmatch(job.get("id", ""))):
        return
    key = job["id"]
    roots = locations()
    if receipt != roots[2] / (key + ".json") or recovery != roots[3]:
        return
    if not _failure_lock.acquire(blocking=False):
        return

    def cleanup():
        try:
            result = recover(*roots, apply=True, only={key}, budget=60)
            _log.info("Renderer scratch after failure: %s", result)
        except Exception as exc:
            _log.warning("Scratch recovery deferred (%s)", type(exc).__name__)
        finally:
            _failure_lock.release()

    try:
        threading.Thread(target=cleanup, name="render-scratch", daemon=True).start()
    except Exception:
        _failure_lock.release()
        raise


def require_offline():
    import errno
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", 7860)) != errno.ECONNREFUSED:
            raise RuntimeError("Web service may be running; recovery deferred.")


def startup():
    parser = argparse.ArgumentParser(description="Preview renderer scratch recovery. Apply only offline.")
    parser.add_argument("--apply-offline", action="store_true")
    args = parser.parse_args()
    if args.apply_offline:
        require_offline()
    print(json.dumps(recover(*locations(), apply=args.apply_offline)))


if __name__ == "__main__":
    startup()
