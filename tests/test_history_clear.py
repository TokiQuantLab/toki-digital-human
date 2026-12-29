"""Use isolated jobs and media; never clears production history."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
QA = Path(os.environ.get('DIGITAL_HUMAN_TEST_DIR', str(Path(tempfile.gettempdir())/'digital-human-tests')))
QA.mkdir(parents=True, exist_ok=True)
sys.path[:0] = [str(QA), str(ROOT)]
APP_SOURCE = Path(os.environ.get('DIGITAL_HUMAN_TEST_APP', str(ROOT / 'app.py')))


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=QA)
        with patch.dict(os.environ, {'DIGITAL_HUMAN_HOME': self.tmp.name}):
            spec = importlib.util.spec_from_file_location('isolated_history_app', APP_SOURCE)
            self.m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.m)
        self.client = TestClient(self.m.app, base_url='http://127.0.0.1:7860', client=('127.0.0.1', 12345))
        self.media = self.m.TEMP_DIR / 'preserved.wav'
        self.media.write_bytes(b'user-media-fixture')
        self.hash = hashlib.sha256(self.media.read_bytes()).hexdigest()
        for i in range(40):
            job = {'id': f'{i:032x}', 'status': 'completed' if i % 2 else 'failed',
                   'mode': 'tts', 'created_at': i, 'files': {'audio': str(self.media)}}
            self.m.jobs[job['id']] = job
            self.m._persist(job)
        for i, status in [(40, 'running'), (41, 'queued')]:
            job = {'id': f'{i:032x}', 'status': status, 'mode': 'pipeline',
                   'created_at': i, 'files': {}}
            self.m.jobs[job['id']] = job
            self.m._persist(job)
        self.m.active_job = f'{40:032x}'

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def test_clear_all_terminal_persistent_preserves_active_and_downloads(self):
        self.assertEqual(len(self.client.get('/api/jobs').json()), 30)
        response = self.client.post('/api/jobs/history/clear')
        self.assertEqual(response.status_code, 200)
        clear = response.json()
        self.assertEqual(clear['cleared_count'], 40)
        self.assertEqual(set(clear['cleared_ids']), {f'{i:032x}' for i in range(40)})
        self.assertEqual({j['status'] for j in self.client.get('/api/jobs').json()}, {'running', 'queued'})
        self.assertEqual(self.m.active_job, f'{40:032x}')
        self.assertEqual(len(self.m.jobs), 42)
        persisted = json.loads(self.m._job_path(f'{0:032x}').read_text())
        self.assertEqual(persisted['history_clear_id'], clear['clear_id'])
        self.assertEqual(self.client.get('/api/jobs/' + f'{0:032x}').status_code, 200)
        download = self.client.get('/api/jobs/' + f'{0:032x}' + '/files/audio?download=true')
        self.assertEqual(download.content, self.media.read_bytes())
        self.assertEqual(hashlib.sha256(self.media.read_bytes()).hexdigest(), self.hash)
        # Route must beat /api/{collection}/{profile_id}/restore.
        restored = self.client.post('/api/jobs/history/restore', json={'clear_id': clear['clear_id']})
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.json()['restored_count'], 40)
        self.assertEqual(len(self.client.get('/api/jobs').json()), 30)

    def test_empty_repeat_and_old_undo_cannot_undo_new_clear(self):
        first = self.client.post('/api/jobs/history/clear').json()
        self.assertEqual(self.client.post('/api/jobs/history/clear').json()['cleared_count'], 0)
        self.client.post('/api/jobs/history/restore', json={'clear_id': first['clear_id']})
        second = self.client.post('/api/jobs/history/clear').json()
        old_undo = self.client.post('/api/jobs/history/restore', json={'clear_id': first['clear_id']})
        self.assertEqual(old_undo.json()['restored_count'], 0)
        self.assertEqual(len(self.client.get('/api/jobs').json()), 2)
        self.assertNotEqual(first['clear_id'], second['clear_id'])
        self.assertEqual(self.client.post('/api/jobs/history/restore', json={'clear_id': '../bad'}).status_code, 400)

    def test_pending_review_can_be_hidden_and_restored_without_deciding_or_deleting(self):
        pending={'id':'f'*32,'status':'audio_review_required','mode':'tts','created_at':100,
                 'files':{'audio':str(self.media)},'audio_gate':{'status':'review_required','review':None}}
        self.m.jobs[pending['id']]=pending;self.m._persist(pending)
        clear=self.client.post('/api/jobs/history/clear').json()
        self.assertEqual(clear['cleared_count'],41);self.assertIn(pending['id'],clear['cleared_ids'])
        self.assertEqual({j['status'] for j in self.client.get('/api/jobs').json()},{'running','queued'})
        restored=self.client.get('/api/jobs/'+pending['id']).json()
        self.assertEqual(restored['status'],'audio_review_required')
        self.assertIsNone(restored['audio_gate']['review'])
        self.assertEqual(self.client.get('/api/jobs/'+pending['id']+'/files/audio').content,self.media.read_bytes())
        self.m.jobs.clear();self.m._restore_jobs()
        self.assertEqual(self.m.jobs[pending['id']]['history_clear_id'],clear['clear_id'])
        self.assertEqual(self.m.jobs[pending['id']]['status'],'audio_review_required')
        self.assertEqual(self.client.post('/api/jobs/history/restore',json={'clear_id':clear['clear_id']}).json()['restored_count'],41)

    def test_media_clear_releases_fixture_files_and_preserves_dependencies(self):
        root = self.m.TEMP_DIR
        self.m.RENDER_TEMP_DIR = root / 'scratch'
        self.m.RENDER_TEMP_DIR.mkdir()
        hidden, visible, ancestor, active, queued, pending = [f'{i:032x}' for i in (0, 1, 2, 40, 41, 42)]

        def media(directory, name, content=b'fixture'):
            path = directory / name
            path.write_bytes(content)
            return path

        original = media(root, f'{hidden}_input.wav')
        script = media(root, f'{hidden}_text.txt')
        voice = media(root, f'{hidden}_reference.wav')
        waveform = media(root, f'{hidden}_speech.wav', b'x' * (2 * 1024**2))
        video = media(root, f'{visible}_calibrated.mp4')
        cache = self.m.RENDER_TEMP_DIR / hidden / 'png'
        cache.mkdir(parents=True)
        frame = media(cache, '000001.png')
        inherited = media(root, f'{ancestor}_final.wav')
        shared = media(root, f'{visible}_speech_clean.wav')
        held = [media(root, f'{key}_final.wav') for key in (active, queued, pending)]
        outside = media(Path(self.tmp.name), f'{visible}_speech.wav')
        (root / outside.name).symlink_to(outside)
        external_frame = media(Path(self.tmp.name), '000002.png')
        (cache / external_frame.name).symlink_to(external_frame)
        self.m.jobs[hidden].update(history_clear_id='c' * 32, input_audio=str(original), reference_audio=str(voice),
                                   files={'audio': str(waveform)})
        self.m.jobs[visible]['files'] = {'video': str(video), 'audio': str(shared), 'other': str(outside)}
        self.m.jobs[active]['source_audio_job_id'] = ancestor
        self.m.jobs[pending] = {'id': pending, 'status': 'audio_review_required', 'created_at': 42,
                                'mode': 'tts', 'files': {'audio': str(held[-1])},
                                'reuse_tts': {'cleaned': str(shared)}}
        before = [waveform, video, frame]
        expected_bytes = sum(p.stat().st_size for p in before)
        preview = self.client.post('/api/jobs/history/media-preview').json()
        self.assertEqual((preview['file_count'], preview['estimated_bytes']), (3, expected_bytes))
        self.assertEqual(self.client.post('/api/jobs/history/media-clear', json={'snapshot': preview['snapshot']}).status_code, 400)
        changes = {'confirm': 'permanently-delete-media', 'snapshot': preview['snapshot']}
        result = self.client.post('/api/jobs/history/media-clear', json=changes).json()
        self.assertEqual((result['deleted_count'], result['deleted_bytes'], result['failed_count']), (3, expected_bytes, 0))
        self.assertTrue(all(not p.exists() for p in before))
        self.assertTrue(all(p.is_file() for p in [original, script, voice, inherited, shared, outside, external_frame, *held]))
        self.assertTrue(self.m._job_path(hidden).is_file())
        self.assertEqual(self.client.get(f'/api/jobs/{hidden}/files/audio').status_code, 404)
        self.assertEqual(self.m.jobs[pending]['status'], 'audio_review_required')
        self.assertEqual(self.client.post('/api/jobs/history/media-clear', json=changes).status_code, 409)
        repeat = self.client.post('/api/jobs/history/media-preview').json()
        self.assertEqual(repeat['file_count'], 0)

    def test_media_clear_rechecks_snapshot_and_keeps_failed_deletions(self):
        self.m.RENDER_TEMP_DIR = self.m.TEMP_DIR / 'scratch'
        job_id = f'{1:032x}'
        path = self.m.TEMP_DIR / f'{job_id}_speech.wav'
        path.write_bytes(b'original fixture')
        self.m.jobs[job_id]['files'] = {'audio': str(path)}
        preview = self.client.post('/api/jobs/history/media-preview').json()
        with patch.dict(self.m.media_downloads, {path: 1}):
            self.assertEqual(self.client.post('/api/jobs/history/media-preview').json()['file_count'], 0)
            request = {'confirm': 'permanently-delete-media', 'snapshot': preview['snapshot']}
            self.assertEqual(self.client.post('/api/jobs/history/media-clear', json=request).status_code, 409)
        path.write_bytes(b'changed fixture')
        changes = {'confirm': 'permanently-delete-media', 'snapshot': preview['snapshot']}
        self.assertEqual(self.client.post('/api/jobs/history/media-clear', json=changes).status_code, 409)
        changes['snapshot'] = self.client.post('/api/jobs/history/media-preview').json()['snapshot']
        with patch.object(self.m, 'remove_media', side_effect=PermissionError('fixture denied')):
            response = self.client.post('/api/jobs/history/media-clear', json=changes)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['failed_count'], 1)
        self.assertEqual(response.json()['deleted_count'], 0)
        self.assertNotIn('history_clear_id', self.m.jobs[job_id])
        self.assertEqual(path.read_bytes(), b'changed fixture')


if __name__ == '__main__':
    unittest.main(verbosity=2)
