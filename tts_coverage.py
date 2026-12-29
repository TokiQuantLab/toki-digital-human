"""Fail-closed content screening for generated speech.

Recognizer differences are review evidence, never a claim of TTS mispronunciation.
"""
import difflib
import hashlib
import re
import unicodedata

from whisper_review import MODEL_FILES as WHISPER_MODEL_FILES, RECOGNIZER as WHISPER_RECOGNIZER, OPTIONS as WHISPER_OPTIONS

VERSION = 'multilingual-content-coverage-v6'
POLICY = {'version':VERSION,'minimum_script_coverage':.95,'maximum_unmatched_run':12,
          'minimum_last_30_coverage':.9,'ending_window':'last_half_up_to_30_tokens_including_final_token',
          'failure_action':'retain_audio_and_stop_before_video',
          'english_acronym_spacing':'one Title word (3+ letters) + 2-4 uppercase consonants (excluding Y) or 2 uppercase vowels; other tokens exact',
          'independent_review':{'primary':'paraformer-zh','when':'any_primary_coverage_failure',
                                'requires':'same_audio_unprompted_full_script_token_match',
                                'latin_spelling':'identical CamelCase component spelling may be spaced',
                                'tie_breaker':{'recognizer':WHISPER_RECOGNIZER,
                                               'when':'different_transcripts_at_one_latin_word_and_verified_ending',
                                               'requires':'same_audio_unprompted_full_script_token_match'}}}
