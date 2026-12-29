"""Conservative generated-utterance edge edits, before sealing and lip rendering."""
import difflib
import hashlib
import re

import numpy as np
import soundfile as sf
from speech_timing import timing_view
ACOUSTIC_GAP_POLICY = {'version':'matched-gap-quiet-core-v1','frame_ms':10,
    'quiet_rms_db':-55,'quiet_peak_db':-40,'minimum_cut_ms':200,
    'candidate_indicator_only':True,
    'meaning':'Matched consecutive script context plus raw/clean quiet; cut only outside every word/VAD/uncertain protection. Acoustic duration sets excess, never authorizes a speech cut.'}

VERSION = 'verified-utterance-edges-v1'
POLICY = {'version': VERSION, 'edge_trigger_ms': 800, 'leading_guard_ms': 150,
          'trailing_guard_ms': 200, 'join_gap_ms': 650, 'minimum_cut_ms': 200,
          'word_pre_ms': 100, 'word_post_ms': 150, 'fade_ms': 5,
          'rms_ceiling_db': -50, 'peak_ceiling_db': -40,
          'original_rms_ceiling_db': -45, 'original_peak_ceiling_db': -40,
          'authorization': 'aligned text, VAD, word guards and quiet samples; not energy alone'}
TOKEN = re.compile(r'[\u3400-\u9fff]|[A-Za-z0-9]+(?:[\u2019\x27][A-Za-z]+)?')
COARSE_POLICY = dict(POLICY)
VERSION = 'verified-utterance-edges-v2'
VERSION = 'verified-utterance-edges-v3'
POLICY = dict(POLICY, version=VERSION, interior_refinement=ACOUSTIC_GAP_POLICY,
    leading_refinement={'frame_ms':10,'quiet_rms_db':-55,'quiet_peak_db':-50,
                        'guard_ms':150,'search_ms':800,'rise_db':18,'sustained_ms':80,
                        'meaning':'Refine only a text/VAD-authorized leading edge using continuous raw AND clean strict quiet, then preserve onset guard'})


