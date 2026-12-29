"""CPU regression coverage for MP4 movie clock quantization."""
import json
import os
from pathlib import Path
from fractions import Fraction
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
import av_sync
from av_sync_media import audio_clock_error_samples


def probe(path):
    return json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(path)
    ], text=True))['streams']


class ClockTests(unittest.TestCase):
    def test_integer_clock_over_decimal_display(self):
        self.assertEqual(audio_clock_error_samples(
            {'duration_ts': 536000, 'time_base': '1/48000', 'duration': '11.166667'},
            48000, 536000), 0)
        self.assertEqual(audio_clock_error_samples(
            {'duration_ts': 535968, 'time_base': '1/48000'}, 48000, 536000), -32)

    def test_frame_remainders_and_negative_and_bypass(self):
        records = []
        with tempfile.TemporaryDirectory(dir=WORK_ROOT) as directory:
            root = Path(directory)
            for source_frames, delay in [(28, 100), (29, 100), (30, 100), (30, -100), (30, 0)]:
                name = f'{source_frames}-{delay}'
                video, audio = root / (name + '.mp4'), root / (name + '.wav')
                subprocess.run([
                    'ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                    'color=c=blue:s=64x64:r=30', '-frames:v', str(source_frames),
                    '-c:v', 'libx264', '-threads', '1', '-pix_fmt', 'yuv420p', str(video)
                ], check=True)
                samples = source_frames * 1600
                source = (np.sin(np.arange(samples) * 2 * np.pi * 237 / 48000) * 6000).astype('int16')
                sf.write(audio, source, 48000, subtype='PCM_16')
                policy = {**av_sync.LEGACY_POLICY, 'audio_delay_ms': delay}
                receipt = av_sync.receipt_for('pipeline', policy['voice_id'], policy['avatar_id'], policy)
                v, a, result = av_sync.finalize(video, audio, root / (name + '-out.mp4'), root / (name + '-out.wav'), receipt)
                if delay == 0:
                    self.assertEqual((v, a), (video, audio))
                    self.assertFalse(result['applied'])
                    continue
                streams = probe(v)
                vs = next(s for s in streams if s['codec_type'] == 'video')
                aus = next(s for s in streams if s['codec_type'] == 'audio')
                target_frames = source_frames + 3
                target_samples = target_frames * 1600
                self.assertEqual(int(vs['nb_frames']), target_frames)
                self.assertEqual(Fraction(aus['start_time']), 0)
                self.assertEqual(Fraction(vs['start_time']), 0)
                self.assertEqual(audio_clock_error_samples(aus, 48000, target_samples), 0)
                y, rate = sf.read(a, dtype='int16')
                lead = 4800 if delay > 0 else 0
                self.assertEqual(rate, 48000)
                self.assertEqual(len(y), target_samples)
                self.assertTrue(np.array_equal(y[lead:lead+samples], source))
                self.assertFalse(np.any(y[:lead]))
                self.assertFalse(np.any(y[lead+samples:]))
                self.assertEqual(result['audio_clock_error_samples'], 0)
                self.assertEqual(result['audio_delay_ms'], delay)
                self.assertTrue(result['applied'])
                self.assertEqual(result['speech_trimmed_samples'], 0)
                records.append({'target_frames': target_frames, 'remainder_mod_3': target_frames % 3, 'delay_ms': delay, 'target_samples': target_samples, 'receipt': result})
            (WORK_ROOT / 'regression-results.json').write_text(json.dumps(records, indent=2))

    def test_clock_error_still_rejected_and_outputs_rolled_back(self):
        # The new timescale must not turn off the original one-sample guard.
        with tempfile.TemporaryDirectory(dir=WORK_ROOT) as directory:
            root = Path(directory)
            video = root / 'in.mp4'
            audio = root / 'in.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                'color=c=blue:s=64x64:r=30', '-frames:v', '28', '-c:v', 'libx264',
                '-threads', '1', '-pix_fmt', 'yuv420p', str(video)], check=True)
            sf.write(audio, np.zeros(44800, dtype='int16'), 48000, subtype='PCM_16')
            receipt = av_sync.receipt_for('pipeline', av_sync.LEGACY_POLICY['voice_id'], av_sync.LEGACY_POLICY['avatar_id'], av_sync.LEGACY_POLICY)
            with patch('av_sync_media.audio_clock_error_samples', return_value=Fraction(-32)):
                with self.assertRaisesRegex(ValueError, 'Output audio clock validation failed'):
                    av_sync.finalize(video, audio, root / 'bad.mp4', root / 'bad.wav', receipt)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ['in.mp4', 'in.wav'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
