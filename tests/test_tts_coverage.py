import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from tts_coverage import check, failure_detail
from whisper_review import MODEL_FILES, OPTIONS, RECOGNIZER


def evidence_for(primary, independent):
    source_sha = 'a' * 64
    return {'recognizer': 'paraformer-zh', 'language': 'Chinese', 'source_sha256': source_sha,
            'asr': {'text': primary},
            'language_detection': {'recognizer': 'qwen3-asr-0.6b', 'language': 'Chinese',
                                   'source_sha256': source_sha,
                                   'language_selection': 'automatic_from_audio; language=None',
                                   'text': independent}}

class CoverageTests(unittest.TestCase):
    def test_proper_name_conflict_needs_independent_same_audio_full_match(self):
        text = '我是Toki，这里是TokiQuantLab。我想在这里和你一起探索金融市场、AI以及下一代金融科技。'
        primary = text.replace('TokiQuantLab', 'turkey CATL lab').replace('Toki', 'turkey')
        evidence = {'recognizer': 'paraformer-zh', 'language': 'Chinese', 'source_sha256': 'a' * 64,
                    'asr': {'text': primary}}
        self.assertEqual(check(text, evidence)['status'], 'quality_failed')
        secondary = {'recognizer': 'qwen3-asr-0.6b', 'language': 'Chinese', 'source_sha256': 'a' * 64,
                     'language_selection': 'automatic_from_audio; language=None', 'text': text}
        evidence['language_detection'] = secondary
        result = check(text, evidence)
        self.assertEqual(result['status'], 'automated_content_passed')
        self.assertEqual(result['recognition_review']['primary']['matched_script_fraction'], .9375)
        self.assertEqual(result['matched_script_fraction'], 1)
        evidence['language_detection'] = {**secondary, 'text': text.replace('TokiQuantLab', 'Toki Quant Lab')}
        self.assertEqual(check(text, evidence)['status'], 'automated_content_passed')
        for change in ({'source_sha256': 'b' * 64}, {'text': primary},
                       {'text': text.replace('TokiQuantLab', 'Toki Quantum Club')},
                       {'text': text.replace('TokiQuantLab', 'Toki Quantum Lab')},
                       {'text': text.replace('TokiQuantLab', '')}, {'text': text[:-12]},
                       {'text': text + '无关的内容'}, {'language_selection': 'prompted'}):
            with self.subTest(change=change):
                evidence['language_detection'] = {**secondary, **change}
                self.assertEqual(check(text, evidence)['status'], 'quality_failed')

    def test_new_voice_mixed_script_disagreement_is_checked_and_can_still_fail(self):
        text = '我是 Toki，这里是 TokiQuantLab。我想在这里，和你一起探索金融市场、AI，以及下一代金融科技。'
        primary = 'whats talking 这里是 token 宽乐带 我想在这里和你一起探索金融市场AI以及下一代金融科技'
        independent = '我是Tokyo，这里是Tokyo Cloud Lab。我想在这里和你一起探索金融市场、AI以及下一代金融科技。'
        result = check(text, evidence_for(primary, independent))
        self.assertEqual(result['status'], 'quality_failed')
        self.assertEqual(result['recognition_review']['status'], 'transcript_mismatch')
        self.assertIn('tokyo', failure_detail(result))
        result = check(text, evidence_for(primary, text))
        self.assertEqual(result['status'], 'automated_content_passed')
        self.assertEqual(result['recognition_review']['status'], 'matched')

    def test_non_brand_review_and_exact_match_even_when_secondary_threshold_passes(self):
        text = '今天我们用 WebSocket 传输数据。' + '系统已经连接并开始工作。' * 6
        primary = '早上的会议到此结束，下午讨论后续的安排。'
        confirmed = text.replace('WebSocket', 'Web Socket')
        result = check(text, evidence_for(primary, confirmed))
        self.assertEqual(result['status'], 'automated_content_passed')
        for mismatch in (confirmed.replace('Web Socket', 'Web Server'),
                         confirmed.replace('Web Socket', ''), confirmed[:-10],
                         confirmed.replace('Web Socket', 'Web Socket Web Socket'),
                         confirmed + '额外内容' * 10):
            with self.subTest(mismatch=mismatch):
                result = check(text, evidence_for(primary, mismatch))
                self.assertEqual(result['status'], 'quality_failed')
                self.assertEqual(result['recognition_review']['status'], 'transcript_mismatch')

    def test_short_opening_disagreement_reaches_third_review_only_for_exact_bound_audio(self):
        text = '我是 Nilo。我想在这里，和你一起探索金融市场、AI，以及下一代金融科技。'
        primary = 'whatspeaking 我想在这里和你一起探索金融市场AI以及下一代金融科技'
        secondary = text.replace('Nilo', 'Nile')
        evidence = evidence_for(primary, secondary)
        result = check(text, evidence)
        self.assertEqual(result['failures'], ['insufficient_asr_script_coverage'])
        self.assertLess(result['last_30_script_token_coverage'], .9)
        self.assertEqual(result['ending_script_token_coverage'], 1)
        self.assertNotIn('结尾内容未能确认', failure_detail(result))
        self.assertEqual(result['recognition_review']['tie_breaker']['status'], 'needed')

        third = {'source_sha256': evidence['source_sha256'], 'recognizer': RECOGNIZER,
                 'model_sha256': MODEL_FILES['model.bin'], 'options': OPTIONS, 'text': text}
        verified = check(text, evidence, third)
        self.assertEqual(verified['status'], 'automated_content_passed')
        self.assertEqual(verified['recognition_review']['tie_breaker']['status'], 'matched')

        for change in ({'source_sha256': 'b' * 64}, {'model_sha256': 'b' * 64},
                       {'options': {**OPTIONS, 'hotwords': 'Nilo'}}, {'text': secondary},
                       {'text': text[:-5]}, {'text': text + ' 多说一句。'}):
            with self.subTest(change=change):
                result = check(text, evidence, {**third, **change})
                self.assertEqual(result['status'], 'quality_failed')
                self.assertNotEqual(result['recognition_review']['tie_breaker']['status'], 'matched')

    def test_third_review_caps_scope_and_preserves_ending_protection(self):
        text = '我是 Nilo。我想在这里，和你一起探索金融市场、AI，以及下一代金融科技。'
        primary = 'whatspeaking 我想在这里和你一起探索金融市场AI以及下一代金融科技'
        secondary = text.replace('Nilo', 'Nile')
        ineligible = (
            (primary, secondary.replace('AI', 'AR')),
            (primary, text.replace('Nilo', '').replace('AI', 'AR')),
            (primary, text.replace('Nilo', '尼罗')),
            (primary, secondary[:-5]),
            (primary.replace('whatspeaking', 'Nile'), secondary),
            (primary[:-1], secondary),
        )
        for heard, independent in ineligible:
            with self.subTest(heard=heard, independent=independent):
                result = check(text, evidence_for(heard, independent))
                self.assertEqual(result['status'], 'quality_failed')
                self.assertNotIn('tie_breaker', result['recognition_review'])
        missing_last_token = check(text, {'asr': {'text': text[:-2]}})
        self.assertIn('final_script_span_not_verified', missing_last_token['failures'])
        self.assertIn('结尾内容未能确认', failure_detail(missing_last_token))

    def test_japanese_kana_are_counted_and_wrong_chinese_recognition_fails(self):
        text='泣いてもいいよ。そばにいるから。'
        good=check(text,{'asr':{'text':'泣いてもいいよ、そばにいるから。'},'language':'Japanese','recognizer':'qwen3-asr-0.6b'})
        self.assertEqual(good['status'],'automated_content_passed')
        self.assertEqual(good['script_tokens'],14)
        self.assertEqual(good['language'],'Japanese')
        bad=check(text,{'asr':{'text':'来一点猛溢油手把你的干了'}})
        self.assertEqual(bad['status'],'quality_failed')
        self.assertEqual(check(text,{'asr':{'text':'泣いてもいいよ。'}})['status'],'quality_failed')

    def test_other_scripts_are_not_silently_dropped(self):
        for text in ('مرحبا بك','안녕하세요','Привет мир','สวัสดี'):
            with self.subTest(text=text):
                result=check(text,{'asr':{'text':text}})
                self.assertEqual(result['status'],'automated_content_passed')
                self.assertGreater(result['script_tokens'],0)
                self.assertEqual(check(text,{'asr':{'text':''}})['status'],'quality_failed')
    def test_missing_middle_and_missing_ending_fail_without_claiming_wrong_pronunciation(self):
        text='甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥乾坤震巽坎离艮兑'*20
        good=check(text,{'asr':{'text':text}})
        self.assertEqual(good['status'],'automated_content_passed')
        self.assertEqual(good['listening_review'],'not_performed')
        bad=check(text,{'asr':{'text':text[:200]+text[260:]}})
        self.assertEqual(bad['status'],'quality_failed')
        self.assertIn('long_unmatched_script_span',bad['failures'])
        tail=check(text,{'asr':{'text':text[:-35]}})
        self.assertEqual(tail['status'],'quality_failed')
        self.assertIn('final_script_span_not_verified',tail['failures'])

if __name__=='__main__':unittest.main()
