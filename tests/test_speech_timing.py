import sys,unittest,importlib.util,os,tempfile
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from speech_timing import timing_view

class LocalTimingTests(unittest.TestCase):
    def test_bad_vad_block_is_isolated_not_zipped_or_globally_disabling(self):
        e={'asr':{'text':'甲乙丙丁戊己','timestamp':[[0,1]]*5},'vad_ms':[[0,1000],[1000,2000],[2000,3000]],
           'asr_alignment_segments':[
               {'index':0,'source_ms':[0,1000],'text':'甲乙','timestamp_local':[[100,200],[300,400]]},
               {'index':1,'source_ms':[1000,2000],'text':'丙丁','timestamp_local':[[100,200]]},
               {'index':2,'source_ms':[2000,3000],'text':'戊己','timestamp_local':[[100,200],[300,400]]}]}
        view,unknown,audit=timing_view(e)
        self.assertEqual(view['text'],'甲 乙 戊 己')
        self.assertEqual(view['timestamp'],[[100,200],[300,400],[2100,2200],[2300,2400]])
        self.assertEqual(unknown,[[1000,2000]])
        self.assertEqual(audit['valid_blocks'],2)
        self.assertEqual(e['asr']['text'],'甲乙丙丁戊己')
        e['asr_alignment_segments'][2]['source_ms']=[1900,3000]
        with self.assertRaises(ValueError):timing_view(e)

    def test_source_text_mismatch_rejected(self):
        e={'asr':{'text':'甲乙'},'vad_ms':[[0,1000]],'asr_alignment_segments':[
            {'index':0,'source_ms':[0,1000],'text':'甲丙','timestamp_local':[[0,100],[200,300]]}]}
        with self.assertRaises(ValueError):timing_view(e)

    def test_empty_asr_vad_region_is_protected(self):
        e={'asr':{'text':'甲'},'vad_ms':[[0,1000],[1000,2000]],'asr_alignment_segments':[
            {'index':0,'source_ms':[0,1000],'text':'','timestamp_local':[]},
            {'index':1,'source_ms':[1000,2000],'text':'甲','timestamp_local':[[100,300]]}]}
        view,unknown,audit=timing_view(e)
        self.assertEqual(unknown,[[0,1000]])
        self.assertEqual(view['timestamp'],[[1100,1300]])
        self.assertEqual(audit['uncertain_blocks'][0]['reason'],'empty_asr_region')

    def test_video_admission_rejects_globally_unprocessed_master(self):
        from fastapi.testclient import TestClient
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':d,'DIGITAL_HUMAN_JOB_RECOVERY':d+'/recovery'}):
                spec=importlib.util.spec_from_file_location('timing_guard_api',root/'app.py')
                app=importlib.util.module_from_spec(spec);spec.loader.exec_module(app)
            source='a'*32;app.jobs[source]={'id':source,'mode':'pipeline','status':'completed',
                'audio_master':{'sealed':True,'policy':'protected-pauses-v3','decision':{'status':'preserved_uncertain'}}}
            with TestClient(app.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234)) as client:
                response=client.post('/api/jobs',data={'mode':'video','source_audio_job_id':source,'avatar_id':'b'*32})
                self.assertEqual(response.status_code,409)
                self.assertEqual(response.json()['detail']['code'],'server_audio_processing_incomplete')

    def test_processing_precondition_409_and_accepted_frozen_echo(self):
        from fastapi.testclient import TestClient
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':d,'DIGITAL_HUMAN_JOB_RECOVERY':d+'/recovery'}):
                spec=importlib.util.spec_from_file_location('processing_fp_api',root/'app.py')
                app=importlib.util.module_from_spec(spec);spec.loader.exec_module(app)
            __import__('single_fixtures').configure(app)
            with TestClient(app.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234)) as client:
                fp=client.get('/api/config').json()['audio_processing']['processing_fingerprint']
                data={'mode':'tts','text':'测试。','audio_processing':'protected-pauses-v3','audio_processing_fingerprint':'0'*64}
                with patch.object(app,'_launch_job'),patch.object(app,'_model_ready',return_value=True):
                    bad=client.post('/api/jobs',data=data)
                    self.assertEqual(bad.status_code,409)
                    self.assertEqual(bad.json()['detail']['code'],'audio_processing_fingerprint_mismatch')
                    data['audio_processing_fingerprint']=fp
                    good=client.post('/api/jobs',data=data)
                self.assertEqual(good.status_code,202,good.text)
                self.assertEqual(good.json()['audio_processing_fingerprint'],fp)

    def test_completion_rejects_changed_processing_fingerprint(self):
        import numpy as np,soundfile as sf
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':d,'DIGITAL_HUMAN_JOB_RECOVERY':d+'/recovery'}):
                spec=importlib.util.spec_from_file_location('processing_drift_api',root/'app.py')
                app=importlib.util.module_from_spec(spec);spec.loader.exec_module(app)
            __import__('single_fixtures').configure(app);id='d'*32
            audio=app.TEMP_DIR/(id+'_speech_clean.wav');sf.write(audio,np.ones(4800)*.1,48000,subtype='PCM_16')
            (app.TEMP_DIR/(id+'_text.txt')).write_text('测试。',encoding='utf8')
            app.jobs[id]={'id':id,'files':{},'audio_processing':'protected-pauses-v3','audio_processing_fingerprint':'0'*64,
                          'tts_recipe':{'version':app.TTS_RECIPE_VERSION}}
            with self.assertRaisesRegex(RuntimeError,'冻结的指纹'):app._seal_job_audio(id,audio,audio)
            self.assertNotIn('final_audio',app.jobs[id]['files'])

if __name__=='__main__':unittest.main()
