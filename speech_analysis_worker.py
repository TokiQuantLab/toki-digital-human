"""Offline automatic language/content evidence and Chinese CPU word timings.

Language detection uses the isolated Qwen process; no audio leaves the computer.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1048576), b''):
            digest.update(block)
    return digest.hexdigest()


def analyze(source, model_root, language_evidence_path=None):
    import soundfile as sf
    from funasr import AutoModel
    started = time.monotonic()
    info = sf.info(source)
    language_result=language_evidence_path or source.parent/(source.stem+'_language_analysis.json')
    language_log=language_result.with_suffix('.log')
    env=os.environ.copy();env['CUDA_VISIBLE_DEVICES']='0'
    with language_log.open('w',encoding='utf8') as log:
        subprocess.run([sys.executable,str(Path(__file__).with_name('multilingual_asr_worker.py')),
                        '--input',str(source),'--output',str(language_result),'--home',str(model_root.parent.parent)],
                       env=env,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=7200)
    detected=json.loads(language_result.read_text(encoding='utf8'))
    if detected['source_sha256']!=sha(source):raise ValueError('Automatic language evidence source mismatch')
    if detected['language']!='Chinese':
        return {'schema':1,'source_sha256':sha(source),'sample_rate':info.samplerate,'samples':info.frames,
                'device':detected['device'],'recognizer':detected['recognizer'],'language':detected['language'],
                'language_detection':detected,'models':[{'repo':'Qwen/Qwen3-ASR-0.6B','file':'model.safetensors','sha256':detected['model_sha256']}],
                'word_timing_supported':False,'vad_ms':[],'asr':{'text':detected['text'],'timestamp':[]},
                'asr_alignment_segments':None,'alignment_capture':{'status':'content_only_no_word_timestamps'},
                'elapsed_seconds':round(time.monotonic()-started,3)}
    provenance = json.loads((model_root / 'provenance.json').read_text(encoding='utf8'))
    weights = []
    for name in ('paraformer-zh', 'fsmn-vad'):
        record = next(row for row in provenance if row['repo'] == 'funasr/' + name and row['file'] == 'model.pt')
        if sha(model_root / name / 'model.pt') != record['sha256']:
            raise ValueError('Speech analysis checkpoint integrity mismatch')
        weights.append(record)
    model = AutoModel(model=str(model_root / 'paraformer-zh'),
                      vad_model=str(model_root / 'fsmn-vad'), device='cpu', ncpu=4,
                      disable_update=True, disable_pbar=True,
                      vad_kwargs={'max_end_silence_time': 100}, log_level='ERROR')
    from speech_timing import capture
    result,regions,capture_record = capture(model, source, batch_size_s=30,
                            merge_vad=False, output_timestamp=True, disable_pbar=True)
    vad = ([r['source_ms'] for r in regions] if regions else
           model.inference(str(source), model=model.vad_model,kwargs=model.vad_kwargs,disable_pbar=True)[0]['value'])
    return {'schema': 1, 'source_sha256': sha(source), 'sample_rate': info.samplerate,
            'samples': info.frames, 'device': 'cpu', 'funasr': '1.4.16',
            'models': weights, 'vad_ms': vad, 'asr': result,
            'asr_alignment_segments':regions,'alignment_capture':capture_record,
            'recognizer':'paraformer-zh','language':'Chinese','language_detection':detected,
            'elapsed_seconds': round(time.monotonic() - started, 3)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model-root', type=Path, required=True)
    args = parser.parse_args()
    os.environ.update(CUDA_VISIBLE_DEVICES='', HF_HUB_OFFLINE='1',
                      MODELSCOPE_OFFLINE='1', OMP_NUM_THREADS='4', MKL_NUM_THREADS='4')
    result = analyze(args.input, args.model_root,args.output.with_name(args.output.stem+'_language.json'))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    print(json.dumps({'ok': True, 'tokens': len(result['asr'].get('timestamp', [])),
                      'elapsed_seconds': result['elapsed_seconds']}))
