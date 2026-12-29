"""Audio admission, immutable receipt binding and explicit human review.

Rule approval is not a claim of perceptual naturalness. Historical receipts are never rewritten.
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import os
import time

from whisper_review import MODEL_FILES as WHISPER_FILES, RUNTIME_VERSIONS as WHISPER_VERSIONS, resources as whisper_resources

VERSION = 'audio-gate-v1'
PROCESSING_VERSION = 'protected-pauses-v4'
IDENTITY_SCHEMA = 'audio-processing-implementation-v2'
POLICY = {'version':PROCESSING_VERSION,'sentence_ms':480,'clause_ms':320,'phrase_ms':220,
          'word_guard_ms':40,'invalid_guard_ms':120,'fade_ms':5,'minimum_cut_ms':20,
          'maximum_quiet_cores_per_pause':2,
          'language_detection':'qwen3-asr-0.6b; automatic_from_audio; language=None',
          'content_recognizers':{'Chinese':'paraformer-zh','other_supported_languages':'qwen3-asr-0.6b'},
          'untimed_languages':'preserve_all_samples; no_Chinese_word_time_edits; gate_still_required',
          'short_native_edge_languages':['Japanese'],'short_native_edge_max_seconds':30,
          'short_japanese_pause_scope':'ASR-matched original punctuation with unmodified raw/clean native word boundaries and strict dual quiet; no phrase interpolation',
          'dense_pause_baseline':'verified native punctuation target or380ms; unverified remains380ms',
          'listening':'optional_nonblocking; pause_or_missing_transcript_warnings_never_require_human_approval',
          'blocking_checks':['master_integrity_failed','content_coverage_failed'],
          'quiet_frame_ms':5,'raw_and_clean_rms_dbfs':-55,'raw_and_clean_peak_dbfs':-45,
          'maximum_endpoint_spread_ms':160,'minimum_native_views':2,
          'candidate_frame_ms':10,'candidate_relative_db':-25,'candidate_minimum_ms':200,
          'review_excess_ms':100,'maximum_leading_ms':800,'maximum_trailing_ms':600,
          'dense_window_ms':10000,'dense_minimum_count':5,'dense_excess_ms':450,
          'content_minimum':.95,'content_tail_minimum':.9,'maximum_unmatched_run':12,
          'window_contexts_seconds':[3.5,6.0],'window_maximum_seconds':30,
          'authorization':'native_positive_unmodified_words_and_matched_script_and_raw_clean_quiet',
          'human_review_binding':'audio_sha256+receipt_fingerprint+processing_fingerprint'}
_cache={}

def digest(path):
    path=Path(path);st=path.stat();key=(str(path),st.st_size,st.st_mtime_ns)
    if key not in _cache:
        h=hashlib.sha256()
        with path.open('rb') as f:
            for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
        _cache[key]=h.hexdigest()
    return _cache[key]

def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode('utf8')).hexdigest()

def resources(home):
    base=Path(home)
    return {'model':Path(os.environ.get('DIGITAL_HUMAN_ALIGNER_MODEL',str(base/'models/speech-analysis/qwen3-forced-aligner'))),
            'python_path':Path(os.environ.get('DIGITAL_HUMAN_ALIGNER_RUNTIME',str(base/'envs/aligner')))}

def identity(home):
    root=Path(__file__).parent;r=resources(home);model=r['model'];runtime=r['python_path']
    code={p:digest(root/p) for p in ('audio_gate.py','aligned_pauses.py','forced_alignment_worker.py',
                                    'audio_master.py','audio_edges.py','speech_timing.py','speech_analysis_worker.py',
                                    'tts_coverage.py','audio_cleanup.py','mossformer2_worker.py','multilingual_asr_worker.py',
                                    'multilingual_edges.py','multilingual_edge_worker.py','whisper_review.py','app.py')}
    model_files={'qwen/'+name:model/name for name in ('model.safetensors','config.json','preprocessor_config.json','tokenizer_config.json','vocab.json','merges.txt')}
    model_files.update({'asr':Path(home)/'models/speech-analysis/paraformer-zh/model.pt',
                        'vad':Path(home)/'models/speech-analysis/fsmn-vad/model.pt',
                        'mossformer2':Path(os.environ.get('DIGITAL_HUMAN_MOSSFORMER_MODEL',str(Path(home)/'models/audio-denoise/MossFormer2_SE_48K')))/'last_best_checkpoint.pt'})
    models={k:digest(p) if p.is_file() else None for k,p in model_files.items()}
    multilingual=Path(home)/'models/speech-analysis/qwen3-asr-0.6b'
    for name in ('model.safetensors','config.json','preprocessor_config.json','tokenizer_config.json','vocab.json','merges.txt','chat_template.json','generation_config.json'):
        path=multilingual/name;models['multilingual_asr/'+name]=digest(path) if path.is_file() else None
    runtime_files={name:runtime/name for name in ('qwen_asr/inference/qwen3_forced_aligner.py',
                    'qwen_asr/inference/qwen3_asr.py',
                    'qwen_asr/inference/utils.py','qwen_asr/core/transformers_backend/modeling_qwen3_asr.py',
                    'transformers/__init__.py')}
    implementation={k:digest(p) if p.is_file() else None for k,p in runtime_files.items()}
    spec=importlib.util.find_spec('jieba')
    dictionary=Path(spec.origin).parent/'dict.txt' if spec and spec.origin else None
    models['jieba_dictionary']=digest(dictionary) if dictionary and dictionary.is_file() else None
    whisper_model, whisper_runtime = whisper_resources(home)
    whisper_files = {name: whisper_model / name for name in WHISPER_FILES}
    whisper_files.update({name: whisper_runtime / f'{name}-{version}.dist-info' / 'RECORD'
                          for name, version in WHISPER_VERSIONS.items()})
    whisper = {name: digest(path) if path.is_file() else None for name, path in whisper_files.items()}
    return {'schema':IDENTITY_SCHEMA,'version':PROCESSING_VERSION,'code_sha256':code,'models_sha256':models,
            'optional_whisper_review_sha256':whisper,
            'runtime_sha256':implementation,'policy':POLICY,
            'runtime_versions':{'qwen_asr':'0.0.6','transformers':'4.57.6','funasr':'1.4.16','torch':'2.8.0+cu126'}}

def capabilities(home):
    value=identity(home)
    ready=(all(value['models_sha256'].values()) and all(value['runtime_sha256'].values())
           and value['models_sha256']['multilingual_asr/model.safetensors']=='79d6cbd4c98c7bbffe9db2edac07f56cd6637d0d5944b27f6c2b8353840323ea'
           and value['models_sha256']['qwen/model.safetensors']=='47831d0e82f96b20e9034dba01a075ee06436654719f6a68289e49f1b65ce0e7')
    return {'version':VERSION,'ready':bool(ready),'processing_version':PROCESSING_VERSION,
            'policy_fingerprint':fingerprint(value),'processing_identity':value,
            'fingerprint_schema':IDENTITY_SCHEMA,'fingerprint_derivation':'sha256(json.dumps(processing_identity,sort_keys=True).encode(utf8)); Python default JSON spaces and ensure_ascii=True',
            'request_precondition_field':'audio_processing_fingerprint',
            'review_endpoint':'POST /api/jobs/{job_id}/audio-review',
            'review_fields':['action','audio_sha256','receipt_fingerprint'],
            'review_actions':['approve','reject'],'job_review_status':'audio_review_required',
            'review_gate_status':'legacy_only','listening_required':False,'pause_warnings_block_video':False,
            'legacy_resume_endpoint':'POST /api/jobs/{job_id}/resume',
            'automatic_pass_meaning':'integrity_and_content_checks; pause_warnings_advisory; not_human_naturalness',
            'required_for_modes':['tts','pipeline','video'],
            'language_detection':'automatic_from_audio',
            'language_detection_forced_language':None,
            'pause_editing_languages':['Chinese','Japanese: matched_punctuation_and_edges_up_to30seconds'],
            'other_language_audio':'content_checked; preserve_all_samples_without_native_word_times'}

def receipt_core(gate):
    return {k:gate[k] for k in ('version','audio_sha256','script_sha256','processing_fingerprint','assessment')}

def valid_binding(gate,audio,processing_fingerprint,authorized=True):
    try:
        if gate['version']!=VERSION or gate['processing_fingerprint']!=processing_fingerprint:return False
        if gate['audio_sha256']!=digest(audio) or gate['receipt_fingerprint']!=fingerprint(receipt_core(gate)):return False
        if not authorized:return True
        if gate['status']=='passed':return gate['assessment']['automatic_status']=='passed'
        approval=gate.get('review') or {}
        return (gate['status']=='approved' and approval.get('action')=='approve'
                and all(approval.get(k)==gate[k] for k in ('audio_sha256','receipt_fingerprint','processing_fingerprint')))
    except (KeyError,ValueError,OSError,TypeError):return False

def assess(audio,text,mother,processing_fingerprint,content=None,processing_requested=True):
    import soundfile as sf
    from aligned_pauses import scan
    info=sf.info(audio);reasons=[];failures=[]
    final=mother.get('final',{})
    if final.get('sha256')!=digest(audio) or (final.get('samples') is not None and final['samples']!=info.frames):failures.append('master_integrity_failed')
    if final.get('samples') is None:reasons.append({'code':'legacy_sample_count_missing','message':'这份历史配音缺少完整的样本回执，请试听确认。'})
    if text and (not content or content.get('status')!='automated_content_passed'):failures.append('content_coverage_failed')
    if not text:reasons.append({'code':'source_transcript_missing','message':'这份配音没有对应的原文，请试听确认内容。'})
    metrics=scan(audio);decision=mother.get('decision',{});candidates=decision.get('pause_candidates',[])
    cuts=decision.get('cuts',[]);sample_rate=info.samplerate
    # Reuse source-space pause assessments through their exact kept sample map.
    uncertain=[]
    def final_seconds(source_seconds):
        point=round(source_seconds*sample_rate)
        removed=sum(max(0,min(point,c['end'])-c['start']) for c in cuts if c['start']<point)
        return round((point-removed)/sample_rate,6)
    for row in candidates:
        remaining=row['duration']-sum(max(0,min(round(row['end']*sample_rate),c['end'])-max(round(row['start']*sample_rate),c['start']))/sample_rate for c in cuts)
        target=row.get('target_s',.28);excess=remaining-target
        if remaining>=.8 or (excess>POLICY['review_excess_ms']/1000 and remaining>=.35):
            uncertain.append({'source_seconds':[row['start'],row['end']],
                              'seconds':[final_seconds(row['start']),final_seconds(row['end'])],
                              'remaining_seconds':round(remaining,6),
                              'target_seconds':target,'reason':row.get('status','unverified_pause')})
    if not candidates:
        uncertain=[{'seconds':[r['start'],r['end']],'remaining_seconds':r['duration'],'reason':'legacy_or_unprocessed_pause'}
                   for r in metrics['runs'] if r['duration']>=.6]
    if uncertain:reasons.append({'code':'unresolved_pauses','message':'部分停顿仍需要试听确认。','items':uncertain})
    dense=[]
    for start in range(max(0,int(metrics['duration'])-9)):
        local=[r for r in metrics['runs'] if r['start']<start+10 and r['end']>start]
        def reference(run):
            # A verified sentence boundary already expects480ms. Count only
            # excess beyond its frozen target, not normal sentence pacing.
            source=[row for row in candidates if row.get('boundary_verified') and
                    abs(final_seconds(row['start'])-run['start'])<=.03 and
                    abs(final_seconds(row['end'])-run['end'])<=.03]
            return max(.38,source[0].get('target_s',.38)) if source else .38
        excess=sum(max(0,r['duration']-reference(r)) for r in local)
        if len(local)>=5 and excess>=.45:dense.append({'seconds':[start,start+10],'candidate_count':len(local),'excess_seconds':round(excess,4)})
    if dense:reasons.append({'code':'dense_pause_review','message':'部分语句的停顿较密集，请重点试听这些位置。','items':dense})
    if metrics['leading_seconds']>.8:reasons.append({'code':'leading_pause','message':'配音开头等待较长，请试听确认。'})
    if metrics['trailing_seconds']>.6:reasons.append({'code':'trailing_pause','message':'配音结尾等待较长，请试听确认。'})
    automatic='failed' if failures else 'passed'
    checks={'content':content or {'status':'not_available'},'integrity':not failures,
            'pauses':{'status':'review_required' if uncertain or dense else 'passed','unresolved':uncertain,'dense':dense},
            'metrics':metrics,'failures':failures,'automatic_status':automatic,'listening_required':False,
            'warnings_are_advisory':True,
            'rule_scope':'Automated rules only; no claim of human naturalness or phonetic listening approval.'}
    gate={'version':VERSION,'audio_sha256':digest(audio),'script_sha256':hashlib.sha256(text.encode('utf8')).hexdigest(),
          'processing_fingerprint':processing_fingerprint,'assessment':checks,'status':automatic,'reasons':reasons,
          'review':None,'created_at':time.time()}
    gate['receipt_fingerprint']=fingerprint(receipt_core(gate))
    return gate

def decide(gate,action,audio_sha256,receipt_fingerprint):
    if action not in ('approve','reject'):raise ValueError('Unknown review action')
    if (audio_sha256,receipt_fingerprint)!=(gate['audio_sha256'],gate['receipt_fingerprint']):raise ValueError('Audio review identity mismatch')
    if gate.get('assessment',{}).get('automatic_status')!='review_required':raise ValueError('Only reviewable audio may be approved')
    result=dict(gate,status='approved' if action=='approve' else 'rejected')
    result['review']={k:gate[k] for k in ('audio_sha256','receipt_fingerprint','processing_fingerprint')}
    result['review'].update(action=action,reviewed_at=time.time())
    return result
