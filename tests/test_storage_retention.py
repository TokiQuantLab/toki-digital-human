"""Regression tests for physical sharing and failure-safe scratch recovery."""
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import profile_snapshots as pool
import job_persistence
import storage_audit
from profile_store import ProfileStore
import render_gc as gc
import render_storage as storage


class SharedSnapshots(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "original.mp4"
        self.source.write_bytes(b"original")
        self.first = self.root / ("1" * 32 + "_template.mp4")
        self.second = self.root / ("2" * 32 + "_template.mp4")

    def snap(self, path, identity="a" * 32):
        pool.snapshot(self.source, path, "avatars", identity)

    def test_reuse_frozen_copies_not_editable_profile(self):
        self.snap(self.first)
        self.snap(self.second)
        self.assertFalse(self.first.samefile(self.source))
        self.assertTrue(self.first.samefile(self.second))
        self.assertEqual(self.first.stat().st_nlink, 2)
        self.source.write_bytes(b"new data")
        self.first.unlink()
        self.assertEqual(self.second.read_bytes(), b"original")
        self.snap(self.first)
        self.assertEqual(self.first.read_bytes(), b"new data")
        self.assertFalse(self.first.samefile(self.second))

    def test_same_size_different_hash_or_different_profile_is_not_reused(self):
        self.snap(self.first)
        self.snap(self.second, "b" * 32)
        self.assertFalse(self.first.samefile(self.second))
        self.second.unlink()
        self.first.write_bytes(b"tampered")
        self.snap(self.second)
        self.assertEqual(self.second.read_bytes(), b"original")
        self.assertFalse(self.second.samefile(self.first))

    def test_voice_profile_can_be_archived_without_changing_jobs(self):
        store = ProfileStore(self.root / "profiles")
        key, staging = store.stage("voices", "test", "")
        (staging / "audio.wav").write_bytes(b"voice")
        store.publish("voices", key, staging, "test", "", {"transcript": "test"})
        a, b = [self.root / (char * 32 + "_reference.wav") for char in "cd"]
        store.snapshot("voices", key, a)
        ProfileStore(store.root).snapshot("voices", key, b)
        self.assertTrue(a.samefile(b))
        self.assertFalse(a.samefile(store.root / "voices" / key / "audio.wav"))
        store.delete("voices", key)
        self.assertEqual(b.read_bytes(), b"voice")

    def test_collision_is_preserved_and_no_links_filesystem_falls_back(self):
        self.snap(self.first)
        with patch.object(pool.os, "link", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            self.snap(self.second)
        self.assertFalse(self.second.samefile(self.first))
        self.second.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            self.snap(self.second)
        self.assertEqual(self.second.read_bytes(), b"existing")

    def test_unsafe_hint_and_symlink_are_not_followed(self):
        self.snap(self.first)
        self.first.unlink()
        self.first.symlink_to(self.source)
        self.snap(self.second)
        self.assertFalse(self.second.samefile(self.source))
        hint = next((self.root / ".snapshot-index-v1").iterdir())
        hint.write_text("../" * 10 + "ab")
        self.first.unlink()
        self.snap(self.first)
        self.assertFalse(self.first.samefile(self.second))

    def test_no_partial_copy_or_hint_on_disk_full(self):
        def fail(reader, writer):
            writer.write(b"some")
            raise OSError(errno.ENOSPC, "no space")
        with patch.object(shutil, "copyfileobj", side_effect=fail), self.assertRaises(OSError):
            self.snap(self.first)
        self.assertFalse(self.first.exists())
        self.assertFalse(list((self.root / ".snapshot-index-v1").iterdir()))
        self.assertEqual(self.source.read_bytes(), b"original")


class ScratchRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.paths = tuple(self.root / n for n in ("scratch", "temp", "jobs", "recovery"))
        for directory in self.paths:
            directory.mkdir()
        self.scratch, self.temp, self.jobs, self.recovery = self.paths
        self.key = "1" * 32
        self.receipt = self.jobs / (self.key + ".json")
        self.copy = self.scratch / (self.key + "_template.mp4")
        self.original = self.temp / self.copy.name
        self.frame = self.scratch / self.key / "png" / "0001.png"
        self.frame.parent.mkdir(parents=True)
        self.sdk = self.scratch / (self.key + "-r.mp4")
        self.master = self.temp / (self.key + "_sdk.mp4")
        for path in (self.copy, self.original, self.frame, self.sdk, self.master):
            path.write_bytes(b"example")
        self.sha = hashlib.sha256(b"example").hexdigest()
        self.job = {"id": self.key, "status": "failed",
                    "render_storage": {"scratch_path": str(self.scratch), "delivery_path": str(self.temp),
                                       "staged_inputs": [{"name": self.copy.name, "sha256": self.sha}]},
                    "render_sdk_copy": {"scratch_name": self.sdk.name, "verified_copy": True, "sha256": self.sha},
                    "sdk_video": str(self.master)}
        self.write_job()
        idle = patch.object(gc, "renderer_stopped", return_value=True)
        self.stopped = idle.start()
        self.addCleanup(idle.stop)

    def write_job(self):
        self.receipt.write_text(json.dumps(self.job))

    def run_gc(self, apply=True, **kwargs):
        return gc.recover(*self.paths, apply=apply, **kwargs)

    def test_preview_apply_and_idempotence(self):
        self.assertEqual(self.run_gc(False)["files"], 3)
        self.assertTrue(self.frame.exists())
        result = self.run_gc()
        self.assertEqual((result["files"], result["bytes"]), (3, 21))
        self.assertFalse(self.frame.parent.parent.exists())
        self.assertEqual(self.run_gc()["bytes"], 0)
        for path in (self.master, self.original):
            self.assertEqual(path.read_bytes(), b"example")

    def test_manual_files_links_and_cross_directory_paths_are_safe(self):
        other = self.root / "unrelated.png"
        other.write_bytes(b"outside")
        symlink = self.frame.with_name("0002.png")
        symlink.symlink_to(other)
        hardlink = self.frame.with_name("0003.png")
        os.link(other, hardlink)
        manual = self.frame.with_name("notes.png")
        manual.write_bytes(b"keep")
        ext = self.root / "elsewhere"
        ext.mkdir()
        (ext / "1.avi").write_bytes(b"keep")
        (self.frame.parent.parent / "avi").symlink_to(ext, target_is_directory=True)
        self.job["render_storage"]["staged_inputs"][0]["name"] = self.key + "/../" + self.copy.name
        self.write_job()
        self.run_gc()
        self.assertFalse(self.frame.exists())
        for path in (self.copy, other, symlink, hardlink, manual, ext / "1.avi"):
            self.assertTrue(path.exists(), str(path))

    def test_unknown_busy_review_or_recovery_state_is_never_collected(self):
        self.assertEqual(self.run_gc(exclude={self.key})["bytes"], 0)
        self.stopped.return_value = False
        self.assertTrue(self.run_gc()["deferred"])
        self.stopped.return_value = True
        self.assertTrue(self.run_gc(budget=0)["deferred"])
        shadow = self.recovery / self.receipt.name
        shadow.write_text("{}")
        self.assertEqual(self.run_gc()["bytes"], 0)
        shadow.unlink()
        for status in ("running", "queued", "audio_review_required", "unknown"):
            self.job["status"] = status
            self.write_job()
            self.assertEqual(self.run_gc()["files"], 0)
        self.receipt.write_text("bad")
        self.assertEqual(self.run_gc()["bytes"], 0)
        self.receipt.unlink()
        self.assertEqual(self.run_gc()["bytes"], 0)
        self.assertTrue(self.frame.exists())

    def test_mismatched_or_missing_other_copy_is_retained(self):
        self.original.write_bytes(b"changed")
        self.master.unlink()
        self.assertEqual(self.run_gc()["files"], 1)
        self.assertTrue(self.copy.exists())
        self.assertTrue(self.sdk.exists())

    def test_identity_rechecked_before_unlink(self):
        real = gc.remove_media
        def replace(path, expected):
            path.unlink()
            path.write_bytes(b"replacement")
            real(path, expected)
        with patch.object(gc, "remove_media", side_effect=replace):
            self.assertEqual(self.run_gc()["files"], 0)
        for path in (self.frame, self.copy, self.sdk):
            self.assertEqual(path.read_bytes(), b"replacement")

    def test_normal_completion_and_renderer_shutdown_guard(self):
        item = {"source": self.copy, "canonical": self.original, "sha256": self.sha}
        with patch.object(gc, "locations", return_value=self.paths):
            self.stopped.return_value = False
            self.assertEqual(storage.cleanup_staged([item], self.scratch, self.key)["status"], "deferred")
            self.assertTrue(self.frame.exists())
            self.stopped.return_value = True
            result = storage.cleanup_staged([item], self.scratch, self.key)
            self.assertEqual(result["released_bytes"], 14)
            self.assertTrue(self.original.exists())
            self.assertFalse(self.frame.exists())
            self.assertTrue(self.sdk.exists())

    def test_failed_staging_rolls_back_only_new_files(self):
        audio = self.temp / (self.key + "_renderer_context.wav")
        audio.write_bytes(b"audio")
        self.copy.unlink()
        original_copy = shutil.copyfileobj
        def fault(src, dst, length):
            if dst.name.endswith(".mp4"):
                dst.write(b"partial")
                raise OSError(errno.ENOSPC, "disk full")
            original_copy(src, dst, length)
        with patch.object(shutil, "copyfileobj", side_effect=fault), self.assertRaises(OSError):
            storage.stage_inputs(audio, self.original, self.scratch)
        self.assertFalse((self.scratch / audio.name).exists())
        self.assertFalse(self.copy.exists())
        self.assertTrue(self.sdk.exists())
        self.assertEqual(audio.read_bytes(), b"audio")

    def test_failure_cleanup_only_after_durable_receipt(self):
        import threading
        done = threading.Event()
        real = gc.recover
        def record(*args, **kwargs):
            try:
                self.assertEqual(json.loads(self.receipt.read_text())["status"], "failed")
                self.assertEqual(kwargs["only"], {self.key})
                return real(*args, **kwargs)
            finally:
                done.set()
        self.receipt.unlink()
        with patch.object(gc, "locations", return_value=self.paths), patch.object(gc, "recover", side_effect=record):
            self.assertTrue(job_persistence.save(self.job, self.receipt, self.recovery))
            self.assertTrue(done.wait(4))
            self.assertFalse(self.frame.exists())
        with patch.object(job_persistence, "after_failure", side_effect=OSError("unavailable")):
            self.assertTrue(job_persistence.save(self.job, self.receipt, self.recovery))
        self.assertTrue(self.receipt.exists())

    def test_preflight_never_deletes_current_job(self):
        audio = self.temp / (self.key + "_renderer_context.wav")
        audio.write_bytes(b"fixture")
        meta = '{"streams":[{"codec_type":"video","avg_frame_rate":"30","width":64,"height":64}]}'
        from types import SimpleNamespace
        with patch.object(gc, "locations", return_value=self.paths), \
             patch.object(storage.sf, "info", return_value=SimpleNamespace(frames=16000, samplerate=16000)), \
             patch.object(storage.subprocess, "check_output", return_value=meta):
            result = storage.plan(audio, self.original, self.scratch, self.temp)
        self.assertEqual(result["scratch_recovery"]["files"], 0)
        self.assertTrue(self.frame.exists())

    def test_legacy_migration_preserves_uploads_review_and_ancestors(self):
        items = []
        for i in range(1, 7):
            key = str(i) * 32
            p = self.temp / (key + "_template.mp4")
            p.write_bytes(b"identical")
            items.append(p)
            row = {"id": key, "input_video": str(p), "avatar_id": "c" * 32, "status": "completed"}
            if i == 3:
                row["status"] = "audio_review_required"
                row["source_video_job_id"] = "4" * 32
            elif i == 5:
                row["avatar_id"] = None
            elif i == 6:
                row["avatar_id"] = "d" * 32
            (self.jobs / (key + ".json")).write_text(json.dumps(row))
        args = self.temp, self.jobs, self.recovery
        preview = storage_audit.audit(*args)
        self.assertEqual(preview["eligible_duplicate_bytes"], 9)
        self.assertFalse(items[0].samefile(items[1]))
        with patch.object(gc, "require_offline", side_effect=RuntimeError("busy")), self.assertRaises(RuntimeError):
            storage_audit.audit(*args, apply=True)
        with patch.object(gc, "require_offline"):
            result = storage_audit.audit(*args, apply=True)
            self.assertEqual(result["saved_bytes"], 9)
            self.assertEqual(storage_audit.audit(*args, apply=True)["saved_bytes"], 0)
        self.assertTrue(items[0].samefile(items[1]))
        self.assertTrue(all(x.read_bytes() == b"identical" for x in items))
        self.assertTrue(all(x.stat().st_nlink == 1 for x in items[2:]))

    def test_migration_rejects_external_links_and_preserves_path_on_failed_replace(self):
        outside = self.root / "original.mp4"
        outside.write_bytes(b"example")
        os.link(outside, self.temp / "link.mp4")
        self.assertIsNone(gc.identity(outside))
        with self.assertRaises(ValueError):
            storage_audit._replace_duplicate(self.original, outside, self.sha, gc.identity(outside))
        with patch.object(os, "replace", side_effect=OSError("full")), self.assertRaises(OSError):
            storage_audit._replace_duplicate(self.original, self.copy, self.sha, gc.identity(self.copy))
        self.assertEqual(self.copy.read_bytes(), b"example")
        self.assertFalse(list(self.scratch.glob(".snapshot-*.tmp")))
        self.assertFalse(self.copy.samefile(self.original))


if __name__ == "__main__":
    unittest.main()
