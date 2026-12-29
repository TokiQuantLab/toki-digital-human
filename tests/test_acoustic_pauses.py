import sys,tempfile,unittest
from pathlib import Path
import numpy as np
import soundfile as sf
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import audio_master as master

class AcousticPauseTests(unittest.TestCase):
    def test_measured_pause_can_exceed_coarse_gap_without_cutting_any_guard(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'source.wav';rate=48000
            x=np.zeros(4*rate,dtype='float32');phones=[(200,500),(1750,2050),(2200,2500),(2650,2950)]
            for a,b in phones:x[a*48:b*48]=.1*np.sin(np.arange((b-a)*48)*.04)
            sf.write(source,x,rate,subtype='PCM_16')
            evidence={'source_sha256':master.digest(source),'sample_rate':rate,'samples':len(x),
                'asr':{'text':'甲乙丙丁','timestamp':[[300,800],[1300,1900],[2200,2500],[2650,2950]]},
                'vad_ms':[[180,520],[1730,2070],[2180,2520],[2630,2970]]}
            r=master.seal(source,source,p/'out.wav',p/'out.json','甲。乙丙丁',master.VERSION,evidence)
            self.assertTrue(any(c['boundary']=='matched_acoustic_sentence' for c in r['decision']['cuts']))
            a,_=sf.read(source,dtype='int16');b,_=sf.read(p/'out.wav',dtype='int16')
            for cut in r['decision']['cuts']:
                self.assertFalse(master._overlap(cut['start']-240,cut['end']+240,r['decision']['protected_ranges']))
            for start,end in phones:
                keep=next(k for k in r['sample_map'] if k['source_start']<=start*48 and k['source_end']>=end*48)
                out=keep['output_start']+start*48-keep['source_start']
                np.testing.assert_array_equal(a[start*48:end*48],b[out:out+(end-start)*48])

    def test_quiet_lexical_speech_never_becomes_an_unprotected_pause(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'source.wav';x=np.zeros(4*48000,dtype='float32')
            for a,b in [(200,500),(1750,2050),(2200,2500),(2650,2950)]:
                x[a*48:b*48]=.001*np.sin(np.arange((b-a)*48)*.04)
            sf.write(source,x,48000,subtype='PCM_16')
            e={'source_sha256':master.digest(source),'sample_rate':48000,'samples':len(x),
               'asr':{'text':'甲乙丙丁','timestamp':[[200,500],[1750,2050],[2200,2500],[2650,2950]]},
               'vad_ms':[[180,520],[1730,2070],[2180,2520],[2630,2970]]}
            r=master.seal(source,source,p/'out.wav',p/'out.json','甲。乙丙丁',master.VERSION,e)
            a,_=sf.read(source,dtype='int16');b,_=sf.read(p/'out.wav',dtype='int16')
            for start,end in [(200,500),(1750,2050),(2200,2500),(2650,2950)]:
                keep=next(k for k in r['sample_map'] if k['source_start']<=start*48 and k['source_end']>=end*48)
                out=keep['output_start']+start*48-keep['source_start']
                np.testing.assert_array_equal(a[start*48:end*48],b[out:out+(end-start)*48])

if __name__=='__main__':unittest.main()
