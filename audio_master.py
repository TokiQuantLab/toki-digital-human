"""Conservative pause editing and immutable sample provenance for the existing chain.

Cuts require agreement of recognized text/time, source punctuation, VAD and quiet
samples. Low volume alone can never authorize a cut. Uncertain speech is retained.
"""
import difflib
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import uuid

import numpy as np
import soundfile as sf

LEGACY_VERSION = 'protected-pauses-v1'
COARSE_VERSION = 'protected-pauses-v2'
VERSION = 'protected-pauses-v3'
from audio_edges import POLICY as EDGE_POLICY, COARSE_POLICY as COARSE_EDGE_POLICY, extend_plan
from speech_timing import timing_view, VERSION as TIMING_PARSER_VERSION
EDGE_BOUND_MS = 100
VOICE_ID = '0' * 32  # Synthetic legacy test fixture only
POLICY = {'version': LEGACY_VERSION, 'word_pre_ms': 100, 'word_post_ms': 150,
          'sentence_gap_ms': 650, 'clause_gap_ms': 400, 'phrase_gap_ms': 280,
          'minimum_excess_ms': 200, 'fade_ms': 5, 'minimum_match': 0.90,
          'rms_ceiling_db': -50, 'peak_ceiling_db': -40,
          'relative_rms_db': -28, 'edges': 'preserved',
          'timing_parser_version': TIMING_PARSER_VERSION, 'edge_bound_ms': EDGE_BOUND_MS}
LEGACY_POLICY = dict(POLICY)
COARSE_POLICY = dict(POLICY, version=COARSE_VERSION, edges='verified_generated_utterance_edges', edge_policy=COARSE_EDGE_POLICY)
POLICY = dict(POLICY, version=VERSION, edges='verified_generated_utterance_edges', edge_policy=EDGE_POLICY)
TOKEN = re.compile(r'[\u3400-\u9fff]|[A-Za-z0-9]+(?:[\u2019\x27][A-Za-z]+)?')


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1048576), b''):
            h.update(block)
    return h.hexdigest()


def policy_for(requested, voice_id):
    from audio_gate import PROCESSING_VERSION
    if requested not in ('auto', 'off', PROCESSING_VERSION, VERSION, LEGACY_VERSION, COARSE_VERSION):
        raise ValueError('Unknown audio processing policy')
    return PROCESSING_VERSION if requested == 'auto' else requested


def capabilities(home):
    from audio_gate import capabilities as gate_capabilities,PROCESSING_VERSION
    gate=gate_capabilities(home)
    root = Path(home) / 'models/speech-analysis'
    return {'version': PROCESSING_VERSION, 'owner': 'server', 'default': 'auto',
            'timing_parser_version': TIMING_PARSER_VERSION,
            'processing_fingerprint': gate['policy_fingerprint'],
            'fingerprint_schema':gate['fingerprint_schema'],'processing_identity':gate['processing_identity'],
            'fingerprint_derivation':gate['fingerprint_derivation'],
            'auto_voice_id': None, 'auto_scope':'all_voices', 'choices': ['auto', 'off', LEGACY_VERSION, COARSE_VERSION, VERSION, PROCESSING_VERSION],
            'edge_policy': EDGE_POLICY, 'legacy_policy_available': True,
            'ready': gate['ready'] and all((root / name).is_file() for name in
                         ('provenance.json', 'paraformer-zh/model.pt', 'fsmn-vad/model.pt')),
            'video_source_job': True, 'reuse_cleaned_tts': True,
            'uncertain_boundaries': 'preserve', 'edges': 'verified_generated_utterance_edges',
            'legacy_edges': 'preserved'}


def analyze(source, destination, python, home):
    env = os.environ.copy()
    env.update(CUDA_VISIBLE_DEVICES='', HF_HUB_OFFLINE='1', MODELSCOPE_OFFLINE='1',
               OMP_NUM_THREADS='4', MKL_NUM_THREADS='4')
    log = destination.with_suffix('.log')
    with log.open('w', encoding='utf8') as stream:
        command=[python, str(Path(__file__).with_name('speech_analysis_worker.py')),
                        '--input', str(source), '--output', str(destination),
                        '--model-root', str(Path(home) / 'models/speech-analysis')]
        subprocess.run(command,
                       env=env, stdout=stream, stderr=subprocess.STDOUT,
                       check=True, timeout=7200)
    return json.loads(destination.read_text(encoding='utf8'))


def _overlap(a, b, ranges):
    return any(a < end and b > start for start, end in ranges)


