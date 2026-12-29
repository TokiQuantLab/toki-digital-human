"""Offline third transcription for narrowly scoped ASR disagreements."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

RECOGNIZER = 'whisper-large-v3-turbo'
MODEL_FILES = {
    'model.bin': 'e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da',
    'config.json': 'b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e',
    'preprocessor_config.json': '7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711',
    'tokenizer.json': '297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd',
    'vocabulary.json': 'c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1',
}
RUNTIME_VERSIONS = {'faster_whisper': '1.2.1', 'ctranslate2': '4.6.3', 'av': '18.1.1'}
OPTIONS = {'language': None, 'initial_prompt': None, 'hotwords': None, 'prefix': None,
           'task': 'transcribe', 'beam_size': 5, 'temperature': 0.0,
           'condition_on_previous_text': False, 'vad_filter': False}


def resources(home):
    home = Path(home)
    return (home / 'models' / 'speech-analysis' / RECOGNIZER, Path(os.environ.get('DIGITAL_HUMAN_WHISPER_RUNTIME', home / 'envs' / 'whisper-review-python')))


def transcribe(source, output, python, home):
    command = [python, '-I', '-S', str(Path(__file__).resolve()), '--input', str(source),
               '--output', str(output), '--home', str(home)]
    with output.with_suffix('.log').open('w', encoding='utf8') as log:
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                       check=True, timeout=180)
    evidence = json.loads(output.read_text(encoding='utf8'))
    if not isinstance(evidence, dict):
        raise ValueError('Invalid Whisper evidence')
    return evidence


def _sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--home', type=Path, required=True)
    args = parser.parse_args()
    started = time.monotonic()
    model_path, runtime_path = resources(args.home)
    for filename, expected in MODEL_FILES.items():
        if _sha(model_path / filename) != expected:
            raise ValueError('Whisper model file integrity mismatch: ' + filename)

    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', CUDA_VISIBLE_DEVICES='',
                      OMP_NUM_THREADS='8', MKL_NUM_THREADS='8')
    sys.path.insert(0, str(runtime_path))
    import av
    import ctranslate2
    import faster_whisper

    versions = {module.__name__: module.__version__ for module in (av, ctranslate2, faster_whisper)}
    if versions != RUNTIME_VERSIONS:
        raise ValueError('Unexpected Whisper runtime version')
    source_sha = _sha(args.input)
    model = faster_whisper.WhisperModel(str(model_path), device='cpu', compute_type='int8', cpu_threads=8,
                                         local_files_only=True)
    segments, info = model.transcribe(str(args.input), **OPTIONS)
    transcript = ''.join(segment.text for segment in segments).strip()
    if source_sha != _sha(args.input):
        raise ValueError('Whisper input changed during transcription')
    result = {'source_sha256': source_sha, 'recognizer': RECOGNIZER, 'text': transcript,
              'language': info.language, 'model_sha256': MODEL_FILES['model.bin'], 'options': OPTIONS,
              'runtime_versions': RUNTIME_VERSIONS, 'device': 'cpu', 'compute_type': 'int8',
              'elapsed_seconds': round(time.monotonic() - started, 3)}
    temporary = args.output.with_suffix('.partial.json')
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
    temporary.replace(args.output)


if __name__ == '__main__':
    main()
