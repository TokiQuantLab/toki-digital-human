"""Persistent, reusable voice and avatar assets stored beside the E: models.

Profiles hold media conditioning inputs, not newly trained model weights. Every
job receives an immutable media snapshot before dispatch. Equal frozen inputs
may share storage with other jobs, independently of the editable library.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time
from typing import Any
import uuid

from fastapi import HTTPException
from profile_snapshots import snapshot as save_profile_snapshot


VOICE_EXTENSIONS = {".wav", ".mp3", ".m4a", ".webm", ".ogg"}
AVATAR_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm"}
VOICE_MIN_SECONDS = 2
VOICE_MAX_SECONDS = 60
MAX_TRANSCRIPT_CHARS = 2000
AVATAR_MAX_DIMENSION = 1280


def _validate_name(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80:
        raise HTTPException(400, "档案名称需要填写 1～80 个字。")
    return value.strip()


def _validate_description(value: Any) -> str:
    if not isinstance(value, str) or len(value.strip()) > 1000:
        raise HTTPException(400, "档案说明最多 1000 个字。")
    return value.strip()


def validate_transcript(value: str) -> str:
    value = value.strip()
    if not value or len(value) > MAX_TRANSCRIPT_CHARS:
        raise HTTPException(400, f"请填写参考音频的准确转写（1～{MAX_TRANSCRIPT_CHARS} 字），必须与录音中的实际内容一致。")
    return value


def _media_command(command: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True,
                              timeout=timeout, shell=False)
    except FileNotFoundError:
        raise HTTPException(503, "尚未安装 ffmpeg / ffprobe，无法准备档案。")
    except subprocess.TimeoutExpired:
        raise HTTPException(400, "素材处理超时，请缩短录音或视频后重新上传。")
    except subprocess.CalledProcessError:
        raise HTTPException(400, "无法读取或转换该素材，请检查文件是否有效，并重新导出后上传。")


def probe_media(path: Path, stream_type: str, *, allow_unknown_duration: bool = False
                ) -> tuple[dict[str, Any], dict[str, Any], float | None]:
    result = _media_command([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_streams",
        "-show_format", "-of", "json", str(path),
    ], timeout=30)
    try:
        metadata = json.loads(result.stdout)
        stream = next(row for row in metadata.get("streams", [])
                      if row.get("codec_type") == stream_type)
    except (ValueError, TypeError, StopIteration, AttributeError):
        raise HTTPException(400, f"素材没有可读取的{'声音' if stream_type == 'audio' else '视频'}，请检查文件后重新上传。")
    # Browser MediaRecorder writes streaming WebM containers without a duration
    # header. Validate their stream first and measure the normalized media later.
    try:
        duration = float(stream.get("duration") or metadata.get("format", {}).get("duration") or 0)
    except (ValueError, TypeError):
        duration = 0
    if duration <= 0 or not math.isfinite(duration):
        if not allow_unknown_duration:
            raise HTTPException(400, "无法确定素材时长，请重新导出后上传。")
        duration = None
    return metadata, stream, duration


def normalize_voice(source: Path, destination: Path) -> dict[str, Any]:
    _, _, duration = probe_media(source, "audio", allow_unknown_duration=True)
    if duration is not None and duration > VOICE_MAX_SECONDS:
        raise HTTPException(400, f"录音为 {duration:.1f} 秒，超过 {VOICE_MAX_SECONDS} 秒上限；请缩短录音后上传。")
    _media_command([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "file,pipe", "-i", str(source), "-map", "0:a:0",
        "-t", str(VOICE_MAX_SECONDS + 1), "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "pcm_s16le", "-threads", "4",
        "-y", str(destination),
    ])
    _, _, normalized_duration = probe_media(destination, "audio")
    if normalized_duration is None:
        raise HTTPException(400, "无法确定转换后录音的时长，请重新录制后上传。")
    # Decode at most one second beyond the maximum. Reject oversize recordings
    # rather than publishing a silently truncated profile with a full transcript.
    if normalized_duration > VOICE_MAX_SECONDS:
        raise HTTPException(400, f"录音超过 {VOICE_MAX_SECONDS} 秒上限；请缩短录音并更新准确转写后上传。")
    if normalized_duration < VOICE_MIN_SECONDS:
        raise HTTPException(400, f"录音为 {normalized_duration:.1f} 秒；请上传 {VOICE_MIN_SECONDS}～{VOICE_MAX_SECONDS} 秒的单人清晰录音，建议 5～30 秒，并填写准确转写。")
    warnings: list[str] = []
    if normalized_duration < 5 or normalized_duration > 30:
        warnings.append("这段录音已通过时长检查；5～30 秒的清晰单人录音通常更适合作为参考。")
    return {"media": {"duration": round(normalized_duration, 3), "sample_rate": 16000,
                       "channels": 1, "codec": "pcm_s16le"}, "warnings": warnings}


def normalize_avatar(source: Path, destination: Path, thumbnail: Path) -> dict[str, Any]:
    _, stream, duration = probe_media(source, "video", allow_unknown_duration=True)
    if int(stream.get("width", 0)) < 64 or int(stream.get("height", 0)) < 64:
        raise HTTPException(400, "视频尺寸太小，请上传清晰的真人出镜 MP4 视频。")
    if duration is not None and duration > 600:
        raise HTTPException(400, "视频模板最多 10 分钟，建议先用 5～15 秒的正面单人视频。")
    # Fixed CPU normalization also removes audio and produces even dimensions.
    # The portrait can be reused, while poses/background follow this template.
    scale = f"scale=w='min(iw,{AVATAR_MAX_DIMENSION})':h='min(ih,{AVATAR_MAX_DIMENSION})':force_original_aspect_ratio=decrease:force_divisible_by=2"
    _media_command([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "file,pipe", "-i", str(source), "-map", "0:v:0",
        "-t", "601", "-an", "-vf", scale, "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-pix_fmt", "yuv420p", "-threads", "4", "-movflags", "+faststart", "-y", str(destination),
    ], timeout=1800)
    _, normalized, normalized_duration = probe_media(destination, "video")
    if normalized_duration is None:
        raise HTTPException(400, "无法确定转换后视频的时长，请重新导出后上传。")
    if normalized_duration > 600:
        raise HTTPException(400, "视频模板超过 10 分钟上限，请缩短视频后上传。")
    _media_command([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", str(min(1, normalized_duration / 2)), "-i", str(destination),
        "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "3", "-threads", "2",
        "-y", str(thumbnail),
    ])
    if not thumbnail.is_file() or thumbnail.stat().st_size == 0:
        raise HTTPException(400, "无法生成模板预览，请重新导出视频后上传。")
    warnings = ["已完成视频格式与尺寸检查；请通过预览确认正面单人、嘴部清晰、无镜头切换。"]
    if normalized_duration < 5:
        warnings.append("模板不足 5 秒；建议上传 5～15 秒以上的自然出镜视频。")
    return {"media": {"duration": round(normalized_duration, 3),
                       "width": int(normalized["width"]), "height": int(normalized["height"]),
                       "codec": "h264", "pixel_format": "yuv420p"}, "warnings": warnings}


class ProfileStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.lock = threading.RLock()
        for directory in (self.root / "voices", self.root / "avatars", self.root / "trash" / "voices",
                          self.root / "trash" / "avatars", self.root / ".staging"):
            directory.mkdir(parents=True, exist_ok=True)

    def _directory(self, collection: str, profile_id: str, deleted: bool = False) -> Path:
        if collection not in ("voices", "avatars") or not isinstance(profile_id, str) or not re.fullmatch(r"[0-9a-f]{32}", profile_id):
            raise HTTPException(404, "档案不存在。")
        path = self.root / ("trash" if deleted else "") / collection / profile_id
        if not path.resolve().is_relative_to(self.root):
            raise HTTPException(404, "档案路径无效。")
        return path

    def stage(self, collection: str, name: str, description: str) -> tuple[str, Path]:
        _validate_name(name)
        _validate_description(description)
        profile_id = uuid.uuid4().hex
        path = self.root / ".staging" / profile_id
        path.mkdir()
        return profile_id, path

    def discard_stage(self, path: Path) -> None:
        resolved = path.resolve()
        if resolved.parent != (self.root / ".staging").resolve():
            raise RuntimeError("Refusing to remove a path outside profile staging.")
        if resolved.is_dir():
            shutil.rmtree(resolved)

    @staticmethod
    def _write(directory: Path, record: dict[str, Any]) -> None:
        temporary = directory / f"metadata.{uuid.uuid4().hex}.tmp"
        try:
            temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(directory / "metadata.json")
        finally:
            temporary.unlink(missing_ok=True)

    def publish(self, collection: str, profile_id: str, stage: Path, name: str,
                description: str, prepared: dict[str, Any], **extra: Any) -> dict[str, Any]:
        record = {"id": profile_id, "kind": "voice" if collection == "voices" else "avatar",
                  "name": _validate_name(name), "description": _validate_description(description),
                  "status": "ready", "created_at": time.time(), "updated_at": time.time(),
                  "clone_method": "zero_shot_reference" if collection == "voices" else "reusable_video_template",
                  **prepared, **extra}
        with self.lock:
            if stage.resolve().parent != (self.root / ".staging").resolve():
                raise RuntimeError("Invalid profile staging directory.")
            self._write(stage, record)
            stage.rename(self._directory(collection, profile_id))
        return record

    def get(self, collection: str, profile_id: str, include_deleted: bool = False) -> tuple[dict[str, Any], Path]:
        with self.lock:
            candidates = [self._directory(collection, profile_id)]
            if include_deleted:
                candidates.append(self._directory(collection, profile_id, True))
            for directory in candidates:
                metadata = directory / "metadata.json"
                if not metadata.is_file():
                    continue
                try:
                    record = json.loads(metadata.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    raise HTTPException(409, "档案记录损坏，请重新上传素材建立档案。")
                if record.get("id") != profile_id or record.get("kind") != ("voice" if collection == "voices" else "avatar"):
                    raise HTTPException(409, "档案记录与素材目录不一致。")
                # Directory location is authoritative if a process was stopped
                # between a rename and its atomic metadata update.
                physically_deleted = directory.parent == self.root / "trash" / collection
                record["status"] = "deleted" if physically_deleted else "ready"
                if not include_deleted and record.get("status") != "ready":
                    raise HTTPException(404, "档案已移到回收站。")
                return record, directory
        raise HTTPException(404, "档案不存在或已移到回收站。")

    def list(self, collection: str, include_deleted: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            roots = [self.root / collection]
            if include_deleted:
                roots.append(self.root / "trash" / collection)
            records = []
            for root in roots:
                for directory in root.iterdir():
                    if not directory.is_dir() or not re.fullmatch(r"[0-9a-f]{32}", directory.name):
                        continue
                    try:
                        record, _ = self.get(collection, directory.name, include_deleted)
                        records.append(record)
                    except HTTPException:
                        continue
            return sorted(records, key=lambda row: row["created_at"], reverse=True)

    def patch(self, collection: str, profile_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        allowed = {"name", "description"} | ({"default_voice_id"} if collection == "avatars" else set())
        if not changes or set(changes) - allowed:
            raise HTTPException(400, "只支持修改名称、说明和数字人的默认声音。")
        with self.lock:
            record, directory = self.get(collection, profile_id)
            if "name" in changes:
                changes["name"] = _validate_name(changes["name"])
            if "description" in changes:
                changes["description"] = _validate_description(changes["description"])
            if "default_voice_id" in changes:
                voice_id = changes["default_voice_id"]
                if voice_id:
                    self.get("voices", voice_id)
                changes["default_voice_id"] = voice_id or None
            record.update(changes, updated_at=time.time())
            self._write(directory, record)
            return record

    def delete(self, collection: str, profile_id: str) -> dict[str, Any]:
        with self.lock:
            record, directory = self.get(collection, profile_id, True)
            if record.get("status") == "deleted":
                return record
            destination = self._directory(collection, profile_id, True)
            directory.rename(destination)
            try:
                record.update(status="deleted", deleted_at=time.time(), updated_at=time.time())
                self._write(destination, record)
            except BaseException:
                destination.rename(directory)
                raise
            return record

    def restore(self, collection: str, profile_id: str) -> dict[str, Any]:
        with self.lock:
            record, directory = self.get(collection, profile_id, True)
            if record.get("status") == "ready":
                return record
            destination = self._directory(collection, profile_id)
            directory.rename(destination)
            try:
                record.update(status="ready", updated_at=time.time())
                record.pop("deleted_at", None)
                self._write(destination, record)
            except BaseException:
                destination.rename(directory)
                raise
            return record

    def clear_trash(self, collection: str) -> int:
        """Purge one validated trash snapshot, never live profiles or job media.

        All API mutations share this lock. Anchored dir-fd operations reject
        symlinked parents and entries; rmtree's fd implementation prevents
        following a link swapped in during removal. Failed removal is not a
        successful clear: preserve/re-expose survivors for inspection/retry.
        """
        if collection not in ('voices', 'avatars'):
            raise HTTPException(404, '档案类型不存在。')
        if not getattr(shutil.rmtree, 'avoids_symlink_attacks', False):
            raise HTTPException(503, '当前环境不支持安全清理，请联系维护者。')
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

        def open_directory(name, parent=None):
            return os.open(name, flags, dir_fd=parent)

        def validate_tree(fd):
            for name in os.listdir(fd):
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = open_directory(name, fd)
                    try:
                        if (os.fstat(child).st_dev, os.fstat(child).st_ino) != (info.st_dev, info.st_ino):
                            raise ValueError('Directory changed')
                        validate_tree(child)
                    finally:
                        os.close(child)
                elif not stat.S_ISREG(info.st_mode):
                    raise ValueError('Non-regular profile entry')

        with self.lock:
            descriptors = []
            try:
                root_fd = open_directory(str(self.root)); descriptors.append(root_fd)
                trash_fd = open_directory('trash', root_fd); descriptors.append(trash_fd)
                stage_fd = open_directory('.staging', root_fd); descriptors.append(stage_fd)
                pending = re.compile(r'trash-clear-' + collection + r'-[0-9a-f]{32}')
                if any(pending.fullmatch(name) for name in os.listdir(stage_fd)):
                    raise HTTPException(409, '上次清理尚未完成，剩余项目已保留，请联系维护者处理后重试。')
                collection_fd = open_directory(collection, trash_fd); descriptors.append(collection_fd)
                expected = os.fstat(collection_fd)
                names = os.listdir(collection_fd)
                for name in names:
                    if not re.fullmatch(r'[0-9a-f]{32}', name):
                        raise ValueError('Unexpected trash entry')
                    profile_fd = open_directory(name, collection_fd)
                    try:
                        validate_tree(profile_fd)
                        metadata_fd = os.open('metadata.json', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=profile_fd)
                        with os.fdopen(metadata_fd, 'r', encoding='utf8') as source:
                            if os.fstat(source.fileno()).st_size > 1024 * 1024:
                                raise ValueError('Oversized metadata')
                            record = json.load(source)
                        if (not isinstance(record, dict) or record.get('id') != name
                                or record.get('kind') != ('voice' if collection == 'voices' else 'avatar')
                                or record.get('status') != 'deleted'):
                            raise ValueError('Trash metadata mismatch')
                    finally:
                        os.close(profile_fd)
                if not names:
                    return 0
                current = os.stat(collection, dir_fd=trash_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
                    raise ValueError('Trash changed')
                # DrvFS/NTFS keeps a renamed directory inaccessible while an old
                # handle is open. Parent dir-fds stay anchored; close only this
                # fully validated child, then verify its identity after rename.
                os.close(collection_fd)
                descriptors.remove(collection_fd)
                batch = 'trash-clear-' + collection + '-' + uuid.uuid4().hex
                os.rename(collection, batch, src_dir_fd=trash_fd, dst_dir_fd=stage_fd)
                fresh_created = False
                try:
                    detached = os.stat(batch, dir_fd=stage_fd, follow_symlinks=False)
                    if (detached.st_dev, detached.st_ino) != (expected.st_dev, expected.st_ino):
                        raise ValueError('Detached trash changed')
                    os.mkdir(collection, dir_fd=trash_fd)
                    fresh_created = True
                    shutil.rmtree(batch, dir_fd=stage_fd)
                except Exception:
                    try:
                        if fresh_created:
                            os.rmdir(collection, dir_fd=trash_fd)
                        os.rename(batch, collection, src_dir_fd=stage_fd, dst_dir_fd=trash_fd)
                    except OSError:
                        # Never broaden cleanup or delete another path to force a rollback.
                        pass
                    raise HTTPException(500, '清理未完成，剩余项目已保留，请联系维护者或稍后重试。') from None
                return len(names)
            except HTTPException:
                raise
            except (OSError, ValueError, json.JSONDecodeError):
                raise HTTPException(409, '已删除档案存在异常或路径已改变，未执行清理。') from None
            finally:
                for descriptor in reversed(descriptors):
                    os.close(descriptor)

    def snapshot(self, collection: str, profile_id: str, destination: Path) -> dict[str, Any]:
        with self.lock:
            record, directory = self.get(collection, profile_id)
            filename = "audio.wav" if collection == "voices" else "template.mp4"
            source = (directory / filename).resolve()
            if not source.is_relative_to(directory.resolve()) or not source.is_file():
                raise HTTPException(409, "档案素材缺失，请重新建立档案。")
            # Hold the deletion lock until the independent snapshot is published.
            save_profile_snapshot(source, destination, collection, profile_id)
            return record

    def media_path(self, collection: str, profile_id: str, filename: str) -> Path:
        with self.lock:
            _, directory = self.get(collection, profile_id)
            path = (directory / filename).resolve()
            if not path.is_relative_to(directory.resolve()) or not path.is_file():
                raise HTTPException(404, "档案素材不存在。")
            return path

    @staticmethod
    def public(collection: str, record: dict[str, Any]) -> dict[str, Any]:
        result = dict(record)
        base = f"/api/{collection}/{record['id']}"
        if record.get("status") == "ready":
            if collection == "voices":
                result["audio_url"] = base + "/audio"
            else:
                result["video_url"] = base + "/video"
                result["thumbnail_url"] = base + "/thumbnail"
        return result
