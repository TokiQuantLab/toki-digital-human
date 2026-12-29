"""Real FFmpeg fixtures for the final MP4 delivery contract (no GPU/TTS)."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from video_delivery import prepare_renderer_audio, pack_generated_video, inspect_delivery, digest, probe, encoded_audio_identity


def run(*args):
    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', *map(str, args)], check=True)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.master = self.root/'master.wav'
        t = np.arange(16000*1.13)/16000
        # Speech-like varying frequencies, deliberately non-silent ending.
        sf.write(self.master, .2*np.sin(2*np.pi*(170*t+110*t*t)), 16000, subtype='PCM_16')
        self.video = self.root/'generated.mp4'
        run('-f','lavfi','-i','testsrc2=size=96x64:rate=30','-t','1.7',
            '-c:v','libx264','-threads','2','-pix_fmt','yuv420p',self.video)

    def tearDown(self):
        self.temp.cleanup()

    def pack(self, name='final.mp4'):
        driver = self.root/'driver.wav'
        renderer = prepare_renderer_audio(self.master, driver)
        output = self.root/name
        finish = pack_generated_video(self.video, self.master, output, renderer)
        return output, finish

    def inspect(self, output, finish, **kwargs):
        return inspect_delivery(output, self.master, self.master, finish, {'applied':False}, {},
                                expected_master_sha256=digest(self.master), require_encode_reference=True, **kwargs)

    def test_full_master_ready_and_native_decoded_hash(self):
        before = digest(self.master)
        output, finish = self.pack()
        receipt = self.inspect(output, finish)
        self.assertEqual(receipt['status'], 'ready', receipt)
        self.assertEqual(finish['cloned_frames'], 0)
        self.assertEqual(finish['speech_trimmed_samples'], 0)
        self.assertEqual(digest(self.master), before)
        self.assertEqual(receipt['audio']['stream_index'],1)
        decoded = subprocess.check_output(['ffmpeg','-v','error','-i',str(output),'-map','0:1',
                    '-c:a','pcm_s16le','-f','s16le','pipe:1'])
        self.assertEqual(receipt['audio']['decoded_pcm_sha256'],hashlib.sha256(decoded).hexdigest())
        self.assertNotEqual(receipt['audio']['decoded_pcm_sha256'],before)

    def test_absolute_audio_stream_index_zero(self):
        output, finish = self.pack()
        reordered = self.root/'audio-first.mp4'
        run('-i',output,'-map','0:a:0','-map','0:v:0','-c','copy',
            '-movie_timescale','16000',reordered)
        receipt = self.inspect(reordered, finish)
        self.assertEqual(receipt['status'],'ready',receipt)
        self.assertEqual(receipt['audio']['stream_index'],0)

    def test_packet_and_extradata_hash_raw_bytes_and_container_independence(self):
        output, finish = self.pack()
        def raw_dump(value):
            return b''.join(bytes.fromhex(line.split(':',1)[1].split('  ',1)[0].strip())
                            for line in value.splitlines() if ':' in line)
        payload=json.loads(subprocess.check_output(['ffprobe','-v','error','-select_streams','a',
            '-show_packets','-show_streams','-show_data','-show_entries','packet=data:stream=index,extradata',
            '-of','json',str(output)],text=True))
        packets=b''.join(raw_dump(p['data']) for p in payload['packets'])
        extra=raw_dump(payload['streams'][0]['extradata'])
        identity=encoded_audio_identity(output,1)
        self.assertEqual(identity['encoded_packets_sha256'],hashlib.sha256(packets).hexdigest())
        self.assertEqual(identity['codec_extradata_sha256'],hashlib.sha256(extra).hexdigest())
        reordered=self.root/'remux.mp4'
        run('-i',output,'-map','0:a:0','-map','0:v:0','-c','copy','-metadata','comment=container changed',
            '-movie_timescale','16000',reordered)
        actual=encoded_audio_identity(reordered,0)
        self.assertNotEqual(digest(output),digest(reordered))
        self.assertEqual(actual['encoded_packets_sha256'],identity['encoded_packets_sha256'])
        self.assertEqual(actual['codec_extradata_sha256'],identity['codec_extradata_sha256'])
        receipt=self.inspect(reordered,finish)
        self.assertEqual(receipt['status'],'ready',receipt)
        self.assertTrue(receipt['validation']['encoded_aac_packets_match_independent_master_encode'])
        self.assertTrue(receipt['validation']['codec_extradata_matches_independent_master_encode'])

    def test_short_generated_video_cannot_hide_missing_speech(self):
        short = self.root/'short.mp4'
        run('-i',self.video,'-frames:v','20','-an','-c:v','copy',short)
        with self.assertRaisesRegex(ValueError,'renderer_missing_source_frames'):
            pack_generated_video(short,self.master,self.root/'bad.mp4')

    def test_wrong_audio_and_non_silent_tail_are_quality_failed(self):
        output, finish = self.pack()
        wrong = self.root/'wrong.wav'
        sf.write(wrong, np.zeros(sf.info(self.master).frames),16000,subtype='PCM_16')
        replaced = self.root/'replaced.mp4'
        run('-i',output,'-i',wrong,'-map','0:v:0','-map','1:a:0','-c:v','copy',
            '-c:a','aac','-b:a','192k','-movie_timescale','16000',replaced)
        receipt = self.inspect(replaced,finish)
        self.assertEqual(receipt['status'],'quality_failed')
        self.assertIn('decoded_aac_matches_independent_master_encode',receipt['validation']['failures'])
        receipt = self.inspect(output,{'status':'requires_review_non_silent_tail'})
        self.assertEqual(receipt['status'],'quality_failed')
        self.assertIn('media_finish_verified',receipt['validation']['failures'])

    def test_missing_and_extra_audio_streams_fail(self):
        output, finish = self.pack()
        receipt = self.inspect(self.video,finish)
        self.assertEqual(receipt['status'],'quality_failed')
        self.assertEqual(receipt['validation']['conclusion'],'quality_failed')
        extra = self.root/'extra.mp4'
        run('-i',output,'-map','0:v','-map','0:a','-map','0:a','-c','copy','-movie_timescale','16000',extra)
        receipt = self.inspect(extra,finish)
        self.assertEqual(receipt['status'],'quality_failed')
        self.assertIn('exactly_one_audio_stream',receipt['validation']['failures'])


class ApiDeliveryTests(unittest.TestCase):
    def test_single_pipeline_submission_runs_full_chain_without_client_wav_roundtrip(self):
        from fastapi.testclient import TestClient
        import shutil
        fixture=DeliveryTests();fixture.setUp()
        try:
            with tempfile.TemporaryDirectory() as directory:
                with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':directory}):
                    spec=importlib.util.spec_from_file_location('isolated_pipeline_delivery',ROOT/'app.py')
                    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);__import__('single_fixtures').configure(m);__import__('single_fixtures').consent_fixture(m)
                with TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234)) as client:
                    with patch.object(m,'_launch_job'),patch.object(m,'_model_ready',return_value=True):
                        response=client.post('/api/jobs',data={'mode':'pipeline','delivery':'video-only',
                            'text':'完整配音一次提交。','audio_processing':'off'},
                            files={'video':('template.mp4',fixture.video.read_bytes(),'video/mp4')})
                    self.assertEqual(response.status_code,202,response.text);id=response.json()['id']
                    stages=[]
                    def tts(id,command,timeout):
                        stages.append('tts');output=Path(command[command.index('--output')+1])
                        shutil.copyfile(fixture.master,output)
                        output.with_suffix('.tts-recipe.json').write_text(json.dumps({
                            **__import__('single_fixtures').recipe(m),'seed':42,'inference_timesteps':10,'output_sha256':digest(output)}))
                    def clean(source,target):
                        stages.append('denoise');shutil.copyfile(source,target);return {'method':'test_fixture'}
                    def render(id,audio,video):
                        stages.append('render');self.assertTrue(m.jobs[id]['audio_master']['sealed'])
                        self.assertTrue(m.jobs[id]['renderer_audio']['source_samples_exact'])
                        m.jobs[id]['video_audio_provenance']={'submitted_sha256':digest(audio)}
                        return fixture.video
                    with patch.object(m,'_prepare_video',side_effect=lambda id,p:p), \
                            patch.object(m,'_run',side_effect=tts),patch.object(m,'_compose'), \
                            patch.object(m,'_probe',return_value={'format':{'duration':'1.13'}}), \
                            patch.object(m,'clean_complete_audio',side_effect=clean), \
                            patch.object(m,'_render_video',side_effect=render):m._work(id)
                    job=client.get(f'/api/jobs/{id}').json()
                    self.assertEqual(job['status'],'completed',job)
                    self.assertEqual(stages,['tts','denoise','render'])
                    self.assertEqual(job['video_delivery']['status'],'ready',job)
                    self.assertEqual(set(job['artifacts']),{'video'})
                    self.assertIn('audio_gate',job['diagnostics'])
                    self.assertEqual(job['video_delivery']['master_sha256'],job['audio_master']['final']['sha256'])
        finally:fixture.tearDown()

    def test_workflow_publishes_only_verified_video_and_keeps_diagnostic_audio(self):
        from fastapi.testclient import TestClient
        fixture = DeliveryTests()
        fixture.setUp()
        try:
            with tempfile.TemporaryDirectory() as directory:
                with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':directory}):
                    spec=importlib.util.spec_from_file_location('isolated_delivery_workflow',ROOT/'app.py')
                    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);__import__('single_fixtures').configure(m);__import__('single_fixtures').consent_fixture(m)
                with TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234)) as client:
                    def renderer(id,audio,video):
                        self.assertEqual(digest(audio),m.jobs[id]['renderer_audio']['renderer_sha256'])
                        m.jobs[id]['video_audio_provenance']={'submitted_sha256':digest(audio)}
                        return fixture.video
                    for fail in [False,True]:
                        with patch.object(m,'_launch_job'):
                            response=client.post('/api/jobs',data={'mode':'video','delivery':'video-only'},
                                files={'audio':('input.wav',fixture.master.read_bytes(),'audio/wav'),
                                       'video':('template.mp4',fixture.video.read_bytes(),'video/mp4')})
                        self.assertEqual(response.status_code,202,response.text)
                        id=response.json()['id']
                        with patch.object(m,'_prepare_video',side_effect=lambda id,p:p),patch.object(m,'_probe'), \
                                patch.object(m,'_render_video',side_effect=renderer),patch.object(m,'_compose'):
                            if fail:
                                with patch.object(m,'inspect_delivery',return_value={'schema':1,'status':'quality_failed',
                                        'validation':{'failures':['wrong_audio']}}):m._work(id)
                            else:m._work(id)
                        job=client.get(f'/api/jobs/{id}').json()
                        if fail:
                            self.assertEqual(job['status'],'failed',job)
                            self.assertEqual(job['artifacts'],{})
                            self.assertIn('audio_gate',job['diagnostics'])
                            self.assertEqual(client.get(f'/api/jobs/{id}/files/video').status_code,404)
                        else:
                            self.assertEqual(job['status'],'completed',job)
                            self.assertEqual(job['video_delivery']['status'],'ready',job)
                            self.assertEqual(set(job['artifacts']),{'video'})
                            self.assertIn('audio_gate',job['diagnostics'])
                            self.assertEqual(client.get(f'/api/jobs/{id}/files/video').status_code,200)
                        self.assertEqual(client.get(f'/api/jobs/{id}/files/audio').status_code,200)
                        self.assertIsNone(m.active_job)
        finally:fixture.tearDown()

    def test_explicit_contract_legacy_default_and_validation(self):
        from fastapi.testclient import TestClient
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':directory}):
                spec = importlib.util.spec_from_file_location('isolated_video_delivery_app',ROOT/'app.py')
                m = importlib.util.module_from_spec(spec);spec.loader.exec_module(m);__import__('single_fixtures').configure(m);__import__('single_fixtures').consent_fixture(m)
            with TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234)) as client:
                self.assertEqual(client.get('/api/config').json()['video_delivery']['schema'],1)
                self.assertFalse(client.get('/api/config').json()['video_delivery']['ready'])
                certificate=Path(directory)/'remote-access/video-delivery-validation.json'
                certificate.parent.mkdir(exist_ok=True)
                certificate.write_text(json.dumps({'schema':1,'status':'passed',
                    'audio_processing_fingerprint':m.audio_capabilities(m.HOME)['processing_fingerprint'],
                    'app_sha256':digest(ROOT/'app.py'),'module_sha256':digest(ROOT/'video_delivery.py'),
                    'sync_policy_fingerprint':m.public_policy(m.HOME)['policy_fingerprint'],
                    'sync_module_sha256':digest(ROOT/'av_sync.py'),'sync_media_sha256':digest(ROOT/'av_sync_media.py'),'picture_module_sha256':digest(ROOT/'picture_reuse.py')}))
                self.assertTrue(client.get('/api/config').json()['video_delivery']['ready'])
                with patch.object(m,'audio_capabilities',return_value={'processing_fingerprint':'0'*64}):
                    self.assertFalse(m._video_delivery_capabilities()['ready'])
                certificate.write_text('{}')
                self.assertFalse(client.get('/api/config').json()['video_delivery']['ready'])
                with patch.object(m,'_launch_job'),patch.object(m,'_model_ready',return_value=True):
                    response=client.post('/api/jobs',data={'mode':'tts','text':'测试。','audio_processing':'off'})
                    self.assertEqual(response.status_code,202,response.text)
                    self.assertEqual(response.json()['delivery'],'legacy')
                    m.active_job=None
                    for mode,delivery in [('tts','video-only'),('video','invalid')]:
                        response=client.post('/api/jobs',data={'mode':mode,'delivery':delivery,'text':'测试。'})
                        self.assertEqual(response.status_code,400,response.text)
                job={'id':'a'*32,'delivery':'video-only','status':'completed',
                     'files':{'video':'output.mp4','audio':'out.wav'},'video_delivery':{'status':'ready'}}
                self.assertEqual(set(m._public_job(job)['artifacts']),{'video'})
                job['video_delivery']['status']='quality_failed'
                self.assertEqual(m._public_job(job)['artifacts'],{})


if __name__ == '__main__': unittest.main()
