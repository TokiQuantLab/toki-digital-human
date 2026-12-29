"""General text/native-alignment pause planning. Never interpolate authorization times."""
import difflib
import hashlib
import json
import os
import sys
from pathlib import Path
import re
import subprocess
import uuid
import numpy as np
import soundfile as sf
from audio_gate import POLICY,PROCESSING_VERSION,digest,fingerprint,identity,resources
from speech_timing import timing_view,TOKEN

def units(text):
    result=[]
    digits='零一二三四五六七八九'
    def number(n):
        if '.' in n:return number(n.split('.')[0])+'点'+''.join(digits[int(c)] for c in n.split('.')[1])
        value=int(n)
        if value>=10000:return ''.join(digits[int(c)] for c in n)
        if value<10:return digits[value]
        out='';zero=False
        for place,name in [(1000,'千'),(100,'百'),(10,'十'),(1,'')]:
            d,value=divmod(value,place)
            if d:
                if zero:out+='零';zero=False
                out+=('' if d==1 and place==10 and not out else digits[d])+name
            elif out and value:zero=True
        return out
    for m in re.finditer(r'[\u3400-\u9fff]|[A-Za-z]+|\d+(?:\.\d+)?%?',text):
        value=m.group();a,b=m.span()
        if value[0].isdigit():
            spoken=('百分之'+number(value[:-1])) if value.endswith('%') else (''.join(digits[int(c)] for c in value) if len(value)==4 and text[b:b+1]=='年' else number(value))
            words=list(spoken)
        elif value.isascii() and value.isalpha():words=list(value.lower()) if value.isupper() and len(value)<=8 else [value.lower()]
        else:words=[value]
        result.extend({'text':word,'source_chars':[a,b],'original':value} for word in words)
    return result

def scan(path):
    raw=subprocess.check_output(['ffmpeg','-v','error','-nostdin','-i',str(path),'-map','0:a:0','-vn','-ac','1','-ar','16000','-f','f32le','pipe:1'])
    x=np.frombuffer(raw,dtype='<f4');n=len(x)//160
    if not n:return {'duration':0,'runs':[],'leading_seconds':0,'trailing_seconds':0}
    rms=np.sqrt(np.mean(x[:n*160].reshape(n,160).astype(np.float64)**2,axis=1))
    threshold=float(np.percentile(rms,95)*10**(-25/20));low=rms<threshold
    edges=np.diff(np.r_[False,low,False].astype(np.int8))
    allruns=[{'start':int(a)/100,'end':int(b)/100,'duration':int(b-a)/100} for a,b in zip(np.flatnonzero(edges==1),np.flatnonzero(edges==-1))]
    return {'duration':len(x)/16000,'runs':[r for r in allruns if r['duration']>=.2],
            'leading_seconds':allruns[0]['duration'] if allruns and allruns[0]['start']==0 else 0,
            'trailing_seconds':allruns[-1]['duration'] if allruns and allruns[-1]['end']>=n/100 else 0,
            'threshold_dbfs':float(20*np.log10(max(threshold,1e-12))),'frame_ms':10}

def merge(ranges):
    out=[]
    for a,b in sorted(ranges):
        if b<=a:continue
        if out and a<=out[-1][1]:out[-1][1]=max(b,out[-1][1])
        else:out.append([a,b])
    return out

def free(a,b,guards):
    result=[];cursor=a
    for u,v in guards:
        if v<=cursor:continue
        if u>=b:break
        if cursor<u:result.append([cursor,min(b,u)])
        cursor=max(cursor,v)
    if cursor<b:result.append([cursor,b])
    return result

