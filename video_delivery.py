"""Server-only MP4 delivery proof. Decoded AAC PCM is never a WAV-file hash."""
import hashlib
import json
import math
import re
from pathlib import Path
import subprocess
import uuid
from fractions import Fraction

import numpy as np
import soundfile as sf

VERSION = 'mp4-master-delivery-v1'
GUARD_SECONDS = .5


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1048576), b''):
            h.update(block)
    return h.hexdigest()


def probe(path, count_frames=False):
    command = ['ffprobe', '-v', 'error', '-show_data_hash', 'sha256']
    if count_frames:
        command += ['-count_frames']
    result = subprocess.run(command + ['-show_streams', '-of', 'json', str(path)],
                            capture_output=True, text=True, check=True, timeout=7200)
    if result.stderr.strip():
        raise ValueError('Media decoding reported errors')
    return json.loads(result.stdout)['streams']


def pcm_hash(path):
    h = hashlib.sha256()
    with sf.SoundFile(path) as source:
        for block in source.blocks(blocksize=65536, dtype='int16', always_2d=True):
            h.update(block.astype('<i2', copy=False).tobytes())
    return h.hexdigest()


def prepare_renderer_audio(master, output, sync=None):
    master, output = Path(master), Path(output)
    info = sf.info(master)
    if info.subtype != 'PCM_16' or info.frames <= 0 or output.exists():
        raise ValueError('Renderer context requires a nonempty PCM16 master and new path')
    guard = round((1.0 if sync and sync.get('version') == 'signed-audio-delay-v2' else GUARD_SECONDS) * info.samplerate)
    original_sha = digest(master)
    with sf.SoundFile(master) as source, sf.SoundFile(output, 'w', samplerate=info.samplerate,
            channels=info.channels, subtype='PCM_16', format='WAV') as target:
        for block in source.blocks(blocksize=65536, dtype='int16', always_2d=True):
            target.write(block)
        target.write(np.zeros((guard, info.channels), dtype='int16'))
    # Verify the exact source samples, not merely the padded file's duration.
    with sf.SoundFile(output) as rendered, sf.SoundFile(master) as source:
        for block in source.blocks(blocksize=65536, dtype='int16', always_2d=True):
            if not np.array_equal(block, rendered.read(len(block), dtype='int16', always_2d=True)):
                raise ValueError('Renderer input changed master samples')
        if np.any(rendered.read(dtype='int16')):
            raise ValueError('Renderer guard is not digital silence')
    if digest(master) != original_sha:
        raise ValueError('Master changed during renderer preparation')
    return {'version': VERSION, 'master_sha256': original_sha, 'renderer_sha256': digest(output),
            'master_samples': info.frames, 'sample_rate': info.samplerate, 'channels': info.channels,
            'leading_samples': 0, 'trailing_context_samples': guard,
            'source_samples_exact': True, 'purpose': 'Generate genuine frames past source end; remove context afterwards'}


