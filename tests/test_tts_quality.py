import hashlib,importlib.util,json,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from fastapi.testclient import TestClient
import tts_quality


class QualityTests(unittest.TestCase):
    def test_exact_scoped_match_and_invalid_registry_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory);remote=home/'remote-access';remote.mkdir()
            path=remote/'voice-quality-rejections.json'
            recipe={'output_sha256':'a'*64,'reference_sha256':'b'*64,'model_config_sha256':'c'*64}
            row={'id':'user-rejected-case','raw_sha256':'a'*64,'reference_sha256':'b'*64,'model_config_sha256':'c'*64}
            self.assertIsNone(tts_quality.rejection_for(recipe,home))
            path.write_text(json.dumps({'schema':1,'rejections':[row]}))
            self.assertEqual(tts_quality.rejection_for(recipe,home)['status'],'rejected_known_synthesis')
            for field in recipe:
                other={**recipe,field:'d'*64}
                self.assertIsNone(tts_quality.rejection_for(other,home))
            path.write_text(json.dumps({'schema':1,'rejections':[{}]}))
            with self.assertRaises(ValueError):tts_quality.rejection_for(recipe,home)

    def test_known_rejected_raw_retained_and_no_denoising_or_video(self):
        work=Path(str(Path(tempfile.gettempdir())/'digital-human-tests'));work.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':directory}):
                spec=importlib.util.spec_from_file_location('isolated_quality_app',ROOT/'app.py')
                m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
            import numpy as np
            import soundfile as sf
            id='f'*32;m.active_job=id
            (m.TEMP_DIR/f'{id}_text.txt').write_text('测试。',encoding='utf8')
            audio=m.TEMP_DIR/f'{id}_speech.wav'
            sf.write(audio,np.sin(np.arange(4800)*.02)*.1,48000,subtype='PCM_16')
            payload=audio.read_bytes();sha=hashlib.sha256(payload).hexdigest()
            row={'id':'known','raw_sha256':sha,'reference_sha256':'b'*64,'model_config_sha256':'c'*64}
            (m.HOME/'remote-access').mkdir(exist_ok=True)
            (m.HOME/'remote-access/voice-quality-rejections.json').write_text(json.dumps({'schema':1,'rejections':[row]}))
            fixture=__import__('single_fixtures').recipe(m)
            m.jobs[id]={'id':id,'mode':'tts','status':'queued','files':{},'text_sha256':fixture['text_sha256'],
                        'tts_recipe':{**fixture,'seed':42,'inference_timesteps':10}}
            m.active_job=id
            def generate(job,command,timeout):
                audio=m.TEMP_DIR/f'{id}_speech.wav';audio.write_bytes(payload)
                recipe={**__import__('single_fixtures').recipe(m),'seed':42,'inference_timesteps':10,'output_sha256':sha,'reference_sha256':'b'*64,'model_config_sha256':'c'*64}
                audio.with_suffix('.tts-recipe.json').write_text(json.dumps(recipe))
            with patch.object(m,'_compose'),patch.object(m,'_run',side_effect=generate),patch.object(m,'clean_complete_audio') as clean,patch.object(m,'_render_video') as video:
                m._work(id)
                clean.assert_not_called();video.assert_not_called()
            self.assertEqual(m.jobs[id]['status'],'failed')
            self.assertEqual(m.jobs[id]['audio_quality']['status'],'rejected_known_synthesis')
            self.assertIsNone(m.active_job)
            self.assertNotIn('audio',m.jobs[id]['files'])
            client=TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234))
            try:self.assertEqual(client.get(f'/api/jobs/{id}/files/original_audio').content,payload)
            finally:client.close()


if __name__=='__main__':unittest.main()