def prepare(raw,clean,text,evidence):
    info=sf.info(clean);rate=info.samplerate
    if rate!=48000 or info.channels!=1 or sf.info(raw).frames!=info.frames:raise ValueError('Aligned processing requires shared48k mono source clock')
    if evidence['source_sha256']!=digest(clean):raise ValueError('Speech analysis source identity mismatch')
    script=units(text)
    if evidence.get('word_timing_supported') is False:
        return {'schema':1,'raw':str(raw),'clean':str(clean),'raw_sha256':digest(raw),'clean_sha256':digest(clean),
                'sample_rate':rate,'samples':info.frames,'text_sha256':hashlib.sha256(text.encode()).hexdigest(),
                'units':script,'asr_matched_units':[],'unknown_ms':[[0,info.frames*1000/rate]],
                'timing':{'status':'content_only_no_word_timestamps','language':evidence.get('language'),
                          'reason':'Preserve complete audio; do not apply Chinese word-time editing to this language.'},
                'word_boundaries':[],'metrics':scan(clean),'windows':[]}
    view,unknown,timing=timing_view(evidence);recognized=[];coarse=[]
    for token,pair in zip(TOKEN.findall(view['text']),view['timestamp']):
        expanded=units(token)
        recognized.extend(u['text'] for u in expanded);coarse.extend([pair]*len(expanded))
    matched={}
    for block in difflib.SequenceMatcher(None,recognized,[u['text'] for u in script],autojunk=False).get_matching_blocks():
        matched.update({block.b+k:block.a+k for k in range(block.size)})
    metrics=scan(clean);vad=evidence.get('vad_ms',[]);windows={}
    for run in metrics['runs']:
        for pad in POLICY['window_contexts_seconds']:
            a=max(0,round((run['start']-pad)*1000));b=min(round(info.frames*1000/rate),round((run['end']+pad)*1000))
            blocks=[(x,y) for x,y in vad if x<b and y>a]
            if blocks:a,b=blocks[0][0],blocks[-1][1]
            if b-a>30000:a=max(a,round((run['start']-12)*1000));b=min(b,a+30000)
            indices=[i for i,j in matched.items() if coarse[j][0]<b and coarse[j][1]>a]
            if len(indices)<3:continue
            preceding=[i for i,j in matched.items() if coarse[j][1]<=a]
            following=[i for i,j in matched.items() if coarse[j][0]>=b]
            first=min(min(indices),max(preceding)+1 if preceding else 0)
            last=max(max(indices)+1,min(following) if following else len(script))
            key=(a,b,first,last)
            windows[key]={'index':len(windows),'start_sample':max(0,round(a*rate/1000)),
                          'end_sample':min(info.frames,round(b*rate/1000)),
                          'unit_indices':list(range(first,last)),
                          'text':' '.join(u['text'] for u in script[first:last])}
    import jieba
    boundaries=sorted({b for _,a,b in jieba.tokenize(text,HMM=False)})
    return {'schema':1,'raw':str(raw),'clean':str(clean),'raw_sha256':digest(raw),'clean_sha256':digest(clean),
            'sample_rate':rate,'samples':info.frames,'text_sha256':hashlib.sha256(text.encode()).hexdigest(),
            'units':script,'asr_matched_units':sorted(matched),'unknown_ms':unknown,'timing':timing,
            'word_boundaries':boundaries,'metrics':metrics,'windows':list(windows.values()),
            'coarse_times_usage':'Only window/context selection. Expanded numeric/letter units share parent coarse interval; never interpolated or used to authorize cuts.'}

