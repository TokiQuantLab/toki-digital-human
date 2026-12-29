import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
WORK_ROOT = Path(os.environ.get('DIGITAL_HUMAN_TEST_DIR', str(Path(tempfile.gettempdir())/'digital-human-tests')))
WORK_ROOT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))
import audio_cleanup as cleanup
from mossformer2_worker import enhance_windows, match_speech_level


class WindowTests(unittest.TestCase):
    def test_fixed_gain_preserves_speech_level(self):
        x = (0.1*np.sin(np.arange(48000)*0.02)).astype('float32')
        y, receipt = match_speech_level(x, x*0.5, 48000)
        self.assertTrue(np.allclose(y, x, atol=1e-7))
        self.assertFalse(receipt['compressor_or_gate'])
        self.assertAlmostEqual(receipt['applied_gain_db'], 6.020599913, places=6)

    def test_silent_input_and_removed_speech(self):
        x = np.zeros(48000, dtype='float32')
        y, receipt = match_speech_level(x, x, 48000)
        self.assertTrue(np.array_equal(y, x))
        self.assertEqual(receipt['applied_gain_db'], 0)
        with self.assertRaises(ValueError):
            match_speech_level(np.ones_like(x)*0.1, x, 48000)

    def test_identity_exact_clock_and_both_edges(self):
        for length in [1, 1000, 48000, 864000, 864001, 1700003]:
            with self.subTest(length=length):
                x = np.random.default_rng(42).normal(0, 0.05, length).astype('float32')
                y, receipt = enhance_windows(x, lambda block: block)
                self.assertEqual(y.shape, x.shape)
                self.assertTrue(np.array_equal(x, y))
                self.assertEqual((y[0], y[-1]), (x[0], x[-1]))
                self.assertGreaterEqual(receipt['windows'], 1)

    def test_bad_model_output_and_late_failure(self):
        x = np.zeros(900000, dtype='float32')
        for decode in [lambda block: block[:-1], lambda block: np.full_like(block, np.nan)]:
            with self.assertRaises(ValueError):
                enhance_windows(x, decode)
        calls = []
        def fail_second(block):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError('model failure')
            return block
        with self.assertRaises(RuntimeError):
            enhance_windows(x, fail_second)


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=WORK_ROOT)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source.wav'
        sf.write(self.source, 0.1*np.sin(np.arange(48000)*0.02), 48000, subtype='PCM_16')
        self.source_hash = cleanup.file_sha256(self.source)
        self.model = self.root / 'model'
        self.model.mkdir()
        (self.model / 'last_best_checkpoint.pt').write_bytes(b'fixture')
        self.env = patch.dict(os.environ, {'DIGITAL_HUMAN_HOME': str(self.root),
            'DIGITAL_HUMAN_MOSSFORMER_PYTHON': sys.executable,
            'DIGITAL_HUMAN_MOSSFORMER_MODEL': str(self.model),
            'DIGITAL_HUMAN_DENOISER': 'mossformer2'})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def fake_worker(self, command, **kwargs):
        out = Path(command[command.index('--output')+1])
        report = Path(command[command.index('--report')+1])
        self.assertEqual(kwargs['env']['CUDA_VISIBLE_DEVICES'], '')
        self.assertEqual(kwargs['env']['HF_HUB_OFFLINE'], '1')
        x, sr = sf.read(self.source)
        sf.write(out, x, sr, subtype='PCM_16')
        data = {'method': 'mossformer2-se-48k-ola-v1', 'device': 'cpu', 'samples': len(x),
                'sample_rate': sr, 'source_sha256': self.source_hash,
                'output_sha256': cleanup.file_sha256(out)}
        report.write_text(json.dumps(data))
        return subprocess.CompletedProcess(command, 0, stdout='worker receipt')

    def test_atomic_success_and_source_retention(self):
        out = self.root / 'output.wav'
        with patch.object(cleanup.subprocess, 'run', side_effect=self.fake_worker):
            result = cleanup.clean_complete_audio(self.source, out)
        self.assertEqual(result['method'], 'mossformer2-se-48k-ola-v1')
        self.assertEqual(cleanup.file_sha256(self.source), self.source_hash)
        self.assertEqual(sf.info(out).frames, 48000)
        self.assertFalse(list(self.root.glob('*.partial.*')))
        with self.assertRaises(ValueError):
            cleanup.clean_complete_audio(self.source, out)

    def test_worker_failure_no_output_or_partial(self):
        def fail(command, **kwargs):
            self.fake_worker(command, **kwargs)
            raise subprocess.CalledProcessError(1, command, output='test failure')
        out = self.root / 'failed.wav'
        with patch.object(cleanup.subprocess, 'run', side_effect=fail):
            with self.assertRaises(RuntimeError):
                cleanup.clean_complete_audio(self.source, out)
        self.assertFalse(out.exists())
        self.assertFalse(list(self.root.glob('*.partial.*')))
        self.assertEqual(cleanup.file_sha256(self.source), self.source_hash)

    def test_invalid_receipt_rejected(self):
        def invalid(command, **kwargs):
            result = self.fake_worker(command, **kwargs)
            report = Path(command[command.index('--report')+1])
            data = json.loads(report.read_text())
            data['source_sha256'] = 'bad'
            report.write_text(json.dumps(data))
            return result
        out = self.root / 'bad.wav'
        with patch.object(cleanup.subprocess, 'run', side_effect=invalid):
            with self.assertRaises(ValueError):
                cleanup.clean_complete_audio(self.source, out)
        self.assertFalse(out.exists())
        self.assertFalse(list(self.root.glob('*.partial.*')))

    def test_explicit_legacy_rollback(self):
        with patch.dict(os.environ, {'DIGITAL_HUMAN_DENOISER': 'afftdn'}):
            record = cleanup.clean_complete_audio(self.source, self.root/'legacy.wav')
        self.assertEqual(record['method'], 'ffmpeg-afftdn-conservative-v1')
        self.assertEqual(record['samples'], 48000)


if __name__ == '__main__':
    unittest.main(verbosity=2)
