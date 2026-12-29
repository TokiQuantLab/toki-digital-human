"""Atomic complete-TTS enhancement; CPU MossFormer2 with explicit legacy rollback."""
import hashlib
import json
import os
import uuid
import subprocess
from pathlib import Path
import numpy as np
import soundfile as sf

FILTER = 'afftdn=nr=6:nf=-45:tn=0:gs=8'
DEFAULT_DENOISER = 'mossformer2'

def file_sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1048576), b''):
            h.update(block)
    return h.hexdigest()


def clean_complete_audio(source, output):
    backend = os.environ.get('DIGITAL_HUMAN_DENOISER', DEFAULT_DENOISER)
    if backend == 'afftdn':
        return _clean_afftdn(source, output)
    if backend != 'mossformer2':
        raise ValueError('Unknown audio enhancement backend')
    source, output = Path(source), Path(output)
    if source.resolve() == output.resolve() or output.exists():
        raise ValueError('Cleanup requires a new output path')
    before = sf.info(source)
    home = Path(os.environ.get('DIGITAL_HUMAN_HOME', str(Path.home()/"DigitalHumanData")))
    python = Path(os.environ.get('DIGITAL_HUMAN_MOSSFORMER_PYTHON',
                                str(home / 'envs/mossformer2-cpu/bin/python')))
    model = Path(os.environ.get('DIGITAL_HUMAN_MOSSFORMER_MODEL',
                               str(home / 'models/audio-denoise/MossFormer2_SE_48K')))
    if not python.is_file() or not (model / 'last_best_checkpoint.pt').is_file():
        raise RuntimeError('声音优化环境尚未准备好，请检查服务配置。')
    temporary = output.with_name(output.stem+'.'+uuid.uuid4().hex+'.partial.wav')
    report = temporary.with_suffix('.json')
    log = output.with_suffix('.denoise.log')
    env = os.environ.copy()
    cache = home / 'cache/mossformer2'
    for key, directory in {'HF_HOME': cache/'huggingface', 'TORCH_HOME': cache/'torch',
                           'NUMBA_CACHE_DIR': cache/'numba', 'XDG_CACHE_HOME': cache/'xdg',
                           'TMPDIR': cache/'tmp'}.items():
        directory.mkdir(parents=True, exist_ok=True)
        env[key] = str(directory)
    env.update(CUDA_VISIBLE_DEVICES='', HF_HUB_OFFLINE='1', OMP_NUM_THREADS='4', MKL_NUM_THREADS='4')
    command = [str(python), str(Path(__file__).with_name('mossformer2_worker.py')),
               '--input', str(source), '--output', str(temporary), '--report', str(report),
               '--model-dir', str(model)]
    try:
        try:
            result = subprocess.run(command, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, check=True,
                                    timeout=24*3600)
            log.write_text(result.stdout or '', encoding='utf8')
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            message = exc.stdout or str(exc)
            if isinstance(message, bytes):
                message = message.decode('utf8', errors='replace')
            log.write_text(message, encoding='utf8')
            raise RuntimeError('声音优化失败，请查看任务日志。') from exc
        record = json.loads(report.read_text(encoding='utf8'))
        after = sf.info(temporary)
        if ((before.frames, before.samplerate, before.channels) !=
                (after.frames, after.samplerate, after.channels) or after.subtype != 'PCM_16'):
            raise ValueError('Cleanup changed the audio clock')
        if (record['method'] != 'mossformer2-se-48k-ola-v1' or record['device'] != 'cpu'
                or record['samples'] != before.frames or record['sample_rate'] != before.samplerate
                or record['source_sha256'] != file_sha256(source)
                or record['output_sha256'] != file_sha256(temporary)):
            raise ValueError('Enhancement receipt validation failed')
        with sf.SoundFile(temporary) as audio:
            for block in audio.blocks(blocksize=65536, dtype='float32'):
                if not np.isfinite(block).all() or np.max(np.abs(block)) >= 1:
                    raise ValueError('Cleanup produced invalid or clipped audio')
        if output.exists():
            raise ValueError('Cleanup output already exists')
        temporary.replace(output)
        return record
    finally:
        temporary.unlink(missing_ok=True)
        report.unlink(missing_ok=True)

def _clean_afftdn(source, output):
    source, output = Path(source), Path(output)
    if source.resolve() == output.resolve() or output.exists():
        raise ValueError('Cleanup requires a new output path')
    before = sf.info(source)
    temporary = output.with_suffix('.partial.wav')
    try:
        impulse = np.zeros(before.samplerate, dtype=np.float32)
        impulse[before.samplerate // 2] = 0.5
        calibration = subprocess.run(
            ['ffmpeg', '-v', 'error', '-f', 'f32le', '-ar', str(before.samplerate),
             '-ac', '1', '-i', 'pipe:0', '-af', FILTER, '-f', 'f32le', 'pipe:1'],
            input=impulse.tobytes(), capture_output=True, check=True, timeout=30)
        response = np.frombuffer(calibration.stdout, dtype=np.float32)
        delay = int(np.argmax(np.abs(response))) - before.samplerate // 2
        if not 0 <= delay <= before.samplerate // 10:
            raise ValueError('Unexpected cleanup filter latency')
        # Flush the filter tail and remove only measured processing latency;
        # all original samples keep their original positions and pauses.
        filters = (f'apad=pad_len={delay},' + FILTER +
                   f',atrim=start_sample={delay}:end_sample={before.frames + delay},asetpts=PTS-STARTPTS')
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
                        '-i', str(source), '-map', '0:a:0', '-af', filters,
                        '-ar', str(before.samplerate), '-ac', str(before.channels),
                        '-c:a', 'pcm_s16le', '-y', str(temporary)],
                       check=True, timeout=24 * 3600)
        after = sf.info(temporary)
        if (before.frames, before.samplerate, before.channels) != (after.frames, after.samplerate, after.channels):
            raise ValueError('Cleanup changed the audio clock')
        peak = 0.0
        with sf.SoundFile(temporary) as audio:
            for block in audio.blocks(blocksize=65536, dtype='float32'):
                if not np.isfinite(block).all():
                    raise ValueError('Cleanup produced invalid audio')
                peak = max(peak, float(np.max(np.abs(block))))
        if peak >= 1:
            raise ValueError('Cleanup produced clipping')
        record = {'method': 'ffmpeg-afftdn-conservative-v1', 'filter': FILTER,
                  'source': str(source), 'source_sha256': file_sha256(source),
                  'samples': after.frames, 'sample_rate': after.samplerate,
                  'compensated_latency_samples': delay,
                  'channels': after.channels, 'duration': after.duration,
                  'output_peak': peak, 'output_sha256': file_sha256(temporary)}
        temporary.replace(output)
        return record
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