def plan_cuts(raw,clean,text,prepared,alignment,edge_cuts=()):
    if (alignment['clean_sha256']!=prepared['clean_sha256'] or alignment['raw_sha256']!=prepared['raw_sha256']):raise ValueError('Native alignment source mismatch')
    x,rate=sf.read(clean,dtype='int16');before,r=sf.read(raw,dtype='int16');assert r==rate and len(x)==len(before)
    guards=[];predictions={};script=prepared['units'];matched=set(prepared['asr_matched_units']);fade=240
    for row in alignment['windows']:
        indices=row['unit_indices'];pairs=row['raw_timestamp_ms'];fixed=row['fixed_timestamp_ms'];offset=row['start_sample']
        if len(pairs)!=2*len(indices) or len(row['words'])!=len(indices):raise ValueError('Native token/time count mismatch')
        if row['words']!=[script[i]['text'] for i in indices]:raise ValueError('Native input/token identity mismatch')
        for j,i in enumerate(indices):
            a,b=pairs[2*j:2*j+2];fa,fb=fixed[2*j:2*j+2]
            good=(a<b and 2*j not in row['modified_positions'] and 2*j+1 not in row['modified_positions']
                  and 0<=a<b<=(row['end_sample']-offset)/48+100)
            u,v=offset+round(a*48),offset+round(b*48)
            guard=1920 if good else 5760
            if not good:u=offset+round(min(a,fa)*48);v=offset+round(max(b,fb)*48)
            guards.append([max(0,u-guard),min(len(x),v+guard)])
            usable=(good and i in matched and j>=2 and j<len(indices)-2
                    and u>=offset+9600 and v<=row['end_sample']-9600)
            predictions.setdefault(i,{})[(row['index'],row['variant'])]={'a':u,'b':v,'valid':usable}
    guards.extend([[max(0,round((a-100)*48)),min(len(x),round((b+150)*48))] for a,b in prepared['unknown_ms']])
    guards=merge(guards);cuts=[];candidates=[]
    def energy(z):
        z=z.astype(np.float64)/32768
        return {'rms_dbfs':float(20*np.log10(max(np.sqrt(np.mean(z*z)),1e-12))),
                'peak_dbfs':float(20*np.log10(max(np.max(np.abs(z)),1e-12)))}
    def quiet(a,b):
        return b>a and all(s['rms_dbfs']<=-55 and s['peak_dbfs']<=-45 for s in (energy(x[a:b]),energy(before[a:b])))
    for run in prepared['metrics']['runs']:
        a,b=round(run['start']*rate),min(len(x),round(run['end']*rate));row=dict(run,target_s=.28,status='protected_unverified')
        if a==0 or b>=len(x)-480:
            for c in edge_cuts:
                if c['boundary'] not in ('leading_silence','trailing_silence'):continue
                if (c['start']<b and c['end']>a and quiet(max(0,c['start']-fade),min(len(x),c['end']+fade))
                        and not any(max(0,c['start']-fade)<v and min(len(x),c['end']+fade)>u for u,v in guards)):
                    cuts.append(c);row.update(status='verified_edge',target_s=.48)
            candidates.append(row);continue
        options=[]
        for i in range(len(script)-1):
            # Original text and unconstrained ASR must agree around the cut boundary.
            if any(k not in matched for k in range(max(0,i-1),min(len(script),i+3))):continue
            lc,rc=script[i]['source_chars'][1],script[i+1]['source_chars'][0]
            if rc<lc:continue
            punct=text[lc:rc]
            if re.search(r'[。！？!?\n\r]|(?<!\d)\.(?!\d)',punct):kind,target='sentence',.48
            elif re.search(r'[，,、；;：:]',punct):kind,target='clause',.32
            elif lc==rc and lc in prepared['word_boundaries']:kind,target='phrase',.22
            else:continue
            left=predictions.get(i,{});right=predictions.get(i+1,{})
            common=[k for k in left.keys()&right.keys() if left[k]['valid'] and right[k]['valid']]
            if len(common)<2 or {k[1] for k in common}!={'raw','clean'}:continue
            ends=[left[k]['b'] for k in common];starts=[right[k]['a'] for k in common]
            if max(ends)-min(ends)>7680 or max(starts)-min(starts)>7680:continue
            overlap=min(b,min(starts))-max(a,max(ends))
            if overlap<960:continue
            options.append({'left_unit':i,'right_unit':i+1,'source_char_boundary':[lc,rc],'kind':kind,'target_s':target,
                            'native_views':len(common),'left_end_samples':ends,'right_start_samples':starts,'overlap':overlap})
        if not options:candidates.append(row);continue
        edge=max(options,key=lambda z:z['overlap']);target=edge['target_s'];row['target_s']=target;row['native_evidence']=edge
        desired=round((run['duration']-target)*rate)
        if desired<960:row['status']='within_reference';candidates.append(row);continue
        ranges=[];start=None
        for p in range(a,b-239,240):
            ok=quiet(p,p+240)
            if ok and start is None:start=p
            if not ok and start is not None:ranges.append([start,p]);start=None
        if start is not None:ranges.append([start,p+240])
        available=[(max(u,p),min(v,q)) for u,v in free(a,b,guards) for p,q in ranges if max(u,p)<min(v,q)]
        removed=0;cores=0
        for region in sorted(available,key=lambda z:z[1]-z[0],reverse=True):
            if cores>=POLICY['maximum_quiet_cores_per_pause'] or desired-removed<960:break
            capacity=region[1]-region[0]-2*fade
            if capacity<960:continue
            count=min(desired-removed,capacity);start=region[0]+fade+(capacity-count)//2;end=start+count
            assert not any(start-fade<v and end+fade>u for u,v in guards)
            assert quiet(start-fade,end+fade)
            cuts.append({'start':start,'end':end,'boundary':kind,'fade_samples':fade,'evidence':edge,
                         'raw_energy':energy(before[start-fade:end+fade]),'clean_energy':energy(x[start-fade:end+fade])})
            removed+=count;cores+=1
        row.update(status='edited' if removed else 'protected_no_safe_core',removed_samples=removed,quiet_cores=cores);candidates.append(row)
    cuts.sort(key=lambda c:c['start'])
    if any(a['end']+fade>b['start']-fade for a,b in zip(cuts,cuts[1:])):raise ValueError('Overlapping native pause edits')
    return {'status':'edited' if cuts else 'preserved','reason':('preserved_without_native_word_timing' if prepared['timing'].get('status')=='content_only_no_word_timestamps' else 'native_original_text_and_raw_clean_quiet'),
            'cuts':cuts,'protected_ranges':guards,'pause_candidates':candidates,'timing_alignment':prepared['timing'],
            'native_window_count':len(alignment['windows']),'native_invalid_values_never_authorize':True}

