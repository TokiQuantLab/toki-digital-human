"""Offline automatic language detection/transcription in the pinned Qwen runtime."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

def main():
    p=argparse.ArgumentParser();p.add_argument('--input',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--home',type=Path,required=True);args=p.parse_args()
    from audio_gate import resources,digest
    model_path=args.home/'models/speech-analysis/qwen3-asr-0.6b'
    expected='79d6cbd4c98c7bbffe9db2edac07f56cd6637d0d5944b27f6c2b8353840323ea'
    if digest(model_path/'model.safetensors')!=expected:raise ValueError('Multilingual ASR checkpoint integrity mismatch')
    sys.path.insert(0,str(resources(args.home)['python_path']))
    os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HOME=str(args.home/'cache/alignment/hf'),
                      TORCH_HOME=str(args.home/'cache/alignment/torch'),OMP_NUM_THREADS='4',MKL_NUM_THREADS='4')
    import torch
    from qwen_asr import Qwen3ASRModel
    started=time.monotonic();torch.set_num_threads(4)
    device='cuda:0' if torch.cuda.is_available() else 'cpu'
    model=Qwen3ASRModel.from_pretrained(str(model_path),dtype=torch.bfloat16 if device.startswith('cuda') else torch.float32,
        device_map=device,attn_implementation='sdpa',local_files_only=True,max_inference_batch_size=1,max_new_tokens=4096)
    # None is intentional: do not force a language using the requested script.
    rows=model.transcribe(audio=str(args.input),language=None,return_time_stamps=False)
    texts=[row.text for row in rows];languages=[row.language for row in rows]
    del model
    if device.startswith('cuda'):torch.cuda.empty_cache()
    result={'source_sha256':digest(args.input),'text':' '.join(texts),'languages':languages,
            'language':languages[0] if len(set(languages))==1 else 'Mixed','recognizer':'qwen3-asr-0.6b',
            'language_selection':'automatic_from_audio; language=None','device':device,'model_sha256':expected,
            'elapsed_seconds':round(time.monotonic()-started,3),'gpu_released':True,'word_timing_supported':False}
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps({k:result[k] for k in ('language','recognizer','elapsed_seconds','gpu_released')}),flush=True)

if __name__=='__main__':main()
