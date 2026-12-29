"""Sentence-bounded independent synthesis and atomic, ordered PCM assembly."""
import hashlib
import importlib.util
import json
import re
from pathlib import Path

VERSION = 'semantic-segments-call-v1'
RECIPE_VERSION = 'voxcpm2-semantic-segments-v4'
SEGMENT_MAX_CHARS = 500
MAX_PCM_BYTES = 4 * 1024**3 - 4096
SENTENCE_END = re.compile(r'''(?:[。！？!?]+|(?<!\d)\.(?=\s|$|[”’」』"']))[”’」』"']*''')

def canonical_script(text):
    """Use LF for script identity while preserving internal breaks and blank lines."""
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    # Match the worker's UTF-8 BOM and outer whitespace handling at submission.
    return re.sub(r'^[\s\ufeff]+', '', text).rstrip()

def read_script(path):
    return canonical_script(Path(path).read_bytes().decode('utf-8'))

def digest(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(1024*1024), b''):
            value.update(block)
    return value.hexdigest()

def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf8')).hexdigest()

def policy_manifest(project, model):
    project = Path(project)
    sources = {p.name: digest(p) if p.exists() else None for p in
               [project/'semantic_tts.py', project/'tts_worker.py', Path(model)/'config.json']}
    spec = importlib.util.find_spec('voxcpm')
    inference = {}
    if spec and spec.origin:
        package = Path(spec.origin).parent
        inference = {str(p.relative_to(package)):digest(p) for p in sorted(package.rglob('*.py'))}
    return {'version':VERSION, 'recipe_version':RECIPE_VERSION, 'sources':sources,
            'voxcpm_sources':inference, 'segmentation':'sentences', 'segment_max_chars':SEGMENT_MAX_CHARS,
            'generation_calls':'one_per_segment', 'concat_performed':'segment_count > 1',
            'retry_badcase':False, 'max_len_per_segment':4096, 'segment_seed':'reset_to_requested_seed',
            'reference':'fixed_saved_reference_per_segment', 'assembly':'ordered_exact_pcm16_no_added_gap'}

def policy_fingerprint(project, model):
    return fingerprint(policy_manifest(project, model))

def split_text(text, limit=SEGMENT_MAX_CHARS):
    if not 1 <= limit <= SEGMENT_MAX_CHARS:
        raise ValueError('Invalid segment limit')
    chunks = []
    while len(text) > limit:
        positions = [m.end() for m in SENTENCE_END.finditer(text) if m.end() <= limit]
        if not positions:
            raise ValueError(f'单句超过 {limit} 个字符，请在合适位置添加句号、问号或感叹号后再提交。')
        end = positions[-1]
        chunks.append(text[:end]); text = text[end:]
    if text:chunks.append(text)
    return chunks

def plan_segments(text):
    result = []; position = 0
    for index, segment in enumerate(split_text(text)):
        result.append({'index':index, 'text':segment, 'chars':len(segment), 'text_start':position,
                       'text_end':position+len(segment), 'text_sha256':hashlib.sha256(segment.encode('utf8')).hexdigest()})
        position += len(segment)
    if not result or ''.join(row['text'] for row in result) != text:
        raise ValueError('Invalid complete script plan')
    return result

