"""Public API + actual media adapters; only GPU inference is replaced by fixtures."""
import copy, hashlib, importlib.util, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
import av_sync
from video_delivery import digest, pack_generated_video, prepare_renderer_audio, inspect_delivery


class SyncTests(unittest.TestCase):
    def test_global_baseline_follows_actual_fps_for_unknown_and_changed_profiles(self):
        import math
        from fractions import Fraction
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);a=p/'master.wav';sf.write(a,np.ones(17777,dtype='int16')*1000,48000,subtype='PCM_16')
            for rate in ('24','25','30','60','30000/1001'):
                v=p/(rate.replace('/','_')+'.mp4');subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=64x64:r='+rate,'-t','1','-c:v','libx264','-threads','1',str(v)],check=True)
                for voice in (None,'new-profile'):
                    r=av_sync.receipt_for('video',voice,'new-avatar')
                    self.assertEqual(r['requested_audio_delay_ms'],-66)
                    tag=rate.replace('/','_')+str(voice)
                    _,_,done=av_sync.finalize(v,a,p/(tag+'.mp4'),p/(tag+'.wav'),r)
                    expected=math.ceil(Fraction(66,1000)*Fraction(rate))
                    self.assertEqual(done['video_leading_frames'],expected)
                    self.assertAlmostEqual(done['audio_delay_ms'],-float(expected/Fraction(rate))*1000)
                    self.assertEqual(done['audio_leading_samples'],0)
                    self.assertEqual(done['speech_trimmed_samples'],0)

    def test_rules_are_deterministic_and_fingerprint_changes(self):
        rules=[{'id':'voice','priority':0,'match':{'voice_id':'v'},'audio_delay_ms':0},
               {'id':'pair','priority':0,'match':{'voice_id':'v','avatar_id':'a'},'audio_delay_ms':-100},
               {'id':'override','priority':10,'match':{'avatar_id':'a'},'audio_delay_ms':200}]
        policy={**av_sync.POLICY,'rules':rules}
        r=av_sync.receipt_for('video','v','a',policy)
        self.assertEqual(r['requested_audio_delay_ms'],200)
        self.assertEqual(r['plan']['rule_id'],'override')
        self.assertEqual(r['policy_fingerprint'],av_sync.receipt_for('video','v','a',{**policy,'rules':rules[::-1]})['policy_fingerprint'])
        self.assertEqual(av_sync.receipt_for('video','v','a',{**policy,'rules':rules[:2]})['requested_audio_delay_ms'],-100)
        self.assertEqual(av_sync.receipt_for('video','v','b',policy)['requested_audio_delay_ms'],0)
        self.assertEqual(av_sync.receipt_for('video',None,'b',policy)['requested_audio_delay_ms'],-66)
        self.assertEqual(av_sync.receipt_for('tts','v','a',policy)['requested_audio_delay_ms'],0)
        self.assertNotEqual(r['policy_fingerprint'],av_sync.receipt_for('video','v','a')['policy_fingerprint'])
        av_sync.validate_plan(json.loads(json.dumps(r)))
        r['plan']['requested_audio_delay_ms']=300
        with self.assertRaisesRegex(ValueError,'Frozen'):av_sync.validate_plan(r)
        for value in [True,501,-501,'100',100.0,float('nan'),float('inf'),-float('inf')]:
            with self.assertRaises(ValueError):av_sync.normalize_policy({**av_sync.POLICY,'audio_delay_ms':value})
            from av_sync_media import prepare_timeline
            with self.assertRaises(ValueError):prepare_timeline('missing.mp4','missing.wav','out.mp4','out.wav',value)
        for invalid in [None,[],{**av_sync.POLICY,'rules':None},{**av_sync.POLICY,'rules':[False]},
                        {**av_sync.POLICY,'rules':[rules[0],rules[0]]},
                        {**av_sync.POLICY,'rules':[rules[0],{'id':'overlap','priority':0,'match':{'avatar_id':'a'},'audio_delay_ms':100}]}]:
            with self.assertRaises(ValueError):av_sync.normalize_policy(invalid)

    def test_public_api_all_paths_freeze_identity_and_execute_once(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':d,'DIGITAL_HUMAN_JOB_RECOVERY':d+'/recovery'}):
                spec=importlib.util.spec_from_file_location('sync_v2_app',ROOT/'app.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);__import__('single_fixtures').configure(m);__import__('single_fixtures').consent_fixture(m)
            template=root/'template.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=64x64:rate=30',
                            '-t','1.5','-c:v','libx264','-threads','1',str(template)],check=True)
            wave=(np.sin(np.arange(17777)*.05)*6000).astype('int16')
            reference=root/'reference.wav';sf.write(reference,wave,48000,subtype='PCM_16')
            bound=['voice-a']
            def get(collection,key,*args,**kwargs):
                return ({'name':key,'default_voice_id':bound[0],'transcript':'参考。'},root)
            def snapshot(collection,key,path):
                shutil.copyfile(reference if collection=='voices' else template,path)
                return get(collection,key)[0]
            m.profiles.get=get;m.profiles.snapshot=snapshot
            policy_path=root/'remote-access/av-sync-policy.json';policy_path.parent.mkdir(exist_ok=True)
            policy_path.write_text(json.dumps({**av_sync.POLICY,'audio_delay_ms':100}))
            client=TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234))
            def generate(job,command,timeout):
                out=m.TEMP_DIR/f'{job}_speech.wav';sf.write(out,wave,48000,subtype='PCM_16')
                out.with_suffix('.tts-recipe.json').write_text(json.dumps({**__import__('single_fixtures').recipe(m),'seed':42,'inference_timesteps':10,'output_sha256':digest(out)}))
            def clean(source,target):shutil.copyfile(source,target);return {'method':'fixture'}
            def render(job,audio,video):
                m.jobs[job]['video_audio_provenance']={'submitted_sha256':digest(audio)}
                return template
            def accept(data,files=None):
                with patch.object(m,'_launch_job'),patch.object(m,'_model_ready',return_value=True):
                    response=client.post('/api/jobs',data=data,files=files)
                self.assertEqual(response.status_code,202,response.text)
                return m.jobs[response.json()['id']]
            def execute(job):
                before=copy.deepcopy(job['av_sync']['plan'])
                with patch.object(m,'_run',side_effect=generate),patch.object(m,'_compose'),patch.object(m,'_prepare_video',side_effect=lambda i,p:p), \
                     patch.object(m,'clean_complete_audio',side_effect=clean),patch.object(m,'_render_video',side_effect=render):m._work(job['id'])
                self.assertEqual(job['status'],'completed',job.get('error'))
                self.assertEqual(job['av_sync']['plan'],before)
                if job['mode']!='tts':
                    self.assertEqual(job['video_delivery']['status'],'ready',job['video_delivery'])
                    self.assertEqual(job['av_sync']['plan_fingerprint'],job['video_delivery']['av_sync']['plan_fingerprint'])
                return job
            try:
                base={'mode':'pipeline','text':'自然朗读。','avatar_id':'avatar-new','audio_processing':'off','delivery':'video-only'}
                a=execute(accept(base));self.assertEqual(a['av_sync']['audio_delay_ms'],100)
                self.assertEqual(a['voice_id'],'voice-a');self.assertEqual(a['av_sync']['audio_leading_samples'],4800)
                master=Path(a['files']['final_audio']);original=digest(master)
                bound[0]='voice-b'
                reuse={'mode':'video','source_audio_job_id':a['id'],'avatar_id':'other-avatar','delivery':'video-only'}
                b=accept(reuse)
                self.assertEqual(b['voice_id'],'voice-a')
                self.assertEqual(b['voice_identity']['reference_sha256'],digest(reference))
                policy_path=root/'remote-access/av-sync-policy.json';policy_path.parent.mkdir(exist_ok=True)
                policy_path.write_text(json.dumps({**av_sync.POLICY,'audio_delay_ms':-100}))
                execute(b) # accepted +100 survives a policy update before execution
                self.assertEqual(b['av_sync']['audio_delay_ms'],100)
                self.assertEqual(b['av_sync']['audio_leading_samples'],4800)
                self.assertEqual(digest(master),original)
                self.assertEqual(sf.info(b['files']['final_audio']).frames,len(wave))
                stale=client.post('/api/jobs',data={**reuse,'av_sync_policy_fingerprint':a['av_sync']['policy_fingerprint']})
                self.assertEqual(stale.status_code,409)
                # Reuse already calibrated VIDEO source, always its canonical final_audio.
                c=execute(accept({**reuse,'source_audio_job_id':b['id']}))
                self.assertEqual(c['av_sync']['audio_delay_ms'],-100)
                self.assertEqual(c['av_sync']['video_leading_frames'],3)
                self.assertEqual(sf.info(c['files']['final_audio']).frames,len(wave))
                policy_path.write_text(json.dumps({**av_sync.POLICY,'audio_delay_ms':100}))
                upload=execute(accept({'mode':'video','avatar_id':'avatar-new','voice_id':'pretend','delivery':'video-only'},
                                      {'audio':('input.wav',reference.read_bytes(),'audio/wav')}))
                self.assertEqual(upload['voice_identity']['status'],'unknown');self.assertIsNone(upload['voice_id'])
                self.assertEqual(upload['av_sync']['audio_delay_ms'],100)
                changed=execute(accept(base));self.assertEqual(changed['voice_id'],'voice-b')
                self.assertEqual(changed['av_sync']['audio_delay_ms'],100)
                zero={**av_sync.POLICY,'audio_delay_ms':0};policy_path.write_text(json.dumps(zero))
                off=execute(accept({**reuse,'source_audio_job_id':a['id']}));self.assertFalse(off['av_sync']['applied'])
                self.assertEqual(off['av_sync']['master_sample_map'],{'source':[0,len(wave)],'delivery':[0,len(wave)]})
                self.assertEqual(off['av_sync']['delivery_audio_samples'],len(wave))
                tts=execute(accept({'mode':'tts','text':'配音。','voice_id':'voice-b','audio_processing':'off'}))
                self.assertEqual(tts['av_sync']['reason'],'tts_only');self.assertEqual(sf.info(tts['files']['final_audio']).frames,len(wave))
                with self.assertRaisesRegex(ValueError,'already applied'):
                    av_sync.finalize(template,master,root/'double.mp4',root/'double.wav',a['av_sync'])
                saved=copy.deepcopy(a['av_sync']);m.jobs.clear();m._restore_jobs()
                self.assertEqual(m.jobs[a['id']]['av_sync'],saved)
                self.assertEqual(digest(master),original)
                pending=accept(reuse);frozen=copy.deepcopy(pending['av_sync'])
                policy_path.write_text(json.dumps(av_sync.POLICY))
                m.jobs.clear();m.active_job=None;m._restore_jobs()
                self.assertEqual(m.jobs[pending['id']]['status'],'failed')
                self.assertEqual(m.jobs[pending['id']]['av_sync'],frozen)
            finally:client.close()

    def test_missing_real_tail_fails_in_media_adapter(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);v=root/'short.mp4';a=root/'master.wav'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=64x64:r=30','-frames:v','30','-c:v','libx264','-threads','1',str(v)],check=True)
            sf.write(a,np.ones(48000,dtype='int16')*1000,48000,subtype='PCM_16')
            receipt=av_sync.receipt_for('video',None,'new',{**av_sync.POLICY,'audio_delay_ms':100})
            with self.assertRaisesRegex(ValueError,'renderer_missing_sync_frames'):
                av_sync.finalize(v,a,root/'bad.mp4',root/'bad.wav',receipt)
            self.assertEqual(sorted(p.name for p in root.iterdir()),['master.wav','short.mp4'])

    def test_fractional_frame_offsets_and_exact_sample_map(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);v=p/'generated.mp4';a=p/'master.wav'
            source=(np.sin(np.arange(17777)*.03)*7000).astype('int16')
            sf.write(a,source,48000,subtype='PCM_16')
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=64x64:r=30000/1001',
                            '-t','1.5','-c:v','libx264','-threads','1',str(v)],check=True)
            for delay in (137,-50,500,-500):
                with self.subTest(delay=delay):
                    receipt=av_sync.receipt_for('video',None,'a',{**av_sync.POLICY,'audio_delay_ms':delay})
                    out, wav, done=av_sync.finalize(v,a,p/f'{delay}.mp4',p/f'{delay}.wav',receipt)
                    done['master_sha256']=digest(a)
                    proof=inspect_delivery(out,a,wav,{'status':'generated_context_trimmed'},done,{},
                                           expected_master_sha256=digest(a),require_encode_reference=True)
                    self.assertEqual(proof['status'],'ready',proof)
                    samples,_=sf.read(wav,dtype='int16');start,end=done['master_sample_map']['delivery']
                    self.assertTrue(np.array_equal(samples[start:end],source))
                    self.assertFalse(np.any(samples[:start]));self.assertFalse(np.any(samples[end:]))
                    self.assertEqual(done['cloned_tail_frames'],0)
                    self.assertEqual(done['audio_clock_error_samples'],0)


if __name__=='__main__':unittest.main(verbosity=2)
