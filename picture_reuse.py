"""Verified picture-only reuse for calibration of the SAME canonical master."""
from pathlib import Path
from video_delivery import digest

def freeze(source, master_sha256, media_root):
    proof=source.get('video_delivery',{});sync=source.get('av_sync',{})
    if source.get('status')!='completed' or proof.get('status')!='ready' or sync.get('version')!='signed-audio-delay-v2':
        raise ValueError('Picture reuse requires completed v2 media proof')
    if proof.get('master_sha256')!=master_sha256:
        raise ValueError('Picture reuse requires the same canonical master; new speech requires lip rendering')
    if sync.get('cloned_tail_frames')!=0 or not sync.get('genuine_frames_required'):
        raise ValueError('Picture reuse requires verified genuine frames')
    path=Path(source['files']['video']).resolve()
    if not path.is_relative_to(Path(media_root).resolve()) or not path.is_file() or digest(path)!=proof['video_sha256']:
        raise ValueError('Picture source hash or media boundary changed')
    start=sync['video_leading_frames'];count=sync['generated_used_frames'];total=proof['video']['frames']
    if type(start) is not int or type(count) is not int or start<0 or count<=0 or start+count!=total:
        raise ValueError('Unverified picture range')
    identity={'source_job_id':source['id'],'source_video_sha256':proof['video_sha256'],
              'source_master_sha256':master_sha256,'source_video_leading_frames':start,'source_genuine_frames':count}
    return {**identity,'identity':identity,'path':str(path),'no_gpu_render':True,
            'scope':'same-master calibration only; source MP4 audio never reused'}
