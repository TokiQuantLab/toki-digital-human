"""Inventory only recognized, job-owned media. The caller holds the job lock."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat


JOB_ID = re.compile(r'[0-9a-f]{32}')
GENERATED = re.compile(
    r'_(?:speech(?:_clean|_segment_\d+)?|final|calibrated|renderer_context)\.wav'
    r'|_(?:template_h264|picture_source|sdk|delivery|tail_fixed|calibrated)\.mp4'
    r'|_(?:final|calibrated|delivery|speech)(?:\.[0-9a-f]{32})?\.partial\.(?:wav|mp4)'
    r'|_(?:calibrated|delivery)\.[0-9a-f]{32}\.(?:delivery\.pcm|reference\.(?:m4a|pcm))'
    r'|(?:[-_](?:r|out|result))?\.(?:mp4|avi)'
)
SCRATCH_COPY = re.compile(r'_(?:template\.mp4|reference\.wav|input\.wav)')
CACHE_FRAME = re.compile(r'\d+\.(?:png|avi)', re.IGNORECASE)


def _path_refs(value):
    if isinstance(value, str) and (value.startswith('/') or os.path.isabs(value)):
        try:
            yield Path(value).resolve()
        except (OSError, RuntimeError, ValueError):
            return
    elif isinstance(value, dict):
        for item in value.values():
            yield from _path_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _path_refs(item)


def _file_identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & 1024):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def identity(path):
    return _file_identity(path.lstat()) if path.resolve() == path else None


def remove_media(path, expected):
    # Pin the directory chain without following links before unlinking. A
    # renamed parent cannot redirect the deletion into a different tree.
    if os.unlink in os.supports_dir_fd:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as opened:
            fd = os.open(path.anchor, flags)
            opened.callback(os.close, fd)
            for part in path.parts[1:-1]:
                fd = os.open(part, flags, dir_fd=fd)
                opened.callback(os.close, fd)
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            if _file_identity(info) != expected:
                raise OSError('Media identity changed')
            os.unlink(path.name, dir_fd=fd)
    else:
        if identity(path) != expected:
            raise OSError('Media identity changed')
        path.unlink()


def _children(path):
    try:
        if path.resolve() == path and not path.is_symlink():
            return list(path.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        pass
    return []


def inventory(jobs, active_job, temp, render, data, leased_paths=()):
    protected_ids = {key for key, job in jobs.items() if job['status'] not in ('completed', 'failed')}
    if active_job is not None:
        protected_ids.add(active_job)
    # Inputs for an active/review task can be inherited several jobs back.
    pending = list(protected_ids)
    while pending:
        job = jobs.get(pending.pop(), {})
        for field in ('source_audio_job_id', 'source_video_job_id'):
            source = job.get(field)
            if source in jobs and source not in protected_ids:
                protected_ids.add(source)
                pending.append(source)
    protected_paths = set(leased_paths)
    for key, job in jobs.items():
        if key in protected_ids:
            protected_paths.update(_path_refs(job))
        for field in ('reference_audio', 'input_audio', 'input_video'):
            value = job.get(field)
            # An owned picture snapshot is generated. Original uploads and
            # older inputs with uncertain provenance are always retained.
            if field == 'input_video' and job.get('picture_reuse') and value == str(temp / f'{key}_picture_source.mp4'):
                continue
            if field == 'input_audio' and job.get('source_audio_job_id') and value == str(temp / f'{key}_input.wav'):
                continue
            protected_paths.update(_path_refs(value))

    candidates = {}
    owners = {key for key in jobs if JOB_ID.fullmatch(key) and key not in protected_ids}
    locations = {temp, render, data, data / 'result'}

    def add(path, key):
        if path in protected_paths:
            return
        try:
            fingerprint = identity(path)
        except FileNotFoundError:
            return
        if fingerprint is not None:
            candidates[path] = (key, fingerprint)

    for root in locations:
        for path in _children(root):
            key, suffix = path.name[:32], path.name[32:]
            if key not in owners:
                continue
            if GENERATED.fullmatch(suffix) or (root == render and root not in (temp, data, data / 'result') and SCRATCH_COPY.fullmatch(suffix)):
                add(path, key)
            elif suffix == '_input.wav' and root == temp and jobs[key].get('source_audio_job_id') and jobs[key].get('input_audio') == str(path):
                add(path, key)
            elif not suffix and root in (temp, render):
                for folder in ('avi', 'png'):
                    for frame in _children(path / folder):
                        if CACHE_FRAME.fullmatch(frame.name):
                            add(frame, key)

    visible = sorted(key for key in owners if not jobs[key].get('history_clear_id'))
    files = [(str(path), owner, info) for path, (owner, info) in sorted(candidates.items())]
    snapshot = hashlib.sha256(json.dumps([visible, files], separators=(',', ':')).encode()).hexdigest()
    return candidates, visible, {'snapshot': snapshot, 'file_count': len(files), 'job_count': len(visible),
                                 'estimated_bytes': sum(info[2] for _, _, info in files)}