def pack_generated_video(video, master, output, renderer=None, sync=None):
    """Trim only extra generated context and mux complete master; never clone frames."""
    video, master, output = map(Path, (video, master, output))
    info = sf.info(master)
    if output.exists() or info.subtype != 'PCM_16':
        raise ValueError('Require a new MP4 path and PCM16 master')
    original_sha = digest(master)
    streams = probe(video, count_frames=True)
    videos = [s for s in streams if s['codec_type'] == 'video']
    if len(videos) != 1:
        raise ValueError('Renderer must produce exactly one video stream')
    stream = videos[0]; fps = Fraction(stream['avg_frame_rate'])
    if fps <= 0 or fps != Fraction(stream['r_frame_rate']) or abs(float(stream.get('start_time', 0))) > 1e-6:
        raise ValueError('Unsupported renderer frame clock')
    source_frames = int(stream.get('nb_read_frames', stream.get('nb_frames')))
    lead = round(max(0, sync['requested_audio_delay_ms']) * info.samplerate/1000) if sync and sync.get('version') == 'signed-audio-delay-v2' else 0
    target_frames = math.ceil(Fraction(info.frames + lead, info.samplerate) * fps)
    if source_frames < target_frames:
        raise ValueError('renderer_missing_source_frames: no frame hold or speech truncation permitted')
    if renderer and renderer['master_sha256'] != original_sha:
        raise ValueError('Renderer context belongs to another master')
    temporary = output.with_name(output.stem+'.'+uuid.uuid4().hex+'.partial.mp4')
    try:
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(video), '-i', str(master),
            '-map', f"0:{stream['index']}", '-map', '1:a:0',
            '-vf', f'trim=end_frame={target_frames},setpts=PTS-STARTPTS',
            '-c:v', 'libx264', '-preset', 'fast', '-crf', '18', '-threads', '4',
            '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart',
            '-movie_timescale', str(info.samplerate), '-n', str(temporary)], check=True, timeout=7200)
        final_stream = next(s for s in probe(temporary) if s['codec_type'] == 'video')
        if int(final_stream['nb_frames']) != target_frames or digest(master) != original_sha:
            raise ValueError('Generated frame trimming or master validation failed')
        temporary.rename(output)
    finally:
        temporary.unlink(missing_ok=True)
    return {'status': 'generated_context_trimmed', 'version': VERSION,
            'source_video_sha256': digest(video), 'source_audio_sha256': original_sha,
            'source_frames': source_frames, 'output_frames': target_frames,
            'removed_generated_context_frames': source_frames-target_frames,
            'retained_sync_audio_delay_ms': sync.get('requested_audio_delay_ms', 0) if sync else 0,
            'cloned_frames': 0, 'speech_trimmed_samples': 0,
            'audio_stream_action': 'AAC encoded from complete master, 192k, sample movie clock',
            'source_wav_action': 'unchanged', 'renderer_context': renderer,
            'output_sha256': digest(output)}


def finish_generated_picture(video, master, video_output, audio_output, sync, renderer=None, picture=None):
    """Single media adapter: genuine generated frames + canonical PCM -> final timeline.

    Source MP4 audio is ignored. Prior delivery padding is excluded by a verified
    picture range; no source or canonical master is modified and no GPU is used.
    """
    from av_sync import finalize, validate_plan
    validate_plan(sync)
    if sync.get('version') != 'signed-audio-delay-v2': raise ValueError('Require frozen v2 sync plan')
    info=sf.info(master);original=digest(master)
    if sync.get('master_sha256') != original: raise ValueError('Canonical master hash changed')
    streams=probe(video,count_frames=True);v=next(s for s in streams if s['codec_type']=='video')
    fps=Fraction(v['avg_frame_rate']);total=int(v.get('nb_read_frames',v.get('nb_frames')))
    start=(picture or {}).get('source_video_leading_frames',0)
    available=(picture or {}).get('source_genuine_frames',total-start)
    lead=round(max(0,sync['requested_audio_delay_ms'])*info.samplerate/1000)
    required=math.ceil(Fraction(info.frames+lead,info.samplerate)*fps)
    if type(start) is not int or type(available) is not int or start<0 or available<required or start+available>total:
        raise ValueError('renderer_missing_source_frames: no frame hold or speech truncation permitted')
    if renderer and renderer['master_sha256']!=original: raise ValueError('Renderer context belongs to another master')
    source_sha=digest(video)
    out,audio,receipt=finalize(video,master,video_output,audio_output,sync,picture=picture)
    if digest(master)!=original or digest(video)!=source_sha: raise ValueError('Source changed during timeline delivery')
    finish={'status':'generated_context_trimmed','version':VERSION,'processing':'single_media_adapter',
            'source_video_sha256':source_sha,'source_audio_sha256':original,'source_frames':available,
            'source_file_frames':total,'source_leading_padding_removed_frames':start,
            'output_frames':required,'final_delivery_frames':receipt['delivery_video_frames'],
            'removed_generated_context_frames':available-required,'retained_sync_audio_delay_ms':sync['requested_audio_delay_ms'],
            'cloned_frames':0,'speech_trimmed_samples':0,'source_wav_action':'unchanged',
            'audio_stream_action':'AAC from canonical master with declared delivery padding; source MP4 audio ignored',
            'renderer_context':renderer,'picture_reuse':picture,'output_sha256':digest(out)}
    return out,audio,receipt,finish


