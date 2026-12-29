"""CPU-only silent-tail completion; never conceal missing speech."""
import hashlib,json,math,subprocess
from fractions import Fraction
from pathlib import Path
import numpy as np
import soundfile as sf

def digest(path):
 h=hashlib.sha256()
 with Path(path).open('rb') as f:
  for chunk in iter(lambda:f.read(1048576),b''):h.update(chunk)
 return h.hexdigest()

def finish_silent_tail(video,audio,output):
 video,audio,output=map(Path,(video,audio,output))
 probe=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(video)],text=True))
 v=next(x for x in probe['streams'] if x['codec_type']=='video');fps=Fraction(v['avg_frame_rate']);info=sf.info(audio);duration=info.frames/info.samplerate
 if fps<=0 or v['avg_frame_rate']!=v['r_frame_rate']:return video,{'status':'unsupported_frame_clock'}
 frames=int(v['nb_frames']);end=float(Fraction(frames,1)/fps);gap=duration-end
 record={'source_video':str(video),'source_video_sha256':digest(video),'source_audio_sha256':digest(audio),'audio_samples':info.frames,'audio_sample_rate':info.samplerate,'audio_duration':duration,'fps':str(fps),'source_frames':frames,'source_video_end':end,'missing_range_seconds':[end,duration]}
 if gap<=0:record['status']='already_covers_audio';return video,record
 if gap>0.15:record['status']='requires_review_gap';return video,record
 start=max(0,math.floor(end*info.samplerate));tail,_=sf.read(audio,start=start,always_2d=True);peak=float(np.max(np.abs(tail)));rms=float(np.sqrt(np.mean(tail**2)));record.update(tail_peak=peak,tail_rms=rms)
 if peak>1/1024 or rms>0.0001:record['status']='requires_review_non_silent_tail';return video,record
 count=math.ceil(Fraction(info.frames,info.samplerate)*fps);extra=count-frames
 if extra>6:record['status']='requires_review_frame_count';return video,record
 subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-i',str(video),'-map','0:v:0','-map','0:a:0','-vf',f'tpad=stop_mode=clone:stop={extra}','-c:v','libx264','-preset','fast','-crf','18','-threads','4','-pix_fmt','yuv420p','-c:a','copy','-movflags','+faststart','-n',str(output)],check=True,timeout=3600)
 after=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(output)],text=True));nv=next(x for x in after['streams'] if x['codec_type']=='video');assert int(nv['nb_frames'])==count
 record.update(status='silent_tail_extended',added_frames=extra,output_frames=count,output_video_end=float(Fraction(count,1)/fps),extended_frame_range=[frames,count-1],output_video=str(output),output_sha256=digest(output),audio_stream_action='copy',source_wav_action='unchanged')
 return output,record