def seal_v4(raw,clean,output,manifest,text,evidence,home,accepted_identity,edge_cuts=()):
    prepared=prepare(raw,clean,text,evidence);prefix=Path(output).with_suffix('')
    short_edges=(evidence.get('word_timing_supported') is False and evidence.get('language') in POLICY['short_native_edge_languages']
                 and prepared['samples']/prepared['sample_rate']<=POLICY['short_native_edge_max_seconds']
                 and any((run['start']==0 and run['duration']>.8) or
                         (run['end']>=prepared['samples']/prepared['sample_rate']-.01 and run['duration']>.6) or
                         (run['start']>0 and run['end']<prepared['samples']/prepared['sample_rate']-.01 and run['duration']>=.35)
                         for run in prepared['metrics']['runs']))
    if short_edges:
        prepared.update(original_text=text,asr_text=evidence.get('asr',{}).get('text',''),native_pause_scope='punctuation_and_edges')
    planpath=prefix.with_name(prefix.name+'_alignment_plan.json');resultpath=prefix.with_name(prefix.name+'_native_alignment.json')
    prepared['processing_identity']=accepted_identity
    planpath.write_text(json.dumps(prepared,ensure_ascii=False),encoding='utf8')
    worker=Path(__file__).with_name('multilingual_edge_worker.py' if short_edges else 'forced_alignment_worker.py');python=os.environ.get('DIGITAL_HUMAN_PYTHON',sys.executable)
    log=resultpath.with_suffix('.log')
    if prepared['windows'] or short_edges:
        with log.open('w',encoding='utf8') as f:
            subprocess.run([python,str(worker),'--plan',str(planpath),'--output',str(resultpath),'--home',str(home)],stdout=f,stderr=subprocess.STDOUT,check=True,timeout=7200)
    else:
        resultpath.write_text(json.dumps({'windows':[],'processing_identity':accepted_identity,
            'raw_sha256':prepared['raw_sha256'],'clean_sha256':prepared['clean_sha256']}),encoding='utf8')
    native=json.loads(resultpath.read_text(encoding='utf8'))
    if native['processing_identity']!=accepted_identity or identity(home)!=accepted_identity:raise ValueError('Processing implementation or model changed during alignment')
    if short_edges:
        from multilingual_edges import plan as edge_plan
        decision=edge_plan(raw,clean,text,prepared,native)
    else:decision=plan_cuts(raw,clean,text,prepared,native,edge_cuts)
    data,rate=sf.read(clean,dtype='int16');cursor=0;outcursor=0;keeps=[]
    for c in decision['cuts']+[{'start':len(data),'end':len(data)}]:
        if c['start']>cursor:
            n=c['start']-cursor;keeps.append({'source_start':cursor,'source_end':c['start'],'output_start':outcursor,'output_end':outcursor+n});outcursor+=n
        cursor=c['end']
    ramp=np.linspace(0,1,240,endpoint=True,dtype=np.float32);temporary=Path(str(output)+'.'+uuid.uuid4().hex+'.partial.wav')
    with sf.SoundFile(temporary,'w',samplerate=rate,channels=1,subtype='PCM_16') as stream:
        for i,k in enumerate(keeps):
            block=data[k['source_start']:k['source_end']].copy()
            if i:block[:240]=np.rint(block[:240].astype(np.float32)*ramp).astype(np.int16)
            if i<len(keeps)-1:block[-240:]=np.rint(block[-240:].astype(np.float32)*ramp[::-1]).astype(np.int16)
            stream.write(block)
    if sf.info(temporary).frames!=outcursor:raise ValueError('Native assembly sample count mismatch')
    temporary.replace(output)
    inputs={'original_sha256':digest(raw),'cleaned_sha256':digest(clean),'text_sha256':hashlib.sha256(text.encode()).hexdigest(),
            'processing_identity':accepted_identity,'processing_fingerprint':fingerprint(accepted_identity),
            'processing_fingerprint_schema':accepted_identity['schema'],'processing_code_sha256':accepted_identity['code_sha256']}
    receipt={'schema':2,'version':PROCESSING_VERSION,'policy':PROCESSING_VERSION,'sealed':True,'owner':'server',
             'fingerprint':fingerprint(inputs),'inputs':inputs,'original':{'sha256':digest(raw),'samples':len(data)},
             'cleaned':{'sha256':digest(clean),'samples':len(data)},
             'final':{'sha256':digest(output),'samples':outcursor,'sample_rate':rate,'channels':1,'subtype':'PCM_16','duration_seconds':outcursor/rate},
             'decision':decision,'sample_map':keeps,'map_source':'original_cleaned_48k_sample_clock',
             'alignment_artifacts':{'plan':str(planpath),'native':str(resultpath),'native_sha256':digest(resultpath)},
             'validation':{'speech_ranges_cut':0,'meaning':'model-protected range intersections zero; human phonetic approval not performed','listening_review':'not_performed'},
             'fade':'Internal kept-block joins only; no additional full-track beginning/end fade, including after edge cuts. Float32 endpoint-inclusive240sample linear ramps; numpy.rint PCM16.',
             'fade_rule':{'version':'internal-kept-block-joins-v1','samples':240,
                          'ramp':'float32 linspace(0,1,240,endpoint=True); numpy.rint PCM16',
                          'first_output_block_fade_in':False,'last_output_block_fade_out':False},
             'output_fades':[{'start':k['output_start'],'end':k['output_start']+240,'kind':'fade_in'} for i,k in enumerate(keeps) if i]+
                            [{'start':k['output_end']-240,'end':k['output_end'],'kind':'fade_out'} for i,k in enumerate(keeps) if i<len(keeps)-1]}
    Path(manifest).write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf8')
    return receipt
