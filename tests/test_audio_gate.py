"""Real PCM plans, fail-closed bindings and API review lifecycle; no GPU inference."""
import copy,hashlib,importlib.util,json,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch,Mock
import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
import aligned_pauses as native
import audio_gate as gate

class NativePauseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.audio=self.root/'audio.wav'
        self.text='甲乙丙丁，戊己庚辛。';self.units=native.units(self.text)
        self.times=[[600,700],[800,900],[1000,1100],[1200,1300],[2800,2900],[3000,3100],[3200,3300],[3400,3500]]
        x=np.zeros(5*48000,dtype=np.float32)
        for a,b in self.times:x[a*48:b*48]=.001*np.sin(np.arange((b-a)*48)*.03)
        sf.write(self.audio,x,48000,subtype='PCM_16')
        self.prepared={'raw_sha256':gate.digest(self.audio),'clean_sha256':gate.digest(self.audio),'sample_rate':48000,'samples':len(x),
            'units':self.units,'asr_matched_units':list(range(8)),'unknown_ms':[],'timing':{},'word_boundaries':list(range(len(self.text))),
            'metrics':{'runs':[{'start':1.3,'end':2.8,'duration':1.5}]},'windows':[{'index':0}]}
        row={'index':0,'unit_indices':list(range(8)),'start_sample':0,'end_sample':len(x),
             'words':[x['text'] for x in self.units],'raw_timestamp_ms':[v for p in self.times for v in p],
             'fixed_timestamp_ms':[v for p in self.times for v in p],'modified_positions':[]}
        self.alignment={'raw_sha256':gate.digest(self.audio),'clean_sha256':gate.digest(self.audio),
                        'windows':[dict(row,variant=k) for k in ('raw','clean')]}
    def tearDown(self):self.tmp.cleanup()
    def test_actual_semantic_plan_stays_outside_very_quiet_speech(self):
        r=native.plan_cuts(self.audio,self.audio,self.text,self.prepared,self.alignment)
        self.assertEqual(len(r['cuts']),1);c=r['cuts'][0]
        self.assertAlmostEqual((c['end']-c['start'])/48000,1.18)
        for a,b in self.times:self.assertFalse(c['start']-240<b*48 and c['end']+240>a*48)
    def test_multilingual_content_without_native_times_preserves_every_sample(self):
        value={'schema':gate.IDENTITY_SCHEMA,'code_sha256':{},'policy':gate.POLICY}
        evidence={'source_sha256':gate.digest(self.audio),'word_timing_supported':False,'language':'Thai',
                  'asr':{'text':'สวัสดี','timestamp':[]}}
        output=self.root/'multilingual.wav'
        with patch.object(native,'identity',return_value=value):
            receipt=native.seal_v4(self.audio,self.audio,output,self.root/'multilingual.json','สวัสดี',evidence,self.root,value)
        a,_=sf.read(self.audio,dtype='int16');b,_=sf.read(output,dtype='int16')
        np.testing.assert_array_equal(a,b)
        self.assertEqual(receipt['decision']['cuts'],[])
        self.assertEqual(receipt['decision']['protected_ranges'],[[0,len(a)]])
        self.assertEqual(receipt['decision']['reason'],'preserved_without_native_word_timing')
    def test_native_japanese_edges_need_positive_unmodified_both_views(self):
        from multilingual_edges import plan
        prepared=copy.deepcopy(self.prepared);prepared['timing']={'language':'Japanese'}
        prepared['metrics']['runs']=[{'start':3.5,'end':5.0,'duration':1.5}]
        aligned=copy.deepcopy(self.alignment)
        result=plan(self.audio,self.audio,self.text,prepared,aligned)
        self.assertEqual(len(result['cuts']),1)
        self.assertEqual(result['cuts'][0]['end']-result['cuts'][0]['start'],round(1.02*48000))
        for c in result['cuts']:
            for a,b in result['protected_ranges']:self.assertFalse(c['start']-240<b and c['end']+240>a)
        for row in aligned['windows']:
            row['raw_timestamp_ms'][-1]=3600;row['fixed_timestamp_ms'][-1]=3600
        weak_tail=plan(self.audio,self.audio,self.text,prepared,aligned)
        self.assertEqual(len(weak_tail['cuts']),1)
        self.assertGreaterEqual(weak_tail['cuts'][0]['start']-240,3600*48+1920)
        for row in aligned['windows']:row['modified_positions']=[15]
        self.assertEqual(plan(self.audio,self.audio,self.text,prepared,aligned)['cuts'],[])
    def test_zero_or_corrected_edges_never_authorize(self):
        for zero in (False,True):
            a=copy.deepcopy(self.alignment)
            for row in a['windows']:
                if zero:row['raw_timestamp_ms'][7]=row['raw_timestamp_ms'][6]
                else:row['modified_positions']=[7]
            r=native.plan_cuts(self.audio,self.audio,self.text,self.prepared,a)
            self.assertEqual(r['cuts'],[])
    def test_japanese_punctuation_requires_both_native_views_and_asr_context(self):
        from multilingual_edges import plan
        p=copy.deepcopy(self.prepared)
        p.update(timing={'language':'Japanese'},native_pause_scope='punctuation_and_edges',asr_text=self.text)
        result=plan(self.audio,self.audio,self.text,p,self.alignment)
        self.assertEqual(len(result['cuts']),1)
        self.assertEqual(result['cuts'][0]['boundary'],'clause')
        self.assertAlmostEqual((result['cuts'][0]['end']-result['cuts'][0]['start'])/48000,1.18)
        self.assertTrue(result['pause_candidates'][0]['boundary_verified'])
        for c in result['cuts']:
            for a,b in result['protected_ranges']:self.assertFalse(c['start']-240<b and c['end']+240>a)
        p['asr_text']='甲乙错错，戊己庚辛。'
        self.assertEqual(plan(self.audio,self.audio,self.text,p,self.alignment)['cuts'],[])
        p['asr_text']=self.text
        bad=copy.deepcopy(self.alignment);bad['windows'][0]['modified_positions']=[7]
        self.assertEqual(plan(self.audio,self.audio,self.text,p,bad)['cuts'],[])
        bad=copy.deepcopy(self.alignment);bad['windows'].pop()
        with self.assertRaises(ValueError):plan(self.audio,self.audio,self.text,p,bad)
    def test_two_quiet_cores_preserve_intervening_transient_and_speech(self):
        x,r=sf.read(self.audio,dtype='int16');x[1900*48:1910*48]=300
        sf.write(self.audio,x,r,subtype='PCM_16')
        for value in (self.prepared,self.alignment):value['raw_sha256']=value['clean_sha256']=gate.digest(self.audio)
        result=native.plan_cuts(self.audio,self.audio,self.text,self.prepared,self.alignment)
        self.assertEqual(len(result['cuts']),2)
        self.assertEqual(sum(c['end']-c['start'] for c in result['cuts']),round(1.18*48000))
        for c in result['cuts']:
            self.assertFalse(c['start']-240<1910*48 and c['end']+240>1900*48)
            for a,b in self.times:self.assertFalse(c['start']-240<b*48 and c['end']+240>a*48)
    def test_uncertain_local_asr_region_is_not_cut(self):
        p=copy.deepcopy(self.prepared);p['unknown_ms']=[[1300,2800]]
        r=native.plan_cuts(self.audio,self.audio,self.text,p,self.alignment);self.assertEqual(r['cuts'],[])
    def test_wrong_native_token_or_count_is_contract_failure(self):
        for mode in ('count','word'):
            a=copy.deepcopy(self.alignment)
            if mode=='count':a['windows'][0]['raw_timestamp_ms'].pop()
            else:a['windows'][0]['words'][3]='错'
            with self.assertRaises(ValueError):native.plan_cuts(self.audio,self.audio,self.text,self.prepared,a)
    def test_original_script_disagreement_cannot_authorize(self):
        p=copy.deepcopy(self.prepared);p['asr_matched_units'].remove(3)
        self.assertEqual(native.plan_cuts(self.audio,self.audio,self.text,p,self.alignment)['cuts'],[])
    def test_numeric_letter_normalization_keeps_original_spans(self):
        u=native.units('GDP为3%，100元。')
        self.assertEqual(''.join(v['text'] for v in u),'gdp为百分之三一百元')
        self.assertEqual({tuple(v['source_chars']) for v in u[4:8]},{(4,6)})
    def test_actual_seal_maps_samples_and_preserves_all_word_pcm(self):
        value={'schema':gate.IDENTITY_SCHEMA,'code_sha256':{},'policy':gate.POLICY};alignment=copy.deepcopy(self.alignment);alignment['processing_identity']=value
        def worker(command,**kwargs):
            path=Path(command[command.index('--output')+1]);path.write_text(json.dumps(alignment))
        out=self.root/'out.wav'
        with patch.object(native,'prepare',return_value=copy.deepcopy(self.prepared)),patch.object(native,'identity',return_value=value),patch.object(native.subprocess,'run',side_effect=worker):
            r=native.seal_v4(self.audio,self.audio,out,self.root/'manifest.json',self.text,{},self.root,value)
        a,_=sf.read(self.audio,dtype='int16');b,_=sf.read(out,dtype='int16')
        self.assertEqual(len(b),len(a)-sum(c['end']-c['start'] for c in r['decision']['cuts']))
        self.assertEqual(r['fade_rule']['version'],'internal-kept-block-joins-v1')
        self.assertFalse(r['fade_rule']['first_output_block_fade_in'])
        self.assertFalse(r['fade_rule']['last_output_block_fade_out'])
        self.assertEqual(len(r['output_fades']),2*len(r['decision']['cuts']))
        for s,e in r['decision']['protected_ranges']:
            k=next(k for k in r['sample_map'] if k['source_start']<=s and e<=k['source_end'])
            pos=k['output_start']+s-k['source_start'];np.testing.assert_array_equal(a[s:e],b[pos:pos+e-s])

