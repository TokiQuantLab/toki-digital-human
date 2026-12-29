"""Keep exact ASR/VAD timing pairs; isolate uncertain VAD blocks without guessing."""
import copy
import re

TOKEN = re.compile(r'[\u3400-\u9fff]|[A-Za-z0-9]+(?:[\u2019\x27][A-Za-z]+)?')
VERSION = 'funasr-vad-local-timing-v3'

def capture(model, source, **kwargs):
    original=model.inference;parts=[];vads=[]
    def observed(*a,**kw):
        result=original(*a,**kw)
        if kw.get('model') is model.model:parts.extend(copy.deepcopy(result))
        if kw.get('model') is model.vad_model:vads.extend(copy.deepcopy(result))
        return result
    model.inference=observed
    try:whole=model.generate(input=str(source),**kwargs)[0]
    finally:model.inference=original
    if len(vads)!=1:return whole,None,{'status':'unavailable','reason':'vad_result_count'}
    vad=vads[0]['value'];order=sorted(range(len(vad)),key=lambda i:vad[i][1]-vad[i][0])
    if len(parts)!=len(vad):return whole,None,{'status':'unavailable','reason':'asr_vad_count'}
    records=[]
    for index,part in zip(order,parts):
        records.append({'index':index,'source_ms':vad[index], 'text':part.get('text',''),
                        'timestamp_local':part.get('timestamp',[])})
    records.sort(key=lambda r:r['index'])
    if TOKEN.findall(' '.join(r['text'] for r in records))!=TOKEN.findall(whole.get('text','')):
        return whole,None,{'status':'unavailable','reason':'restored_text_order_mismatch'}
    return whole,records,{'status':'captured','version':VERSION,'vad_segments':len(records),
                          'basis':'exact pre-concatenation ASR results; duration-sort restored by VAD index'}

def timing_view(evidence):
    regions=evidence.get('asr_alignment_segments')
    if not regions:return evidence.get('asr',{}),[],{'status':'legacy_whole_alignment'}
    if len(regions)!=len(evidence.get('vad_ms',[])):
        raise ValueError('Local timing and VAD region counts differ')
    if TOKEN.findall(' '.join(r['text'] for r in regions))!=TOKEN.findall(evidence['asr'].get('text','')):
        raise ValueError('Local ASR timing text does not match the full transcript')
    words=[];times=[];uncertain=[];rejected=[]
    for index,region in enumerate(regions):
        a,b=region['source_ms'];local=region.get('timestamp_local',[]);tokens=TOKEN.findall(region['text'])
        if region['index']!=index or region['source_ms']!=evidence['vad_ms'][index] or not 0<=a<b:
            raise ValueError('Invalid ASR/VAD source order')
        reason=None
        if not tokens:reason='empty_asr_region'
        elif len(tokens)!=len(local):reason='token_timestamp_count_mismatch'
        elif any(not isinstance(t,(list,tuple)) or len(t)!=2 or not -100<=t[0]<t[1]<=b-a+100 for t in local):
            reason='invalid_local_timestamp'
        if reason:
            uncertain.append([a,b]);rejected.append({'index':index,'source_ms':[a,b],'tokens':len(tokens),
                                                   'timestamps':len(local),'reason':reason});continue
        words.extend(tokens);times.extend([[x+a,y+a] for x,y in local])
    return {'text':' '.join(words),'timestamp':times},uncertain,{
        'status':'localized_uncertainty' if rejected else 'all_local_blocks_valid','version':VERSION,
        'valid_blocks':len(regions)-len(rejected),'uncertain_blocks':rejected,
        'synthetic_or_shifted_word_times':False}
