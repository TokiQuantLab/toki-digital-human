"""WSL administrator report and explicit offline dedup of legacy snapshots.

Only independent inputs from the same saved profile and terminal jobs qualify.
There is no new master file or dependency on the lifetime of a profile.
"""
import argparse
import collections
import json
import os
import shutil
import uuid

from job_media_clear import JOB_ID, identity
from profile_snapshots import KINDS, digest, remember, _regular
import render_gc


def snapshot_candidates(temp, jobs, recovery):
    records = {}
    for path in jobs.glob("*.json"):
        if not JOB_ID.fullmatch(path.stem):
            continue
        if (not identity(path) or path.stat().st_size > 32 * 1024 ** 2
                or (recovery / path.name).exists()):
            raise ValueError("Unresolved or unsafe receipt; refusing consolidation")
        job = json.loads(path.read_text(encoding="utf8"))
        if job["id"] != path.stem:
            raise ValueError("Receipt identity mismatch")
        records[path.stem] = job
    blocked = {key for key, job in records.items()
               if job.get("status") not in ("completed", "failed")
               or (jobs / (key + ".json.tmp")).exists()}
    pending = list(blocked)
    while pending:
        job = records[pending.pop()]
        for field in ("source_video_job_id", "source_audio_job_id"):
            ancestor = job.get(field)
            if ancestor in records and ancestor not in blocked:
                blocked.add(ancestor)
                pending.append(ancestor)
    for key, job in records.items():
        if key in blocked:
            continue
        for kind, (owner, field, suffix) in KINDS.items():
            profile_id = job.get(owner)
            path = temp / (key + suffix)
            if (not isinstance(profile_id, str) or not JOB_ID.fullmatch(profile_id)
                    or job.get(field) != str(path) or job.get("picture_reuse") and kind == "avatars"
                    or not path.is_file() or path.is_symlink()):
                continue
            yield kind, profile_id, path, _regular(path)


def _replace_duplicate(keeper, path, sha, original):
    # The new name exists before replacing the redundant path. No interval in
    # which the job would lack an input, even on interruption or ENOSPC.
    if (not original or identity(path) != original or keeper.samefile(path)
            or digest(keeper) != sha or digest(path) != sha):
        raise ValueError("Snapshot changed before consolidation")
    staging = path.with_name(".snapshot-" + uuid.uuid4().hex + ".tmp")
    os.link(keeper, staging, follow_symlinks=False)
    try:
        if not staging.samefile(keeper) or digest(staging) != sha or identity(path) != original:
            raise ValueError("Snapshot changed during consolidation")
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)
    if not path.samefile(keeper) or digest(path) != sha:
        raise ValueError("Snapshot verification failed")


def audit(temp, jobs, recovery, *, apply=False):
    if (not render_gc._directory(temp) or not render_gc._directory(jobs)
            or (recovery.exists() and (not render_gc._directory(recovery)
                or any(recovery.glob("*.json*"))))):
        raise ValueError("Missing, redirected or unresolved job storage")
    if apply:
        render_gc.require_offline()
        if not render_gc.renderer_stopped():
            raise RuntimeError("Renderer state prevents consolidation")
    grouped = collections.defaultdict(list)
    stats = dict(snapshot_paths=0, logical_bytes=0, unique_bytes_before=0,
                 eligible_duplicate_bytes=0, consolidated_paths=0, saved_bytes=0)
    physical = {}
    for kind, profile_id, path, st in snapshot_candidates(temp, jobs, recovery):
        if st.st_size == 0:
            continue
        inode = (st.st_dev, st.st_ino)
        if inode not in physical:
            physical[inode] = digest(path)
            stats["unique_bytes_before"] += st.st_size
        stats["snapshot_paths"] += 1
        stats["logical_bytes"] += st.st_size
        grouped[kind, profile_id, physical[inode]].append((path, st))

    for (kind, profile_id, sha), rows in grouped.items():
        # Avoid linking an unknown existing hard link (e.g. a user upload).
        known = collections.Counter((st.st_dev, st.st_ino) for _, st in rows)
        safe = [(p, s) for p, s in rows if s.st_nlink == known[s.st_dev, s.st_ino]]
        if not safe:
            continue
        safe.sort(key=lambda row: (-row[1].st_nlink, row[0].name))
        keeper, _ = safe[0]
        for path, st in safe[1:]:
            if st.st_nlink != 1 or path.samefile(keeper):
                continue
            stats["eligible_duplicate_bytes"] += st.st_size
            if apply:
                render_gc.require_offline()
                original = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                _replace_duplicate(keeper, path, sha, original)
                stats["saved_bytes"] += st.st_size
                stats["consolidated_paths"] += 1
        if apply:
            remember(temp, kind, profile_id, keeper.name[:32])
    stats["shared_bytes_before"] = stats["logical_bytes"] - stats["unique_bytes_before"]
    return stats


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--consolidate-offline", action="store_true",
                     help="Stop web and renderer first. Keep every path, share identical frozen inputs.")
    args = cli.parse_args()
    scratch, temp, jobs, recovery = render_gc.locations()
    report = {"profile_inputs": audit(temp, jobs, recovery, apply=args.consolidate_offline),
              "scratch_preview": render_gc.recover(scratch, temp, jobs, recovery),
              "free_bytes": {"jobs": shutil.disk_usage(temp).free,
                             "scratch": shutil.disk_usage(scratch).free if scratch.is_dir() else None}}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