def extend_plan(source, text, evidence, decision, segments=None, original=None, refine=True):
    result = dict(decision, cuts=list(decision['cuts']))
    result['edge_policy'] = POLICY if refine else COARSE_POLICY
    result['edge_edits'] = []
    if decision.get('reason') != 'agreement_of_asr_script_vad_and_quiet_samples':
        result['edge_status'] = 'preserved_uncertain_alignment'
        return result
    info = sf.info(source);rate=info.samplerate;total=info.frames
    asr,uncertain,_=timing_view(evidence)
    times = asr['timestamp'];vad=evidence['vad_ms']
    recognized=list(TOKEN.finditer(asr['text']));script=list(TOKEN.finditer(text))
    if len(times)!=len(recognized) or not times or not vad:return result
    aligned={}
    matcher=difflib.SequenceMatcher(None,[m.group().lower() for m in recognized],
                                   [m.group().lower() for m in script],autojunk=False)
    for block in matcher.get_matching_blocks():
        aligned.update({block.b+k:block.a+k for k in range(block.size)})
    ms=lambda value:round(value*rate/1000)
    protected=decision['protected_ranges'];fade=ms(POLICY['fade_ms'])
    peak=10**(POLICY['peak_ceiling_db']/20);rms=10**(POLICY['rms_ceiling_db']/20)
    def overlaps(a,b,ranges):return any(a<end and b>start for start,end in ranges)
    with sf.SoundFile(source) as stream, sf.SoundFile(original or source) as raw:
        def quiet(a,b):
            if b<=a or overlaps(a,b,protected):return False
            stream.seek(a);x=stream.read(b-a,dtype='float32')
            raw.seek(a);before=raw.read(b-a,dtype='float32')
            return bool(len(x) and np.max(np.abs(x))<=peak and np.sqrt(np.mean(x*x))<=rms
                        and np.max(np.abs(before))<=10**(POLICY['original_peak_ceiling_db']/20)
                        and np.sqrt(np.mean(before*before))<=10**(POLICY['original_rms_ceiling_db']/20))
        def add(a,b,kind,proof):
            if b-a<ms(POLICY['minimum_cut_ms']):return False
            guard_a=max(0,a-fade);guard_b=min(total,b+fade)
            if overlaps(guard_a,guard_b,[(c['start'],c['end']) for c in result['cuts']]):return False
            if not quiet(guard_a,guard_b):return False
            item={'start':a,'end':b,'boundary':kind,'fade_samples':fade,'evidence':proof}
            result['cuts'].append(item);result['edge_edits'].append(item)
            return True
        def refine_leading(coarse):
            cfg=POLICY['leading_refinement'];hop=ms(cfg['frame_ms'])
            limit=min(total,coarse+ms(cfg['search_ms']))
            quiet_rms=10**(cfg['quiet_rms_db']/20);quiet_peak=10**(cfg['quiet_peak_db']/20)
            rows=[];onset=None
            for pos in range((coarse//hop)*hop,limit-hop+1,hop):
                raw.seek(pos);a=raw.read(hop,dtype='float64');stream.seek(pos);b=stream.read(hop,dtype='float64')
                ar,br=float(np.sqrt(np.mean(a*a))),float(np.sqrt(np.mean(b*b)))
                ap,bp=float(np.max(np.abs(a))),float(np.max(np.abs(b)))
                is_quiet=ar<=quiet_rms and br<=quiet_rms and ap<=quiet_peak and bp<=quiet_peak
                rows.append({'start_sample':pos,'raw_rms_db':20*np.log10(max(ar,1e-12)),
                             'raw_peak_db':20*np.log10(max(ap,1e-12)),
                             'clean_rms_db':20*np.log10(max(br,1e-12)),
                             'clean_peak_db':20*np.log10(max(bp,1e-12)),'strict_quiet':bool(is_quiet)})
                if not is_quiet:onset=pos;break
            if onset is None:return None
            sustained=[]
            if onset+ms(cfg['sustained_ms'])>total:return None
            for pos in range(onset,onset+ms(cfg['sustained_ms']),hop):
                raw.seek(pos);a=raw.read(hop,dtype='float64');stream.seek(pos);b=stream.read(hop,dtype='float64')
                if len(a)!=hop or len(b)!=hop:return None
                sustained.append(min(float(np.sqrt(np.mean(a*a))),float(np.sqrt(np.mean(b*b)))))
            if not sustained:return None
            rise=20*np.log10(max(float(np.median(sustained)),1e-12))-cfg['quiet_rms_db']
            end=onset-ms(cfg['guard_ms'])
            if end<=coarse or rise<cfg['rise_db']:return None
            return end,{'version':POLICY['version'],'coarse_cut_sample':coarse,
                'acoustic_onset_sample':onset,'retained_pre_onset_samples':onset-end,
                'probe_frames':rows,'continuous_prefix_strict_quiet':True,'sustained_rise_db':rise,
                'protection_revision':'Only coarse leading ASR/VAD prefix bounds refined; no interior word protection changed'}
        # A bounded leading recognition error (e.g. HUBI for 货币) must not
        # disable an independently verified quiet prefix. Four consecutive
        # exact anchors near both starts are still required; no times are made up.
        prefix_exact=all(i in aligned and aligned[i]==i for i in range(min(3,len(script))))
        prefix_pairs=[(i,aligned[i]) for i in sorted(aligned) if i<8]
        prefix_anchor=next((prefix_pairs[i:i+4] for i in range(max(0,len(prefix_pairs)-3))
            if prefix_pairs[i][0]<=2 and prefix_pairs[i][1]<=2 and
            all(b[0]==a[0]+1 and b[1]==a[1]+1 for a,b in zip(prefix_pairs[i:i+4],prefix_pairs[i+1:i+4]))),None)
        prefix_certain=not any(a<max(times[0][1],vad[0][1]) and b>0 for a,b in uncertain)
        if prefix_certain and (prefix_exact or (refine and prefix_anchor)):
            bound=min(ms(times[0][0]-POLICY['word_pre_ms']),ms(vad[0][0]-POLICY['leading_guard_ms']))
            if bound>=ms(POLICY['edge_trigger_ms']):
                end=max(0,bound-fade);proof={'first_word_ms':times[0], 'first_vad_ms':vad[0],
                                          'bounded_prefix_anchors':prefix_anchor}
                revised=refine_leading(end) if refine else None
                if revised and not prefix_exact and revised[0]>ms(times[0][0]):revised=None
                previous_protected=protected
                if revised:
                    end,detail=revised;proof['onset_refinement']=detail
                    protected=[(max(a,end+fade),b) for a,b in protected if b>end+fade]
                if add(0,end,'leading_silence',proof) and revised:
                    result['coarse_prefix_protection_revised']=[(a,b) for a,b in previous_protected if a<end+fade]
                    result['protected_ranges']=protected
                else:protected=previous_protected
        last_script=range(max(0,len(script)-3),len(script))
        if all(i in aligned and aligned[i]==len(recognized)-len(script)+i for i in last_script):
            bound=max(ms(times[-1][1]+POLICY['word_post_ms']),ms(vad[-1][1]+POLICY['trailing_guard_ms']))
            if total-bound>=ms(POLICY['edge_trigger_ms']):
                add(min(total,bound+fade),total,'trailing_silence',{'last_word_ms':times[-1], 'last_vad_ms':vad[-1]})
        if segments:
            parts=segments['segments'];cursor=chars=0
            for index,part in enumerate(parts):
                if (part['index']!=index or part['start_sample']!=cursor or part['text_start']!=chars
                    or part['text_sha256']!=hashlib.sha256(text[chars:part['text_end']].encode()).hexdigest()):
                    raise ValueError('TTS segment map does not match source text/sample clock')
                cursor+=part['samples'];chars=part['text_end']
            if cursor!=total or chars!=len(text):raise ValueError('Incomplete TTS segment source map')
            for part in parts[1:]:
                boundary=part['text_start']
                right=next((i for i,m in enumerate(script) if m.start()>=boundary),None)
                if right is None or right<1 or right not in aligned or right-1 not in aligned:continue
                left=aligned[right-1];next_word=aligned[right]
                if next_word!=left+1:continue
                gap=times[next_word][0]-times[left][1]
                if gap<POLICY['join_gap_ms']+POLICY['minimum_cut_ms']:continue
                a=max(0,ms(times[left][1]+POLICY['word_post_ms']))
                b=min(total,ms(times[next_word][0]-POLICY['word_pre_ms']))
                hop=ms(10);runs=[];start=None
                for pos in range(a,b,hop):
                    if quiet(pos,min(b,pos+hop)):
                        if start is None:start=pos
                    elif start is not None:runs.append((start,pos));start=None
                if start is not None:runs.append((start,b))
                if not runs:continue
                x,y=max(runs,key=lambda v:v[1]-v[0]);remove=min(ms(gap-POLICY['join_gap_ms']),y-x-2*fade)
                cut=x+(y-x-remove)//2
                add(cut,cut+remove,'utterance_join',{'segment_index':part['index'],
                    'source_join_sample':part['start_sample'],'left_word':left,'right_word':next_word,
                    'original_gap_ms':gap,'retained_gap_ms':gap-remove*1000/rate})
        # Coarse timestamps can include hundreds of milliseconds of silence
        # inside their guards. Detect the full quiet duration, but remove ONLY
        # the unprotected core. This also replaces a smaller overlapping plan
        # instead of allowing that plan to block a stronger verified correction.
        stream.seek(0);clean_wave=stream.read(dtype='float32')
        raw.seek(0);raw_wave=raw.read(dtype='float32')
        hop=ms(ACOUSTIC_GAP_POLICY['frame_ms']);count=total//hop
        qlimit=10**(ACOUSTIC_GAP_POLICY['quiet_rms_db']/20)
        plimit=10**(ACOUSTIC_GAP_POLICY['quiet_peak_db']/20)
        c=clean_wave[:count*hop].reshape(count,hop);r=raw_wave[:count*hop].reshape(count,hop)
        quiet_frames=(np.sqrt(np.mean(c*c,axis=1))<=qlimit)&(np.max(np.abs(c),axis=1)<=plimit)&(np.sqrt(np.mean(r*r,axis=1))<=qlimit)&(np.max(np.abs(r),axis=1)<=plimit)
        edges=np.diff(np.r_[False,quiet_frames,False].astype('int8'))
        quiet_runs=list(zip(np.flatnonzero(edges==1)*hop,np.flatnonzero(edges==-1)*hop))
        reverse={v:k for k,v in aligned.items()}
        excluded={item['index'] for item in decision.get('edge_time_adjustments',[])}
        for i in (range(len(times)-1) if refine else ()):
            context=range(max(0,i-1),min(len(times),i+3))
            if any(k not in reverse or k in excluded for k in context) or reverse.get(i+1)!=reverse.get(i,-2)+1:continue
            punctuation=text[script[reverse[i]].end():script[reverse[i+1]].start()]
            kind,target=('sentence',650) if re.search(r'[。！？!?\n\r]|(?<!\d)\.(?!\d)',punctuation) else ('clause',400) if re.search(r'[，,、；;：:]',punctuation) else ('phrase',280)
            left=max(0,ms(times[i][1]+POLICY['word_post_ms']));right=min(total,ms(times[i+1][0]-POLICY['word_pre_ms']))
            if right-left<ms(POLICY['minimum_cut_ms'])+2*fade:continue
            for qa,qb in quiet_runs:
                if qb<=left or qa>=right or qb-qa<ms(target+POLICY['minimum_cut_ms']):continue
                if qa<ms(times[i][0]-200) or qb>ms(times[i+1][1]+200):continue
                safe=[(max(left,int(qa)),min(right,int(qb)))]
                for pa,pb in protected:
                    next_safe=[]
                    for sa,sb in safe:
                        if pb<=sa or pa>=sb:next_safe.append((sa,sb));continue
                        if sa<pa:next_safe.append((sa,pa))
                        if pb<sb:next_safe.append((pb,sb))
                    safe=next_safe
                if not safe:continue
                a,b=max(safe,key=lambda pair:pair[1]-pair[0])
                same_gap=[cut for cut in result['cuts'] if left<=cut['start'] and cut['end']<=right and overlaps(int(qa),int(qb),[(cut['start'],cut['end'])])]
                outside_removed=sum(max(0,min(int(qb),cut['end'])-max(int(qa),cut['start'])) for cut in result['cuts'] if cut not in same_gap)
                remove=min(int(qb-qa)-ms(target)-outside_removed,int(b-a)-2*fade)
                if remove<ms(POLICY['minimum_cut_ms']):continue
                start=int(a+(b-a-remove)//2);end=start+remove
                prior=[cut for cut in result['cuts'] if cut in same_gap or overlaps(start-fade,end+fade,[(cut['start'],cut['end'])])]
                if prior and remove<=sum(cut['end']-cut['start'] for cut in prior):continue
                if not quiet(start-fade,end+fade):continue
                for cut in prior:
                    result['cuts'].remove(cut)
                    if cut in result['edge_edits']:result['edge_edits'].remove(cut)
                proof={'left_word':i,'right_word':i+1,'script_boundary':[script[reverse[i]].end(),script[reverse[i+1]].start()],
                    'acoustic_quiet_samples':[int(qa),int(qb)],'original_quiet_ms':(int(qb)-int(qa))*1000/rate,
                    'target_gap_ms':target,'retained_quiet_ms':(int(qb)-int(qa)-remove)*1000/rate,
                    'all_word_vad_uncertain_guards_preserved':True,'superseded_cuts':prior}
                if add(start,end,'matched_acoustic_'+kind,proof):
                    result['edge_edits'][-1].update(left_token=i,right_token=i+1)
    result['cuts'].sort(key=lambda c:c['start'])
    result['edge_status']='edited' if result['edge_edits'] else 'preserved'
    if result['edge_edits']:result['status']='edited'
    return result