TOKEN = re.compile(r'[A-Za-z0-9]+|[^\W_]',re.UNICODE)
CAMEL_BOUNDARY = re.compile(r'(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
LATIN_WORD = re.compile(r'[a-z]+')
MINIMUM_VERIFIED_SUFFIX = 3
# Only an explicit initialism in the script licenses this boundary. Restrict
# ambiguous word-like suffixes (e.g. "Can NOT", "Stand BY") even in all caps.
BRAND = re.compile(r'([A-Z][a-z]{2,}) *([BCDFGHJKLMNPQRSTVWXZ]{2,4}|[AEIOU]{2})')


def language_for_text(text):
    if re.search(r'[\u3040-\u30ff\u31f0-\u31ff]',text):return 'ja'
    if re.search(r'[\uac00-\ud7af]',text):return 'ko'
    return 'zh'


def tokens(text):
    return TOKEN.findall(unicodedata.normalize('NFKC', text).lower())


def _original_span(raw, normalized, start, end):
    """Keep indices in the original sequence, including the ASR timing axis."""
    words = list(TOKEN.finditer(raw))
    if ([w.group().lower() for w in words] != normalized
            or any(not w.group().isascii() for w in words)):
        return None
    left, right = words[start].start(), words[end - 1].end()
    # Only standalone words. Do not cross hyphens, identifiers or punctuation.
    if (left and not raw[left - 1].isspace()) or not re.match(r'[.,!?:;]?(?:\s|$)', raw[right:]):
        return None
    return left, right


def _english_spacing(text, source, recognized, evidence, primary):
    if (evidence.get('language') != 'English' or evidence.get('recognizer') != 'qwen3-asr-0.6b'
            or len(primary['differences']) != 1):
        return None
    row = primary['differences'][0]
    a, b = row['script_start'], row['script_end']
    c, d = row['recognized_start'], row['recognized_end']
    if (row['operation'] != 'replace' or (b - a, d - c) not in ((1, 2), (2, 1))
            or source[:a] != recognized[:c] or source[b:] != recognized[d:]):
        return None
    transcript = evidence['asr']['text']
    script_span = _original_span(text, source, a, b)
    asr_span = _original_span(transcript, recognized, c, d)
    if not script_span or not asr_span:
        return None
    expected = text[slice(*script_span)]
    observed = transcript[slice(*asr_span)]
    brand = BRAND.fullmatch(expected)
    if not brand:
        return None
    stem, suffix = brand.groups()
    separator = ' +' if d - c == 2 else ''
    if not re.fullmatch(stem + separator + suffix, observed, re.ASCII | re.IGNORECASE):
        return None
    return {'method': 'english_initialism_spacing', 'status': 'matched',
            'primary': primary, 'source_sha256': evidence.get('source_sha256'),
            'transcript_sha256': hashlib.sha256(transcript.encode('utf8')).hexdigest(),
            'script_char_span': list(script_span), 'recognized_char_span': list(asr_span),
            'script': expected, 'recognized': observed}


def _review_tokens(script, transcript_tokens):
    """Accept spacing at CamelCase boundaries with exactly the original letters."""
    normalized = []
    index = 0
    for expected in TOKEN.findall(unicodedata.normalize('NFKC', script)):
        if index == len(transcript_tokens):
            break
        parts = [piece.lower() for piece in CAMEL_BOUNDARY.split(expected)]
        if len(parts) > 1 and transcript_tokens[index:index + len(parts)] == parts:
            normalized.append(expected.lower())
            index += len(parts)
        else:
            normalized.append(transcript_tokens[index])
            index += 1
    return normalized + transcript_tokens[index:]


def _isolated_disagreement(source, reviewed, recognized, primary, secondary):
    if (len(source) != len(reviewed) or secondary['failures']
            or 'final_script_span_not_verified' in primary['failures']):
        return False
    differences = [i for i, (expected, heard) in enumerate(zip(source, reviewed)) if expected != heard]
    if len(differences) != 1:
        return False
    index = differences[0]
    if (index >= len(source) - MINIMUM_VERIFIED_SUFFIX
            or not LATIN_WORD.fullmatch(source[index]) or not LATIN_WORD.fullmatch(reviewed[index])):
        return False
    return any(
        row['script_start'] <= index < row['script_end']
        and row['operation'] == 'replace'
        and reviewed[index] not in recognized[row['recognized_start']:row['recognized_end']]
        for row in primary['differences']
    )


def check(text, evidence, third_review=None):
    source = tokens(text)
    recognized = tokens(evidence.get('asr', {}).get('text', ''))
    primary = _compare(source, recognized, evidence, text, allow_spacing=True)
    if not primary['failures'] or evidence.get('recognizer') != 'paraformer-zh':
        return primary

    # The language detector already produces an independent transcript without
    # seeing the script. Compare the full sequence, including repeats and tail.
    secondary = evidence.get('language_detection') or {}
    source_sha = evidence.get('source_sha256')
    review = {'method': 'independent_full_script_match', 'source_sha256': source_sha}
    if (not source_sha or secondary.get('source_sha256') != source_sha
            or secondary.get('recognizer') != 'qwen3-asr-0.6b'
            or secondary.get('language_selection') != 'automatic_from_audio; language=None'
            or not isinstance(secondary.get('text'), str)):
        primary['recognition_review'] = {**review, 'status': 'evidence_unavailable_or_unbound'}
        return primary
    reviewed = _review_tokens(text, tokens(secondary['text']))
    comparison = _compare(source, reviewed, secondary, text)
    review.update({
        'unprompted_transcript_sha256': hashlib.sha256(secondary['text'].encode('utf-8')).hexdigest(),
        'secondary_transcript': secondary['text'],
        'secondary': comparison,
    })
    if source and reviewed == source:
        return {**comparison, 'recognition_review': {**review, 'status': 'matched', 'primary': primary}}
    if _isolated_disagreement(source, reviewed, recognized, primary, comparison):
        review['tie_breaker'] = {'recognizer': WHISPER_RECOGNIZER, 'status': 'needed'}
        if third_review is None:
            return {**primary, 'recognition_review': {**review, 'status': 'transcript_mismatch'}}
        if (third_review.get('source_sha256') != source_sha
                or third_review.get('recognizer') != WHISPER_RECOGNIZER
                or third_review.get('model_sha256') != WHISPER_MODEL_FILES['model.bin']
                or third_review.get('options') != WHISPER_OPTIONS
                or not isinstance(third_review.get('text'), str)):
            review['tie_breaker']['status'] = 'evidence_unavailable_or_unbound'
        else:
            third_tokens = _review_tokens(text, tokens(third_review['text']))
            third_comparison = _compare(source, third_tokens, third_review, text)
            matched = third_tokens == source
            review['tie_breaker'] = {**third_review, 'comparison': third_comparison,
                                     'status': 'matched' if matched else 'transcript_mismatch'}
            if matched:
                return {**third_comparison, 'recognition_review': {**review, 'status': 'matched', 'primary': primary}}
    return {**primary, 'recognition_review': {**review, 'status': 'transcript_mismatch'}}


def failure_detail(content):
    """Short user-facing error. Full alignment differences stay in the receipt."""
    labels = {
        'insufficient_asr_script_coverage': '识别内容与文稿差异较大',
        'final_script_span_not_verified': '结尾内容未能确认',
        'long_unmatched_script_span': '部分文稿内容未能确认',
        'long_unmatched_recognized_span': '识别到较多文稿之外的内容',
    }
    reason = '、'.join(labels.get(code, '内容需要复核') for code in content['failures'])
    review = content.get('recognition_review', {})
    if review.get('status') == 'evidence_unavailable_or_unbound':
        return f'{reason}。独立复核缺少与本次音频匹配的有效证据。'
    if review.get('status') == 'transcript_mismatch':
        examples = []
        for row in review['secondary']['differences'][:2]:
            expected = row['script'][:24] or '无对应文稿'
            heard = row['recognized'][:24] or '未识别到'
            examples.append(f'「{expected}」→「{heard}」')
        detail = f'{reason}。独立复核仍有差异：' + '、'.join(examples) + '。'
        tie_breaker = review.get('tie_breaker', {}).get('status')
        if tie_breaker == 'evidence_unavailable_or_unbound':
            detail += '第三路复核缺少与本次配音匹配的有效证据。'
        elif tie_breaker == 'transcript_mismatch':
            detail += '第三路复核也未确认全文。'
        return detail
    return reason + '。'


def _compare(source, recognized, evidence, text, *, allow_spacing=False):
    matching=difflib.SequenceMatcher(None,source,recognized,autojunk=False)
    covered=set();differences=[];max_missing=max_extra=0
    for a,b,n in matching.get_matching_blocks():covered.update(range(a,a+n))
    for kind,a,b,c,d in matching.get_opcodes():
        if kind=='equal':continue
        max_missing=max(max_missing,b-a);max_extra=max(max_extra,d-c)
        differences.append({'operation':kind,'script_start':a,'script_end':b,
                            'recognized_start':c,'recognized_end':d,
                            'script':''.join(source[a:b]),'recognized':''.join(recognized[c:d])})
    primary = _score(source, recognized, evidence, text, covered, differences, max_missing, max_extra)
    if allow_spacing and primary['failures']:
        review = _english_spacing(text, source, recognized, evidence, primary)
        if review:
            # The only unmatched block is verified. Keep the real ASR length
            # and original match positions when rescoring, including the tail.
            row = differences[0]
            covered.update(range(row['script_start'], row['script_end']))
            verified = _score(source, recognized, evidence, text, covered, [], 0, 0)
            return {**verified, 'spacing_review': review}
    return primary


def _score(source, recognized, evidence, text, covered, differences, max_missing, max_extra):
    ratio=len(covered)/max(1,len(source))
    last_30 = range(max(0, len(source) - 30), len(source))
    ending_size = min(30, (len(source) + 1) // 2)
    ending = range(len(source) - ending_size, len(source))
    tail_ratio = sum(i in covered for i in last_30) / max(1, len(last_30))
    ending_ratio = sum(i in covered for i in ending) / max(1, ending_size)
    failures = []
    if not source or ratio<POLICY['minimum_script_coverage']:failures.append('insufficient_asr_script_coverage')
    if max_missing>POLICY['maximum_unmatched_run']:failures.append('long_unmatched_script_span')
    if max_extra>POLICY['maximum_unmatched_run']:failures.append('long_unmatched_recognized_span')
    if ending_ratio < POLICY['minimum_last_30_coverage'] or len(source) - 1 not in covered:
        failures.append('final_script_span_not_verified')
    return {'version':VERSION,'status':'quality_failed' if failures else 'automated_content_passed',
            'policy':POLICY,'script_tokens':len(source),'recognized_tokens':len(recognized),
            'language':evidence.get('language',language_for_text(text)),'recognizer':evidence.get('recognizer','paraformer-zh'),
            'matched_script_fraction':ratio,'last_30_script_token_coverage':tail_ratio,
            'ending_script_token_coverage':ending_ratio,'ending_script_tokens':ending_size,
            'largest_unmatched_script_run':max_missing,'largest_unmatched_recognized_run':max_extra,
            'failures':failures,'differences':differences,'listening_review':'not_performed',
            'meaning':'ASR consistency screen; discrepancies require review and are not proof of TTS wrong words'}
