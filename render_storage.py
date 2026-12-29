"""Bounded per-render scratch, capacity planning, and verified SDK copy-out."""
import hashlib,json,math,shutil,subprocess,time,uuid
from fractions import Fraction
from pathlib import Path
import soundfile as sf
import render_gc

VERSION='render-scratch-capacity-v1'
MIB=1024**2

class RenderStorageError(RuntimeError):
    def __init__(self,receipt):
        super().__init__('视频处理空间不足，尚未启动合成；请检查服务器临时空间和作品存储空间。')
        self.receipt=receipt

def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda:f.read(MIB),b''):h.update(b)
    return h.hexdigest()

def plan(audio,video,scratch,delivery):
    audio,video,scratch,delivery=map(Path,(audio,video,scratch,delivery))
    scratch.mkdir(parents=True,exist_ok=True);delivery.mkdir(parents=True,exist_ok=True)
    recovery = None
    # The app serializes generation. Only run against its configured scratch,
    # with the current job explicitly excluded, before staging its first byte.
    try:
        roots = render_gc.locations()
        if roots[:2] == (scratch, delivery) and audio.name[:32] == video.name[:32] and render_gc.JOB_ID.fullmatch(audio.name[:32]):
            recovery = render_gc.recover(*roots, apply=True, exclude={audio.name[:32]}, budget=20)
    except (OSError, RuntimeError, ValueError):
        recovery = {"deferred": True}
    info=sf.info(audio)
    streams=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(video)],text=True))['streams']
    v=next(s for s in streams if s['codec_type']=='video');fps=Fraction(v['avg_frame_rate'])
    if fps<=0 or info.frames<=0:raise ValueError('Invalid rendering media clocks')
    duration=info.frames/info.samplerate;frames=math.ceil(duration*fps)+8
    # Observed aborted trial: ~1.15GB /1597 files. Budget2 bytes/pixel/frame
    # for PNG+AVI caches, plus feature arrays, staged input/output and10%reserve.
    core=frames*int(v['width'])*int(v['height'])*2+info.frames*16+audio.stat().st_size+video.stat().st_size+math.ceil(duration*MIB)
    scratch_required=core+max(256*MIB,math.ceil(core*.1))
    delivery_required=max(64*MIB,math.ceil(duration*2*MIB))+64*MIB
    scratch_free=shutil.disk_usage(scratch).free;delivery_free=shutil.disk_usage(delivery).free
    same_volume=scratch.stat().st_dev==delivery.stat().st_dev
    ready=(scratch_free>=scratch_required+delivery_required if same_volume else
           scratch_free>=scratch_required and delivery_free>=delivery_required)
    receipt={'version':VERSION,'status':'ready' if ready else 'insufficient_space','duration_seconds':duration,
        'estimated_frames':frames,'width':int(v['width']),'height':int(v['height']),'fps':str(fps),
        'scratch_required_bytes':scratch_required,'scratch_free_bytes':scratch_free,
        'delivery_required_bytes':delivery_required,'delivery_free_bytes':delivery_free,'same_volume':same_volume,
        'scratch_path':str(scratch),'delivery_path':str(delivery),'budget':'2bytes/pixel/frame +16bytes/audio-sample +input/output +reserve'}
    if recovery is not None:
        receipt['scratch_recovery'] = recovery
    if not ready:raise RenderStorageError(receipt)
    return receipt


def plan_repack(audio,video,delivery):
    audio,video,delivery=map(Path,(audio,video,delivery))
    required=video.stat().st_size*3+audio.stat().st_size*2+64*MIB
    free=shutil.disk_usage(delivery).free
    receipt={'version':VERSION,'status':'ready' if free>=required else 'insufficient_space',
             'mode':'picture_repack','gpu_render':False,'scratch_required_bytes':0,
             'delivery_required_bytes':required,'delivery_free_bytes':free,
             'budget':'3x picture bytes +2x master bytes +64MiB reserve'}
    if free<required:raise RenderStorageError(receipt)
    return receipt

