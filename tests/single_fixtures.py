"""Content recognizer fixture for CPU API tests; inference remains explicitly mocked."""
import soundfile as sf
import hashlib,json
from semantic_tts import RECIPE_VERSION,VERSION,plan_segments,fingerprint,policy_manifest

def configure(app):
    original=app.audio_capabilities
    app.audio_capabilities=lambda home:{**original(home),'ready':True}
    def analyze(source,*args):
        text=app.TEMP_DIR/(source.name.split('_',1)[0]+'_text.txt')
        info=sf.info(source)
        return {'source_sha256':app._sha256_file(source),'samples':info.frames,'sample_rate':info.samplerate,
                'asr':{'text':text.read_text(encoding='utf8'),'timestamp':[]},'vad_ms':[]}
    app.analyze_speech=analyze

def consent_fixture(app):
    """Codec-only tests explicitly approve their exact synthetic audio; gate API has separate tests."""
    original=app._audio_gate_for
    def accept(job_id,audio):
        gate=original(job_id,audio)
        if gate['status']=='review_required':
            gate=app.decide_audio_review(gate,'approve',gate['audio_sha256'],gate['receipt_fingerprint'])
            app._store_audio_gate(job_id,gate)
        return gate
    app._audio_gate_for=accept

def recipe(app):
    job=app.active_job;output=app.TEMP_DIR/f'{job}_speech.wav'
    text=(app.TEMP_DIR/f'{job}_text.txt').read_text(encoding='utf8');plan=plan_segments(text)
    manifest=output.with_suffix('.manifest.json')
    if manifest.exists():
        result=json.loads(manifest.read_text(encoding='utf8'))
    else:
        assert len(plan)==1,'Multi-segment fixtures must use the real assembler'
        wave,rate=sf.read(output,dtype='int16');pcm=hashlib.sha256(wave.astype('<i2').tobytes()).hexdigest()
        result={'segment_count':1,'generation_calls':1,'concat_performed':False,'sample_rate':rate,'samples':len(wave),
                'segment_max_chars':500,'segmentation_plan_fingerprint':fingerprint(plan),'assembled_pcm_sha256':pcm,
                'segments':[dict(plan[0],call_index=0,generation_calls=1,start_sample=0,end_sample=len(wave),samples=len(wave),pcm_sha256=pcm)]}
    return {**result,'version':RECIPE_VERSION,'generation_version':VERSION,'segmentation':'sentences',
            'text_sha256':hashlib.sha256(text.encode('utf8')).hexdigest(),
            'generation_checks':[{'segment_index':p['index'],'text_sha256':p['text_sha256']} for p in plan],
            'generation_implementation':policy_manifest(app.PROJECT_DIR,app.MODEL_DIR),
            'generation_fingerprint':app.tts_generation_fingerprint_for(app.PROJECT_DIR,app.MODEL_DIR)}