def render_complete(text, output, sample_rate, generate):
    import numpy as np
    import soundfile as sf

    plan = plan_segments(text)
    output = Path(output); output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix('.partial.wav')
    records = []; samples = 0; assembled = hashlib.sha256()
    try:
        with sf.SoundFile(temporary, 'w', samplerate=sample_rate, channels=1, format='WAV', subtype='PCM_16') as merged:
            for row in plan:
                wave = np.asarray(generate(row['text']), dtype=np.float32)
                if wave.ndim == 2 and wave.shape[1] == 1:wave = wave[:, 0]
                if wave.ndim != 1 or not wave.size or not np.isfinite(wave).all():
                    raise ValueError('Invalid speech segment waveform')
                if (samples+len(wave))*2 > MAX_PCM_BYTES:raise ValueError('Complete audio exceeds PCM WAV capacity')
                part = output.with_name(output.stem+f"_segment_{row['index']:04d}.wav")
                sf.write(part, wave, sample_rate, subtype='PCM_16')
                pcm = hashlib.sha256()
                with sf.SoundFile(part) as source:
                    if (source.samplerate,source.channels,source.subtype)!=(sample_rate,1,'PCM_16'):
                        raise ValueError('Speech segment format mismatch')
                    for block in source.blocks(blocksize=65536,dtype='int16'):
                        data=block.astype('<i2',copy=False).tobytes();pcm.update(data);assembled.update(data);merged.write(block)
                records.append(dict(row, call_index=row['index'], generation_calls=1, start_sample=samples,
                                    end_sample=samples+len(wave), samples=len(wave), audio_sha256=digest(part),
                                    pcm_sha256=pcm.hexdigest()))
                samples += len(wave)
        result = {'version':VERSION,'segmentation':'sentences','segment_max_chars':SEGMENT_MAX_CHARS,
                  'independent_utterances':True,'generation_calls':len(records),'concat_performed':len(records)>1,
                  'segment_count':len(records),'samples':samples,'sample_rate':sample_rate,'channels':1,'subtype':'PCM_16',
                  'text_sha256':hashlib.sha256(text.encode('utf8')).hexdigest(),
                  'segmentation_plan_fingerprint':fingerprint(plan),'segments':records,
                  'assembled_pcm_sha256':assembled.hexdigest()}
        temporary.replace(output)
        manifest=output.with_suffix('.manifest.json');tmp=manifest.with_suffix('.partial.json')
        tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8');tmp.replace(manifest)
        return result
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise

def validate_receipt(text, output, recipe, expected_fingerprint):
    import soundfile as sf

    plan=plan_segments(text);segments=recipe.get('segments',[])
    if (recipe.get('version')!=RECIPE_VERSION or recipe.get('generation_version')!=VERSION or
        recipe.get('segmentation')!='sentences' or recipe.get('generation_fingerprint')!=expected_fingerprint or
        recipe.get('text_sha256')!=hashlib.sha256(text.encode('utf8')).hexdigest() or
        recipe.get('segment_max_chars')!=SEGMENT_MAX_CHARS or
        fingerprint(recipe.get('generation_implementation'))!=expected_fingerprint or
        recipe.get('segmentation_plan_fingerprint')!=fingerprint(plan) or
        recipe.get('generation_calls')!=len(plan) or recipe.get('segment_count')!=len(plan) or
        recipe.get('concat_performed')!=(len(plan)>1) or len(segments)!=len(plan)):
        raise ValueError('分段生成策略或实际调用次数回执不一致。')
    checks=recipe.get('generation_checks',[])
    if len(checks)!=len(plan) or any(c.get('segment_index')!=p['index'] or c.get('text_sha256')!=p['text_sha256'] for c,p in zip(checks,plan)):
        raise ValueError('各段推理轨迹回执缺失或顺序不一致。')
    position=0;whole=hashlib.sha256()
    with sf.SoundFile(output) as audio:
        if (audio.samplerate,audio.channels,audio.subtype)!=(recipe.get('sample_rate'),1,'PCM_16'):
            raise ValueError('拼接音轨格式与回执不一致。')
        for expected,actual in zip(plan,segments):
            if (any(actual.get(k)!=v for k,v in expected.items()) or actual.get('call_index')!=expected['index'] or
                actual.get('generation_calls')!=1 or actual.get('start_sample')!=position or
                type(actual.get('samples')) is not int or actual['samples']<=0 or
                actual.get('end_sample')!=position+actual['samples']):
                raise ValueError('分段台词顺序或音频边界不一致。')
            part=hashlib.sha256();remaining=actual['samples']
            while remaining:
                block=audio.read(min(65536,remaining),dtype='int16')
                if not len(block):raise ValueError('拼接音轨缺失采样。')
                data=block.astype('<i2',copy=False).tobytes();part.update(data);whole.update(data);remaining-=len(block)
            if part.hexdigest()!=actual.get('pcm_sha256'):raise ValueError('分段 PCM 内容与拼接音轨不一致。')
            position+=actual['samples']
        if len(audio)!=position or recipe.get('samples')!=position or whole.hexdigest()!=recipe.get('assembled_pcm_sha256'):
            raise ValueError('完整拼接音轨采样数或内容不一致。')
    return True
