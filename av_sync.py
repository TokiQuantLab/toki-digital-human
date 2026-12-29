"""Frozen calibration decisions; media execution never reads live profiles/policy."""
import hashlib
import json
from pathlib import Path
from av_sync_media import prepare_timeline

VERSION = 'signed-audio-delay-v2'
POLICY = {'version': VERSION, 'engine': 'heygem', 'audio_delay_ms': -66, 'rules': []}
LEGACY_POLICY = {'version': 'signed-audio-delay-v1', 'audio_delay_ms': 100,
 'modes':['pipeline'], 'voice_id':'0'*32, 'avatar_id':'1'*32}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def normalize_policy(policy):
    if not isinstance(policy,dict): raise ValueError('Calibration policy must be an object')
    if set(policy) - {'version','engine','audio_delay_ms','rules'}:
        raise ValueError('Unknown calibration policy field')
    if policy.get('version', VERSION) != VERSION or policy.get('engine', 'heygem') != 'heygem':
        raise ValueError('Unsupported calibration version/engine')
    def delay(value):
        if type(value) is not int or abs(value) > 500:
            raise ValueError('Calibration must be integer milliseconds within +/-500')
        return value
    rules, ids = [], set()
    if not isinstance(policy.get('rules', []),list): raise ValueError('Calibration rules must be a list')
    for rule in policy.get('rules', []):
        if not isinstance(rule,dict): raise ValueError('Calibration rule must be an object')
        if set(rule) - {'id','priority','match','audio_delay_ms'}:
            raise ValueError('Unknown calibration rule field')
        key, match, priority = rule.get('id'), rule.get('match', {}), rule.get('priority', 0)
        if not isinstance(key,str) or not key or key in ids or type(priority) is not int:
            raise ValueError('Require unique rule id and integer priority')
        if not isinstance(match,dict) or set(match) - {'engine','voice_id','avatar_id'}:
            raise ValueError('Unknown calibration match field')
        if any(not isinstance(v,str) or not v for v in match.values()):
            raise ValueError('Matches require nonempty strings; use unknown for unknown voice')
        ids.add(key)
        rules.append({'id':key,'priority':priority,'match':dict(match),'audio_delay_ms':delay(rule['audio_delay_ms'])})
    rules.sort(key=lambda r:(-r['priority'],-len(r['match']),r['id']))
    for index,left in enumerate(rules):
        for right in rules[index+1:]:
            same_rank = left['priority']==right['priority'] and len(left['match'])==len(right['match'])
            overlap = all(left['match'][k]==right['match'][k] for k in left['match'].keys() & right['match'].keys())
            if same_rank and overlap and left['audio_delay_ms']!=right['audio_delay_ms']:
                raise ValueError('Conflicting calibration rules: '+left['id']+' / '+right['id'])
    return {'version':VERSION,'engine':'heygem','audio_delay_ms':delay(policy.get('audio_delay_ms',-66)),'rules':rules}


def load_policy(home=None):
    path = Path(home)/'remote-access/av-sync-policy.json' if home else None
    return normalize_policy(json.loads(path.read_text(encoding='utf-8-sig')) if path and path.exists() else POLICY)


def public_policy(home=None):
    policy = load_policy(home)
    return {**policy,'enabled':True,'owner':'server','modes':['pipeline','video'],
      'policy_fingerprint':fingerprint(policy),'positive_means':'audio_later',
      'negative_means':'audio_earlier_by_video_delay','request_precondition_field':'av_sync_policy_fingerprint',
      'default_calibration_status':'initial_baseline_not_measured',
      'timeline':'final_mp4_presentation_clock','rule_order':'priority descending, match specificity descending, id ascending'}