def stage_inputs(audio,video,scratch):
    scratch = Path(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    records, created = [], []
    try:
        for source in map(Path, (audio, video)):
            target = scratch / source.name
            expected = sha(source)
            if target.is_symlink() or (target.exists() and (
                    target.stat().st_nlink != 1 or not target.is_file() or sha(target) != expected)):
                raise ValueError('Conflicting renderer scratch input')
            if not target.exists():
                # Never overwrite another request's file or leave a half-written
                # input after ENOSPC. No renderer has been submitted yet.
                with source.open("rb") as reader, target.open("xb") as writer:
                    created.append((target, target.stat()))
                    shutil.copyfileobj(reader, writer, length=MIB)
            if sha(target) != expected or sha(source) != expected:
                raise ValueError('Renderer scratch copy changed input')
            records.append({'name': target.name, 'sha256': expected, 'bytes': target.stat().st_size})
        return records
    except BaseException:
        for target, initial in created:
            try:
                info = render_gc.identity(target)
                if info and info[:2] == (initial.st_dev, initial.st_ino):
                    render_gc.remove_media(target, info)
            except (OSError, RuntimeError):
                pass
        raise

def materialize(source,output):
    source,output=map(Path,(source,output))
    if output.exists():raise ValueError('SDK copy-out requires a new target')
    subprocess.run(['ffprobe','-v','error','-show_streams','-of','json',str(source)],check=True,capture_output=True,timeout=120)
    expected=sha(source);temporary=output.with_name(output.name+'.'+uuid.uuid4().hex+'.partial')
    try:
        shutil.copyfile(source,temporary)
        if sha(temporary)!=expected or sha(source)!=expected:raise ValueError('SDK copy-out checksum mismatch')
        temporary.rename(output)
    finally:temporary.unlink(missing_ok=True)
    return output

def cleanup_staged(items,scratch,job_id):
    """Release verified duplicates and job frames only after the renderer exits."""
    root=Path(scratch);checked=[]
    if not render_gc.JOB_ID.fullmatch(job_id) or root.resolve() != root:
        raise ValueError('Unsafe renderer scratch root or job id')
    for item in items:
        source=Path(item['source']);canonical=Path(item['canonical'])
        if (source.is_symlink() or source.parent != root or source.resolve().parent!=root or not source.name.startswith(job_id)
                or source.resolve()==canonical.resolve()):
            raise ValueError('Unsafe renderer scratch cleanup target')
        checked.append((source,canonical,item['sha256']))
    removed=[];retained=[];size=0
    configured, delivery, _, _ = render_gc.locations()
    managed = root == configured
    if managed:
        for source, canonical, _ in checked:
            suffix = source.name[32:]
            if not ((render_gc.INPUT.fullmatch(suffix) and canonical == delivery / source.name)
                    or (render_gc.SDK.fullmatch(suffix) and canonical == delivery / (job_id + "_sdk.mp4"))):
                raise ValueError('Unexpected renderer staging pair')
    if managed and checked and not render_gc.renderer_stopped():
        return {'status': 'deferred', 'removed_files': [], 'released_bytes': 0,
                'retained_files': [s.name for s, _, _ in checked], 'canonical_files_unchanged': True}
    for source,canonical,expected in checked:
        if not source.exists():continue
        try:
            length = render_gc.discard_copy(source, canonical, expected, True)
            if length is None:
                retained.append(source.name);continue
            size+=length;removed.append(source.name)
        except (OSError, RuntimeError, ValueError):retained.append(source.name)
    frames = {}
    if managed and checked:
        frames = render_gc.reclaim_frames(root, job_id, apply=True, deadline=time.monotonic()+15)
        size += frames['bytes']
    partial = bool(retained or frames.get('skipped') or frames.get('deferred'))
    return {'status':'partial' if partial else 'cleaned','removed_files':removed, 'frames':frames,
            'retained_files':retained,'released_bytes':size,'canonical_files_unchanged':True}
