"""Native Japanese punctuation and track edges with dual strict quiet evidence.

No text-to-time interpolation; unmatched or modified word boundaries stay intact.
"""
import difflib,re,unicodedata
import numpy as np
import soundfile as sf
from aligned_pauses import merge,free

def plan(raw,clean,text,prepared,alignment):
    if any(alignment[k]!=prepared[k] for k in ('raw_sha256','clean_sha256')):raise ValueError('Native edge source mismatch')
    data,rate=sf.read(clean,dtype='int16');original,r=sf.read(raw,dtype='int16')
    if rate!=48000 or r!=rate or len(data)!=len(original):raise ValueError('Native edge clocks differ')
    def normalize(value):return ''.join(c for c in unicodedata.normalize('NFKC',value).lower() if c.isalnum())
    guards=[];endpoints=[];views=[]
    for row in alignment['windows']:
        words=row['words'];raw_times=row['raw_timestamp_ms'];fixed=row['fixed_timestamp_ms'];changed=set(row['modified_positions'])
        if normalize(''.join(words))!=normalize(text) or len(raw_times)!=len(words)*2 or len(fixed)!=len(raw_times):raise ValueError('Native Japanese input identity mismatch')
        valid=[]
        for i,word in enumerate(words):
            a,b=raw_times[2*i:2*i+2];u,v=fixed[2*i:2*i+2]
            good=0<a<b<=len(data)/48+100 and not ({2*i,2*i+1}&changed)
            pad=1920 if good else 5760
            guards.append([max(0,round(min(a,u)*48)-pad),min(len(data),round(max(b,v)*48)+pad)])
            valid.append(good)
        endpoints.append({'variant':row['variant'],'first':raw_times[0]*48,'last':raw_times[-1]*48,
                          'first_valid':valid[0],'last_valid':valid[-1]})
        views.append({'words':words,'times':raw_times,'valid':valid})
    if {e['variant'] for e in endpoints}!={'raw','clean'}:raise ValueError('Both native raw/clean views required')
    guards=merge(guards);cuts=[];candidates=[];boundaries=[]
    # Map exact original characters to native words without manufacturing times.
    chars=[(c,i) for i,ch in enumerate(text) for c in normalize(ch)]
    normalized=''.join(c for c,i in chars)
    matched=set()
    for block in difflib.SequenceMatcher(None,normalize(prepared.get('asr_text','')),normalized,autojunk=False).get_matching_blocks():
        matched.update(range(block.b,block.b+block.size))
    if prepared.get('native_pause_scope')=='punctuation_and_edges' and all(v['words']==views[0]['words'] for v in views):
        cursor=0
        for i,word in enumerate(views[0]['words'][:-1]):
            cursor+=len(normalize(word))
            if not 0<cursor<len(chars):continue
            # ASR must independently match the immediate text on both sides.
            if not set(range(max(0,cursor-2),min(len(chars),cursor+2)))<=matched:continue
            left,right=chars[cursor-1][1]+1,chars[cursor][1]
            punct=text[left:right]
            if re.search(r'[。！？!?\n\r]|(?<!\d)\.(?!\d)',punct):kind,target='sentence',.48
            elif re.search(r'[，,、；;：:]',punct):kind,target='clause',.32
            else:continue
            if not all(v['valid'][i] and v['valid'][i+1] for v in views):continue
            ends=[v['times'][2*i+1]*48 for v in views];starts=[v['times'][2*i+2]*48 for v in views]
            if max(ends)-min(ends)>7680 or max(starts)-min(starts)>7680:continue
            if max(ends)>=min(starts):continue
            boundaries.append({'kind':kind,'target_s':target,'left_ends':ends,'right_starts':starts,
                               'source_char_boundary':[left,right],'native_views':len(views),
                               'scope':'matched_punctuation_with_native_raw_clean_words'})
    def quiet(a,b):
        for x in (data[a:b],original[a:b]):
            z=x.astype(np.float64)/32768
            if not len(z) or np.sqrt(np.mean(z*z))>10**(-55/20) or np.max(np.abs(z))>10**(-45/20):return False
        return True
    for run in prepared['metrics']['runs']:
        a,b=round(run['start']*rate),min(len(data),round(run['end']*rate))
        row=dict(run,target_s=.28,status='protected_unverified')
        edge='leading' if a==0 else 'trailing' if b>=len(data)-480 else None
        evidence=None
        if edge:
            target=.48
            values=[e['first' if edge=='leading' else 'last'] for e in endpoints]
            good=all(e['first_valid' if edge=='leading' else 'last_valid'] for e in endpoints)
            evidence={'language':prepared['timing']['language'],'native_views':len(endpoints),'endpoints_samples':values,'scope':'whole_utterance_edge_only'}
        else:
            options=[v for v in boundaries if min(b,min(v['right_starts']))>max(a,max(v['left_ends']))]
            if not options:candidates.append(row);continue
            evidence=max(options,key=lambda v:min(b,min(v['right_starts']))-max(a,max(v['left_ends'])))
            target=evidence['target_s'];good=True;values=[]
            row.update(boundary_verified=True,native_evidence=evidence)
        row['target_s']=target
        if run['duration']<=target:row['status']='within_reference';candidates.append(row);continue
        if not good or (values and max(values)-min(values)>7680):candidates.append(row);continue
        # RMS can classify a weak word tail as low energy before the native
        # word actually ends. Keep that overlap and its guard; only search the
        # quiet core beyond every native endpoint, never require the entire
        # energy candidate to lie outside speech.
        if edge=='leading':b=min(b,min(values)-1920)
        elif edge=='trailing':a=max(a,max(values)+1920)
        else:
            a=max(a,max(evidence['left_ends'])+1920)
            b=min(b,min(evidence['right_starts'])-1920)
        spans=[];start=None
        for p in range(a,b-239,240):
            ok=quiet(p,p+240)
            if ok and start is None:start=p
            if not ok and start is not None:spans.append([start,p]);start=None
        if start is not None:spans.append([start,p+240])
        available=[(max(u,p),min(v,q)) for u,v in free(a,b,guards) for p,q in spans if max(u,p)<min(v,q)]
        removed=0
        for region in sorted(available,key=lambda v:v[1]-v[0],reverse=True)[:2]:
            count=min(round((run['duration']-target)*rate)-removed,region[1]-region[0]-480)
            if count<960:continue
            u=region[0]+240+(region[1]-region[0]-480-count)//2;v=u+count
            assert quiet(u-240,v+240) and not any(u-240<y and v+240>x for x,y in guards)
            cuts.append({'start':u,'end':v,'boundary':edge+'_silence' if edge else evidence['kind'],'fade_samples':240,'evidence':evidence})
            removed+=count
        row.update(status='edited' if removed else 'protected_no_safe_core',removed_samples=removed,native_evidence=evidence);candidates.append(row)
    cuts.sort(key=lambda c:c['start'])
    if any(a['end']+240>b['start']-240 for a,b in zip(cuts,cuts[1:])):raise ValueError('Overlapping native Japanese pause edits')
    return {'status':'edited' if cuts else 'preserved','reason':('native_short_japanese_punctuation_and_edges' if prepared.get('native_pause_scope')=='punctuation_and_edges' else 'native_short_multilingual_edges_only'),
            'cuts':cuts,'protected_ranges':guards,'pause_candidates':candidates,
            'timing_alignment':prepared['timing'],'native_window_count':len(endpoints),'native_invalid_values_never_authorize':True,
            'interior_audio':'only_matched_original_punctuation_with_dual_native_and_quiet_evidence' if boundaries else 'preserved_without_native_word_boundary_editing'}
