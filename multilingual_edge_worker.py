"""Native full-utterance alignment for bounded Japanese punctuation and edges."""
import argparse,json,os,sys,time
from pathlib import Path

def main():
    p=argparse.ArgumentParser();p.add_argument('--plan',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--home',type=Path,required=True);args=p.parse_args()
    from audio_gate import resources,identity,digest
    request=json.loads(args.plan.read_text(encoding='utf8'));actual=identity(args.home)
    if actual!=request['processing_identity']:raise ValueError('Accepted processing identity changed')
    sys.path.insert(0,str(resources(args.home)['python_path']))
    os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HOME=str(args.home/'cache/alignment/hf'),TORCH_HOME=str(args.home/'cache/alignment/torch'))
    import torch
    from qwen_asr import Qwen3ForcedAligner
    torch.set_num_threads(4);started=time.monotonic()
    model=Qwen3ForcedAligner.from_pretrained(str(resources(args.home)['model']),dtype=torch.bfloat16,device_map='cuda:0',attn_implementation='sdpa',local_files_only=True)
    native=model.aligner_processor.parse_timestamp;captured=[]
    def observe(words,timestamps):
        raw=[int(t) for t in timestamps];result=native(words,timestamps)
        fixed=[int(t) for r in result for t in (r['start_time'],r['end_time'])]
        captured.append({'words':words,'raw_timestamp_ms':raw,'fixed_timestamp_ms':fixed,'modified_positions':[i for i,(a,b) in enumerate(zip(raw,fixed)) if a!=b]})
        return result
    model.aligner_processor.parse_timestamp=observe;windows=[]
    for variant in ('raw','clean'):
        if digest(request[variant])!=request[variant+'_sha256']:raise ValueError('Alignment input changed')
        captured.clear();model.align(audio=request[variant],text=request['original_text'],language=request['timing']['language'])
        if len(captured)!=1:raise ValueError('Unexpected native result count')
        windows.append(dict(captured[0],variant=variant,index=0,start_sample=0,end_sample=request['samples']))
    del model;torch.cuda.empty_cache()
    result={'schema':1,'processing_identity':actual,'raw_sha256':request['raw_sha256'],'clean_sha256':request['clean_sha256'],
            'windows':windows,'native_full_utterance':True,'scope':request.get('native_pause_scope','edges_only'),
            'elapsed_seconds':time.monotonic()-started,'gpu_released':True}
    args.output.write_text(json.dumps(result,ensure_ascii=False),encoding='utf8');print(json.dumps({'native_edge_views':len(windows),'gpu_released':True}),flush=True)

if __name__=='__main__':main()
