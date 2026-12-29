"""Atomic whole-document speech output: exactly one call, no split/concatenation."""
import hashlib
import json
from pathlib import Path
import numpy as np
import soundfile as sf

VERSION = 'whole-text-single-call-v1'
RECIPE_VERSION = 'voxcpm2-whole-text-v3'
MAX_PCM_BYTES = 4 * 1024**3 - 4096


def policy_fingerprint(project, model):
    sources = [Path(project)/'single_tts.py', Path(project)/'tts_worker.py', Path(model)/'config.json']
    values = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None for p in sources}
    values.update(version=VERSION, segmentation='single', generation_calls=1, retry_badcase=False,
                  max_len=4096, automatic_segmentation_fallback=False)
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def render_single(text, output, sample_rate, generate):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix('.partial.wav')
    try:
        waveform = np.asarray(generate(text), dtype=np.float32)
        if waveform.ndim == 2 and waveform.shape[1] == 1: waveform = waveform[:, 0]
        if waveform.ndim != 1 or not waveform.size or not np.isfinite(waveform).all():
            raise ValueError('Invalid whole-document waveform')
        if waveform.size * 2 > MAX_PCM_BYTES: raise ValueError('Complete audio exceeds PCM WAV capacity')
        sf.write(temporary, waveform, sample_rate, subtype='PCM_16')
        result = {'version':VERSION, 'segmentation':'single', 'generation_calls':1, 'concat_performed':False,
                  'samples':len(waveform), 'sample_rate':sample_rate, 'channels':1, 'subtype':'PCM_16',
                  'text_chars':len(text), 'text_sha256':hashlib.sha256(text.encode('utf8')).hexdigest()}
        output.with_suffix('.manifest.json').write_text(json.dumps(result,indent=2),encoding='utf8')
        temporary.replace(output)
        return result
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
