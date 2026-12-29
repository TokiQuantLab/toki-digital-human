import copy,json,sys,tempfile,unittest
from pathlib import Path
import numpy as np
import soundfile as sf
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from semantic_tts import (VERSION,RECIPE_VERSION,split_text,render_complete,validate_receipt,fingerprint)

class SemanticTests(unittest.TestCase):
    def test_common_sentence_endings_quotes_and_no_mid_sentence_fallback(self):
        for ending in ['。','！','？','!','?','. ','。”','？』']:
            with self.subTest(ending=ending):
                text='甲'*490+ending+'乙'*50+'。'
                chunks=split_text(text)
                self.assertEqual(''.join(chunks),text)
                self.assertTrue(all(len(c)<=500 for c in chunks))
                self.assertEqual(len(chunks),2)
                self.assertFalse(chunks[0].endswith('甲'))
        with self.assertRaises(ValueError):split_text('甲'*491+'3.14'+'乙'*50+'。')
        with self.assertRaises(ValueError):split_text('甲'*501)

    def test_assembler_exact_order_calls_pcm_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'speech.wav';text=('甲'*240+'。')*5;calls=[]
            def generate(chunk):
                calls.append(chunk)
                return np.full(1600,.05*len(calls),dtype='float32')
            manifest=render_complete(text,path,16000,generate)
            self.assertEqual(''.join(calls),text)
            self.assertEqual(len(calls),3)
            self.assertEqual(sf.info(path).frames,4800)
            implementation={'test':'assembler'};fp=fingerprint(implementation)
            recipe={**manifest,'version':RECIPE_VERSION,'generation_version':VERSION,'generation_fingerprint':fp,
                    'generation_implementation':implementation,
                    'generation_checks':[{'segment_index':r['index'],'text_sha256':r['text_sha256']} for r in manifest['segments']]}
            self.assertTrue(validate_receipt(text,path,recipe,fp))
            for name in ['count','order','boundary','text','pcm']:
                bad=copy.deepcopy(recipe)
                if name=='count':bad['generation_calls']=1
                if name=='order':bad['segments'].reverse()
                if name=='boundary':bad['segments'][1]['start_sample']+=1
                if name=='text':bad['segments'][1]['text']='丢失了原文'
                if name=='pcm':bad['segments'][1]['pcm_sha256']='0'*64
                with self.subTest(name=name),self.assertRaises(ValueError):validate_receipt(text,path,bad,fp)

if __name__=='__main__':unittest.main()