def bounded_word_times(raw, duration_ms):
    """Intersect only bounded outer word intervals with the real source clock.

    The installed FunASR timestamp estimator can emit a slightly negative first
    onset or a last end after the waveform. Never shift/stretch the clock. An
    invalid interior interval or a large/empty outer interval remains uncertain.
    """
    normalized, adjusted = [], []
    for index, pair in enumerate(raw):
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2 or
                not all(type(t) in (int, float) and math.isfinite(t) for t in pair)):
            return None, [], 'invalid_token_time_shape'
        a, b = pair
        if b <= a:
            return None, [], 'empty_or_reversed_token_time'
        if a < 0 and (index != 0 or a < -EDGE_BOUND_MS):
            return None, [], 'invalid_interior_or_large_edge_time'
        if b > duration_ms and (index != len(raw)-1 or b > duration_ms+EDGE_BOUND_MS):
            return None, [], 'invalid_interior_or_large_edge_time'
        clamped = [max(0, a), min(duration_ms, b)]
        if clamped[1] <= clamped[0]:
            return None, [], 'token_outside_source_clock'
        if clamped != list(pair):
            adjusted.append({'index': index, 'raw_ms': list(pair), 'bounded_ms': clamped,
                             'adjacent_cut_context': 'excluded'})
        normalized.append(clamped)
    return normalized, adjusted, None


def plan(source, text, evidence):
    info = sf.info(source)
    rate, total = info.samplerate, info.frames
    if (evidence.get('source_sha256') != digest(source) or
            (evidence.get('sample_rate'), evidence.get('samples')) != (rate, total)):
        raise ValueError('Speech evidence does not belong to this WAV')
    asr,uncertain,timing_audit = timing_view(evidence)
    recognized = list(TOKEN.finditer(asr.get('text', '')))
    script = list(TOKEN.finditer(text))
    times = asr.get('timestamp', [])
    base = {'cuts': [], 'protected_ranges': [], 'match': 0, 'status': 'preserved_uncertain',
            'reason': 'missing_or_ambiguous_token_times',
            'timing_parser_version': TIMING_PARSER_VERSION,
            'timing_counts': {'recognized': len(recognized), 'timestamps': len(times), 'script': len(script)},
            'timing_alignment':timing_audit}
    if not script or len(recognized) != len(times) or len(times) < 2:
        return base
    times, adjustments, timing_error = bounded_word_times(times, total * 1000 / rate)
    if timing_error:
        base['reason'] = timing_error
        return base
    base['edge_time_adjustments'] = adjustments
    excluded_context = {item['index'] for item in adjustments}
    # FunASR may overlap a few word times at a VAD seam. Protect their union;
    # an uncertain seam must not disable valid, independently protected gaps.
    base['overlapping_token_pairs'] = [i for i in range(1, len(times)) if times[i][0] < times[i-1][1]]
    matcher = difflib.SequenceMatcher(None, [m.group().lower() for m in recognized],
                                      [m.group().lower() for m in script], autojunk=False)
    matched = {}
    for block in matcher.get_matching_blocks():
        for k in range(block.size):
            matched[block.a+k] = block.b+k
    ratio = len(matched) / max(len(script), len(recognized))
    base['match'] = round(ratio, 5)
    ms = lambda value: int(round(value * rate / 1000))
    protected = [(max(0, ms(a-POLICY['word_pre_ms'])), min(total, ms(b+POLICY['word_post_ms'])))
                 for a, b in times]
    vad = evidence.get('vad_ms', [])
    if not vad or any(len(pair) != 2 or pair[0] < 0 or pair[1] <= pair[0] or
                      pair[1] > total * 1000 / rate + 20 for pair in vad):
        return base
    protected += [(max(0, ms(a)), min(total, ms(b))) for a, b in vad]
    protected += [(max(0,ms(a-POLICY['word_pre_ms'])),min(total,ms(b+POLICY['word_post_ms']))) for a,b in uncertain]
    base['protected_ranges'] = sorted(protected)
    if ratio < POLICY['minimum_match']:
        base['reason'] = 'recognition_script_mismatch'
        return base
    # Additional amplitude veto, never the speech detector or cut authorization.
    with sf.SoundFile(source) as stream:
        speech_rms = []
        for a, b in times[:200]:
            stream.seek(ms(a))
            x = stream.read(max(1, ms(b)-ms(a)), dtype='float32')
            speech_rms.append(float(np.sqrt(np.mean(x*x))))
    ceiling = min(10**(POLICY['rms_ceiling_db']/20),
                  float(np.median(speech_rms)) * 10**(POLICY['relative_rms_db']/20))
    peak_limit = 10**(POLICY['peak_ceiling_db']/20)
    fade = ms(POLICY['fade_ms'])
    candidates = []
    with sf.SoundFile(source) as stream:
        for i in range(len(times)-1):
            # Require the neighboring lexical context, not only two guessed words.
            context = range(max(0, i-1), min(len(times), i+3))
            if any(k not in matched or k in excluded_context for k in context):
                continue
            if matched[i+1] != matched[i] + 1:
                continue
            punctuation = text[script[matched[i]].end():script[matched[i+1]].start()]
            if re.search(r'[。！？!?\n\r]|(?<!\d)\.(?!\d)', punctuation):
                kind, target = 'sentence', POLICY['sentence_gap_ms']
            elif re.search(r'[，,、；;：:]', punctuation):
                kind, target = 'clause', POLICY['clause_gap_ms']
            else:
                kind, target = 'phrase', POLICY['phrase_gap_ms']
            gap = times[i+1][0] - times[i][1]
            if gap < target + POLICY['minimum_excess_ms']:
                continue
            left, right = protected[i][1], protected[i+1][0]
            if right-left <= 2*fade:
                continue
            stream.seek(left)
            wave = stream.read(right-left, dtype='float32')
            hop = max(1, ms(10))
            runs, start = [], None
            for offset in range(0, len(wave), hop):
                end = min(len(wave), offset+hop)
                frame = wave[offset:end]
                quiet = (not _overlap(left+offset, left+end, protected)
                         and np.max(np.abs(frame)) <= peak_limit
                         and np.sqrt(np.mean(frame*frame)) <= ceiling)
                if quiet and start is None:
                    start = offset
                if not quiet and start is not None:
                    runs.append((start, offset)); start = None
            if start is not None:
                runs.append((start, len(wave)))
            if not runs:
                continue
            a, b = max(runs, key=lambda pair: pair[1]-pair[0])
            remove = min(ms(gap-target), b-a-2*fade)
            if remove < ms(POLICY['minimum_excess_ms']):
                continue
            cut_a = left+a+(b-a-remove)//2
            cut_b = cut_a+remove
            if _overlap(cut_a-fade, cut_b+fade, protected):
                raise ValueError('A cut touches a protected speech region')
            candidates.append({'start': cut_a, 'end': cut_b, 'boundary': kind,
                               'left_token': i, 'right_token': i+1,
                               'script_boundary': [script[matched[i]].end(), script[matched[i+1]].start()],
                               'original_gap_ms': round(gap, 3), 'target_gap_ms': target,
                               'retained_gap_ms': round(gap-remove*1000/rate, 3),
                               'fade_samples': fade})
    base.update(cuts=candidates, status='edited' if candidates else 'preserved',
                reason='agreement_of_asr_script_vad_and_quiet_samples', rms_ceiling=ceiling)
    return base


