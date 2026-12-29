"""No energy-only trimming; boundaries preserve guarded source speech samples."""
import copy,hashlib,json,sys,tempfile,unittest
from pathlib import Path
import numpy as np
import soundfile as sf
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import audio_master as m
from single_tts import render_single

class EdgeTests(unittest.TestCase):
    def test_weak_initial_consonant_blocks_refinement_even_when_later_voice_is_loud(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'weak.wav';rate=48000;x=np.zeros(5*rate,dtype='int16')
            a,b=round(2.4*rate),round(2.6*rate)
            x[a:b]=np.rint(90*np.sin(np.arange(b-a)*.2)).astype('int16')
            for left,right in [(2.7,3.0),(3.2,3.5),(3.7,4.0),(4.2,4.5)]:
                left,right=round(left*rate),round(right*rate)
                x[left:right]=np.rint(1000*np.sin(np.arange(right-left)*.05)).astype('int16')
            sf.write(source,x,rate,subtype='PCM_16')
            evidence={'source_sha256':m.digest(source),'samples':len(x),'sample_rate':rate,'models':[],
                'asr':{'text':'甲乙丙丁','timestamp':[[2300,3000],[3200,3500],[3700,4000],[4200,4500]]},
                'vad_ms':[[2390,4550]]}
            result=m.seal(source,source,p/'out.wav',p/'out.json','甲乙丙丁',m.VERSION,evidence)
            self.assertNotIn('onset_refinement',result['decision']['edge_edits'][0]['evidence'])
            y,_=sf.read(p/'out.wav',dtype='int16');keep=result['sample_map'][0]
            offset=keep['output_start']+a-keep['source_start']
            np.testing.assert_array_equal(x[a:b],y[offset:offset+b-a])

    def test_verified_prefix_trim_is_before_master_and_legacy_remains_available(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'raw.wav';rate=48000;x=np.zeros(6*rate,dtype='int16')
            times=[[2700,3000],[3200,3500],[3700,4000],[4200,4500]]
            for a,b in times:x[a*48:b*48]=np.rint(1000*np.sin(np.arange((b-a)*48)*.05)).astype('int16')
            sf.write(source,x,rate,subtype='PCM_16')
            evidence={'source_sha256':m.digest(source),'samples':len(x),'sample_rate':rate,'models':[],
                      'asr':{'text':'甲乙丙丁','timestamp':times},'vad_ms':[[2500,4550]]}
            before=m.digest(source)
            new=m.seal(source,source,p/'new.wav',p/'new.json','甲乙丙丁',m.VERSION,evidence)
            self.assertEqual(new['decision']['edge_edits'][0]['boundary'],'leading_silence')
            self.assertGreater(new['sample_map'][0]['source_start'],2*rate)
            y,_=sf.read(p/'new.wav',dtype='int16')
            for a,b in times:
                keep=next(k for k in new['sample_map'] if k['source_start']<=a*48 and k['source_end']>=b*48)
                offset=keep['output_start']+a*48-keep['source_start']
                np.testing.assert_array_equal(x[a*48:b*48],y[offset:offset+(b-a)*48])
            old=m.seal(source,source,p/'old.wav',p/'old.json','甲乙丙丁',m.LEGACY_VERSION,evidence)
            self.assertEqual(old['version'],m.LEGACY_VERSION)
            self.assertEqual(old['sample_map'][0]['source_start'],0)
            self.assertNotEqual(old['fingerprint'],new['fingerprint'])
            coarse=m.seal(source,source,p/'coarse.wav',p/'coarse.json','甲乙丙丁',m.COARSE_VERSION,evidence)
            self.assertEqual(coarse['version'],m.COARSE_VERSION)
            self.assertLess(coarse['sample_map'][0]['source_start'],new['sample_map'][0]['source_start'])
            self.assertIn('onset_refinement',new['decision']['edge_edits'][0]['evidence'])
            self.assertEqual(m.digest(source),before)
            bad=copy.deepcopy(evidence);bad['asr']['text']='完全不同'
            uncertain=m.seal(source,source,p/'uncertain.wav',p/'uncertain.json','甲乙丙丁',m.VERSION,bad)
            self.assertEqual(uncertain['decision']['cuts'],[])
            # Even if denoising removed an unrecognized quiet onset, raw speech
            # energy vetoes trimming; denoised silence alone cannot authorize it.
            raw=p/'original-with-onset.wav';x[1000*48:1200*48]=1000
            sf.write(raw,x,rate,subtype='PCM_16')
            protected=m.seal(raw,source,p/'raw-protected.wav',p/'raw-protected.json',
                             '甲乙丙丁',m.VERSION,evidence)
            self.assertEqual(protected['sample_map'][0]['source_start'],0)

    def test_seam_cuts_require_matching_script_map_and_do_not_cut_word_internal_gap(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'joined.wav';rate=16000;x=np.zeros(8*rate,dtype='int16')
            times=[[100,500],[700,1000],[3700,4000],[4300,4700]]
            for a,b in times:x[a*16:b*16]=np.rint(1000*np.sin(np.arange((b-a)*16)*.05)).astype('int16')
            # A 219ms acoustic closure inside the third protected word must stay.
            x[3750*16:3969*16]=0
            sf.write(source,x,rate,subtype='PCM_16')
            evidence={'source_sha256':m.digest(source),'samples':len(x),'sample_rate':rate,'models':[],
                      'asr':{'text':'甲乙丙丁','timestamp':times},'vad_ms':[[0,1100],[3500,4800]]}
            manifest={'segments':[{'index':0,'start_sample':0,'samples':32000,'text_start':0,'text_end':2,
                'text_sha256':hashlib.sha256('甲乙'.encode()).hexdigest()},
                {'index':1,'start_sample':32000,'samples':96000,'text_start':2,'text_end':4,
                'text_sha256':hashlib.sha256('丙丁'.encode()).hexdigest()}]}
            receipt=m.seal(source,source,p/'new.wav',p/'new.json','甲乙丙丁',m.VERSION,evidence,segments=manifest)
            self.assertTrue(receipt['decision']['cuts'])
            for cut in receipt['decision']['cuts']:
                self.assertFalse(cut['start']<4000*16 and cut['end']>3700*16)
            manifest['segments'][1]['text_sha256']='bad'
            with self.assertRaises(ValueError):
                m.seal(source,source,p/'bad.wav',p/'bad.json','甲乙丙丁',m.VERSION,evidence,segments=manifest)

    def test_single_utterance_does_not_split_long_text_and_maps_all_characters(self):
        with tempfile.TemporaryDirectory() as d:
            calls=[];text='这是完整的一句话。'*80
            def generate(segment):calls.append(segment);return np.ones(1600,dtype='float32')*.1
            record=render_single(text,Path(d)/'single.wav',16000,generate)
            self.assertEqual(calls,[text]);self.assertEqual(record['text_chars'],len(text))
            self.assertFalse(record['concat_performed']);self.assertEqual(record['generation_calls'],1)
            self.assertEqual(record['segmentation'],'single')

if __name__=='__main__':unittest.main()
