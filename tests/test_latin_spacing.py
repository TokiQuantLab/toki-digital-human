"""English ASR spacing checks on synthetic text only. No model invocation."""
import copy
import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tts_coverage import POLICY, check, tokens


def evidence(transcript, **changes):
    return {'language': 'English', 'recognizer': 'qwen3-asr-0.6b',
            'source_sha256': 'b' * 64,
            'asr': {'text': transcript, 'timestamp': []}, **changes}


class EnglishSpacingTests(unittest.TestCase):
    def assert_blocked(self, script, heard, **changes):
        result = check(script, evidence(heard, **changes))
        self.assertEqual(result['status'], 'quality_failed')
        self.assertTrue(result['failures'])
        self.assertNotIn('spacing_review', result)
        return result

    def test_raw_indices_and_evidence_are_preserved(self):
        script = 'A car ad. Lib TV calls now.'
        heard = 'A car ad. libtv calls now.'
        original = evidence(heard)
        original['asr']['timestamp'] = [[i * 100, (i + 1) * 100] for i in range(6)]
        snapshot = copy.deepcopy(original)
        result = check(script, original)
        self.assertEqual(original, snapshot)
        self.assertEqual(tokens(script)[3:5], ['lib', 'tv'])
        self.assertEqual(tokens(heard)[3:4], ['libtv'])
        self.assertEqual((result['script_tokens'], result['recognized_tokens']), (7, 6))
        self.assertEqual(result['failures'], [])
        self.assertEqual(result['matched_script_fraction'], 1)
        self.assertEqual(result['ending_script_token_coverage'], 1)
        review = result['spacing_review']
        self.assertEqual(review['source_sha256'], snapshot['source_sha256'])
        self.assertEqual(review['transcript_sha256'], hashlib.sha256(heard.encode()).hexdigest())
        self.assertEqual(script[slice(*review['script_char_span'])], 'Lib TV')
        self.assertEqual(heard[slice(*review['recognized_char_span'])], 'libtv')
        raw = review['primary']
        self.assertEqual(raw['status'], 'quality_failed')
        self.assertEqual(raw['matched_script_fraction'], 5/7)
        self.assertIn('final_script_span_not_verified', raw['failures'])
        row, = raw['differences']
        self.assertEqual((row['script_start'], row['script_end']), (3, 5))
        self.assertEqual((row['recognized_start'], row['recognized_end']), (3, 4))
        self.assertEqual(original['asr']['timestamp'][row['recognized_end']], [400, 500])

    def test_bidirectional_exact_boundary_at_start_middle_or_tail(self):
        pairs = [('Lib TV is live.', 'LibTV is live.'),
                 ('LibTV is live.', 'lib tv is live.'),
                 ('Now watch Nova  XR!', 'Now watch novaxr!'),
                 ('Stream ArcBBC now.', 'stream arc bbc now'),
                 ('Meet Delta AI.', 'Meet DELTAAI.'),
                 ('EchoVR', 'echo vr')]
        for script, heard in pairs:
            with self.subTest(script=script):
                result = check(script, evidence(heard))
                self.assertEqual(result['status'], 'automated_content_passed')
                self.assertEqual(result['spacing_review']['status'], 'matched')
                self.assertEqual(result['recognized_tokens'], len(tokens(heard)))
                self.assertEqual(result['ending_script_token_coverage'], 1)

    def test_spelling_differences_and_surrounding_edits_are_not_rescued(self):
        for heard in ('A card on LibTV.', 'A car edit on LibTV.', 'A car ad on loop TV.',
                      'A car ad on LipTV.', 'A car ad on LibVT.', 'A car ad on LibT.',
                      'A car ad on LibTTV.', 'A car ad on TV Lib.', 'A car ad LibTV.',
                      'A car ad now on LibTV.', 'A car ad on LibTV twice.'):
            with self.subTest(heard=heard):
                self.assert_blocked('A car ad on Lib TV.', heard)
        self.assert_blocked('A car ad.', 'A card.')
        self.assert_blocked('A car ad.', 'A car edit.')
        self.assert_blocked('Lib TV.', 'Loop TV.')
        self.assert_blocked('Lib TV.', 'LipTV.')

    def test_no_general_join_split_or_guess_from_recognizer_case(self):
        for script, heard in [('ice cream', 'icecream'), ('car ad', 'carad'),
                              ('The rapist', 'therapist'), ('Can NOT', 'cannot'),
                              ('Now HERE', 'nowhere'), ('Log IN', 'login'), ('Stand BY', 'standby'),
                              ('Some ONE', 'someone'), ('Lib Tv', 'LibTV'),
                              ('lib TV', 'LibTV'), ('Lib tv', 'LibTV'),
                              ('LIB TV', 'libtv'), ('libtv', 'Lib TV'),
                              ('LibTV', 'li btv'), ('LibTV', 'libt v'),
                              ('Lib TV and Nova XR', 'libtv and novaxr')]:
            with self.subTest(script=script, heard=heard):
                self.assert_blocked(script, heard)

    def test_raw_adjacency_and_outer_boundaries(self):
        pairs = [('Lib' + sep + 'TV', 'libtv') for sep in ('-', '.', ' / ', ',', '\n', '_', '\u200b', '：')]
        pairs += [('LibTV', 'lib-tv'), ('LibTV', 'lib. tv'), ('LibTV', 'lib\ntv'),
                  ('my-Lib TV', 'my-libtv'), ('Lib TV_now', 'libtv_now'),
                  ("Lib TV's", "libtv's"), ('Lib TV.net', 'libtv.net'),
                  ('Lib TV', 'ＬibTV'), ('Ｌib TV', 'libtv'), ('Lib TV2', 'libtv2'),
                  ('Lib2 TV', 'lib2tv'), ('Lib TV', 'libtⅴ'), ('Lib TV', 'lib tvx')]
        for script, heard in pairs:
            with self.subTest(script=script, heard=heard):
                self.assert_blocked(script, heard)

    def test_language_and_recognizer_scope(self):
        for lang in ('Chinese', 'Japanese', 'Korean', 'unknown', None):
            with self.subTest(lang=lang):
                self.assert_blocked('Lib TV', 'libtv', language=lang)
        self.assert_blocked('Lib TV', 'libtv', recognizer='paraformer-zh')
        self.assert_blocked('你好 Lib TV', '你好 libtv')
        self.assert_blocked('Lib TV 日本', 'libtv 日本')
        self.assert_blocked('Lib TV 23', 'libtv 32')

    def test_original_quality_and_tail_thresholds_including_last_token(self):
        self.assertEqual(POLICY['minimum_script_coverage'], .95)
        self.assertEqual(POLICY['minimum_last_30_coverage'], .9)
        self.assertEqual(POLICY['maximum_unmatched_run'], 12)
        prefix = ' '.join('word' + str(i) for i in range(50))
        result = self.assert_blocked(prefix + ' Lib TV end', prefix + ' libtv')
        self.assertIn('final_script_span_not_verified', result['failures'])
        result = self.assert_blocked(prefix + ' Lib TV end', prefix + ' libtv finish')
        self.assertIn('final_script_span_not_verified', result['failures'])
        # One other error would otherwise be hidden by the 95% threshold.
        self.assert_blocked(prefix + ' Lib TV end', prefix.replace('word1 ', 'oops ') + ' libtv end')
        good = check('Look at Lib TV.', evidence('look at lib tv'))
        self.assertEqual(good['status'], 'automated_content_passed')
        self.assertNotIn('spacing_review', good)


if __name__ == '__main__':
    unittest.main()
