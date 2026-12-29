"""Sample invariants and isolated API admission. No GPU or production media writes."""
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import audio_master as master


class MasterTests(unittest.TestCase):
    def setUp(self):
        work = Path(os.environ.get('DIGITAL_HUMAN_TEST_DIR', str(Path(tempfile.gettempdir())/'digital-human-tests')))
        work.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=work)
        self.root = Path(self.tmp.name)
        self.source = self.root/'clean.wav'
        self.rate = 48000
        self.times = [[100, 400], [1800, 2100], [3500, 3800], [4100, 4400]]
        x = np.zeros(48000*5, dtype=np.float32)
        for a,b in self.times:
            samples = np.arange(round((b-a)*48))
            # Deliberately quiet speech must remain byte-identical in protected ranges.
            x[a*48:b*48] = .001*np.sin(samples*2*np.pi*217/48000)
        sf.write(self.source,x,48000,subtype='PCM_16')
        self.evidence = {'source_sha256': master.digest(self.source), 'sample_rate':48000,
                         'samples':len(x), 'models':[],
                         'asr':{'text':'甲乙丙丁','timestamp':self.times},
                         'vad_ms':[[80,450],[1760,2150],[3460,3850],[4060,4450]]}
        self.text='甲，乙。丙丁'

    def tearDown(self):
        self.tmp.cleanup()

    def test_actual_samples_map_and_quiet_speech_preserved(self):
        output=self.root/'final.wav';manifest=self.root/'master.json'
        receipt=master.seal(self.source,self.source,output,manifest,self.text,master.VERSION,self.evidence)
        self.assertEqual(len(receipt['decision']['cuts']),2)
        self.assertEqual([c['boundary'] for c in receipt['decision']['cuts']],['clause','sentence'])
        x,_=sf.read(self.source,dtype='int16'); y,_=sf.read(output,dtype='int16')
        self.assertEqual(len(y),len(x)-sum(c['end']-c['start'] for c in receipt['decision']['cuts']))
        self.assertEqual(receipt['final']['sha256'],master.digest(output))
        fade=round(.005*self.rate)
        for keep in receipt['sample_map']:
            a,b=keep['source_start'],keep['source_end']; c,d=keep['output_start'],keep['output_end']
            np.testing.assert_array_equal(x[a+fade:b-fade],y[c+fade:d-fade])
        for cut in receipt['decision']['cuts']:
            self.assertFalse(master._overlap(cut['start']-fade,cut['end']+fade,receipt['decision']['protected_ranges']))
        for a,b in self.times:
            keep=next(k for k in receipt['sample_map'] if k['source_start']<=a*48 and k['source_end']>=b*48)
            target=keep['output_start']+a*48-keep['source_start']
            np.testing.assert_array_equal(x[a*48:b*48],y[target:target+(b-a)*48])

    def test_no_energy_only_cut_and_bad_recognition_preserved(self):
        self.evidence['vad_ms']=[[0,5000]]
        self.assertEqual(master.plan(self.source,self.text,self.evidence)['cuts'],[])
        self.evidence['vad_ms']=[[80,450],[1760,2150]]
        self.assertEqual(master.plan(self.source,'完全不同的文字',self.evidence)['cuts'],[])
        self.evidence['asr'].pop('timestamp')
        self.assertEqual(master.plan(self.source,self.text,self.evidence)['status'],'preserved_uncertain')

    def test_evidence_binding_off_and_immutability(self):
        self.evidence['source_sha256']='0'*64
        with self.assertRaises(ValueError):master.plan(self.source,self.text,self.evidence)
        out=self.root/'off.wav';manifest=self.root/'off.json'
        result=master.seal(self.source,self.source,out,manifest,self.text,'off')
        self.assertEqual(result['final']['sha256'],master.digest(self.source))
        with self.assertRaises(ValueError):master.seal(self.source,self.source,out,manifest,self.text,'off')
        self.assertEqual(master.policy_for('auto',master.VOICE_ID),'protected-pauses-v4')
        self.assertEqual(master.policy_for('auto','another-voice'),'protected-pauses-v4')

    def test_overlap_seam_protected_and_nonzero_quiet_fades(self):
        x,_=sf.read(self.source,dtype='int16')
        x=x.astype('int32')*100
        x[x==0]=8
        sf.write(self.source,x.astype('int16'),48000,subtype='PCM_16')
        self.evidence['source_sha256']=master.digest(self.source)
        self.evidence['asr']['timestamp'][-2][1]=4300
        receipt=master.seal(self.source,self.source,self.root/'smooth.wav',self.root/'smooth.json',
                             self.text,master.VERSION,self.evidence)
        self.assertTrue(receipt['decision']['cuts'])
        self.assertEqual(receipt['decision']['overlapping_token_pairs'],[3])
        y,_=sf.read(self.root/'smooth.wav',dtype='int16')
        for keep in receipt['sample_map'][:-1]:
            self.assertEqual(y[keep['output_end']-1],0)
            self.assertEqual(y[keep['output_end']],0)

    def test_bounded_outer_times_keep_edge_context_and_allow_independent_interior(self):
        times=[[-90,300],[500,800],[1000,1300],[2700,3000],
               [3200,3500],[4900,5200],[5400,5700],[6700,8040]]
        wave=np.zeros(8*48000,dtype='float32')
        for a,b in times:
            a,b=max(0,a)*48,min(8000,b)*48
            wave[a:b]=.1*np.sin(np.arange(b-a)*2*np.pi*217/48000)
        sf.write(self.source,wave,48000,subtype='PCM_16')
        evidence={'source_sha256':master.digest(self.source),'sample_rate':48000,'samples':len(wave),
                  'asr':{'text':'甲乙丙丁戊己庚辛','timestamp':times},
                  'vad_ms':[[max(0,a-20),min(8000,b+20)] for a,b in times]}
        receipt=master.seal(self.source,self.source,self.root/'bounded.wav',self.root/'bounded.json',
                             '甲乙丙，丁戊。己庚辛',master.VERSION,evidence)
        decision=receipt['decision']
        self.assertEqual(len(decision['edge_time_adjustments']),2)
        self.assertEqual(decision['match'],1)
        self.assertEqual([cut['left_token'] for cut in decision['cuts']],[2,4])
        self.assertTrue(all(0<=a<b<=len(wave) for a,b in decision['protected_ranges']))
        self.assertEqual(master.digest(self.source),evidence['source_sha256'])

    def test_bad_interior_large_or_empty_edge_times_still_rejected(self):
        cases=[([[-101,100],[200,1000]],1000),
               ([[0,100],[200,1101]],1000),
               ([[0,100],[-1,200],[400,1000]],1000),
               ([[0,100],[800,1020],[900,1000]],1000),
               ([[-50,-1],[200,1000]],1000),
               ([[0,100],[1001,1040]],1000)]
        for times,duration in cases:
            normalized,adjustments,error=master.bounded_word_times(times,duration)
            self.assertIsNone(normalized);self.assertTrue(error)
        normalized,adjustments,error=master.bounded_word_times([[-90,210],[7190,7400]],7360)
        self.assertEqual(normalized,[[0,210],[7190,7360]])
        self.assertIsNone(error)

    def test_api_reprocess_then_video_reuses_exact_sealed_bytes(self):
        with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':str(self.root/'home')}):
            spec=importlib.util.spec_from_file_location('isolated_master_app',ROOT/'app.py')
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        old='a'*32
        raw=module.TEMP_DIR/f'{old}_speech.wav'; clean=module.TEMP_DIR/f'{old}_speech_clean.wav'
        shutil.copyfile(self.source,raw);shutil.copyfile(self.source,clean)
        (module.TEMP_DIR/f'{old}_text.txt').write_text(self.text,encoding='utf8')
        module.jobs[old]={'id':old,'mode':'tts','status':'completed','created_at':0,
                          'voice_id':master.VOICE_ID,'voice_name':'voice',
                          'original_generated_audio':str(raw),'files':{'audio':str(clean)}}
        module.profiles.get=Mock(return_value=({'name':'voice'},self.root))
        def snapshot(collection,profile,path):
            path.write_bytes(b'avatar fixture')
            return {'name':'avatar'}
        module.profiles.snapshot=snapshot
        client=TestClient(module.app,base_url='http://127.0.0.1:7860',client=('127.0.0.1',1234))
        try:
            with patch.object(module,'_launch_job'),patch.object(module,'audio_capabilities',return_value={'ready':True}):
                response=client.post('/api/jobs',data={'mode':'tts','source_audio_job_id':old,'audio_processing':'protected-pauses-v3'})
            self.assertEqual(response.status_code,202,response.text)
            job=response.json()['id']
            with patch.object(module,'analyze_speech',return_value=self.evidence),patch.object(module,'_compose',side_effect=AssertionError('No TTS/GPU rerun allowed')):
                module._work(job)
            if module.jobs[job]['status']=='audio_review_required':
                gate=module.jobs[job]['audio_gate']
                accepted=client.post(f'/api/jobs/{job}/audio-review',json={'action':'approve','audio_sha256':gate['audio_sha256'],'receipt_fingerprint':gate['receipt_fingerprint']})
                self.assertEqual(accepted.status_code,200,accepted.text)
            self.assertEqual(module.jobs[job]['status'],'completed',module.jobs[job].get('error'))
            self.assertEqual(module.jobs[old]['files']['audio'],str(clean))
            self.assertEqual(client.get(f'/api/jobs/{job}/files/audio_manifest').status_code,200)
            with patch.object(module,'_launch_job'):
                response=client.post('/api/jobs',data={'mode':'video','source_audio_job_id':job,'avatar_id':'b'*32})
            self.assertEqual(response.status_code,202,response.text)
            video=module.jobs[response.json()['id']]
            self.assertEqual(master.digest(video['input_audio']),module.jobs[job]['audio_master']['final']['sha256'])
            Path(video['input_audio']).write_bytes(b'tampered')
            with patch.object(module,'_compose',side_effect=AssertionError('Bad hash must prevent GPU use')):
                with self.assertRaisesRegex(RuntimeError,'校验失败'):
                    module._render_video(video['id'],Path(video['input_audio']),Path(video['input_video']))
            module.active_job=None
            with patch.object(module,'_launch_job'),patch.object(module,'audio_capabilities',return_value={'ready':True}):
                bad=client.post('/api/jobs',data={'mode':'tts','source_audio_job_id':old,'text':'改变台词'})
            self.assertEqual(bad.status_code,400)
            with patch.object(module,'_launch_job'):
                legacy=client.post('/api/jobs',data={'mode':'video','avatar_id':'b'*32},files={'audio':('clip.wav',b'legacy fixture','audio/wav')})
            self.assertEqual(legacy.status_code,202)
        finally:client.close()


if __name__=='__main__':unittest.main()