def decode_pcm(path, stream_index, target):
    # No -ar/-ac: keep the track's own sample rate and channel layout.
    command = ['ffmpeg', '-v', 'error', '-nostdin', '-i', str(path), '-map', f'0:{stream_index}',
               '-vn', '-sn', '-dn', '-c:a', 'pcm_s16le', '-f', 's16le', 'pipe:1']
    h = hashlib.sha256(); size = 0
    with target.open('xb') as output, target.with_suffix('.stderr').open('wb') as error:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=error)
        try:
            for block in iter(lambda: process.stdout.read(1048576), b''):
                output.write(block); h.update(block); size += len(block)
            if process.wait(timeout=7200):
                raise ValueError('Final audio decode failed')
        except BaseException:
            if process.poll() is None:
                process.kill(); process.wait()
            raise
        finally:
            process.stdout.close()
    if target.with_suffix('.stderr').stat().st_size:
        raise ValueError('Final audio decode reported errors')
    return h.hexdigest(), size


def encoded_audio_identity(path, stream_index, stream=None):
    """Hash demuxed packet payload concatenation and raw codec extradata, no decode."""
    if stream is None:
        stream = next(s for s in probe(path) if s['index'] == stream_index and s['codec_type'] == 'audio')
    extra = stream.get('extradata_hash', '')
    if not re.fullmatch(r'SHA256:[0-9a-fA-F]{64}', extra):
        raise ValueError('Missing raw codec extradata SHA256')
    command = ['ffmpeg', '-v', 'error', '-nostdin', '-i', str(path), '-map', f'0:{stream_index}',
               '-c:a', 'copy', '-f', 'hash', '-hash', 'sha256', '-']
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=7200)
    value = result.stdout.strip()
    if result.stderr.strip() or not re.fullmatch(r'SHA256=[0-9a-fA-F]{64}', value):
        raise ValueError('Encoded packet payload hash failed')
    return {'encoded_packets_sha256': value.split('=', 1)[1].lower(),
            'codec_extradata_sha256': extra.split(':', 1)[1].lower(),
            'encoded_packets_hash_format': 'SHA256 of concatenated demuxed audio packet payload bytes; no container, timestamps or decoder',
            'codec_extradata_hash_format': 'SHA256 of raw codec extradata bytes',
            'encoded_packets_hash_command': ['ffmpeg', '-v', 'error', '-nostdin', '-i', '<final.mp4>',
                '-map', f'0:{stream_index}', '-c:a', 'copy', '-f', 'hash', '-hash', 'sha256', '-']}


def _source_map(master, delivery, sync):
    a, b = sf.info(master), sf.info(delivery)
    if (a.samplerate, a.channels, a.subtype) != (b.samplerate, b.channels, b.subtype) or a.subtype != 'PCM_16':
        return False
    lead = sync.get('audio_leading_samples', 0) if sync.get('applied') else 0
    tail = sync.get('audio_trailing_samples', 0) if sync.get('applied') else 0
    if type(lead) is not int or type(tail) is not int or min(lead, tail) < 0 or b.frames != a.frames+lead+tail:
        return False
    with sf.SoundFile(master) as source, sf.SoundFile(delivery) as actual:
        for n in range(0, lead, 65536):
            if np.any(actual.read(min(65536, lead-n), dtype='int16')):return False
        for block in source.blocks(blocksize=65536, dtype='int16', always_2d=True):
            if not np.array_equal(block, actual.read(len(block), dtype='int16', always_2d=True)):return False
        for block in actual.blocks(blocksize=65536, dtype='int16'):
            if np.any(block):return False
    return True


