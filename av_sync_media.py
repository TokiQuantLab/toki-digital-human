"""CPU timeline renderer preserving every source speech sample."""
import math,subprocess,json,hashlib
from pathlib import Path
from fractions import Fraction
import numpy as np
import soundfile as sf

def audio_clock_error_samples(stream, sample_rate, target_samples):
 # ffprobe's decimal duration is rounded; use the track's integer clock.
 duration = int(stream['duration_ts']) * Fraction(stream['time_base'])
 return duration * sample_rate - target_samples

def prepare_timeline(video,audio,output_video,output_audio,delay_ms,already_applied=False,genuine_frames=False,source_start_frame=0,source_frame_count=None):
 if already_applied:raise ValueError('Calibration already applied')
 if type(delay_ms) is not int or abs(delay_ms)>500:raise ValueError('Calibration must be integer milliseconds within +/-500')
 video,audio,output_video,output_audio=map(Path,(video,audio,output_video,output_audio))
 if output_video.exists() or output_audio.exists():raise ValueError('Require new output paths')
 info=sf.info(audio)
 if info.subtype!='PCM_16' or info.frames<=0:raise ValueError('Calibration requires nonempty PCM_16 WAV')
 probe=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(video)],text=True));v=next(x for x in probe['streams'] if x['codec_type']=='video');fps=Fraction(v['avg_frame_rate']);
 if fps<=0 or Fraction(v['r_frame_rate'])!=fps or abs(float(v.get('start_time',0)))>=1e-6:raise ValueError('Calibration requires CFR video at zero timestamp')
 file_frames=int(v['nb_frames']);frames=file_frames-source_start_frame if source_frame_count is None else source_frame_count
 if type(source_start_frame) is not int or type(frames) is not int or source_start_frame<0 or frames<=0 or source_start_frame+frames>file_frames:raise ValueError('Invalid genuine picture range')
 audio_lead=round(max(0,delay_ms)*info.samplerate/1000);video_lead=math.ceil(Fraction(max(0,-delay_ms),1000)*fps)
 required_frames=math.ceil(Fraction(info.frames+audio_lead,info.samplerate)*fps)
 if genuine_frames and frames<required_frames:raise ValueError('renderer_missing_sync_frames: no frozen tail permitted')
 target_frames=(required_frames+video_lead if genuine_frames else max(frames+video_lead,required_frames));target_samples=(info.frames if genuine_frames and delay_ms==0 else math.ceil(Fraction(target_frames,1)/fps*info.samplerate));audio_tail=target_samples-info.frames-audio_lead
 with sf.SoundFile(output_audio,'w',samplerate=info.samplerate,channels=info.channels,subtype='PCM_16') as out:
  out.write(np.zeros((audio_lead,info.channels),dtype='int16'))
  with sf.SoundFile(audio) as source:
   for block in source.blocks(blocksize=65536,dtype='int16',always_2d=True):out.write(block)
  out.write(np.zeros((audio_tail,info.channels),dtype='int16'))
 video_tail=max(0,target_frames-frames-video_lead)
 vf=(f'trim=start_frame={source_start_frame}:end_frame={source_start_frame+required_frames},setpts=PTS-STARTPTS,tpad=start_mode=add:start={video_lead}:stop=0'
     if genuine_frames else f'setpts=PTS-STARTPTS,tpad=start_mode=clone:start={video_lead}:stop_mode=clone:stop={video_tail}')
 # MP4's default 1000 Hz movie clock truncates non-millisecond endings.
 # Match the PCM sample clock so edit-list durations retain every sample.
 subprocess.run(['ffmpeg','-v','error','-nostdin','-i',str(video),'-i',str(output_audio),'-map','0:v:0','-map','1:a:0','-vf',vf,'-c:v','libx264','-preset','fast','-crf','18','-threads','4','-c:a','aac','-b:a','192k','-movflags','+faststart','-movie_timescale',str(info.samplerate),'-n',str(output_video)],check=True,timeout=24 * 3600)
 check=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(output_video)],text=True))
 ov=next(x for x in check['streams'] if x['codec_type']=='video');oa=next(x for x in check['streams'] if x['codec_type']=='audio')
 if int(ov['nb_frames'])!=target_frames or abs(float(ov.get('start_time',0)))>1e-6 or abs(float(oa.get('start_time',0)))>1e-6:raise ValueError('Output frame clock validation failed')
 clock_error = audio_clock_error_samples(oa, info.samplerate, target_samples)
 if abs(clock_error)>1:raise ValueError('Output audio clock validation failed')
 record = {'movie_timescale':info.samplerate,'audio_clock_duration_ts':int(oa['duration_ts']),'audio_clock_time_base':oa['time_base'],'audio_clock_error_samples':float(clock_error),'renderer_version':'mp4-sample-clock-v2','version':'signed-audio-delay-v1','applied':delay_ms!=0,'owner':'server','requested_audio_delay_ms':delay_ms,'effective_audio_delay_ms':float(Fraction(audio_lead,info.samplerate)*1000-Fraction(video_lead,1)/fps*1000),'audio_leading_samples':audio_lead,'video_leading_frames':video_lead,'audio_trailing_samples':audio_tail,'video_trailing_frames':video_tail,'source_audio_samples':info.frames,'delivery_audio_samples':target_samples,'delivery_video_frames':target_frames,'sample_rate':info.samplerate,'fps':str(fps),'speech_trimmed_samples':0,'audio_encoding':'AAC from delivery WAV; lossy codec, same source timeline','delivery_audio_sha256':hashlib.sha256(output_audio.read_bytes()).hexdigest(),'client_action':'do_not_apply_additional_offset' if delay_ms else 'none'}

 record.update(genuine_frames_required=genuine_frames, generated_source_frames=frames, generated_used_frames=required_frames if genuine_frames else frames, cloned_tail_frames=0 if genuine_frames else video_tail, leading_frame_action='black' if genuine_frames and video_lead else 'none')
 record.update(source_picture_start_frame=source_start_frame,source_picture_file_frames=file_frames)
 record['source_picture_frame_map']={'source':[source_start_frame,source_start_frame+(required_frames if genuine_frames else frames)],'delivery':[video_lead,video_lead+(required_frames if genuine_frames else frames)]}
 return record
