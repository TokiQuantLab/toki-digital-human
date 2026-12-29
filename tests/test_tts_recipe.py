"""Keep the known production default contract while enabling explicit experiments."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import shutil
import hashlib
import unittest
from unittest.mock import patch,Mock
from fastapi.testclient import TestClient

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
import tts_worker


class WorkerRecipeTests(unittest.TestCase):
    def test_unchanged_default_generation_contract(self):
        args=tts_worker.parse_args(['--text-file','text.txt','--output','out.wav',
            '--reference-audio','ref.wav','--prompt-audio','ref.wav','--prompt-text','transcript'])
        self.assertEqual((args.seed,args.inference_timesteps),(42,10))
        self.assertEqual(tts_worker.generation_kwargs(args,'hello'),{
            'text':'hello','reference_wav_path':'ref.wav','prompt_wav_path':'ref.wav','prompt_text':'transcript',
            'cfg_value':2.0,'inference_timesteps':10,'normalize':False,'denoise':False,
            'max_len':4096,'retry_badcase':False,'retry_badcase_max_times':1})
        varied=tts_worker.parse_args(['--text-file','text.txt','--output','out.wav',
                                     '--seed','43','--inference-timesteps','20'])
        self.assertEqual(varied.seed,43)
        self.assertEqual(tts_worker.generation_kwargs(varied,'hello')['inference_timesteps'],20)
        self.assertNotIn('seed',tts_worker.generation_kwargs(varied,'hello'))

    def test_invalid_explicit_values_rejected_before_model_loading(self):
        for flag,value in [('--seed','-1'),('--seed','4294967296'),
                           ('--inference-timesteps','3'),('--inference-timesteps','51')]:
            with self.subTest(flag=flag,value=value),self.assertRaises(SystemExit):
                tts_worker.parse_args(['--text-file','text.txt','--output','out.wav',flag,value])


class ApiRecipeTests(unittest.TestCase):
    def test_lf_and_crlf_share_plan_and_pass_worker_receipt_validation(self):
        import numpy as np
        import single_fixtures
        from semantic_tts import read_script, render_complete

        # With LF the second sentence ends at exactly the 500-character
        # boundary. Counting CRLF literally would choose a different split.
        script = '甲' * 244 + '。\n\n' + '乙' * 252 + '？\n继续。'
        expected_text_hash = hashlib.sha256(script.encode('utf-8')).hexdigest()
        receipts = []
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {'DIGITAL_HUMAN_HOME': directory,
                                         'DIGITAL_HUMAN_JOB_RECOVERY': str(Path(directory) / 'recovery')}):
                spec = importlib.util.spec_from_file_location('isolated_newline_app', ROOT / 'app.py')
                app_module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(app_module)
                single_fixtures.configure(app_module)

            def generate(job_id, command, timeout):
                text_path = Path(command[command.index('--text-file') + 1])
                output = Path(command[command.index('--output') + 1])
                worker_script = read_script(text_path)
                render_complete(worker_script, output, 48000,
                                lambda segment: np.sin(np.arange(4800) * .02) * .1)
                receipt = dict(single_fixtures.recipe(app_module), seed=42, inference_timesteps=10,
                               output_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                               termination_verified=True)
                output.with_suffix('.tts-recipe.json').write_text(json.dumps(receipt), encoding='utf-8')

            def clean(source, output):
                shutil.copyfile(source, output)
                return {'method': 'fixture'}

            with TestClient(app_module.app, base_url='http://127.0.0.1:7860', client=('127.0.0.1', 1234)) as client:
                for newline in ('\n', '\r\n'):
                    with self.subTest(newline=repr(newline)):
                        raw_script = script.replace('\n', newline)
                        with patch.object(app_module, '_launch_job'), patch.object(app_module, '_model_ready', return_value=True):
                            response = client.post('/api/jobs', data={'mode': 'tts', 'text': raw_script, 'audio_processing': 'off'})
                        self.assertEqual(response.status_code, 202, response.text)
                        accepted = response.json()
                        self.assertEqual(accepted['text_sha256'], expected_text_hash)
                        self.assertEqual(accepted['text_raw_sha256'], hashlib.sha256(raw_script.encode('utf-8')).hexdigest())
                        self.assertEqual(accepted['text_chars'], len(script))
                        plan = accepted['tts_recipe']['segments_planned']
                        self.assertEqual(''.join(segment['text'] for segment in plan), script)
                        self.assertEqual([segment['chars'] for segment in plan], [500, len(script) - 500])
                        text_path = app_module.TEMP_DIR / f"{accepted['id']}_text.txt"
                        self.assertEqual(text_path.read_bytes(), script.encode('utf-8'))
                        with (patch.object(app_module, '_run', side_effect=generate),
                              patch.object(app_module, '_compose'),
                              patch.object(app_module, '_probe', return_value={'format': {'duration': '.2'}}),
                              patch.object(app_module, 'clean_complete_audio', side_effect=clean)):
                            app_module._work(accepted['id'])
                        finished = app_module.jobs[accepted['id']]
                        self.assertEqual(finished['status'], 'completed', finished.get('error'))
                        receipt = finished['tts_recipe']
                        self.assertEqual(receipt['segmentation_plan_fingerprint'], accepted['tts_recipe']['segmentation_plan_fingerprint'])
                        self.assertEqual([row['text_sha256'] for row in receipt['segments']], [row['text_sha256'] for row in plan])
                        receipts.append(receipt)
        self.assertEqual(receipts[0], receipts[1])

    def test_saved_profile_reference_only_dispatch_keeps_identity_without_prompt_continuation(self):
        import numpy as np
        import soundfile as sf
        work=Path(str(Path(tempfile.gettempdir())/'digital-human-tests'));work.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':directory}):
                spec=importlib.util.spec_from_file_location('isolated_conditioning_app',ROOT/'app.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);__import__('single_fixtures').configure(m)
            m.profiles.get=Mock(return_value=({'name':'saved voice'},Path(directory)))
            def snapshot(collection,profile,path):
                sf.write(path,np.zeros(1600),16000,subtype='PCM_16')
                return {'name':'saved voice','transcript':'exact reference transcript'}
            m.profiles.snapshot=snapshot
            client=TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234))
            try:
                with patch.object(m,'_launch_job'),patch.object(m,'_model_ready',return_value=True):
                    response=client.post('/api/jobs',data={'mode':'tts','text':'自然朗读。','voice_id':'a'*32,'tts_conditioning':'reference_only','tts_inference_timesteps':20,'audio_processing':'off'})
                self.assertEqual(response.status_code,202,response.text);id=response.json()['id'];commands=[]
                def generate(job,command,timeout):
                    commands.append(command);output=m.TEMP_DIR/f'{id}_speech.wav';sf.write(output,np.sin(np.arange(4800)*.02)*.1,48000,subtype='PCM_16')
                    recipe={**__import__('single_fixtures').recipe(m),'seed':42,'inference_timesteps':20,'output_sha256':hashlib.sha256(output.read_bytes()).hexdigest(),'conditioning':'reference_only'}
                    output.with_suffix('.tts-recipe.json').write_text(__import__('json').dumps(recipe))
                def clean(source,output):shutil.copyfile(source,output);return {'method':'fixture'}
                with patch.object(m,'_run',side_effect=generate),patch.object(m,'_compose'),patch.object(m,'_probe',return_value={'format':{'duration':'.1'}}),patch.object(m,'clean_complete_audio',side_effect=clean):m._work(id)
                self.assertEqual(m.jobs[id]['status'],'completed',m.jobs[id].get('error'))
                self.assertIn('--reference-audio',commands[0]);self.assertNotIn('--prompt-audio',commands[0]);self.assertNotIn('--prompt-text',commands[0])
                self.assertEqual(m.jobs[id]['voice_id'],'a'*32)
                self.assertEqual(m.jobs[id]['tts_recipe']['conditioning'],'reference_only')
            finally:client.close()

    def test_explicit_recipe_and_cached_audio_invalidation_boundary(self):
        work=Path(str(Path(tempfile.gettempdir())/'digital-human-tests'));work.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':directory}):
                spec=importlib.util.spec_from_file_location('isolated_recipe_app',ROOT/'app.py')
                m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);__import__('single_fixtures').configure(m)
            client=TestClient(m.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234))
            try:
                with patch.object(m,'_launch_job'),patch.object(m,'_model_ready',return_value=True):
                    response=client.post('/api/jobs',data={'mode':'tts','text':'自然朗读。','tts_seed':43,'tts_inference_timesteps':20,'audio_processing':'off'})
                self.assertEqual(response.status_code,202,response.text)
                job=m.jobs[response.json()['id']]
                self.assertEqual((job['tts_recipe']['seed'],job['tts_recipe']['inference_timesteps']),(43,20))
                self.assertEqual(job['tts_recipe']['segmentation'],'sentences')
                job['status']='completed';m.active_job=None
                original=m.TEMP_DIR/(job['id']+'_speech.wav');original.write_bytes(b'fixture')
                cleaned=m.TEMP_DIR/(job['id']+'_speech_clean.wav');cleaned.write_bytes(b'fixture')
                job.update(original_generated_audio=str(original),files={'cleaned_audio':str(cleaned)})
                response=client.post('/api/jobs',data={'mode':'tts','source_audio_job_id':job['id'],'tts_seed':42,'audio_processing':'off'})
                self.assertEqual(response.status_code,400)
                with patch.object(m,'_launch_job'):
                    response=client.post('/api/jobs',data={'mode':'tts','source_audio_job_id':job['id'],'audio_processing':'off'})
                self.assertEqual(response.status_code,202,response.text)
                recipe=m.jobs[response.json()['id']]['tts_recipe']
                self.assertEqual((recipe['seed'],recipe['inference_timesteps']),(43,20))
                m.active_job=None
                with patch.object(m,'_launch_job'),patch.object(m,'_model_ready',return_value=True), \
                        patch.object(m,'audio_capabilities',return_value={'ready':True}):
                    response=client.post('/api/jobs',data={'mode':'tts','text':'完整生成。'*200,
                        'tts_segmentation':'sentences','audio_processing':'off'})
                self.assertEqual(response.status_code,202,response.text)
                self.assertEqual(response.json()['tts_recipe']['segmentation'],'sentences')
                m.active_job=None
                for field,value in [('tts_seed',-1),('tts_inference_timesteps',51)]:
                    response=client.post('/api/jobs',data={'mode':'tts','text':'测试。',field:value})
                    self.assertEqual(response.status_code,422)
            finally:client.close()


if __name__=='__main__':unittest.main()