class GateBindingTests(unittest.TestCase):
    def test_dense_pauses_respect_verified_sentence_pacing_but_keep_real_excess(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'a.wav';sf.write(p,np.ones(12*48000)*.1,48000,subtype='PCM_16')
            runs=[{'start':i*2+1,'end':i*2+1.48,'duration':.48} for i in range(5)]
            candidates=[dict(r,target_s=.48,boundary_verified=True,status='within_reference') for r in runs]
            mother={'final':{'sha256':gate.digest(p),'samples':12*48000},'decision':{'cuts':[],'pause_candidates':candidates}}
            metrics={'duration':12,'runs':runs,'leading_seconds':0,'trailing_seconds':0}
            with patch.object(native,'scan',return_value=metrics):
                passed=gate.assess(p,'甲',mother,'f'*64,{'status':'automated_content_passed'})
                self.assertEqual(passed['status'],'passed')
                for row in candidates:row.pop('boundary_verified')
                advised=gate.assess(p,'甲',mother,'f'*64,{'status':'automated_content_passed'})
                self.assertEqual(advised['status'],'passed')
                self.assertIn('dense_pause_review',[r['code'] for r in advised['reasons']])
            for row in runs:row.update(duration=.9,end=row['start']+.9)
            for row in candidates:row.update(duration=.9,end=row['start']+.9,boundary_verified=True)
            with patch.object(native,'scan',return_value=metrics):
                bad=gate.assess(p,'甲',mother,'f'*64,{'status':'automated_content_passed'})
                self.assertEqual(bad['status'],'passed')
                self.assertTrue(bad['assessment']['warnings_are_advisory'])
    def test_binding_status_forgery_wrong_sha_and_mutated_assessment_fail(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'a.wav';sf.write(p,np.sin(np.arange(48000)*.03)*.1,48000,subtype='PCM_16')
            mother={'final':{'sha256':gate.digest(p),'samples':48000},'decision':{'cuts':[]}}
            passed=gate.assess(p,'甲',mother,'f'*64,{'status':'automated_content_passed'})
            self.assertEqual(passed['status'],'passed');self.assertTrue(gate.valid_binding(passed,p,'f'*64))
            pending=gate.assess(p,'',mother,'f'*64)
            self.assertEqual(pending['status'],'passed')
            self.assertFalse(pending['assessment']['listening_required'])
            self.assertTrue(pending['reasons'])
            # Historical review receipts remain verifiable; new warnings pass.
            pending['status']='review_required';pending['assessment']['automatic_status']='review_required'
            pending['receipt_fingerprint']=gate.fingerprint(gate.receipt_core(pending))
            forged=copy.deepcopy(pending);forged['status']='passed';self.assertFalse(gate.valid_binding(forged,p,'f'*64))
            approved=gate.decide(pending,'approve',pending['audio_sha256'],pending['receipt_fingerprint'])
            self.assertTrue(gate.valid_binding(approved,p,'f'*64));self.assertFalse(gate.valid_binding(approved,p,'0'*64))
            approved['assessment']['metrics']['duration']=900
            self.assertFalse(gate.valid_binding(approved,p,'f'*64))
            with self.assertRaises(ValueError):gate.decide(pending,'approve','0'*64,pending['receipt_fingerprint'])
    def test_severe_integrity_failure_cannot_be_manually_approved(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'a.wav';sf.write(p,np.ones(4800)*.1,48000,subtype='PCM_16')
            result=gate.assess(p,'甲',{'final':{'sha256':'0'*64,'samples':4800}},'f'*64,{'status':'automated_content_passed'})
            self.assertEqual(result['status'],'failed')
            with self.assertRaises(ValueError):gate.decide(result,'approve',result['audio_sha256'],result['receipt_fingerprint'])

class GateApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':str(self.root),'DIGITAL_HUMAN_JOB_RECOVERY':str(self.root/'recovery')}):
            spec=importlib.util.spec_from_file_location('gate_api_test_'+self.root.name,ROOT/'app.py');self.m=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.m)
        self.client=TestClient(self.m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234))
        self.wav=self.root/'a.wav';sf.write(self.wav,np.sin(np.arange(48000)*.03)*.1,48000,subtype='PCM_16')
    def tearDown(self):self.client.close();self.tmp.cleanup()
    def pending(self):
        with patch.object(self.m,'_launch_job'):
            r=self.client.post('/api/jobs',data={'mode':'video'},files={'audio':('a.wav',self.wav.read_bytes(),'audio/wav'),'video':('v.mp4',b'video fixture','video/mp4')})
        self.assertEqual(r.status_code,202,r.text);job=self.m.jobs[r.json()['id']]
        assess=self.m.assess_audio_gate
        def legacy(*args,**kwargs):
            result=assess(*args,**kwargs)
            result['status']='review_required';result['assessment']['automatic_status']='review_required'
            result['receipt_fingerprint']=gate.fingerprint(gate.receipt_core(result))
            return result
        with patch.object(self.m,'assess_audio_gate',side_effect=legacy),patch.object(self.m,'_prepare_video',side_effect=lambda i,p:p),patch.object(self.m,'_render_video') as render,patch.object(self.m,'_compose'):
            self.m._work(job['id']);render.assert_not_called()
        self.assertEqual(job['status'],'audio_review_required',job.get('error'));self.assertIsNone(self.m.active_job)
        return job
    def body(self,job,action='approve'):
        g=job['audio_gate'];return {'action':action,'audio_sha256':g['audio_sha256'],'receipt_fingerprint':g['receipt_fingerprint']}
    def test_pending_persists_artifacts_and_cannot_be_reused_without_review(self):
        j=self.pending();id=j['id']
        public=self.client.get(f'/api/jobs/{id}').json()
        self.assertEqual(set(public['artifacts']),{'audio'})
        self.assertIn('audio_gate',public['diagnostics'])
        self.assertEqual(public['next_action']['type'],'resume_legacy')
        self.assertEqual(public['next_action']['review_url'],'/?job='+id)
        self.assertEqual(self.client.get('/api/config').json()['job_outputs']['version'],'media-only-v2')
        self.assertEqual(self.client.get(f'/api/jobs/{id}/files/final_audio').status_code,200)
        self.assertEqual(self.client.get(f'/api/jobs/{id}/files/audio_gate').status_code,200)
        denied=self.client.post('/api/jobs',data={'mode':'video','source_audio_job_id':id,'avatar_id':'x'})
        self.assertEqual(denied.status_code,409)
        self.m.jobs.clear();self.m._restore_jobs();self.assertEqual(self.m.jobs[id]['status'],'audio_review_required')
    def test_wrong_review_identity_never_resumes(self):
        j=self.pending();body=self.body(j);body['audio_sha256']='0'*64
        with patch.object(self.m,'_launch_job') as launch:
            r=self.client.post(f"/api/jobs/{j['id']}/audio-review",json=body);launch.assert_not_called()
        self.assertEqual(r.status_code,409);self.assertEqual(r.json()['detail']['code'],'audio_review_identity_mismatch')
    def test_changed_audio_and_stale_processing_block_approval(self):
        j=self.pending();body=self.body(j)
        with patch.object(self.m,'audio_capabilities',return_value={'processing_fingerprint':'0'*64}),patch.object(self.m,'_launch_job') as launch:
            r=self.client.post(f"/api/jobs/{j['id']}/audio-review",json=body);launch.assert_not_called()
        self.assertEqual(r.status_code,409)
        sf.write(j['files']['final_audio'],np.ones(48000)*.1,48000,subtype='PCM_16')
        with patch.object(self.m,'_launch_job') as launch:
            r=self.client.post(f"/api/jobs/{j['id']}/audio-review",json=body);launch.assert_not_called()
        self.assertEqual(r.status_code,409);self.assertEqual(j['status'],'audio_review_required')
    def test_picture_reuse_cannot_skip_failed_integrity(self):
        j=self.pending();j['picture_reuse']={'path':str(self.root/'fixture.mp4')}
        sf.write(j['files']['final_audio'],np.ones(48000)*.1,48000,subtype='PCM_16')
        with patch.object(self.m,'_render_video') as render,patch.object(self.m,'finish_generated_picture') as finish,patch.object(self.m,'_compose'):
            self.m._work(j['id']);render.assert_not_called();finish.assert_not_called()
        self.assertEqual(j['status'],'failed')

    def test_new_warning_only_audio_continues_without_listening_or_approval(self):
        with patch.object(self.m,'_launch_job'):
            r=self.client.post('/api/jobs',data={'mode':'video'},files={'audio':('a.wav',self.wav.read_bytes(),'audio/wav'),'video':('v.mp4',b'video fixture','video/mp4')})
        j=self.m.jobs[r.json()['id']]
        with patch.object(self.m,'_prepare_video',side_effect=lambda i,p:p),patch.object(self.m,'_render_video',side_effect=RuntimeError('automatic_renderer_called')) as render,patch.object(self.m,'_compose'):
            self.m._work(j['id']);render.assert_called_once()
        self.assertEqual(j['audio_gate']['status'],'passed')
        self.assertIsNone(j['audio_gate']['review'])
        self.assertFalse(j['audio_gate']['assessment']['listening_required'])
        self.assertIn('automatic_renderer_called',j['error'])

    def test_legacy_resume_retains_audio_and_old_receipt_without_human_approval(self):
        j=self.pending();old=copy.deepcopy(j['audio_gate']);audio_sha=self.m._sha256_file(Path(j['files']['final_audio']))
        cap=self.m.audio_capabilities(self.m.HOME)
        with patch.object(self.m,'audio_capabilities',return_value={**cap,'ready':True}),patch.object(self.m,'_launch_job') as launch:
            r=self.client.post(f"/api/jobs/{j['id']}/resume");self.assertEqual(r.status_code,200,r.text)
            again=self.client.post(f"/api/jobs/{j['id']}/resume");self.assertEqual(again.status_code,200)
            launch.assert_called_once()
        with patch.object(self.m,'_prepare_video',side_effect=lambda i,p:p),patch.object(self.m,'_render_video',side_effect=RuntimeError('resumed_renderer_called')) as render,patch.object(self.m,'_compose'),patch.object(self.m,'_run',side_effect=AssertionError('No new TTS')):
            self.m._work(j['id']);render.assert_called_once()
        self.assertEqual(j['audio_gate']['status'],'passed');self.assertIsNone(j['audio_gate']['review'])
        self.assertEqual(j['audio_gate_history'],[old])
        self.assertEqual(json.loads(Path(j['files']['previous_audio_gate']).read_text()),old)
        archive=self.client.get(f"/api/jobs/{j['id']}/files/previous_audio_gate")
        self.assertEqual(archive.json(),old)
        self.assertEqual(archive.headers['content-type'],'application/json')
        self.assertEqual(self.m._sha256_file(Path(j['files']['final_audio'])),audio_sha)
        self.assertFalse(j['audio_processing_context']['audio_reprocessed'])
        self.assertFalse(j['automatic_resume']['human_approval_performed'])

    def test_legacy_resume_blocks_tampered_audio(self):
        j=self.pending();Path(j['files']['final_audio']).write_bytes(b'tampered')
        with patch.object(self.m,'_launch_job') as launch:
            r=self.client.post(f"/api/jobs/{j['id']}/resume");self.assertEqual(r.status_code,409);launch.assert_not_called()
    def test_inherited_gate_retains_old_master_and_records_new_verifier(self):
        j=self.pending();body=self.body(j)
        with patch.object(self.m,'_launch_job'):
            self.assertEqual(self.client.post(f"/api/jobs/{j['id']}/audio-review",json=body).status_code,200)
        j['audio_master']['inputs']={'processing_fingerprint':'a'*64,'processing_fingerprint_schema':'historical-fixture-v1'}
        gate=self.m._audio_gate_for(j['id'],Path(j['files']['final_audio']))
        self.assertEqual(gate['master_processing_fingerprint'],'a'*64)
        self.assertEqual(j['audio_processing_context']['gate_processing_fingerprint'],j['audio_processing_fingerprint'])
        self.assertFalse(j['audio_processing_context']['audio_reprocessed'])
        self.assertTrue(j['audio_processing_fingerprint_verified'])
    def test_approval_resumes_same_job_once_and_no_tts(self):
        j=self.pending();body=self.body(j)
        with patch.object(self.m,'_launch_job') as launch:
            r=self.client.post(f"/api/jobs/{j['id']}/audio-review",json=body);self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.json()['status'],'queued');self.assertEqual(r.json()['audio_gate']['status'],'approved')
            again=self.client.post(f"/api/jobs/{j['id']}/audio-review",json=body);self.assertEqual(again.status_code,200);launch.assert_called_once()
        with patch.object(self.m,'_prepare_video',side_effect=lambda i,p:p),patch.object(self.m,'_render_video',side_effect=RuntimeError('approved_renderer_called')) as render,patch.object(self.m,'_compose'):
            self.m._work(j['id']);render.assert_called_once()
        self.assertIn('approved_renderer_called',j['error']);self.assertTrue(j['resume_from_audio_gate'])
    def test_reject_keeps_audio_and_never_resumes(self):
        j=self.pending()
        with patch.object(self.m,'_launch_job') as launch:
            r=self.client.post(f"/api/jobs/{j['id']}/audio-review",json=self.body(j,'reject'));launch.assert_not_called()
        self.assertEqual(r.json()['status'],'failed');self.assertEqual(r.json()['audio_gate']['status'],'rejected')
        self.assertEqual(self.client.get(f"/api/jobs/{j['id']}/files/audio").status_code,200)
    def test_processing_precondition_applies_to_uploaded_video_path(self):
        r=self.client.post('/api/jobs',data={'mode':'video','audio_processing_fingerprint':'0'*64})
        self.assertEqual(r.status_code,409);self.assertEqual(r.json()['detail']['code'],'audio_processing_fingerprint_mismatch')

    def test_failed_recognition_can_be_rechecked_without_tts_or_rewriting_source(self):
        old_id='e'*32;text='泣いてもいいよ。そばにいるから。'
        original=self.m.TEMP_DIR/f'{old_id}_speech.wav';original.write_bytes(self.wav.read_bytes())
        (self.m.TEMP_DIR/f'{old_id}_text.txt').write_text(text,encoding='utf8')
        old={'id':old_id,'status':'failed','mode':'pipeline','created_at':1,'voice_id':None,
             'audio_cleanup':{'output_sha256':self.m._sha256_file(original)},
             'original_generated_audio':str(original),'files':{'original_audio':str(original),'cleaned_audio':str(original)},
             'tts_content':{'status':'quality_failed'},'tts_recipe':{'termination_verified':True,'version':'voxcpm2-semantic-segments-v4',
             'segmentation':'sentences','seed':42,'inference_timesteps':10,'conditioning':'unconditioned',
             'output_sha256':self.m._sha256_file(original)}}
        self.m.jobs[old_id]=copy.deepcopy(old);self.m._persist(self.m.jobs[old_id]);old=copy.deepcopy(self.m.jobs[old_id])
        actual=self.m.audio_capabilities(self.m.HOME)
        with patch.object(self.m,'audio_capabilities',return_value={**actual,'ready':True}),patch.object(self.m,'_launch_job'):
            response=self.client.post('/api/jobs',data={'mode':'tts','source_audio_job_id':old_id})
        self.assertEqual(response.status_code,202,response.text);job=self.m.jobs[response.json()['id']]
        evidence={'source_sha256':self.m._sha256_file(original),'asr':{'text':text,'timestamp':[]},'word_timing_supported':False,'language':'Japanese'}
        with patch.object(self.m,'analyze_speech',return_value=evidence),patch.object(self.m,'_run',side_effect=AssertionError('No TTS')),patch.object(self.m,'_compose',side_effect=AssertionError('No renderer')):
            self.m._work(job['id'])
        self.assertEqual(job['status'],'completed',job.get('error'))
        self.assertEqual(job['audio_gate']['status'],'passed')
        self.assertEqual(self.m.jobs[old_id],old)
        denied=self.client.post('/api/jobs',data={'mode':'video','source_audio_job_id':old_id})
        self.assertEqual(denied.status_code,409)
        original.write_bytes(b'changed source')
        with patch.object(self.m,'audio_capabilities',return_value={**actual,'ready':True}),patch.object(self.m,'_launch_job') as launch:
            denied=self.client.post('/api/jobs',data={'mode':'tts','source_audio_job_id':old_id});launch.assert_not_called()
        self.assertEqual(denied.status_code,409)

if __name__=='__main__':unittest.main()
