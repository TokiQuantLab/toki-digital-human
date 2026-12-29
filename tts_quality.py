"""Exact user-rejected synthesis fingerprints, not speculative pitch thresholds."""
import json
import hashlib
from pathlib import Path
import re

VERSION = 'user-rejected-tts-digest-v1'


def _registry(home):
    path = Path(home) / 'remote-access/voice-quality-rejections.json'
    if not path.exists():
        return [], None
    raw = path.read_bytes()
    data = json.loads(raw.decode('utf8'))
    if data.get('schema') != 1 or not isinstance(data.get('rejections'), list):
        raise ValueError('Invalid voice quality rejection registry')
    for row in data['rejections']:
        required = ('raw_sha256', 'reference_sha256', 'model_config_sha256')
        if not isinstance(row, dict) or any(not re.fullmatch('[0-9a-f]{64}', str(row.get(key, ''))) for key in required):
            raise ValueError('Invalid voice quality rejection fingerprint')
    return data['rejections'], hashlib.sha256(raw).hexdigest()


def public_policy(home):
    rows, registry_sha = _registry(home)
    return {'version': VERSION, 'scope': 'fresh_synthesis', 'enabled': bool(rows),
            'basis': 'user_rejected_exact_digest', 'automatic_retry': False,
            'unseen_audio_naturalness_guaranteed': False, 'registry_sha256': registry_sha,
            'cache_action': 'invalidate_only_matching_rejected_audio_and_derived_outputs',
            'rejected_audio': [{key: row[key] for key in ('id', 'source_job_id', 'raw_sha256', 'master_sha256') if key in row}
                               for row in rows]}


def rejection_for(recipe, home):
    rows, _ = _registry(home)
    for row in rows:
        if (recipe.get('output_sha256') == row['raw_sha256'] and
                recipe.get('reference_sha256') == row['reference_sha256'] and
                recipe.get('model_config_sha256') == row['model_config_sha256']):
            return {'version': VERSION, 'status': 'rejected_known_synthesis',
                    'rule_id': row['id'], 'source_job_id': row.get('source_job_id'),
                    'basis': 'actual_user_listening_rejection_and_exact_pcm_file_identity',
                    'raw_sha256': row['raw_sha256'], 'naturalness_verified': False}
    return None
