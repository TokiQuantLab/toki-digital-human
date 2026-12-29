"""CPU-only MossFormer2 enhancement, bounded context and exact output clock."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import time

import numpy as np
import soundfile as sf

MODEL_SHA256 = '03692b9f773bbd6bb43b9c5a41f96b1e28affd66e13796b7bec66ad3d8b227c6'
METHOD = 'mossformer2-se-48k-ola-v1'


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def enhance_windows(source, decode, sr=48000):
    """18s windows, 12s stride, complementary 6s ramps; no clock changes."""
    if source.ndim != 1 or not len(source) or not np.isfinite(source).all():
        raise ValueError('Invalid enhancement input')
    window, stride, margin, hop = 18*sr, 12*sr, 3*sr, 384

    def checked(block):
        result = np.asarray(decode(block), dtype=np.float32).reshape(-1)
        if len(result) != len(block) or not np.isfinite(result).all():
            raise ValueError('Enhancer returned an invalid sample clock or waveform')
        return result

    if len(source) <= window:
        # Hamming STFT has a finite window. Supply guard samples at both ends,
        # aligned to its hop; remove only this artificial context afterward.
        guard = 1920
        count = math.ceil((len(source)+2*guard)/hop)*hop
        block = np.pad(source, (guard, count-len(source)-guard))
        result = checked(block)[guard:guard+len(source)]
        return result, {'windows': 1, 'window_seconds': 18, 'stride_seconds': 12,
                        'edge_guard_samples': guard, 'overlap_seconds': 6}

    ramp = np.linspace(0, 1, window-stride, endpoint=False)
    weights = np.ones(window, dtype=np.float64)
    weights[:len(ramp)], weights[-len(ramp):] = ramp, 1-ramp
    accumulated = np.zeros(len(source), dtype=np.float64)
    coverage = np.zeros(len(source), dtype=np.float64)
    count = 0
    for core in range(0, len(source), stride):
        start = core-margin
        left, right = max(0, start), min(len(source), start+window)
        offset = left-start
        block = np.zeros(window, dtype=np.float32)
        block[offset:offset+right-left] = source[left:right]
        result = checked(block)
        w = weights[offset:offset+right-left]
        accumulated[left:right] += result[offset:offset+right-left]*w
        coverage[left:right] += w
        count += 1
    if not np.all(coverage > 0):
        raise ValueError('Uncovered enhancement samples')
    return (accumulated/coverage).astype(np.float32), {
        'windows': count, 'window_seconds': 18, 'stride_seconds': 12,
        'overlap_seconds': 6, 'edge_guard_samples': margin}


def match_speech_level(source, enhanced, sr):
    """One constant gain on common energetic windows, no compressor or gate."""
    import pyloudnorm as pyln
    meter = pyln.Meter(sr)

    def weighted(x):
        y = x.astype(np.float64)
        for filt in meter._filters.values():
            y = filt.apply_filter(y)
        return y

    block = 1920
    energies = np.mean(np.pad(source, (0, (-len(source)) % block)).reshape(-1, block)**2, axis=1)
    frames = energies >= max(float(np.percentile(energies, 50)), 1e-12)
    mask = np.repeat(frames, block)[:len(source)]
    gain = 1.0
    if np.any(mask):
        before = float(np.mean(weighted(source)[mask]**2))
        after = float(np.mean(weighted(enhanced)[mask]**2))
        if before > 1e-20:
            if after <= 1e-20:
                raise ValueError('Enhancer removed all active speech energy')
            gain = math.sqrt(before/after)
    desired = gain
    peak = float(np.max(np.abs(enhanced)))
    if peak:
        gain = min(gain, 0.98/peak)
    return enhanced*gain, {
        'method': 'constant_gain_common_speech_windows_kweighted',
        'desired_gain_db': 20*math.log10(desired),
        'applied_gain_db': 20*math.log10(gain),
        'peak_headroom_limited': gain < desired, 'compressor_or_gate': False}


def load_decoder(model_dir, threads):
    import torch
    from clearvoice.network_wrapper import network_wrapper
    from clearvoice.models.mossformer2_se.mossformer2_se_wrapper import MossFormer2_SE_48K
    from clearvoice.utils.decode import decode_one_audio_mossformer2_se_48k

    if torch.version.cuda is not None:
        raise RuntimeError('Enhancer requires the isolated CPU-only runtime')
    torch.set_num_threads(threads)
    torch.set_num_interop_threads(1)
    checkpoint = model_dir / 'last_best_checkpoint.pt'
    if sha256(checkpoint) != MODEL_SHA256:
        raise ValueError('Enhancer model checksum mismatch')
    wrapper = network_wrapper()
    wrapper.model_name = 'MossFormer2_SE_48K'
    wrapper.load_args_se()
    args = wrapper.args
    args.use_cuda, args.task, args.network = 0, 'speech_enhancement', 'MossFormer2_SE_48K'
    args.one_time_decode_length = 20
    if args.sampling_rate != 48000:
        raise ValueError('Unexpected enhancer sample rate')
    model = MossFormer2_SE_48K(args).model
    loaded = torch.load(checkpoint, map_location='cpu', weights_only=True)
    pretrained = loaded.get('model', loaded)
    normalized = {}
    for key, tensor in model.state_dict().items():
        candidate = next((pretrained[name] for name in (key, key.replace('module.', ''), 'module.'+key)
                          if name in pretrained and pretrained[name].shape == tensor.shape), None)
        if candidate is None:
            raise ValueError('Enhancer checkpoint is incomplete: '+key)
        normalized[key] = candidate
    model.load_state_dict(normalized, strict=True)
    model.eval()

    @torch.inference_mode()
    def decode(block):
        return decode_one_audio_mossformer2_se_48k(model, torch.device('cpu'), block[None], args)

    return decode, {'device': 'cpu', 'torch': torch.__version__, 'state_tensors': len(normalized),
                    'model': 'MossFormer2_SE_48K', 'model_sha256': MODEL_SHA256}


def run(source, output, report, model_dir, threads=4):
    start = time.perf_counter()
    if output.exists() or report.exists() or source.resolve() == output.resolve():
        raise ValueError('Require new enhancement output paths')
    info = sf.info(source)
    if info.samplerate != 48000 or info.channels != 1 or info.subtype != 'PCM_16' or info.frames <= 0:
        raise ValueError('Enhancement requires nonempty 48kHz mono PCM_16 WAV')
    source_hash = sha256(source)
    samples, sr = sf.read(source, dtype='float32')
    decode, model = load_decoder(model_dir, threads)
    enhanced, windows = enhance_windows(samples, decode, sr)
    enhanced, level = match_speech_level(samples, enhanced, sr)
    if len(enhanced) != len(samples) or not np.isfinite(enhanced).all():
        raise ValueError('Invalid completed enhancement')
    sf.write(output, enhanced, sr, subtype='PCM_16')
    if sf.info(output).frames != info.frames or sha256(source) != source_hash:
        raise ValueError('Enhancement changed source or sample count')
    record = {'method': METHOD, **model, **windows, 'source': str(source),
              'source_sha256': source_hash, 'samples': info.frames, 'sample_rate': sr,
              'channels': 1, 'duration': info.frames/sr, 'compensated_latency_samples': 0,
              'speech_trimmed_samples': 0, 'volume_match': level,
              'output_peak': float(np.max(np.abs(enhanced))), 'output_sha256': sha256(output),
              'elapsed_seconds': time.perf_counter()-start}
    report.write_text(json.dumps(record, indent=2), encoding='utf8')
    print(json.dumps(record), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--report', required=True, type=Path)
    parser.add_argument('--model-dir', required=True, type=Path)
    parser.add_argument('--threads', type=int, default=4, choices=range(1, 9))
    cli = parser.parse_args()
    os.environ['CUDA_VISIBLE_DEVICES'] = ''
    run(cli.input, cli.output, cli.report, cli.model_dir, cli.threads)
