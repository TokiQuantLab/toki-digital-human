"""Isolated, offline native forced-alignment process; exits before video rendering."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import time

def main():
    p=argparse.ArgumentParser();p.add_argument('--plan',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--home',type=Path,required=True);args=p.parse_args()
    from audio_gate import resources,identity
    request=json.loads(args.plan.read_text(encoding='utf8'));locations=resources(args.home)
    expected=request['processing_identity'];actual=identity(args.home)
    if actual!=expected:raise ValueError('Accepted processing identity changed before native alignment')
    os.environ.update(HF_HOME=str(args.home/'cache/alignment/hf'),TORCH_HOME=str(args.home/'cache/alignment/torch'),
                      HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',OMP_NUM_THREADS='4',MKL_NUM_THREADS='4')
    sys.path.insert(0,str(locations['python_path']))
    import numpy as np
    import soundfile as sf
    import torch
    from qwen_asr import Qwen3ForcedAligner
    versions={k:importlib.metadata.version(k) for k in ('qwen-asr','transformers','torch')}
    if versions!={'qwen-asr':'0.0.6','transformers':'4.57.6','torch':'2.8.0+cu126'}:raise ValueError('Isolated aligner runtime version mismatch')
    arrays={}
    for kind,key,sha_key in [('raw','raw','raw_sha256'),('clean','clean','clean_sha256')]:
        source=Path(request[key]);h=hashlib.sha256(source.read_bytes()).hexdigest()
        if h!=request[sha_key]:raise ValueError('Alignment source WAV changed')
        data,rate=sf.read(source,dtype='float32');arrays[kind]=data
        if rate!=48000 or len(data)!=request['samples']:raise ValueError('Alignment source clock mismatch')
    torch.set_num_threads(4);started=time.monotonic()
    model=Qwen3ForcedAligner.from_pretrained(str(locations['model']),dtype=torch.bfloat16,device_map='cuda:0',attn_implementation='sdpa',local_files_only=True)
    native=model.aligner_processor.parse_timestamp;captured=[]
    def observe(words,timestamps):
        raw=[int(t) for t in timestamps];result=native(words,timestamps)
        fixed=[int(t) for row in result for t in (row['start_time'],row['end_time'])]
        captured.append({'words':words,'raw_timestamp_ms':raw,'fixed_timestamp_ms':fixed,
                         'modified_positions':[i for i,(a,b) in enumerate(zip(raw,fixed)) if a!=b]})
        return result
    model.aligner_processor.parse_timestamp=observe
    windows=[]
    for window in request['windows']:
        for variant in ('raw','clean'):
            captured.clear();a,b=window['start_sample'],window['end_sample']
            model.align(audio=(arrays[variant][a:b],48000),text=window['text'],language='Chinese')
            if len(captured)!=1:raise ValueError('Unexpected native alignment result count')
            row={**window,**captured[0],'variant':variant};row.pop('text',None)
            if row['words']!=[request['units'][i]['text'] for i in window['unit_indices']]:raise ValueError('Native token identity mismatch')
            windows.append(row)
        if len(windows)%20==0:print(json.dumps({'native_windows_completed':len(windows)}),flush=True)
    del model;torch.cuda.empty_cache()
    result={'schema':1,'processing_identity':actual,'raw_sha256':request['raw_sha256'],'clean_sha256':request['clean_sha256'],
            'runtime':versions,'device_dtype':'cuda_bfloat16_sdpa','windows':windows,'elapsed_seconds':time.monotonic()-started,
            'no_interpolated_or_zero_values_authorize_edits':True}
    args.output.write_text(json.dumps(result,ensure_ascii=False),encoding='utf8')
    print(json.dumps({'native_windows':len(windows),'elapsed_seconds':result['elapsed_seconds'],'gpu_released':True}),flush=True)

if __name__=='__main__':main()