def seal(original, cleaned, output, manifest_path, text, policy, evidence=None, segments=None, *, home=None, processing_identity=None):
    from audio_gate import PROCESSING_VERSION,identity
    if policy==PROCESSING_VERSION:
        from aligned_pauses import seal_v4
        home=Path(home or os.environ.get('DIGITAL_HUMAN_HOME',str(Path.home()/"DigitalHumanData")))
        if evidence is None:raise ValueError('Native pause processing requires verified speech evidence')
        coarse=({'cuts':[]} if evidence.get('word_timing_supported') is False else
                extend_plan(cleaned,text,evidence,plan(cleaned,text,evidence),segments=segments,original=original,refine=True))
        edges=[c for c in coarse['cuts'] if c['boundary'] in ('leading_silence','trailing_silence')]
        return seal_v4(original,cleaned,output,manifest_path,text,evidence,home,processing_identity or identity(home),edges)
    if policy not in (VERSION, COARSE_VERSION, LEGACY_VERSION, 'off'):
        raise ValueError('Unknown sealing policy')
    original, cleaned, output, manifest_path = map(Path, (original, cleaned, output, manifest_path))
    if output.exists() or manifest_path.exists() or output.resolve() in (original.resolve(), cleaned.resolve()):
        raise ValueError('Sealing requires new, distinct artifact paths')
    before, raw = sf.info(cleaned), sf.info(original)
    if (before.frames, before.samplerate, before.channels) != (raw.frames, raw.samplerate, raw.channels):
        raise ValueError('Denoised and original WAV clocks differ')
    if before.channels != 1 or before.subtype != 'PCM_16':
        raise ValueError('Master requires mono PCM16 WAV')
    decision = plan(cleaned, text, evidence) if policy != 'off' else {
        'cuts': [], 'protected_ranges': [], 'status': 'bypassed', 'reason': 'policy_off'}
    if policy in (VERSION, COARSE_VERSION):
        decision = extend_plan(cleaned, text, evidence, decision, segments, original=original, refine=policy == VERSION)
    cuts, total = decision['cuts'], before.frames
    for cut in cuts:
        fade=round(POLICY['fade_ms']*before.samplerate/1000)
        if _overlap(max(0,cut['start']-fade),min(total,cut['end']+fade),decision.get('protected_ranges',[])):
            raise ValueError('Final pause plan touches protected speech or uncertain timing')
    keeps, cursor, output_cursor = [], 0, 0
    for cut in cuts + [{'start': total, 'end': total}]:
        if cut['start'] < cursor:
            raise ValueError('Overlapping cuts')
        if cut['start'] > cursor:
            length = cut['start']-cursor
            keeps.append({'source_start': cursor, 'source_end': cut['start'],
                          'output_start': output_cursor, 'output_end': output_cursor+length})
            output_cursor += length
        cursor = cut['end']
    temporary = output.with_name(output.stem+'.'+uuid.uuid4().hex+'.partial.wav')
    receipt_tmp = manifest_path.with_name(manifest_path.name+'.'+uuid.uuid4().hex+'.partial')
    owned_output = False
    try:
        with sf.SoundFile(cleaned) as source, sf.SoundFile(temporary, 'w',
                samplerate=before.samplerate, channels=1, subtype='PCM_16', format='WAV') as target:
            fade = round(POLICY['fade_ms']*before.samplerate/1000)
            for index, keep in enumerate(keeps):
                source.seek(keep['source_start'])
                count, position = keep['source_end']-keep['source_start'], 0
                while position < count:
                    block = source.read(min(65536, count-position), dtype='int16')
                    offsets = np.arange(position, position+len(block))
                    gain = np.ones(len(block))
                    if index > 0 or (policy in (VERSION, COARSE_VERSION) and keep['source_start'] > 0):
                        gain *= np.minimum(1, offsets / max(1, fade-1))
                    if index < len(keeps)-1 or (policy in (VERSION, COARSE_VERSION) and keep['source_end'] < total):
                        gain *= np.minimum(1, (count-1-offsets) / max(1, fade-1))
                    target.write(np.rint(block.astype('float64')*gain).astype('int16'))
                    position += len(block)
        info = sf.info(temporary)
        if info.frames != output_cursor or (info.samplerate, info.channels) != (before.samplerate, 1):
            raise ValueError('Sealed master sample mapping mismatch')
        key = {'original_sha256': digest(original), 'cleaned_sha256': digest(cleaned),
               'text_sha256': hashlib.sha256(text.encode('utf8')).hexdigest(),
               'policy': POLICY if policy == VERSION else COARSE_POLICY if policy == COARSE_VERSION else LEGACY_POLICY if policy == LEGACY_VERSION else {'version': 'off'},
               'segment_map_sha256': hashlib.sha256(json.dumps(segments,sort_keys=True).encode()).hexdigest() if policy in (VERSION, COARSE_VERSION) and segments else None,
               'models': evidence.get('models') if evidence else None}
        if policy in (VERSION, COARSE_VERSION):
            key['processing_code_sha256'] = {name: digest(Path(__file__).with_name(name))
                                            for name in ('audio_master.py', 'audio_edges.py', 'speech_timing.py', 'speech_analysis_worker.py')}
        receipt = {'schema': 1, 'version': policy if policy != 'off' else VERSION, 'owner': 'server', 'sealed': True,
                   'policy': policy, 'fingerprint': hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest(),
                   'inputs': key, 'original': {'sha256': key['original_sha256'], 'samples': raw.frames},
                   'cleaned': {'sha256': key['cleaned_sha256'], 'samples': before.frames},
                   'final': {'sha256': digest(temporary), 'samples': info.frames,
                             'sample_rate': info.samplerate, 'channels': 1, 'subtype': 'PCM_16',
                             'duration_seconds': info.frames/info.samplerate},
                   'decision': decision, 'sample_map': keeps,
                   'map_source': 'original and cleaned share exact sample clock',
                   'fade': '5ms linear fade to/from zero inside verified quiet samples only; no speech crossfade',
                   'asr': {'matched_ratio': decision.get('match'), 'evidence_sha256':
                           hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest() if evidence else None},
                   'validation': {'speech_ranges_cut': 0, 'listening_review': 'not_performed',
                                  'lip_sync_review': 'not_performed'}}
        receipt_tmp.write_text(json.dumps(receipt, ensure_ascii=False, indent=2)+'\n', encoding='utf8')
        temporary.rename(output); owned_output = True
        receipt_tmp.rename(manifest_path)
        return receipt
    except BaseException:
        if owned_output:
            output.unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True); receipt_tmp.unlink(missing_ok=True)