def inspect_delivery(video, master, delivery_audio, media_finish, sync, provenance,
                     expected_master_sha256=None, source_job_id=None, require_encode_reference=False):
    video, master, delivery_audio = map(Path, (video, master, delivery_audio))
    record = {'schema': 1, 'status': 'quality_failed', 'version': VERSION,
              'video_sha256': digest(video), 'master_sha256': digest(master),
              'media_finish': media_finish, 'av_sync': sync,
              'video_audio_provenance': provenance, 'video': {}, 'audio': {},
              'source_master': {'source_job_id': source_job_id,
                                'delivery_wav_sha256': digest(delivery_audio)},
              'validation': {'failures': [], 'conclusion': 'quality_failed',
                             'human_naturalness_lipsync_review': 'not_performed'}}
    failures = record['validation']['failures']
    def check(code, value):
        record['validation'][code] = bool(value)
        if not value:failures.append(code)
    owned = []
    try:
        info = sf.info(delivery_audio)
        if sync.get('version') == 'signed-audio-delay-v2':
            from av_sync import validate_plan
            validate_plan(sync)
            check('sync_master_hash_verified', sync.get('master_sha256') == record['master_sha256'])
            requested = sync['plan']['requested_audio_delay_ms']
            check('sync_audio_lead_matches_plan', sync.get('audio_leading_samples', 0) == round(max(0, requested)*info.samplerate/1000))
            check('sync_no_cloned_tail', sync.get('cloned_tail_frames', 0) == 0)
            check('sync_frozen_plan_preserved', sync['policy_fingerprint'] == sync['plan']['policy_fingerprint'])
            record['sync_policy_fingerprint'] = sync['policy_fingerprint']
            record['sync_plan_fingerprint'] = sync['plan_fingerprint']
            record['presentation_clock'] = 'final_mp4_presentation_clock'
            if sync['plan'].get('picture_identity'):
                picture=media_finish.get('picture_reuse') or {}
                check('picture_reuse_identity_verified', picture.get('identity')==sync['plan']['picture_identity'])
                check('picture_reuse_master_verified',picture.get('source_master_sha256')==record['master_sha256'])
                check('picture_reuse_source_hash_verified',picture.get('source_video_sha256')==media_finish.get('source_video_sha256'))
                record['picture_reuse']=picture
        check('master_hash_verified', expected_master_sha256 is None or expected_master_sha256 == record['master_sha256'])
        check('delivery_wav_preserves_all_master_samples', _source_map(master, delivery_audio, sync))
        streams = probe(video, count_frames=True)
        vs = [s for s in streams if s['codec_type'] == 'video']; aus = [s for s in streams if s['codec_type'] == 'audio']
        check('exactly_one_video_stream', len(vs) == 1); check('exactly_one_audio_stream', len(aus) == 1)
        if not vs or not aus:return record
        v, a = vs[0], aus[0]; fps = Fraction(v['avg_frame_rate']); frames = int(v.get('nb_read_frames', v.get('nb_frames')))
        video_duration = Fraction(frames, 1) / fps
        audio_duration = int(a['duration_ts']) * Fraction(a['time_base'])
        vstart, astart = float(v.get('start_time', 0)), float(a.get('start_time', 0))
        record['video'] = {'duration_seconds': float(video_duration), 'frames': frames,
                          'width': int(v['width']), 'height': int(v['height']), 'fps': str(fps), 'start_time': vstart}
        record['audio'] = {'stream_index': int(a['index']), 'codec': a['codec_name'],
                          'sample_rate': int(a['sample_rate']), 'channels': int(a['channels']),
                          'start_time': astart, 'duration_seconds': float(audio_duration),
                          'decoded_pcm_format': 's16le interleaved, native sample rate/channels, no WAV header',
                          'decode_command': ['ffmpeg','-v','error','-nostdin','-i','<final.mp4>','-map',f"0:{a['index']}",
                                             '-vn','-sn','-dn','-c:a','pcm_s16le','-f','s16le','pipe:1']}
        record['audio'].update(encoded_audio_identity(video, int(a['index']), a))
        record['audio']['decoded_pcm_comparison_scope'] = 'server decoder diagnostics and independent master AAC verification; not cross-decoder byte identity'
        check('supported_frame_clock', fps > 0 and fps == Fraction(v['r_frame_rate']))
        check('zero_start_times', abs(vstart) <= 1e-6 and abs(astart) <= 1/info.samplerate)
        check('audio_native_format_matches_delivery_wav', (int(a['sample_rate']), int(a['channels'])) == (info.samplerate, info.channels))
        check('complete_audio_presentation_clock', abs(audio_duration*info.samplerate-info.frames) <= 1)
        check('video_covers_complete_audio', Fraction(str(vstart))+video_duration >= Fraction(str(astart))+audio_duration-Fraction(1, info.samplerate))
        check('media_finish_verified', media_finish.get('status') in ('already_covers_audio', 'silent_tail_extended', 'generated_context_trimmed'))
        if not record['validation']['audio_native_format_matches_delivery_wav']:return record
        pcm = video.with_name(video.stem+'.'+uuid.uuid4().hex+'.delivery.pcm'); owned += [pcm, pcm.with_suffix('.stderr')]
        decoded_sha, size = decode_pcm(video, int(a['index']), pcm)
        record['audio']['decoded_pcm_sha256'] = decoded_sha
        record['audio']['decoded_samples_per_channel'] = size//(2*info.channels)
        check('decoded_pcm_whole_samples', size % (2*info.channels) == 0)
        check('decoded_pcm_contains_complete_presentation', info.frames <= size//(2*info.channels) <= info.frames+2048)
        if require_encode_reference:
            # Independently encode the known delivery WAV with the same server AAC
            # recipe. Compare two decoded AAC hashes, NEVER AAC PCM with WAV SHA.
            reference = video.with_name(video.stem+'.'+uuid.uuid4().hex+'.reference.m4a')
            ref_pcm = reference.with_suffix('.pcm'); owned += [reference, ref_pcm, ref_pcm.with_suffix('.stderr')]
            subprocess.run(['ffmpeg','-v','error','-nostdin','-i',str(delivery_audio),'-map','0:a:0',
                            '-c:a','aac','-b:a','192k','-movflags','+faststart','-movie_timescale',str(info.samplerate),
                            '-n',str(reference)], check=True, timeout=7200)
            ref_audio = next(s for s in probe(reference) if s['codec_type']=='audio')
            reference_sha, reference_size = decode_pcm(reference, int(ref_audio['index']), ref_pcm)
            encoded_reference = encoded_audio_identity(reference, int(ref_audio['index']), ref_audio)
            record['source_master'].update(aac_reference_recipe={'codec':'aac','bitrate':'192k','movie_timescale':info.samplerate},
                                            independently_encoded_aac_pcm_sha256=reference_sha,
                                            independently_encoded_packets_sha256=encoded_reference['encoded_packets_sha256'],
                                            independently_encoded_codec_extradata_sha256=encoded_reference['codec_extradata_sha256'])
            check('decoded_aac_matches_independent_master_encode', decoded_sha == reference_sha and size == reference_size)
            check('encoded_aac_packets_match_independent_master_encode',
                  record['audio']['encoded_packets_sha256'] == encoded_reference['encoded_packets_sha256'])
            check('codec_extradata_matches_independent_master_encode',
                  record['audio']['codec_extradata_sha256'] == encoded_reference['codec_extradata_sha256'])
        else:
            # Read-only legacy evidence: waveform correlation is diagnostic, not
            # an assertion of codec bit identity or perceptual lip-sync quality.
            decoded = np.memmap(pcm, dtype='<i2', mode='r').reshape(-1, info.channels)
            sx=sy=sxx=syy=sxy=0.; count=0
            with sf.SoundFile(delivery_audio) as source:
                for x in source.blocks(blocksize=65536,dtype='int16',always_2d=True):
                    y=np.asarray(decoded[count:count+len(x)],dtype='float64'); x=x.astype('float64')
                    if y.shape != x.shape:break
                    sx+=float(x.sum());sy+=float(y.sum());sxx+=float((x*x).sum());syy+=float((y*y).sum());sxy+=float((x*y).sum());count+=len(x)
            n=count*info.channels; denom=math.sqrt(max(0,(sxx-sx*sx/max(1,n))*(syy-sy*sy/max(1,n))))
            correlation=(sxy-sx*sy/max(1,n))/denom if denom else (1. if sxx==syy==0 else 0.)
            record['source_master']['legacy_lossy_pcm_correlation'] = correlation
            check('legacy_lossy_source_content_matches', count==info.frames and correlation >= .98)
            del decoded
        check('final_file_hash_stable', digest(video)==record['video_sha256'] and digest(master)==record['master_sha256'])
        record['audio']['decoder'] = subprocess.check_output(['ffmpeg','-version'],text=True).splitlines()[0]
        if not failures:record['status']='ready'
        record['validation']['conclusion'] = 'source_and_timeline_verified' if not failures else 'quality_failed'
    except Exception as error:
        failures.append('delivery_check_exception')
        record['validation']['error'] = str(error)[:1000]
        record['validation']['conclusion'] = 'quality_failed'
    finally:
        for path in owned:path.unlink(missing_ok=True)
    return record
