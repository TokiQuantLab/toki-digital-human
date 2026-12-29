"""All destructive tests use temporary fixture profiles, never production data."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from profile_store import ProfileStore


def fixture(store, kind, deleted=False):
    identity, stage = store.stage(kind, '临时测试档案', '')
    (stage / ('audio.wav' if kind == 'voices' else 'template.mp4')).write_bytes(b'fixture-media')
    store.publish(kind, identity, stage, '临时测试档案', '', {})
    if deleted:
        store.delete(kind, identity)
    return identity


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'profiles'
        self.store = ProfileStore(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_only_requested_trash_is_removed_and_repeated_clear_is_empty(self):
        for kind, other in [('voices', 'avatars'), ('avatars', 'voices')]:
            with self.subTest(kind=kind):
                ready = fixture(self.store, kind)
                deleted = fixture(self.store, kind, True)
                preserved = fixture(self.store, other, True)
                before = (self.root / kind / ready / 'metadata.json').read_bytes()
                self.assertEqual(self.store.clear_trash(kind), 1)
                self.assertEqual(self.store.clear_trash(kind), 0)
                self.assertFalse((self.root / 'trash' / kind / deleted).exists())
                self.assertTrue((self.root / 'trash' / other / preserved).exists())
                self.assertEqual((self.root / kind / ready / 'metadata.json').read_bytes(), before)
                self.store.restore(other, preserved)

    def test_linked_parents_and_linked_profile_or_metadata_or_media_are_rejected(self):
        for target in ('trash', '.staging', 'trash/voices', 'profile', 'metadata', 'media'):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / 'profiles'
                store = ProfileStore(root)
                ready = fixture(store, 'voices')
                deleted = fixture(store, 'voices', True)
                live = root / 'voices' / ready
                victim = root / 'trash/voices' / deleted
                if target in ('trash', '.staging', 'trash/voices'):
                    path = root / target
                    parked = path.with_name(path.name + '-parked')
                    path.rename(parked)
                    path.symlink_to(live, target_is_directory=True)
                elif target == 'profile':
                    victim.rename(victim.with_name('parked'))
                    victim.symlink_to(live, target_is_directory=True)
                else:
                    name = 'metadata.json' if target == 'metadata' else 'audio.wav'
                    (victim / name).unlink()
                    (victim / name).symlink_to(live / name)
                with self.assertRaises(HTTPException) as error:
                    store.clear_trash('voices')
                self.assertEqual(error.exception.status_code, 409)
                self.assertEqual((live / 'audio.wav').read_bytes(), b'fixture-media')

    def test_malformed_metadata_and_ready_record_in_trash_block_whole_clear(self):
        first = fixture(self.store, 'voices', True)
        second = fixture(self.store, 'voices', True)
        file = self.root / 'trash/voices' / second / 'metadata.json'
        original = file.read_text()
        for value in ('{broken', json.dumps({**json.loads(original), 'status': 'ready'}),
                      json.dumps({**json.loads(original), 'id': first})):
            file.write_text(value)
            with self.assertRaises(HTTPException):
                self.store.clear_trash('voices')
            self.assertTrue((self.root / 'trash/voices' / first / 'audio.wav').exists())
        file.write_text(original)

    def test_deletion_failure_returns_error_and_restores_remaining_trash(self):
        deleted = fixture(self.store, 'voices', True)
        with patch('profile_store.shutil.rmtree', side_effect=OSError('fixture failure')):
            with self.assertRaises(HTTPException) as error:
                self.store.clear_trash('voices')
        self.assertEqual(error.exception.status_code, 500)
        self.assertTrue((self.root / 'trash/voices' / deleted / 'audio.wav').exists())
        self.assertEqual(self.store.clear_trash('voices'), 1)

    def test_interrupted_clear_is_not_misreported_as_empty_success(self):
        identity = fixture(self.store, 'voices', True)
        pending = self.root / '.staging' / ('trash-clear-voices-' + 'a' * 32)
        pending.mkdir()
        with self.assertRaises(HTTPException) as error:
            self.store.clear_trash('voices')
        self.assertEqual(error.exception.status_code, 409)
        self.assertTrue(pending.is_dir())
        self.assertTrue((self.root / 'trash/voices' / identity / 'metadata.json').is_file())
        self.assertEqual(self.store.clear_trash('avatars'), 0)

    def test_rename_or_replacement_creation_failure_does_not_lose_trash(self):
        deleted = fixture(self.store, 'voices', True)
        with patch('profile_store.os.mkdir', side_effect=OSError('fixture failure')):
            with self.assertRaises(HTTPException) as error:
                self.store.clear_trash('voices')
        self.assertEqual(error.exception.status_code, 500)
        self.assertTrue((self.root / 'trash/voices' / deleted / 'metadata.json').exists())
        with patch('profile_store.os.rename', side_effect=OSError('fixture failure')):
            with self.assertRaises(HTTPException) as error:
                self.store.clear_trash('voices')
        self.assertEqual(error.exception.status_code, 409)
        self.assertTrue((self.root / 'trash/voices' / deleted / 'metadata.json').exists())

    def test_clear_and_restore_are_serialized(self):
        identity = fixture(self.store, 'voices', True)
        entered, release, restored = threading.Event(), threading.Event(), threading.Event()
        import shutil
        real_delete = shutil.rmtree
        outcomes = {}
        def slow_delete(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('fixture timeout')
            return real_delete(*args, **kwargs)
        slow_delete.avoids_symlink_attacks = True
        def restore():
            try:
                self.store.restore('voices', identity)
                outcomes['restore'] = 200
            except HTTPException as error:
                outcomes['restore'] = error.status_code
            finally:
                restored.set()
        with patch('profile_store.shutil.rmtree', slow_delete):
            worker = threading.Thread(target=lambda: outcomes.update(clear=self.store.clear_trash('voices')))
            worker.start()
            self.assertTrue(entered.wait(2))
            other = threading.Thread(target=restore)
            other.start()
            self.assertFalse(restored.wait(.1))
            release.set(); worker.join(3); other.join(3)
            self.assertFalse(worker.is_alive()); self.assertFalse(other.is_alive())
            self.assertEqual(outcomes, {'clear': 1, 'restore': 404})


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, {'DIGITAL_HUMAN_HOME': self.temp.name,
                        'DIGITAL_HUMAN_REMOTE_AUTH': str(Path(self.temp.name) / 'absent-auth.json')}):
            spec = importlib.util.spec_from_file_location('isolated_trash_app', ROOT / 'app.py')
            self.app = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.app)
        self.client = TestClient(self.app.app, base_url='http://127.0.0.1:7860', client=('127.0.0.1', 1234))

    def tearDown(self):
        self.client.close(); self.temp.cleanup()

    def test_routes_confirmation_and_active_job_guard_preserve_outputs_and_ready_profiles(self):
        media = self.app.TEMP_DIR / 'preserved.wav'; media.write_bytes(b'generated-fixture')
        for kind in ('voices', 'avatars'):
            identity = fixture(self.app.profiles, kind, True)
            ready = fixture(self.app.profiles, kind)
            url = '/api/' + kind + '/trash/clear'
            for body in ({}, {'confirm': 'wrong'}, {'confirm': 'clear-deleted', 'other': True}):
                self.assertEqual(self.client.post(url, json=body).status_code, 400)
            self.app.active_job = 'a' * 32
            self.assertEqual(self.client.post(url, json={'confirm': 'clear-deleted'}).status_code, 409)
            self.assertEqual(self.app.profiles.get(kind, identity, True)[0]['status'], 'deleted')
            self.app.active_job = None
            response = self.client.post(url, json={'confirm': 'clear-deleted'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'cleared_count': 1})
            self.assertEqual(self.app.profiles.get(kind, ready)[0]['status'], 'ready')
            self.assertEqual(media.read_bytes(), b'generated-fixture')
        self.assertEqual(self.client.post('/api/jobs/trash/clear', json={'confirm': 'clear-deleted'}).status_code, 404)


if __name__ == '__main__':
    unittest.main(verbosity=2)
