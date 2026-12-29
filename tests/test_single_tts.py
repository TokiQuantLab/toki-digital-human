import importlib.util,json,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from semantic_tts import render_complete,split_text
from single_fixtures import configure,recipe

class SingleTests(unittest.TestCase):
    def test_actual_api_sentence_segments_ordered_pcm_and_precondition(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':d}):
                spec=importlib.util.spec_from_file_location('single_api_app',ROOT/'app.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
            configure(m);client=TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234))
            try:
                fingerprint=client.get('/api/config').json()['tts_generation']['policy_fingerprint']
                with patch.object(m,'_launch_job'),patch.object(m,'_model_ready',return_value=True):
                    bad=client.post('/api/jobs',data={'mode':'tts','text':'测试。','tts_segmentation':'single'})
                    self.assertEqual(bad.status_code,400);self.assertEqual(bad.json()['detail']['code'],'tts_single_retired')
                    stale=client.post('/api/jobs',data={'mode':'tts','text':'测试。','tts_generation_fingerprint':'0'*64})
                    self.assertEqual(stale.status_code,409)
                    text='这是一份需要按句意分段的完整文稿。'*80
                    r=client.post('/api/jobs',data={'mode':'tts','text':text,'audio_processing':'off','tts_generation_fingerprint':fingerprint})
                self.assertEqual(r.status_code,202,r.text);id=r.json()['id'];calls=[]
                def run(job,command,timeout):
                    self.assertEqual(command[command.index('--segmentation')+1],'sentences')
                    source=(m.TEMP_DIR/f'{id}_text.txt').read_text()
                    out=m.TEMP_DIR/f'{id}_speech.wav'
                    render_complete(source,out,48000,lambda document:calls.append(document) or np.ones(4800)*.1)
                    out.with_suffix('.tts-recipe.json').write_text(json.dumps({**recipe(m),'seed':42,'inference_timesteps':10,'output_sha256':m._sha256_file(out)}))
                def clean(source,target):target.write_bytes(source.read_bytes());return {'method':'fixture'}
                with patch.object(m,'_run',side_effect=run),patch.object(m,'_compose'),patch.object(m,'clean_complete_audio',side_effect=clean):m._work(id)
                job=client.get('/api/jobs/'+id).json();self.assertEqual(job['status'],'completed',job.get('error'))
                self.assertEqual(calls,split_text(text));self.assertEqual(''.join(calls),text)
                self.assertEqual(len(list(m.TEMP_DIR.glob('*_segment_*.wav'))),len(calls))
                self.assertEqual(job['tts_recipe']['generation_calls'],len(calls));self.assertTrue(job['tts_recipe']['concat_performed'])
                self.assertEqual(job['tts_recipe']['generation_fingerprint'],fingerprint)
                self.assertEqual(job['tts_content']['status'],'automated_content_passed')
            finally:client.close()

if __name__=='__main__':unittest.main()