def receipt_for(mode, voice_id, avatar_id, policy=None, *, voice_identity=None, picture_identity=None):
    policy = POLICY if policy is None else policy
    if policy.get('version') == 'signed-audio-delay-v1':
        delay = policy['audio_delay_ms']
        if type(delay) is not int or abs(delay)>500: raise ValueError('Invalid calibration policy')
        reason = ('tts_only' if mode=='tts' else 'mode_not_enabled' if mode!='pipeline' or mode not in policy['modes']
          else 'profile_mismatch' if (voice_id,avatar_id)!=(policy['voice_id'],policy['avatar_id'])
          else 'disabled' if delay==0 else 'pending')
        return {'owner':'server','version':policy['version'],'applied':False,'audio_delay_ms':0,
          'requested_audio_delay_ms':delay if reason=='pending' else 0,
          'client_action':'await_completion' if reason=='pending' else 'none','reason':reason}
    policy = normalize_policy(policy)
    identity = dict(voice_identity or {'status':'known' if voice_id else 'unknown','voice_id':voice_id or None})
    context = {'engine':'heygem','voice_id':identity.get('voice_id') or 'unknown','avatar_id':avatar_id or 'unknown'}
    rule = next((r for r in policy['rules'] if all(context[k]==v for k,v in r['match'].items())),None)
    delay = 0 if mode=='tts' else rule['audio_delay_ms'] if rule else policy['audio_delay_ms']
    if mode not in ('tts','pipeline','video'): raise ValueError('Unknown generation mode')
    plan = {'version':VERSION,'policy_fingerprint':fingerprint(policy),'engine':'heygem','mode':mode,
      'voice_identity':identity,'avatar_id':avatar_id or None,'requested_audio_delay_ms':delay,
      'rule_id':rule['id'] if rule and mode!='tts' else None,'timeline':'final_mp4_presentation_clock'}
    if picture_identity is not None: plan['picture_identity']=dict(picture_identity)
    plan['plan_fingerprint'] = fingerprint(plan)
    reason = 'tts_only' if mode=='tts' else 'disabled' if delay==0 else 'pending'
    return {'owner':'server','version':VERSION,'applied':False,'audio_delay_ms':0,
      'requested_audio_delay_ms':delay,'reason':reason,'plan':plan,'policy_fingerprint':plan['policy_fingerprint'],
      'plan_fingerprint':plan['plan_fingerprint'],'client_action':'await_completion' if reason=='pending' else 'none'}


def validate_plan(receipt):
    if receipt.get('version')!=VERSION: return
    plan = receipt['plan']
    delay = plan.get('requested_audio_delay_ms')
    if plan.get('version')!=VERSION or plan.get('engine')!='heygem' or type(delay) is not int or abs(delay)>500:
        raise ValueError('Invalid frozen calibration plan')
    if (fingerprint({k:v for k,v in plan.items() if k!='plan_fingerprint'})!=plan['plan_fingerprint'] or
      receipt['plan_fingerprint']!=plan['plan_fingerprint'] or receipt['policy_fingerprint']!=plan['policy_fingerprint'] or
      receipt['requested_audio_delay_ms']!=plan['requested_audio_delay_ms']):
        raise ValueError('Frozen calibration plan changed')


def finalize(video, audio, video_output, audio_output, receipt, picture=None):
    video,audio,video_output,audio_output = map(Path,(video,audio,video_output,audio_output))
    validate_plan(receipt)
    if receipt.get('plan',{}).get('picture_identity') != ((picture or {}).get('identity')):
        raise ValueError('Frozen picture identity changed')
    if receipt.get('applied'): raise ValueError('Calibration already applied')
    if receipt['reason']!='pending' and not (receipt.get('version')==VERSION and receipt['reason']=='disabled'):
        return video,audio,dict(receipt)
    if video_output.exists() or audio_output.exists(): raise ValueError('Calibration outputs already exist')
    temporary_video,temporary_audio = video_output.with_suffix('.pending.mp4'),audio_output.with_suffix('.pending.wav')
    owned = []
    try:
        if temporary_video.exists() or temporary_audio.exists(): raise ValueError('Pending calibration files already exist')
        owned.extend([temporary_video,temporary_audio])
        evidence = prepare_timeline(video,audio,temporary_video,temporary_audio,receipt['requested_audio_delay_ms'],
                                    genuine_frames=receipt.get('version')==VERSION,
                                    source_start_frame=(picture or {}).get('source_video_leading_frames',0),
                                    source_frame_count=(picture or {}).get('source_genuine_frames'))
        count, lead = evidence['source_audio_samples'], evidence['audio_leading_samples']
        evidence['master_sample_map'] = {'source':[0,count], 'delivery':[lead,lead+count]}
        evidence['presentation_clock'] = 'final_mp4_presentation_clock'
        complete = {**receipt,**evidence,'version':receipt['version'],'reason':'completed','audio_delay_ms':evidence['effective_audio_delay_ms']}
        temporary_video.rename(video_output); owned.append(video_output)
        temporary_audio.rename(audio_output); owned.append(audio_output)
        return video_output,audio_output,complete
    except BaseException:
        for path in owned: path.unlink(missing_ok=True)
        raise
