"""Actual API, real FFmpeg, original PCM; any GPU operation is a test failure."""
import importlib.util,json,os,shutil,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch,Mock
import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from video_delivery import digest
import av_sync

class PictureTests(unittest.TestCase):
    def test_recalibrate_picture_strips_old_padding_ignores_old_audio_and_never_renders(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':d}):
                spec=importlib.util.spec_from_file_location('picture_app',ROOT/'app.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);__import__('single_fixtures').consent_fixture(m)
            import subprocess
            video=root/'generated.mp4';subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=64x64:r=30',
                '-t','1.7','-c:v','libx264','-threads','1',str(video)],check=True)
            master=m.TEMP_DIR/'canonical.wav';x=(np.sin(np.arange(18080)*.04)*6000).astype('int16');sf.write(master,x,16000,subtype='PCM_16')
            source_id='a'*32
            source={'id':source_id,'mode':'tts','status':'completed','voice_id':'voice','voice_name':'voice',
                    'files':{'final_audio':str(master)},'audio_master':{'sealed':True,'fingerprint':'source-fingerprint','final':{'sha256':digest(master)}},
                    'tts_recipe':{'version':'historical-v2','segmentation':'sentences'}}
            m.jobs[source_id]=source;m._persist(source)
            def snapshot(collection,key,path):shutil.copyfile(video,path);return {'name':key}
            m.profiles.get=Mock(return_value=({'name':'avatar'},root));m.profiles.snapshot=snapshot
            policy_path=root/'remote-access/av-sync-policy.json';policy_path.parent.mkdir(exist_ok=True)
            policy_path.write_text(json.dumps({**av_sync.POLICY,'audio_delay_ms':100}))
            client=TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234))
            def accept(data):
                with patch.object(m,'_launch_job'):
                    r=client.post('/api/jobs',data=data)
                self.assertEqual(r.status_code,202,r.text);return m.jobs[r.json()['id']]
            def render(id,a,v):m.jobs[id]['video_audio_provenance']={'submitted_sha256':digest(a)};return video
            try:
                self.assertTrue(client.get('/api/config').json()['video_delivery']['picture_reuse_supported'])
                base={'mode':'video','source_audio_job_id':source_id,'avatar_id':'avatar','delivery':'video-only'}
                first=accept(base)
                with patch.object(m,'_prepare_video',side_effect=lambda i,p:p),patch.object(m,'_render_video',side_effect=render),patch.object(m,'_compose'):
                    m._work(first['id'])
                self.assertEqual(first['status'],'completed',first.get('error'));self.assertEqual(first['av_sync']['audio_delay_ms'],100)
                policy_path.write_text(json.dumps({**av_sync.POLICY,'rules':[{'id':'measured','priority':100,'match':{'voice_id':'voice','avatar_id':'avatar'},'audio_delay_ms':-66}]}))
                m.profiles.get=Mock(side_effect=AssertionError('Cannot read mutable profile for frozen picture'))
                m.profiles.snapshot=Mock(side_effect=AssertionError('Cannot re-snapshot avatar'))
                expected_frames=None
                done=first
                for _ in range(2):
                    previous=done
                    done=accept({k:v for k,v in dict(base,source_video_job_id=previous['id']).items() if k!='avatar_id'})
                    with patch.object(m,'_compose',side_effect=AssertionError('No GPU engine operations')), \
                         patch.object(m,'_render_video',side_effect=AssertionError('No GPU rendering')), \
                         patch.object(m,'_prepare_video',side_effect=AssertionError('Do not alter source clock')):
                        m._work(done['id'])
                    self.assertEqual(done['status'],'completed',done.get('error'))
                    sync=done['av_sync'];proof=done['video_delivery']
                    self.assertEqual(proof['status'],'ready',proof)
                    self.assertEqual(sync['requested_audio_delay_ms'],-66);self.assertAlmostEqual(sync['audio_delay_ms'],-200/3)
                    self.assertEqual(sync['video_leading_frames'],2);self.assertEqual(sync['audio_leading_samples'],0)
                    self.assertEqual(sync['cloned_tail_frames'],0);self.assertEqual(sync['speech_trimmed_samples'],0)
                    y,_=sf.read(done['files']['audio'],dtype='int16');np.testing.assert_array_equal(y[:len(x)],x)
                    self.assertFalse(np.any(y[len(x):]));self.assertEqual(digest(master),source['audio_master']['final']['sha256'])
                    self.assertFalse(done['tts_generation_context']['generation_performed'])
                    self.assertEqual(done['tts_recipe']['version'],'historical-v2')
                    self.assertEqual(sync['source_picture_start_frame'],previous['av_sync']['video_leading_frames'])
                    if expected_frames is None:expected_frames=proof['video']['frames']
                    self.assertEqual(proof['video']['frames'],expected_frames)
                    raw=subprocess.check_output(['ffmpeg','-v','error','-i',done['files']['video'],'-frames:v','3','-pix_fmt','gray','-f','rawvideo','pipe:1'])
                    pixels=np.frombuffer(raw,dtype=np.uint8).reshape(3,64,64)
                    self.assertLessEqual(pixels[:2].max(),2);self.assertGreater(pixels[2].max(),50)
                negative=done
                policy_path.write_text(json.dumps({**av_sync.POLICY,'audio_delay_ms':0}))
                zero=accept({'mode':'video','delivery':'video-only','source_audio_job_id':source_id,'source_video_job_id':negative['id']})
                with patch.object(m,'_compose',side_effect=AssertionError('No GPU')),patch.object(m,'_render_video',side_effect=AssertionError('No GPU')):
                    m._work(zero['id'])
                self.assertEqual(zero['status'],'completed',zero.get('error'))
                self.assertEqual(zero['av_sync']['video_leading_frames'],0)
                self.assertEqual(zero['av_sync']['source_picture_start_frame'],2)
                self.assertEqual(zero['video_delivery']['video']['frames'],negative['av_sync']['generated_used_frames'])
                policy_path.write_text(json.dumps({**av_sync.POLICY,'audio_delay_ms':100}))
                for previous,success in [(negative,False),(first,True)]:
                    opposite=accept({'mode':'video','delivery':'video-only','source_audio_job_id':source_id,'source_video_job_id':previous['id']})
                    with patch.object(m,'_compose',side_effect=AssertionError('No GPU')),patch.object(m,'_render_video',side_effect=AssertionError('No GPU')):
                        m._work(opposite['id'])
                    self.assertEqual(opposite['status'],'completed' if success else 'failed',opposite.get('error'))
                    if success:
                        self.assertEqual(opposite['av_sync']['audio_leading_samples'],1600)
                        self.assertEqual(opposite['av_sync']['video_leading_frames'],0)
                    else:self.assertIn('renderer_missing_source_frames',opposite['error'])
                other='b'*32;different=m.TEMP_DIR/'other.wav';sf.write(different,x//2,16000,subtype='PCM_16')
                m.jobs[other]={**source,'id':other,'files':{'final_audio':str(different)},'audio_master':{'sealed':True,'final':{'sha256':digest(different)}}}
                with patch.object(m,'_launch_job') as launch:
                    bad=client.post('/api/jobs',data={**base,'source_audio_job_id':other,'source_video_job_id':first['id']})
                    self.assertEqual(bad.status_code,409,bad.text);launch.assert_not_called()
                self.assertEqual(av_sync.receipt_for('video','unmeasured','other')['requested_audio_delay_ms'],-66)
            finally:client.close()

if __name__=='__main__':unittest.main()
