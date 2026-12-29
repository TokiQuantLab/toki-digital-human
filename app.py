"""Local digital-human service. Start with installer/bootstrap.py."""
from __future__ import annotations

import json
import hashlib
import logging
import os
import sys
from pathlib import Path, PurePosixPath
import re
import subprocess
import threading
import time
import traceback
from typing import Annotated, Any, Literal
import uuid

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import requests
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel,Field,ConfigDict

from profile_store import (
    AVATAR_EXTENSIONS, AVATAR_MAX_DIMENSION, MAX_TRANSCRIPT_CHARS, VOICE_EXTENSIONS,
    VOICE_MAX_SECONDS, VOICE_MIN_SECONDS, ProfileStore, normalize_avatar,
    normalize_voice, validate_transcript,
)
from remote_auth import install_remote_access
from media_finish import finish_silent_tail
from audio_cleanup import clean_complete_audio
from av_sync import (public_policy, load_policy as load_sync_policy, fingerprint as sync_fingerprint,
                     VERSION as SYNC_VERSION, receipt_for, finalize as finalize_av_sync)
from semantic_tts import (MAX_PCM_BYTES, SEGMENT_MAX_CHARS, VERSION as TTS_GENERATION_VERSION,
                          RECIPE_VERSION as TTS_RECIPE_VERSION, policy_fingerprint as tts_generation_fingerprint_for,
                          canonical_script, plan_segments, fingerprint as segmentation_fingerprint,
                          validate_receipt as validate_tts_receipt)
from audio_master import (VERSION as AUDIO_MASTER_VERSION, capabilities as audio_capabilities,
                         policy_for as audio_policy_for, analyze as analyze_speech, seal as seal_audio)
from audio_gate import (PROCESSING_VERSION as NATIVE_AUDIO_VERSION, capabilities as gate_capabilities,
                        identity as processing_identity_for, fingerprint as processing_identity_fingerprint,
                        assess as assess_audio_gate, valid_binding as valid_audio_gate, decide as decide_audio_review)
from tts_quality import public_policy as tts_quality_policy, rejection_for as rejected_tts
import tts_style
from video_delivery import (VERSION as VIDEO_DELIVERY_VERSION, prepare_renderer_audio,
                            pack_generated_video, inspect_delivery, finish_generated_picture)
from picture_reuse import freeze as freeze_picture_source
from tts_coverage import POLICY as SINGLE_COVERAGE_POLICY, check as check_tts_coverage, failure_detail
from whisper_review import transcribe as transcribe_third_review
from job_persistence import save as save_job_receipt
from job_media_clear import inventory as media_inventory, remove_media
from render_storage import (plan as plan_render_storage, stage_inputs as stage_render_inputs,
                            materialize as materialize_sdk_output, cleanup_staged as cleanup_render_staged, RenderStorageError,
                            plan_repack)


PROJECT_DIR = Path(__file__).resolve().parent
HOME = Path(os.environ.get('DIGITAL_HUMAN_HOME', str(Path.home()/"DigitalHumanData"))).resolve()
DATA_DIR = HOME / "data" / "face2face"
TEMP_DIR = DATA_DIR / "temp"
LOG_DIR = HOME / "logs"
JOB_DIR = LOG_DIR / "jobs"
RENDER_TEMP_DIR = Path(os.environ.get('DIGITAL_HUMAN_RENDER_TEMP', str(HOME / 'scratch/heygem'))).resolve()
_recovery_namespace = hashlib.sha256(str(HOME).encode()).hexdigest()[:16]
JOB_RECOVERY_DIR = Path(os.environ.get('DIGITAL_HUMAN_JOB_RECOVERY', str(HOME / 'scratch/recovery'))).resolve()
MODEL_DIR = HOME / "models" / 'VoxCPM2'
PROFILE_DIR = HOME / "profiles"
profiles = ProfileStore(PROFILE_DIR)
COMPOSE_FILE = Path(os.environ.get('DIGITAL_HUMAN_COMPOSE', str(PROJECT_DIR / "compose.yaml")))
TTS_PYTHON = os.environ.get('DIGITAL_HUMAN_PYTHON', sys.executable)
HEY_GEM_URL = os.environ.get('HEYGEM_URL', "http://127.0.0.1:8383").rstrip("/")
MAX_VIDEO_BYTES = 1024 * 1024 * 1024
MAX_AUDIO_BYTES = 200 * 1024 * 1024
MAX_TEXT_CHARS = 20000
JOB_TIMEOUT_SECONDS = 7200
for directory in (TEMP_DIR, LOG_DIR, JOB_DIR):
    directory.mkdir(parents=True, exist_ok=True)

app = FastAPI(title='VoxCPM2 + HeyGem 本地数字人', docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=PROJECT_DIR / "static"), name="static")
remote_auth = install_remote_access(app, PROJECT_DIR, HOME)
state_lock = threading.RLock()
jobs: dict[str, dict[str, Any]] = {}
active_job: str | None = None
media_downloads: dict[Path, int] = {}
logger = logging.getLogger("digital-human")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def _model_ready() -> bool:
    expected_files = {"model.safetensors": 4580080592, "audiovae.pth": 376951122}
    return ((MODEL_DIR / "config.json").is_file()
            and all((MODEL_DIR / filename).is_file()
                    and (MODEL_DIR / filename).stat().st_size >= size
                    for filename, size in expected_files.items()))


def _demo_path() -> Path | None:
    for name in ("demo_avatar_540p.mp4", "demo_avatar.mp4"):
        path = HOME / "downloads" / name
        if path.is_file():
            return path
    return None


def _job_path(job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise HTTPException(status_code=404, detail="任务不存在。")
    return JOB_DIR / f"{job_id}.json"


def _persist(job: dict[str, Any]) -> None:
    path = _job_path(job["id"])
    if not save_job_receipt(job, path, JOB_RECOVERY_DIR):
        logger.warning('Job %s receipt retained in recovery storage after primary I/O error', job['id'])


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in job.items() if key not in ("files", "text", "prompt_text", "style_prompt")}
    feedback = HOME/'remote-access/video-quality-feedback.json'
    if feedback.exists():
        for row in json.loads(feedback.read_text(encoding='utf-8-sig')).get('reviews', []):
            if row.get('job_id') == job['id'] and row.get('video_sha256') == job.get('video_delivery', {}).get('video_sha256'):
                result['perceptual_review'] = row
    available = {
        kind: f"/api/jobs/{job['id']}/files/{kind}" for kind in job.get("files", {})
        if job.get('delivery') != 'video-only' or kind=='audio_gate' or
           (job.get('status') == 'failed' and kind in ('original_audio', 'cleaned_audio', 'final_audio')
            and any((job.get(field) or {}).get('status') == 'quality_failed'
                    for field in ('tts_content', 'post_seal_content'))) or
           (job.get('status')=='audio_review_required' and kind in ('audio','final_audio','audio_manifest')) or
           (kind == 'video' and job.get('video_delivery', {}).get('status') == 'ready'
            and job.get('status') == 'completed')
    }
    # Creative clients must never guess a media type for internal JSON/WAV
    # evidence. Keep those authenticated routes discoverable separately.
    result['artifacts'] = {kind:url for kind,url in available.items() if kind in ('audio','video')
                           and (kind!='video' or (job.get('status')=='completed'
                                and job.get('video_delivery',{}).get('status')=='ready'))}
    result['diagnostics'] = {kind:url for kind,url in available.items() if kind not in ('audio','video')}
    if job.get('status')=='audio_review_required':
        result['next_action']={'type':'resume_legacy','label':'继续生成视频','review_url':f"/?job={job['id']}",
                               'message':'这是旧版流程暂停的任务；可直接继续，试听不是必需步骤。',
                               'reasons':[row.get('message','请试听确认。') for row in job.get('audio_gate',{}).get('reasons',[])]}
    return result


def _get_job(job_id: str) -> dict[str, Any]:
    _job_path(job_id)
    with state_lock:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="任务不存在。")
        return jobs[job_id]


def _update(job_id: str, **values: Any) -> None:
    with state_lock:
        job = jobs[job_id]
        job.update(values, updated_at=time.time())
        _persist(job)


def _log(job_id: str, message: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n"
    try:
        with (LOG_DIR / f'{job_id}.log').open('a', encoding='utf8') as handle:
            handle.write(line)
    except OSError:
        try:
            JOB_RECOVERY_DIR.mkdir(parents=True, exist_ok=True)
            with (JOB_RECOVERY_DIR / f'{job_id}.log').open('a', encoding='utf8') as handle:
                handle.write(line)
        except OSError:
            logger.warning('Job %s file logging unavailable; retaining process log', job_id)
    logger.info("%s: %s", job_id, message)


def _run(job_id: str, command: list[str], timeout: int = 3600) -> None:
    logged = ["[省略]" if (i and command[i - 1] in ("--prompt-text", "--style-prompt"))
              or arg.startswith(("--style-prompt=", "--prompt-text=")) else arg
              for i, arg in enumerate(command)]
    _log(job_id, "运行：" + " ".join(logged))
    with (LOG_DIR / f"{job_id}.log").open("a", encoding="utf-8") as log:
        process = subprocess.Popen(
            command, cwd=str(PROJECT_DIR), stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, shell=False, start_new_session=True,
        )
        try:
            exit_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # The TTS subprocess itself owns the GPU; terminate and reap it.
            process.kill()
            process.wait(timeout=30)
            raise RuntimeError(f"步骤超过 {timeout // 60} 分钟，已停止进程。")
    if exit_code:
        raise RuntimeError(f"命令执行失败（退出码 {exit_code}），详情请查看任务日志。")


def _compose(job_id: str, *arguments: str) -> None:
    if not COMPOSE_FILE.is_file():
        raise RuntimeError(f"缺少 Docker 配置：{COMPOSE_FILE}")
    _run(job_id, ["docker", "compose", "-f", str(COMPOSE_FILE), *arguments], timeout=300)


def _probe(job_id: str, path: Path, required_stream: str) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            check=True, capture_output=True, text=True, timeout=30, shell=False,
        )
        metadata = json.loads(result.stdout)
    except FileNotFoundError:
        raise RuntimeError("尚未安装 ffmpeg / ffprobe，请先完成环境安装。")
    except (subprocess.SubprocessError, json.JSONDecodeError):
        raise RuntimeError(f"无法读取上传的{ '视频' if required_stream == 'video' else '音频' }，请检查文件是否有效。")
    if not any(stream.get("codec_type") == required_stream for stream in metadata.get("streams", [])):
        raise RuntimeError(f"上传文件没有 {required_stream} 流。")
    _log(job_id, f"素材验证通过：{path.name}")
    return metadata


def _prepare_video(job_id: str, path: Path) -> Path:
    metadata = _probe(job_id, path, "video")
    stream = next(row for row in metadata["streams"] if row.get("codec_type") == "video")
    if stream.get("codec_name") == "h264" and stream.get("pix_fmt") == "yuv420p":
        return path
    output = TEMP_DIR / f"{job_id}_template_h264.mp4"
    _update(job_id, stage="validating", stage_label="规范视频编码（H.264）", progress=5)
    _run(job_id, [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-i", str(path),
        "-map", "0:v:0", "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-threads", "4", "-pix_fmt", "yuv420p", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-movflags", "+faststart", "-y", str(output),
    ], timeout=3600)
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError("视频转码没有生成有效输出，请查看任务日志。")
    _update(job_id, processed_video=str(output))
    return output


def _api_json(response: requests.Response) -> dict[str, Any]:
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        raise RuntimeError("HeyGem 返回了无效 JSON，请查看服务日志。")
    if not isinstance(result, dict):
        raise RuntimeError("HeyGem 返回格式无法识别。")
    return result


def _wait_for_heygem(job_id: str) -> None:
    _log(job_id, "等待 HeyGem 服务启动（首次加载可能需要数分钟）。")
    deadline = time.monotonic() + 900
    last_error = "服务未就绪"
    while time.monotonic() < deadline:
        try:
            response = requests.get(HEY_GEM_URL + "/status", timeout=8)
            if response.ok:
                _log(job_id, "HeyGem 服务已就绪。")
                return
            # Older builds may omit /status. A structured query error proves
            # that the actual task API is accepting requests.
            if response.status_code == 404:
                query = _api_json(requests.get(
                    HEY_GEM_URL + "/easy/query", params={"code": "health"}, timeout=8,
                ))
                if query.get("code") in (10000, 10002, 10003, 10004, 9999):
                    _log(job_id, "HeyGem 任务 API 已就绪。")
                    return
            last_error = f"HTTP {response.status_code}"
        except (requests.RequestException, RuntimeError) as exc:
            last_error = str(exc)
        time.sleep(3)
    raise RuntimeError(f"HeyGem 启动超时：{last_error}。请查看 Docker 服务日志。")


def _resolve_output(raw_path: Any) -> Path | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    value = raw_path.strip().replace("\\", "/")
    if "://" in value or "\x00" in value or ".." in PurePosixPath(value).parts:
        raise RuntimeError("HeyGem 返回的输出路径不在共享目录内。")
    if value.startswith('/code/data/temp/'):
        relative = value[len('/code/data/temp/'):]
        candidates = [RENDER_TEMP_DIR / relative, TEMP_DIR / relative]
    elif value.startswith("/code/data/"):
        candidates = [DATA_DIR / value[len("/code/data/"):]]
    elif value.startswith(str(RENDER_TEMP_DIR) + '/'):
        candidates = [Path(value)]
    elif value.startswith(str(DATA_DIR) + "/"):
        candidates = [Path(value)]
    else:
        relative = value.lstrip("/")
        candidates = [RENDER_TEMP_DIR / relative, TEMP_DIR / relative, DATA_DIR / relative]
    roots = (DATA_DIR.resolve(), RENDER_TEMP_DIR.resolve())
    for candidate in candidates:
        resolved = candidate.resolve()
        if not any(resolved.is_relative_to(root) for root in roots):
            continue
        if resolved.is_file() and resolved.stat().st_size > 0:
            return resolved
    return None


def _render_video(job_id: str, audio: Path, video: Path) -> Path:
    submitted_sha = _sha256_file(audio)
    master = jobs[job_id].get('audio_master')
    renderer = jobs[job_id].get('renderer_audio')
    expected_sha = renderer['renderer_sha256'] if renderer else master['final']['sha256'] if master else None
    if expected_sha and submitted_sha != expected_sha:
        raise RuntimeError('最终配音校验失败，未提交视频任务。')
    _update(job_id, stage='checking_storage', stage_label='检查处理空间', progress=54)
    try:
        storage = plan_render_storage(audio, video, RENDER_TEMP_DIR, TEMP_DIR)
    except RenderStorageError as error:
        _update(job_id, render_storage=error.receipt)
        raise
    storage['staged_inputs'] = stage_render_inputs(audio, video, RENDER_TEMP_DIR)
    _update(job_id, render_storage=storage)
    _update(job_id, video_audio_provenance={'submitted_sha256': submitted_sha,
            'source_audio_job_id': jobs[job_id].get('source_audio_job_id'),
            'master_fingerprint': master.get('fingerprint') if master else None,
            'master_sha256': renderer['master_sha256'] if renderer else submitted_sha,
            'renderer_context': renderer,
            'submission': 'final_wav_with_trailing_context' if renderer else 'exact_final_wav' if master else 'uploaded_wav'})
    _update(job_id, stage="starting_video", stage_label="启动 HeyGem", progress=55)
    # Reset the service even for an audio-only input so a task interrupted by
    # a previous web-process restart cannot still consume the GPU.
    _compose(job_id, "stop", "-t", "30", "heygem")
    _compose(job_id, "up", "-d", "heygem")
    _wait_for_heygem(job_id)
    payload = {
        "code": job_id, "audio_url": audio.name, "video_url": video.name,
        "chaofen": 0, "watermark_switch": 0, "pn": 1,
    }
    _log(job_id, "提交视频任务：" + json.dumps(payload, ensure_ascii=False))
    result = _api_json(requests.post(HEY_GEM_URL + "/easy/submit", json=payload, timeout=60))
    if result.get("code") != 10000:
        raise RuntimeError("HeyGem 拒绝任务：" + str(result.get("msg") or result))
    _update(job_id, stage="rendering_video", stage_label="合成口型与视频", progress=60)
    def completed_output(output):
        if _sha256_file(audio) != submitted_sha or _sha256_file(RENDER_TEMP_DIR / audio.name) != submitted_sha:
            raise RuntimeError('视频生成期间配音发生变化，结果需要复核。')
        if output.resolve().is_relative_to(RENDER_TEMP_DIR):
            scratch_name = output.name
            target = TEMP_DIR / f'{job_id}_sdk.mp4'
            output = materialize_sdk_output(output, target)
            _update(job_id, render_sdk_copy={'sha256': _sha256_file(output), 'verified_copy': True,
                                            'published_storage': 'primary', 'scratch_name': scratch_name})
        return output
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    consecutive_errors = 0
    last_message = None
    while time.monotonic() < deadline:
        try:
            result = _api_json(requests.get(
                HEY_GEM_URL + "/easy/query", params={"code": job_id}, timeout=30,
            ))
            consecutive_errors = 0
        except requests.RequestException as exc:
            consecutive_errors += 1
            if consecutive_errors >= 10:
                raise RuntimeError(f"与 HeyGem 连续失去连接：{exc}")
            time.sleep(3)
            continue
        if result.get("code") != 10000:
            raise RuntimeError("HeyGem 查询失败：" + str(result.get("msg") or result))
        data = result.get("data") or {}
        status = str(data.get("status", ""))
        message = str(data.get("msg") or "合成口型与视频")
        if message != last_message:
            _log(job_id, message)
            last_message = message
        if status == "3":
            raise RuntimeError("HeyGem 合成失败：" + message)
        if status == "2":
            output = _resolve_output(data.get("result"))
            if output:
                return completed_output(output)
            # A mount can take a short moment to expose the completed file.
            for _ in range(10):
                time.sleep(1)
                output = _resolve_output(data.get("result"))
                if output:
                    return completed_output(output)
            raise RuntimeError(f"HeyGem 报告完成，但共享目录内找不到输出：{data.get('result')!r}")
        try:
            progress = float(data.get("progress", 0))
        except (TypeError, ValueError):
            progress = 0
        _update(job_id, progress=round(min(98, 60 + max(0, min(100, progress)) * 0.38), 1),
                stage_label=message[:240])
        time.sleep(2)
    raise RuntimeError("视频合成超过 2 小时，请查看 HeyGem 服务日志。")


def _check_speech_content(job_id: str, text: str, audio: Path, evidence_path: Path, evidence: dict) -> dict:
    content = check_tts_coverage(text, evidence)
    if content.get('recognition_review', {}).get('tie_breaker', {}).get('status') != 'needed':
        return content
    _update(job_id, stage_label='复核配音中的识别差异')
    try:
        third = transcribe_third_review(audio, evidence_path.with_suffix('.whisper.json'), TTS_PYTHON, HOME)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        _log(job_id, f'第三路离线语音复核不可用（{type(error).__name__}）。')
        third = {}
    content = check_tts_coverage(text, evidence, third_review=third)
    review_status = content['recognition_review']['tie_breaker']['status']
    _log(job_id, f'第三路离线语音复核结果：{review_status}。')
    return content


def _seal_job_audio(job_id: str, original: Path, cleaned: Path) -> Path:
    job = jobs[job_id]
    policy = job.get('audio_processing', 'off')
    text = (TEMP_DIR / f'{job_id}_text.txt').read_text(encoding='utf8')
    evidence = None
    content_required = job.get('tts_recipe', {}).get('version') in (TTS_RECIPE_VERSION, 'voxcpm2-whole-text-v3') or (job.get('tts_recipe', {}).get('segmentation') == 'single' and len(text) > 500)
    if policy in (NATIVE_AUDIO_VERSION,AUDIO_MASTER_VERSION, 'protected-pauses-v1', 'protected-pauses-v2') or content_required:
        _update(job_id, stage='analyzing_speech', stage_label='检查语句与停顿', progress=46)
        evidence_path = TEMP_DIR / f'{job_id}_speech_analysis.json'
        evidence = analyze_speech(cleaned, evidence_path, TTS_PYTHON, HOME)
    if content_required:
        content = _check_speech_content(job_id, text, cleaned, evidence_path, evidence)
        with state_lock:
            job['files'].update(original_audio=str(original), cleaned_audio=str(cleaned))
        _update(job_id, tts_content=content)
        if content['status'] != 'automated_content_passed':
            raise RuntimeError('配音文字核对未通过。已保留音频供试听。' + failure_detail(content))
    output = TEMP_DIR / f'{job_id}_final.wav'
    manifest = TEMP_DIR / f'{job_id}_audio_master.json'
    _update(job_id, stage='sealing_audio', stage_label='保存最终配音', progress=49)
    segment_manifest = original.with_suffix('.manifest.json')
    segments = json.loads(segment_manifest.read_text(encoding='utf8')) if segment_manifest.is_file() else None
    if segments and segments.get('segmentation') == 'single': segments = None
    receipt = seal_audio(original, cleaned, output, manifest, text, policy, evidence, segments=segments,
                         home=HOME,processing_identity=job.get('audio_processing_identity'))
    if policy!=NATIVE_AUDIO_VERSION:
        receipt['legacy_inputs_fingerprint']=receipt['fingerprint']
        receipt['inputs'].update(processing_identity=job.get('audio_processing_identity'),
                                processing_fingerprint=job.get('audio_processing_fingerprint'),
                                processing_fingerprint_schema='audio-processing-implementation-v2')
        receipt['fingerprint']=processing_identity_fingerprint(receipt['inputs'])
        manifest.write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf8')
    accepted_processing=job.get('audio_processing_fingerprint')
    implementation=receipt.get('inputs',{}).get('processing_code_sha256')
    actual_processing=(receipt.get('inputs',{}).get('processing_fingerprint') or
                       hashlib.sha256(json.dumps(implementation,sort_keys=True).encode('utf8')).hexdigest()
                       if implementation else audio_capabilities(HOME).get('processing_fingerprint'))
    # Legacy/off policies execute inside the current suite but retain legacy receipt identities.
    if policy!=NATIVE_AUDIO_VERSION:actual_processing=audio_capabilities(HOME)['processing_fingerprint']
    if accepted_processing and accepted_processing!=actual_processing:
        raise RuntimeError('音频处理实现已改变，与受理时冻结的指纹不一致，未发布配音或继续生成视频。')
    if accepted_processing:_update(job_id,audio_processing_fingerprint_verified=True)
    if policy != 'off' and receipt['decision'].get('status') == 'preserved_uncertain':
        _update(job_id, audio_processing_review={'status':'needs_review','reason':receipt['decision'].get('reason')})
        raise RuntimeError('停顿保护的时间对齐证据不足，已保留原音与降噪音，未发布未处理配音或继续合成视频。')
    if content_required and receipt['decision'].get('cuts'):
        _update(job_id,stage='checking_sealed_speech',stage_label='复核处理后的完整配音',progress=49)
        evidence_path = TEMP_DIR / f'{job_id}_sealed_speech_analysis.json'
        final_evidence = analyze_speech(output, evidence_path, TTS_PYTHON, HOME)
        final_content = _check_speech_content(job_id, text, output, evidence_path, final_evidence)
        _update(job_id,post_seal_content=final_content)
        if final_content['status']!='automated_content_passed':
            with state_lock:
                job['files']['final_audio'] = str(output)
            raise RuntimeError('停顿处理后的配音未通过全文复核。已保留音频供试听。' + failure_detail(final_content))
    with state_lock:
        job['files'].update(original_audio=str(original), cleaned_audio=str(cleaned),
                            final_audio=str(output), audio_manifest=str(manifest))
    _update(job_id, audio_master=receipt)
    return output


def _store_audio_gate(job_id: str, gate: dict[str,Any]) -> None:
    gate=dict(gate,artifacts={'audio':f'/api/jobs/{job_id}/files/final_audio',
                              'evidence':f'/api/jobs/{job_id}/files/audio_gate'})
    path=TEMP_DIR/f'{job_id}_audio_gate.json';temporary=path.with_suffix('.partial.json')
    temporary.write_text(json.dumps(gate,ensure_ascii=False,indent=2),encoding='utf8');temporary.replace(path)
    with state_lock:jobs[job_id]['files']['audio_gate']=str(path)
    _update(job_id,audio_gate=gate)


def _audio_gate_for(job_id: str, audio: Path) -> dict[str,Any]:
    job=jobs[job_id];accepted=job.get('audio_processing_fingerprint')
    current=audio_capabilities(HOME)['processing_fingerprint']
    if not accepted or accepted!=current:raise RuntimeError('配音处理契约已改变，请重新准备任务。')
    existing=job.get('audio_gate') or job.get('audio_gate_source')
    text_path=TEMP_DIR/f'{job_id}_text.txt';text=text_path.read_text(encoding='utf8') if text_path.is_file() else ''
    def record_processing_context(mother):
        source_inputs=mother.get('inputs',{})
        master_processing=(source_inputs.get('processing_fingerprint') or
            (hashlib.sha256(json.dumps(source_inputs['processing_code_sha256'],sort_keys=True).encode('utf8')).hexdigest()
             if source_inputs.get('processing_code_sha256') else None))
        schema=source_inputs.get('processing_fingerprint_schema','legacy-code-map-v1' if master_processing else 'unavailable')
        _update(job_id,audio_processing_context={'audio_reprocessed':job['mode']!='video' and not job.get('reassess_existing_audio'),
            'master_processing_fingerprint':master_processing,'master_processing_fingerprint_schema':schema,
            'gate_processing_fingerprint':accepted},audio_processing_fingerprint_verified=True)
        return master_processing,schema
    if existing and valid_audio_gate(existing,audio,accepted):
        if existing['script_sha256']==hashlib.sha256(text.encode('utf8')).hexdigest():
            master_processing,schema=record_processing_context(job.get('audio_master') or {})
            _store_audio_gate(job_id,dict(existing,master_processing_fingerprint=master_processing,
                master_processing_fingerprint_schema=schema));return jobs[job_id]['audio_gate']
    mother=job.get('audio_master')
    if not mother:
        import soundfile as sf
        info=sf.info(audio)
        mother={'schema':1,'sealed':True,'policy':'uploaded-master-v1',
                'final':{'sha256':_sha256_file(audio),'samples':info.frames,'sample_rate':info.samplerate},'decision':{'cuts':[]}}
        with state_lock:job['files']['final_audio']=str(audio)
        _update(job_id,audio_master=mother)
    _update(job_id,stage='checking_audio_gate',stage_label='检查配音内容与停顿',progress=50)
    content=job.get('post_seal_content') or job.get('tts_content')
    if text and (job['mode']=='video' or content is None):
        evidence_path = TEMP_DIR / f'{job_id}_gate_speech.json'
        evidence = analyze_speech(audio, evidence_path, TTS_PYTHON, HOME)
        content = _check_speech_content(job_id, text, audio, evidence_path, evidence)
        _update(job_id, tts_content=content)
    gate=assess_audio_gate(audio,text,mother,accepted,content)
    master_processing,schema=record_processing_context(mother)
    gate['master_processing_fingerprint']=master_processing
    gate['master_processing_fingerprint_schema']=schema
    _store_audio_gate(job_id,gate)
    _update(job_id,audio_processing_fingerprint_verified=True)
    return jobs[job_id]['audio_gate']


def _work(job_id: str) -> None:
    global active_job
    job = jobs[job_id]
    render_started = False
    try:
        _update(job_id, status="running", stage="validating", stage_label="检查素材", progress=3)
        video = Path(job["input_video"]) if job.get("input_video") else None
        reference = Path(job["reference_audio"]) if job.get("reference_audio") else None
        if video and not job.get('picture_reuse'):
            video = _prepare_video(job_id, video)
        if reference:
            _probe(job_id, reference, "audio")
        if job.get('reassess_existing_audio'):
            audio=Path(job['files']['final_audio'])
            if _sha256_file(audio)!=job['reassess_audio_sha256']:
                raise RuntimeError('原有配音已改变，未继续生成视频。')
        elif job.get('resume_from_audio_gate'):
            audio=Path(job['files']['final_audio'])
            if not valid_audio_gate(job.get('audio_gate') or {},audio,job['audio_processing_fingerprint']):
                raise RuntimeError('已确认配音的身份校验失败，未继续生成视频。')
        elif job.get('reuse_tts'):
            original_audio = Path(job['reuse_tts']['original'])
            cleaned_audio = Path(job['reuse_tts']['cleaned'])
            if (_sha256_file(original_audio) != job['reuse_tts']['original_sha256'] or
                    _sha256_file(cleaned_audio) != job['reuse_tts']['cleaned_sha256']):
                raise RuntimeError('原始配音已变化，无法复用。')
            _update(job_id, original_generated_audio=str(original_audio),
                    audio_cleanup=job['reuse_tts'].get('audio_cleanup'))
            audio = _seal_job_audio(job_id, original_audio, cleaned_audio)
            with state_lock:
                job['files']['audio'] = str(audio)
            _update(job_id, progress=50, audio_duration=job['audio_master']['final']['duration_seconds'])
        elif job["mode"] in ("pipeline", "tts"):
            _update(job_id, stage="releasing_gpu", stage_label="释放显存，准备语音模型", progress=8)
            _compose(job_id, "stop", "-t", "30", "heygem")
            _update(job_id, stage="generating_audio", stage_label='VoxCPM2 生成语音', progress=15)
            audio = TEMP_DIR / f"{job_id}_speech.wav"
            text_path = TEMP_DIR / f'{job_id}_text.txt'
            style = job.get("style_prompt", "")
            worker = "tts_style_worker.py" if style else "tts_worker.py"
            command = [TTS_PYTHON, str(PROJECT_DIR / worker),
                       "--text-file", str(text_path), "--output", str(audio),
                       "--model-dir", str(MODEL_DIR)]
            requested_recipe = job.get('tts_recipe', {'seed': 42, 'inference_timesteps': 10})
            command.extend(['--seed', str(requested_recipe['seed']), '--inference-timesteps',
                            str(requested_recipe['inference_timesteps'])])
            command.extend(['--segmentation', 'sentences'])
            if style:
                command.append("--style-prompt=" + style)
            if reference:
                command.extend(["--reference-audio", str(reference)])
                if job.get("prompt_text") and requested_recipe.get('conditioning', 'auto') != 'reference_only':
                    command.extend(["--prompt-audio", str(reference), "--prompt-text", job["prompt_text"]])
            _run(job_id, command, timeout=24 * 3600)
            if not audio.is_file() or audio.stat().st_size < 44:
                raise RuntimeError('VoxCPM2 没有生成有效 WAV 文件，请查看任务日志。')
            actual_recipe = json.loads(audio.with_suffix('.tts-recipe.json').read_text(encoding='utf8'))
            if (actual_recipe['seed'] != requested_recipe['seed'] or
                    actual_recipe['inference_timesteps'] != requested_recipe['inference_timesteps'] or
                    actual_recipe.get('text_sha256') != job['text_sha256'] or
                    actual_recipe.get('segmentation_plan_fingerprint') != requested_recipe.get('segmentation_plan_fingerprint') or
                    actual_recipe['output_sha256'] != _sha256_file(audio)):
                raise RuntimeError('语音生成参数回执校验失败。')
            script = text_path.read_bytes().decode("utf-8")
            validate_tts_receipt(script, audio, actual_recipe, requested_recipe.get('generation_fingerprint'))
            tts_style.verify(style, requested_recipe, actual_recipe, script,
                             job.get("voice_identity", {}).get("reference_sha256"))
            if actual_recipe.get('termination_verified') is False:
                with state_lock:
                    job['files']['original_audio'] = str(audio)
                _update(job_id, tts_recipe=actual_recipe)
                raise RuntimeError('语音生成触及模型长度上限，已保留原音频，未继续合成。')
            _update(job_id, tts_recipe=actual_recipe)
            rejection = rejected_tts(actual_recipe, HOME)
            if rejection:
                with state_lock:
                    job['files']['original_audio'] = str(audio)
                _update(job_id, original_generated_audio=str(audio), audio_quality=rejection)
                raise RuntimeError('本次语音与用户已确认的异常开头完全一致，已保留原音频并停止后续处理。请试听候选生成方案后重试。')
            original_audio = audio
            audio = TEMP_DIR / f"{job_id}_speech_clean.wav"
            _update(job_id, stage="cleaning_audio", stage_label="优化声音", progress=45)
            cleanup_record = clean_complete_audio(original_audio, audio)
            (TEMP_DIR / f"{job_id}_audio_cleanup.json").write_text(json.dumps(cleanup_record, ensure_ascii=False, indent=2), encoding="utf8")
            _update(job_id, original_generated_audio=str(original_audio), audio_cleanup=cleanup_record)
            audio = _seal_job_audio(job_id, original_audio, audio)
            metadata = _probe(job_id, audio, "audio")
            with state_lock:
                if job.get("av_sync", {}).get("reason") != "pending":
                    job["files"]["audio"] = str(audio)
            _update(job_id, progress=50, audio_duration=metadata.get("format", {}).get("duration"))
            _log(job_id, '语音生成完成，VoxCPM2 进程已退出并释放显存。')
        else:
            audio = Path(job["input_audio"])
            _probe(job_id, audio, "audio")
            with state_lock:
                job["files"]["audio"] = str(audio)
            _update(job_id, progress=50)
        gate=_audio_gate_for(job_id,audio)
        if gate['status']=='failed':
            content = gate['assessment'].get('content') or {}
            if content.get('status') == 'quality_failed':
                raise RuntimeError('配音文字核对未通过。已保留音频供试听。' + failure_detail(content))
            raise RuntimeError('配音未通过完整性检查，未进入视频生成。')
        if gate['status']=='review_required':
            with state_lock:job['files']['audio']=str(audio)
            _update(job_id,status='audio_review_required',stage='audio_review_required',
                    stage_label='配音已就绪，请试听确认后继续',progress=50,error=None)
            return
        if not valid_audio_gate(gate,audio,job['audio_processing_fingerprint']):raise RuntimeError('配音质检放行凭据无效。')
        if job["mode"] in ("pipeline", "video"):
            assert video is not None
            strict_delivery = job.get('delivery') == 'video-only'
            master_audio = audio
            expected_master_sha = (job.get('audio_master', {}).get('final', {}).get('sha256')
                                   or job.get('input_audio_sha256') or _sha256_file(audio))
            if _sha256_file(master_audio) != expected_master_sha:
                raise RuntimeError('最终配音在合成前已变化，未提交视频任务。')
            receipt = dict(job.get('av_sync', {}), master_sha256=expected_master_sha)
            if job.get('picture_reuse'):
                picture = job['picture_reuse']
                sdk_output = Path(picture['path'])
                if _sha256_file(sdk_output) != picture['source_video_sha256']:
                    raise RuntimeError('复用画面快照已改变。')
                _update(job_id, stage='calibrating_picture', stage_label='校准已生成画面', progress=70)
                _update(job_id, video_audio_provenance={
                    'submitted_sha256':expected_master_sha, 'master_sha256':expected_master_sha,
                    'source_audio_job_id':job.get('source_audio_job_id'),
                    'master_fingerprint':job.get('audio_master', {}).get('fingerprint'),
                    'picture_reuse':picture, 'submission':'canonical_master_and_verified_picture; old MP4 audio ignored',
                    'renderer_context':job.get('renderer_audio')})
            else:
                renderer_input = audio
                if strict_delivery or receipt.get('version') == SYNC_VERSION:
                    renderer_input = TEMP_DIR / f'{job_id}_renderer_context.wav'
                    context = prepare_renderer_audio(master_audio, renderer_input, receipt)
                    _update(job_id, renderer_audio=context)
                render_started = True
                sdk_output = _render_video(job_id, renderer_input, video)
            _update(job_id, stage='checking_delivery', stage_label='校验最终成片', progress=98)
            pre_video, pre_audio = sdk_output, master_audio
            if receipt.get('version') == SYNC_VERSION:
                output, delivery_audio, receipt, finish_record = finish_generated_picture(
                    sdk_output, master_audio, TEMP_DIR/f'{job_id}_calibrated.mp4',
                    TEMP_DIR/f'{job_id}_calibrated.wav', receipt, job.get('renderer_audio'),job.get('picture_reuse'))
            else:
                if strict_delivery:
                    output=TEMP_DIR/f'{job_id}_delivery.mp4'
                    finish_record=pack_generated_video(sdk_output,master_audio,output,job.get('renderer_audio'))
                else:
                    output,finish_record=finish_silent_tail(sdk_output,audio,TEMP_DIR/f'{job_id}_tail_fixed.mp4')
                if receipt.get('reason')=='pending' and finish_record.get('status','').startswith(('requires_review','unsupported')):
                    raise RuntimeError('原始声画时钟需要复核，未应用校准。')
                output,delivery_audio,receipt=finalize_av_sync(output,audio,TEMP_DIR/f'{job_id}_calibrated.mp4',
                                                              TEMP_DIR/f'{job_id}_calibrated.wav',receipt)
            (TEMP_DIR/f'{job_id}_tail_fix.json').write_text(json.dumps(finish_record,ensure_ascii=False,indent=2),encoding='utf8')
            _update(job_id,sdk_video=None if job.get('picture_reuse') else str(sdk_output),media_finish=finish_record)
            provenance = dict(job['video_audio_provenance'],
                delivery_audio_sha256=_sha256_file(delivery_audio), av_sync_applied=receipt['applied'],
                master_verified_before_and_after_render=_sha256_file(master_audio) == expected_master_sha)
            proof = inspect_delivery(output, master_audio, delivery_audio, finish_record, receipt,
                provenance, expected_master_sha256=expected_master_sha,
                source_job_id=job.get('source_audio_job_id') or job_id,
                require_encode_reference=strict_delivery or receipt.get('version') == SYNC_VERSION)
            proof['tts_generation_context']=job.get('tts_generation_context')
            proof['audio_gate']=job['audio_gate']
            _update(job_id, video_delivery=proof, video_audio_provenance=provenance,
                    av_sync=receipt, delivery_candidate=str(output))
            if (strict_delivery or receipt.get('version') == SYNC_VERSION) and proof['status'] != 'ready':
                raise RuntimeError('最终成片校验失败：' + ', '.join(proof['validation']['failures']))
            with state_lock:
                job["files"]["video"] = str(output)
                job["files"]["audio"] = str(delivery_audio)
                job["av_sync"] = receipt
                if receipt["applied"]:
                    job["uncalibrated_video"] = str(pre_video)
                    job["uncalibrated_audio"] = str(pre_audio)
                _persist(job)
            _log(job_id, "视频合成完成：" + str(output))
            _update(job_id, stage="releasing_gpu", stage_label="视频已生成，释放显存", progress=99)
            try:
                if not job.get('picture_reuse'):_compose(job_id, "stop", "-t", "30", "heygem")
            except Exception as cleanup_error:
                _log(job_id, "视频已生成，但停止服务失败：" + str(cleanup_error))
                _update(job_id, cleanup_warning="视频已生成，但 HeyGem 未能停止；详见任务日志。")
            if job.get('render_storage'):
                try:
                    items = [{'source': RENDER_TEMP_DIR / row['name'], 'canonical': TEMP_DIR / row['name'],
                              'sha256': row['sha256']} for row in job['render_storage'].get('staged_inputs', [])]
                    sdk = job.get('render_sdk_copy', {})
                    if sdk.get('scratch_name'):
                        items.append({'source': RENDER_TEMP_DIR / sdk['scratch_name'],
                                      'canonical': Path(job['sdk_video']), 'sha256': sdk['sha256']})
                    cleanup = cleanup_render_staged(items, RENDER_TEMP_DIR, job_id)
                    _update(job_id, render_storage={**job['render_storage'], 'cleanup': cleanup})
                except Exception as cleanup_error:
                    _log(job_id, '临时副本清理延后：' + str(cleanup_error))
        _update(job_id, status="completed", stage="completed", stage_label="生成完成", progress=100,
                finished_at=time.time())
    except Exception as exc:
        _log(job_id, traceback.format_exc())
        if job.get('delivery') == 'video-only' and not job.get('video_delivery'):
            _update(job_id, video_delivery={'schema': 1, 'status': 'quality_failed',
                'version': VIDEO_DELIVERY_VERSION,
                'media_finish': job.get('media_finish'), 'av_sync': job.get('av_sync'),
                'validation': {'conclusion': 'quality_failed', 'failures': ['delivery_pipeline_failed'],
                               'stage': job.get('stage'), 'error': str(exc)[:1000]}})
        if render_started or job.get("stage") in ("starting_video", "rendering_video"):
            try:
                _compose(job_id, "logs", "--no-color", "--tail", "80", "heygem")
                if not job.get('picture_reuse'):_compose(job_id, "stop", "-t", "30", "heygem")
            except Exception as cleanup_error:
                _log(job_id, "读取日志或停止视频服务失败：" + str(cleanup_error))
        _update(job_id, status="failed", stage="failed", stage_label="任务失败", error=str(exc),
                finished_at=time.time())
    finally:
        with state_lock:
            if active_job == job_id:
                active_job = None


async def _save_upload(upload: UploadFile, destination: Path, limit: int, extensions: set[str]) -> None:
    extension = Path(upload.filename or "").suffix.lower()
    if extension not in extensions:
        raise HTTPException(400, f"不支持文件格式 {extension or '（无扩展名）'}，请使用 {' / '.join(sorted(extensions))}。")
    size = 0
    try:
        with destination.open("xb") as handle:
            while chunk := await upload.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"文件超过 {limit // (1024 * 1024)} MB 限制。")
                handle.write(chunk)
        if size == 0:
            raise HTTPException(400, "上传的文件为空。")
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    finally:
        await upload.close()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(PROJECT_DIR / "static" / "index.html", media_type="text/html", headers={'Cache-Control':'no-store'})


@app.get("/api/config")
def config() -> dict[str, Any]:
    return {
        "storage": str(HOME), "data_path": str(DATA_DIR),
        "model_ready": _model_ready(),
        "max_video_mb": MAX_VIDEO_BYTES // (1024 * 1024),
        "max_audio_mb": MAX_AUDIO_BYTES // (1024 * 1024),
        "max_audio_bytes": MAX_AUDIO_BYTES, "audio_size_unit": "MiB",
        "input_audio_formats": [".wav"], "input_audio_max_seconds": None,
        "tts_segment_max_chars": SEGMENT_MAX_CHARS, "internal_audio_max_bytes": MAX_PCM_BYTES,
        "av_sync": public_policy(HOME),
        "video_delivery": _video_delivery_capabilities(),
        "audio_processing": {**audio_capabilities(HOME),
                             'request_precondition_field':'audio_processing_fingerprint',
                             'request_precondition_modes':['tts','pipeline','video']},
        'audio_gate':gate_capabilities(HOME),
        'job_outputs':{'version':'media-only-v2','artifacts':['audio','video'],'diagnostics_field':'diagnostics',
                       'pending_status':'audio_review_required','pending_action_field':'next_action',
                       'web_review_url':'/?job={job_id}','listening_required':False},
        'tts_generation': {'version': TTS_GENERATION_VERSION, 'recipe_version': TTS_RECIPE_VERSION,
                           'policy_fingerprint': tts_generation_fingerprint_for(PROJECT_DIR, MODEL_DIR),
                           'request_precondition_field': 'tts_generation_fingerprint',
                           'segmentation_choices': ['auto', 'sentences'], 'default_segmentation': 'sentences',
                           'segment_max_chars': SEGMENT_MAX_CHARS,
                           'generation_calls': None, 'generation_calls_semantics': 'one_per_segment',
                           'concat_performed': None, 'concat_semantics': 'segment_count > 1',
                           'automatic_segmentation_fallback': False, 'single_status': 'retired_for_new_generation',
                           'content_validation': SINGLE_COVERAGE_POLICY,
                           'model_generation_max_patches_per_segment': 4096, 'model_context_tokens': 8192,
                           'default_seed': 42, 'default_inference_timesteps': 10,
                           'seed_range': [0, 4294967295], 'inference_timesteps_range': [4, 50],
                           'conditioning_choices': ['auto', 'reference_only', 'reference_plus_continuation'],
                           'style_prompt': tts_style.capabilities(),
                           'default_conditioning': 'auto_legacy', 'defaults_changed': True},
        'tts_quality': tts_quality_policy(HOME),
        "max_text_chars": MAX_TEXT_CHARS, "active_job": active_job,
        "demo_available": _demo_path() is not None,
        "profile_storage": str(PROFILE_DIR),
        "voice_min_seconds": VOICE_MIN_SECONDS, "voice_max_seconds": VOICE_MAX_SECONDS,
        "voice_recommended_seconds": [5, 30], "max_transcript_chars": MAX_TRANSCRIPT_CHARS,
        "voice_formats": sorted(VOICE_EXTENSIONS), "avatar_max_dimension": AVATAR_MAX_DIMENSION,
        "avatar_formats": sorted(AVATAR_EXTENSIONS),
        "voice_clone_method": '上传录音和准确转写，保存 VoxCPM2 的零样本声音参考；无需重新训练模型权重，以后选择档案即可生成。',
        "avatar_clone_method": "首次上传出镜视频，保存可复用模板；HeyGem 根据新配音合成口型，姿态、服装和背景来自这个模板。",
        "profile_ready_meaning": "素材校验与格式标准化完成，可以复用；声音相似度和口型效果需通过生成预览确认。",
    }


def _video_delivery_capabilities() -> dict[str, Any]:
    # Advertise readiness only after a persisted real-media acceptance matches
    # these exact deployed files. A code change automatically closes the gate.
    ready = False
    try:
        validation = json.loads((HOME / 'remote-access' / 'video-delivery-validation.json').read_text(encoding='utf8'))
        ready = (validation.get('status') == 'passed' and validation.get('schema') == 1
                 and validation.get('audio_processing_fingerprint') == audio_capabilities(HOME)['processing_fingerprint']
                 and validation.get('app_sha256') == _sha256_file(PROJECT_DIR / 'app.py')
                 and validation.get('module_sha256') == _sha256_file(PROJECT_DIR / 'video_delivery.py')
                 and validation.get('sync_policy_fingerprint') == public_policy(HOME)['policy_fingerprint']
                 and validation.get('sync_module_sha256') == _sha256_file(PROJECT_DIR / 'av_sync.py')
                 and validation.get('sync_media_sha256') == _sha256_file(PROJECT_DIR / 'av_sync_media.py')
                 and validation.get('picture_module_sha256') == _sha256_file(PROJECT_DIR / 'picture_reuse.py'))
    except (OSError, ValueError, TypeError):
        pass
    return {'schema': 1, 'owner': 'server', 'ready': ready,
            'choices': ['video-only'], 'version': VIDEO_DELIVERY_VERSION,
            'picture_reuse_supported': True,
            'picture_reuse_scope': 'same_sealed_master_calibration_only; fail_if_missing_genuine_frames; no_gpu_fallback',
            'ready_meaning': 'media_contract_only; not perceptual lip-sync approval'}


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "active_job": active_job,
            "model_ready": _model_ready()}


@app.get("/api/voices")
def list_voices(include_deleted: bool = False) -> list[dict[str, Any]]:
    return [profiles.public("voices", row) for row in profiles.list("voices", include_deleted)]


@app.post("/api/voices", status_code=201)
async def create_voice(name: str = Form(...), transcript: str = Form(...),
                       audio: UploadFile = File(...), description: str = Form("")) -> dict[str, Any]:
    transcript = validate_transcript(transcript)
    profile_id, stage = profiles.stage("voices", name, description)
    try:
        source = stage / ("source" + Path(audio.filename or "").suffix.lower())
        await _save_upload(audio, source, MAX_AUDIO_BYTES, VOICE_EXTENSIONS)
        prepared = await run_in_threadpool(normalize_voice, source, stage / "audio.wav")
        source.unlink()
        record = profiles.publish("voices", profile_id, stage, name, description,
                                  prepared, transcript=transcript)
        return profiles.public("voices", record)
    finally:
        profiles.discard_stage(stage)
        await audio.close()


@app.get("/api/voices/{profile_id}/audio")
def voice_audio(profile_id: str) -> FileResponse:
    return FileResponse(profiles.media_path("voices", profile_id, "audio.wav"), media_type="audio/wav")


@app.get("/api/avatars")
def list_avatars(include_deleted: bool = False) -> list[dict[str, Any]]:
    return [profiles.public("avatars", row) for row in profiles.list("avatars", include_deleted)]


@app.post("/api/avatars", status_code=201)
async def create_avatar(name: str = Form(...), video: UploadFile = File(...),
                        default_voice_id: str = Form(""), description: str = Form("")) -> dict[str, Any]:
    default_voice_id = default_voice_id.strip()
    if default_voice_id:
        profiles.get("voices", default_voice_id)
    profile_id, stage = profiles.stage("avatars", name, description)
    try:
        source = stage / ("source" + Path(video.filename or "").suffix.lower())
        await _save_upload(video, source, MAX_VIDEO_BYTES, AVATAR_EXTENSIONS)
        prepared = await run_in_threadpool(normalize_avatar, source, stage / "template.mp4", stage / "thumbnail.jpg")
        source.unlink()
        record = profiles.publish("avatars", profile_id, stage, name, description,
                                  prepared, default_voice_id=default_voice_id or None)
        return profiles.public("avatars", record)
    finally:
        profiles.discard_stage(stage)
        await video.close()


@app.get("/api/avatars/{profile_id}/video")
def avatar_video(profile_id: str) -> FileResponse:
    return FileResponse(profiles.media_path("avatars", profile_id, "template.mp4"), media_type="video/mp4")


@app.get("/api/avatars/{profile_id}/thumbnail")
def avatar_thumbnail(profile_id: str) -> FileResponse:
    return FileResponse(profiles.media_path("avatars", profile_id, "thumbnail.jpg"), media_type="image/jpeg")


def _profile_collection(collection: str) -> str:
    if collection not in ("voices", "avatars"):
        raise HTTPException(404, "档案类型不存在。")
    return collection


def read_profile(collection: str, profile_id: str) -> dict[str, Any]:
    collection = _profile_collection(collection)
    record, _ = profiles.get(collection, profile_id, include_deleted=True)
    return profiles.public(collection, record)


@app.get("/api/voices/{profile_id}")
def read_voice(profile_id: str) -> dict[str, Any]:
    return read_profile("voices", profile_id)


@app.get("/api/avatars/{profile_id}")
def read_avatar(profile_id: str) -> dict[str, Any]:
    return read_profile("avatars", profile_id)


@app.patch("/api/{collection}/{profile_id}")
def patch_profile(collection: str, profile_id: str,
                  changes: dict[str, Any] = Body(...)) -> dict[str, Any]:
    collection = _profile_collection(collection)
    return profiles.public(collection, profiles.patch(collection, profile_id, changes))


@app.delete("/api/jobs/{job_id}")
def archive_job(job_id: str) -> dict[str, Any]:
    record = _job_path(job_id)
    with state_lock:
        job = _get_job(job_id)
        if active_job == job_id or job["status"] not in ("completed", "failed"):
            raise HTTPException(409, "只能清理已结束且不在运行的任务。")
        if any(t.is_alive() and t.name == f"generation-{job_id[:8]}" for t in threading.enumerate()):
            raise HTTPException(409, "任务线程尚未退出。")
        candidates = {record, LOG_DIR / f"{job_id}.log"}
        for base in (TEMP_DIR, DATA_DIR):
            candidates.update(base.glob(f"{job_id}_*"))
            candidates.update(base.glob(f"{job_id}-*"))
            candidates.add(base / job_id)
        allowed_roots = {TEMP_DIR.resolve(), DATA_DIR.resolve(), LOG_DIR.resolve(), JOB_DIR.resolve()}
        selected = []
        for path in candidates:
            if not path.exists() and not path.is_symlink():
                continue
            if path.is_symlink() or not path.is_file() or path.parent.resolve() not in allowed_roots:
                raise HTTPException(409, "清理范围包含目录或符号链接，请先人工核对。")
            if path.resolve().parent != path.parent.resolve():
                raise HTTPException(409, "文件路径不安全。")
            for other_id, other in jobs.items():
                if other_id == job_id:
                    continue
                refs = list(other.get("files", {}).values()) + [other.get(k) for k in ("input_video", "reference_audio", "input_audio")]
                if any(v and Path(v).resolve() == path.resolve() for v in refs):
                    raise HTTPException(409, "文件仍被其他任务引用。")
            selected.append(path)
        archive = HOME / "task-trash" / job_id
        archive.mkdir(parents=True, exist_ok=False)
        moves = [(path, archive / f"{i:04d}-{path.name}") for i, path in enumerate(sorted(selected))]
        manifest = {"job_id": job_id, "archived_at": time.time(), "files": [{"original": str(a), "archived": str(b)} for a,b in moves]}
        (archive / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf8")
        moved = []
        try:
            for source, target in moves:
                source.rename(target)
                moved.append((source,target))
        except BaseException:
            for source,target in reversed(moved):
                target.rename(source)
            raise
        jobs.pop(job_id)
        return {"id": job_id, "archived": True, "recoverable": True, "files_count": len(moves)}


@app.delete("/api/{collection}/{profile_id}")
def delete_profile(collection: str, profile_id: str) -> dict[str, Any]:
    collection = _profile_collection(collection)
    return profiles.public(collection, profiles.delete(collection, profile_id))


@app.post("/api/jobs/history/clear")
def clear_job_history() -> dict[str, Any]:
    clear_id = uuid.uuid4().hex
    with state_lock:
        selected = [job for job in jobs.values()
                    if job["status"] in ("completed", "failed", "audio_review_required")
                    and job["id"] != active_job and not job.get("history_clear_id")]
        for job in selected:
            updated = {**job, "history_clear_id": clear_id, "history_cleared_at": time.time()}
            _persist(updated)
            job.update(updated)
        return {"clear_id": clear_id, "cleared_count": len(selected),
                "cleared_ids": [job['id'] for job in selected]}


@app.post('/api/{collection}/trash/clear')
def clear_profile_trash(collection: str, changes: dict[str, Any] = Body(...)) -> dict[str, int]:
    collection = _profile_collection(collection)
    if changes != {'confirm': 'clear-deleted'}:
        raise HTTPException(400, '请确认永久清空已删除档案。')
    # Same ordering as job admission: no task can start while a purge is in flight.
    with state_lock:
        if active_job is not None:
            raise HTTPException(409, '有生成任务正在运行，请完成后再清空已删除档案。')
        return {'cleared_count': profiles.clear_trash(collection)}


@app.post('/api/jobs/history/media-preview')
def preview_history_media() -> dict[str, Any]:
    with state_lock:
        _, _, summary = media_inventory(jobs, active_job, TEMP_DIR, RENDER_TEMP_DIR, DATA_DIR, media_downloads)
        return summary


@app.post('/api/jobs/history/media-clear')
def clear_history_media(changes: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if set(changes) != {'confirm', 'snapshot'} or changes.get('confirm') != 'permanently-delete-media':
        raise HTTPException(400, '请先核对文件清单并确认永久删除。')
    with state_lock:
        if active_job is not None and active_job not in jobs:
            raise HTTPException(409, '有任务正在准备素材，请稍后重新核对。')
        candidates, visible, summary = media_inventory(jobs, active_job, TEMP_DIR, RENDER_TEMP_DIR, DATA_DIR, media_downloads)
        if changes['snapshot'] != summary['snapshot']:
            raise HTTPException(409, '可清理清单已变化，请重新点击清空并核对。')

        removed: set[Path] = set()
        failed_owners = set()
        affected = set()
        failed_count = deleted_bytes = 0
        for path, (owner, expected) in candidates.items():
            try:
                remove_media(path, expected)
            except OSError:
                failed_count += 1
                failed_owners.add(owner)
                continue
            removed.add(path)
            affected.add(owner)
            deleted_bytes += expected[2]

        now = time.time()
        clear_id = uuid.uuid4().hex
        cleared_ids = sorted(set(visible) - failed_owners)
        cleared = set(cleared_ids)
        metadata_failed_count = 0
        for job in jobs.values():
            previous = job.get('files', {})
            remaining = {kind: path for kind, path in previous.items() if Path(path).resolve() not in removed}
            job_id = job['id']
            links_removed = remaining != previous
            if not links_removed and job_id not in affected and job_id not in cleared:
                continue
            job.update(files=remaining, updated_at=now)
            if job_id in affected or links_removed:
                job['media_cleared_at'] = now
                affected.add(job_id)
            if job_id in cleared:
                job.update(history_clear_id=clear_id, history_cleared_at=now)
            try:
                _persist(job)
            except OSError:
                metadata_failed_count += 1
                logger.exception('Could not save history cleanup for job %s', job_id)
        return {'deleted_count': len(removed), 'deleted_bytes': deleted_bytes,
                'failed_count': failed_count, 'metadata_failed_count': metadata_failed_count,
                'cleared_count': len(cleared_ids), 'cleared_ids': cleared_ids,
                'affected_ids': sorted(affected)}


@app.post("/api/jobs/history/restore")
def restore_job_history(changes: dict[str, Any] = Body(...)) -> dict[str, int]:
    clear_id = changes.get("clear_id")
    if not isinstance(clear_id, str) or not re.fullmatch(r"[0-9a-f]{32}", clear_id):
        raise HTTPException(400, "无效的清空记录。")
    with state_lock:
        selected = [job for job in jobs.values() if job.get("history_clear_id") == clear_id]
        for job in selected:
            updated = {key: value for key, value in job.items()
                       if key not in ("history_clear_id", "history_cleared_at")}
            _persist(updated)
            job.clear()
            job.update(updated)
        return {"restored_count": len(selected)}


@app.post("/api/{collection}/{profile_id}/restore")
def restore_profile(collection: str, profile_id: str) -> dict[str, Any]:
    collection = _profile_collection(collection)
    return profiles.public(collection, profiles.restore(collection, profile_id))


@app.get("/api/jobs")
def list_jobs() -> list[dict[str, Any]]:
    with state_lock:
        visible = (job for job in jobs.values() if not job.get("history_clear_id"))
        return [_public_job(job) for job in sorted(visible, key=lambda row: row["created_at"], reverse=True)[:30]]


@app.get("/api/jobs/{job_id}")
def read_job(job_id: str) -> dict[str, Any]:
    with state_lock:
        return _public_job(_get_job(job_id))


@app.get("/api/jobs/{job_id}/logs")
def read_logs(job_id: str) -> dict[str, str]:
    _get_job(job_id)
    path = LOG_DIR / f"{job_id}.log"
    if not path.exists():
        return {"text": ""}
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - 30000))
        return {"text": handle.read().decode("utf-8", errors="replace")}


@app.get("/api/jobs/{job_id}/files/{kind}")
def download(job_id: str, kind: str, download: bool = False) -> FileResponse:
    with state_lock:
        job = _get_job(job_id)
        if kind not in ("audio", "video", "original_audio", "cleaned_audio", "final_audio", "audio_manifest","audio_gate","previous_audio_gate") or kind not in job.get("files", {}):
            raise HTTPException(404, "文件尚未生成。")
        path = Path(job["files"][kind]).resolve()
        if not path.is_relative_to(DATA_DIR.resolve()) or not path.is_file():
            raise HTTPException(404, "输出文件不存在。")
        mime = 'application/json' if kind in ('audio_manifest','audio_gate','previous_audio_gate') else ('video/mp4' if kind == 'video' else 'audio/wav')
        response = JobMediaResponse(path, media_type=mime, filename=path.name if download else None)
        media_downloads[path] = media_downloads.get(path, 0) + 1
        return response


class JobMediaResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with state_lock:
                path = self.path
                count = media_downloads[path] - 1
                if count:
                    media_downloads[path] = count
                else:
                    del media_downloads[path]


def _launch_job(job_id: str) -> None:
    threading.Thread(target=_work, args=(job_id,), name=f"generation-{job_id[:8]}", daemon=True).start()


class AudioReviewRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    action:Literal['approve','reject']
    audio_sha256:str=Field(pattern=r'^[0-9a-f]{64}$')
    receipt_fingerprint:str=Field(pattern=r'^[0-9a-f]{64}$')

AudioReviewRequest.model_rebuild(_types_namespace=globals())

@app.post('/api/jobs/{job_id}/resume')
def resume_legacy_job(job_id:str) -> dict[str,Any]:
    """Reassess a legacy paused master automatically, with no human approval claim."""
    global active_job
    with state_lock:
        job=_get_job(job_id)
        if job.get('reassess_existing_audio') and job['status'] in ('queued','running','completed'):
            return _public_job(job)
        if job['status']!='audio_review_required':
            raise HTTPException(409,'此任务不是旧版暂停任务。')
        if active_job is not None:raise HTTPException(409,'已有任务正在运行，请稍后继续。')
        gate=job.get('audio_gate') or {};audio=Path(job.get('files',{}).get('final_audio',''))
        text_path=TEMP_DIR/f'{job_id}_text.txt'
        text=text_path.read_text(encoding='utf8') if text_path.is_file() else ''
        if (not valid_audio_gate(gate,audio,job.get('audio_processing_fingerprint'),authorized=False)
                or gate.get('assessment',{}).get('failures')
                or gate.get('assessment',{}).get('automatic_status')!='review_required'
                or gate.get('script_sha256')!=hashlib.sha256(text.encode('utf8')).hexdigest()):
            raise HTTPException(409,'原有配音或检查记录已改变，不能直接继续。')
        previous=TEMP_DIR/f"{job_id}_previous_audio_gate_{gate['receipt_fingerprint']}.json"
        old_path=Path(job['files']['audio_gate'])
        if not previous.exists():previous.write_bytes(old_path.read_bytes())
        current=audio_capabilities(HOME)
        if not current['ready']:raise HTTPException(503,'音频检查组件尚未就绪。')
        job['files']['previous_audio_gate']=str(previous)
        _update(job_id,audio_gate_history=[*job.get('audio_gate_history',[]),gate],
                audio_processing_fingerprint=current['processing_fingerprint'],
                audio_processing_identity=current['processing_identity'],
                reassess_existing_audio=True,reassess_audio_sha256=gate['audio_sha256'],
                resume_from_audio_gate=False,status='queued',stage='queued',
                stage_label='自动继续生成视频',error=None,
                automatic_resume={'reason':'listening_is_optional','human_approval_performed':False,
                                  'previous_receipt_fingerprint':gate['receipt_fingerprint']})
        active_job=job_id
        _launch_job(job_id)
        return _public_job(job)

@app.post('/api/jobs/{job_id}/audio-review')
def review_audio(job_id:str,review:AudioReviewRequest) -> dict[str,Any]:
    """Confirm/reject one pending audio SHA and gate receipt; never start new TTS.

    audio_review_required -> completed (tts), queued (pipeline/video), or failed
    (reject). Identity drift returns409 audio_review_identity_mismatch. The same
    action is idempotent; human approval is bound to the processing fingerprint.
    """
    global active_job
    with state_lock:
        job=_get_job(job_id);gate=job.get('audio_gate') or {};path=Path(job.get('files',{}).get('final_audio',''))
        accepted=job.get('audio_processing_fingerprint')
        if ((review.action=='approve' and accepted!=audio_capabilities(HOME)['processing_fingerprint'])
                or not valid_audio_gate(gate,path,accepted,authorized=False)):
            raise HTTPException(409,{'code':'audio_review_identity_mismatch','message':'配音或质检契约已改变，请重新准备任务。'})
        if (review.audio_sha256,review.receipt_fingerprint)!=(gate['audio_sha256'],gate['receipt_fingerprint']):
            raise HTTPException(409,{'code':'audio_review_identity_mismatch','message':'确认内容与当前配音不一致。'})
        if gate.get('review',{} ) and gate['review'].get('action')==review.action and job['status']!='audio_review_required':
            return _public_job(job)
        if job['status']!='audio_review_required':raise HTTPException(409,{'code':'audio_review_not_pending','message':'此任务当前不需要确认。'})
        if review.action=='approve' and job['mode']!='tts' and active_job is not None:
            raise HTTPException(409,{'code':'server_busy','message':'已有任务正在运行，请稍后继续。'})
        updated=decide_audio_review(gate,review.action,review.audio_sha256,review.receipt_fingerprint)
        _store_audio_gate(job_id,updated)
        if review.action=='reject':
            _update(job_id,status='failed',stage='audio_rejected',stage_label='已停止此任务',error='这份配音未被采用。',finished_at=time.time())
        elif job['mode']=='tts':
            _update(job_id,status='completed',stage='completed',stage_label='配音已确认',progress=100,finished_at=time.time())
        else:
            active_job=job_id
            _update(job_id,resume_from_audio_gate=True,status='queued',stage='queued',stage_label='配音已确认，准备生成视频')
            _launch_job(job_id)
        return _public_job(job)


@app.post("/api/jobs", status_code=202)
async def create_job(
    mode: str = Form("pipeline"), text: str = Form("", max_length=20000, description="朗读正文，不含口播风格。英文直接填写英文正文。"),
    prompt_text: str = Form("", description="临时参考音频的准确逐字稿，仅供续读。不能与 style_prompt 同时填写。"),
    video: UploadFile | None = File(None), reference_audio: UploadFile | None = File(None),
    audio: UploadFile | None = File(None),
    voice_id: str = Form(""), avatar_id: str = Form(""),
    audio_processing: str = Form('auto'), source_audio_job_id: str = Form(''),
    tts_seed: int | None = Form(None, ge=0, le=4294967295),
    tts_inference_timesteps: int | None = Form(None, ge=4, le=50),
    tts_conditioning: str = Form('auto'),
    delivery: str = Form('legacy'),
    tts_segmentation: str = Form('auto'),
    av_sync_policy_fingerprint: str = Form(''),
    tts_generation_fingerprint: str = Form(''),
    source_video_job_id: str = Form(''),
    audio_processing_fingerprint: str = Form(''),
    style_prompt: Annotated[str, Form(
        max_length=tts_style.MAX_STYLE_CHARS,
        description="可选单行自然语言风格，不加括号。仅用于新 tts 或 pipeline。留空保持原策略。"
                    "auto 有参考音时仅提取音色，无参考音时做声音设计。与高保真续读、临时转写、复用音频互斥。")] = "",
) -> dict[str, Any]:
    global active_job
    try:
        style_prompt = tts_style.normalize_style(style_prompt)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if style_prompt and (mode not in ("tts", "pipeline") or source_audio_job_id or source_video_job_id):
        raise HTTPException(400, "口播风格仅支持新配音或文字生成视频。复用、复核已有音频时请不要传入风格。")
    if tts_segmentation not in ('auto', 'sentences'):
        raise HTTPException(400, {'code':'tts_single_retired', 'message':'新配音使用按句意分段生成，auto 和 sentences 均解析为 sentences。'})
    if delivery not in ('legacy', 'video-only') or (delivery == 'video-only' and mode not in ('pipeline', 'video')):
        raise HTTPException(400, 'delivery 仅支持 legacy 或视频任务的 video-only。')
    accepted_sync_policy = load_sync_policy(HOME)
    accepted_generation_fingerprint = tts_generation_fingerprint_for(PROJECT_DIR, MODEL_DIR)
    if mode in ('tts','pipeline') and not source_audio_job_id and tts_generation_fingerprint and tts_generation_fingerprint != accepted_generation_fingerprint:
        raise HTTPException(409, {'code':'tts_generation_fingerprint_mismatch', 'message':'配音生成契约已改变，请重新准备任务。'})
    if av_sync_policy_fingerprint and av_sync_policy_fingerprint != sync_fingerprint(accepted_sync_policy):
        raise HTTPException(409, {'code': 'av_sync_policy_fingerprint_mismatch',
                                 'message': '音画同步策略已改变，请刷新配置并重新准备任务。',
                                 'policy_fingerprint': sync_fingerprint(accepted_sync_policy)})
    raw_text_chars = len(text)
    text_raw_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    text, prompt_text = canonical_script(text), prompt_text.strip()
    voice_id = voice_id.strip() if mode != "video" else ""
    avatar_id = avatar_id.strip() if mode != "tts" else ""
    source_job = None
    if source_audio_job_id:
        source_job = _get_job(source_audio_job_id.strip())
        recheck_audio=(mode=='tts' and source_job.get('mode') in ('tts','pipeline')
                       and source_job.get('status') in ('failed','audio_review_required')
                       and source_job.get('tts_recipe',{}).get('termination_verified') is True
                       and all(source_job.get('files',{}).get(k) for k in ('original_audio','cleaned_audio')))
        if source_job.get('tts_content', {}).get('status') == 'quality_failed' and not recheck_audio:
            raise HTTPException(409, '源配音未通过内容覆盖检查，不能作为完整配音交付。')
        if (source_job.get('status') != 'completed' and not recheck_audio) or source_job.get('mode') not in ('tts', 'pipeline', 'video'):
            raise HTTPException(409, '请选择已完成的语音任务。')
        if audio is not None or reference_audio is not None or prompt_text:
            raise HTTPException(400, '复用服务器配音时不能同时上传音频或参考转写。')
        if mode == 'pipeline':
            raise HTTPException(400, '复用配音请使用 tts 重新处理，或 video 生成视频。')
        if mode == 'tts':
            if source_job.get('mode') == 'video':
                raise HTTPException(400, '视频任务的母版仅支持复用生成视频。')
            old_text_path = TEMP_DIR / f"{source_job['id']}_text.txt"
            if not old_text_path.is_file():
                raise HTTPException(409, '历史任务的台词文件已不可用。')
            old_text = old_text_path.read_text(encoding='utf8')
            original_hashes = (source_job.get("text_sha256"), source_job.get("tts_recipe", {}).get("text_sha256"))
            if any(value and value != tts_style.sha_text(old_text) for value in original_hashes):
                raise HTTPException(409, "历史台词与原任务回执不一致，未重新处理。")
            if (text and text != old_text) or (voice_id and voice_id != source_job.get('voice_id')):
                raise HTTPException(400, '复用配音不能更改台词或声音，请新建语音任务。')
            text, voice_id = old_text, source_job.get('voice_id') or ''
            raw_text_chars = len(text)
            text_raw_sha256 = hashlib.sha256(text.encode('utf8')).hexdigest()
        elif mode == 'video' and not source_job.get('audio_master', {}).get('sealed'):
            raise HTTPException(409, '这份历史配音尚未封存，请先用 tts 模式重新处理。')
        if (mode == 'video' and str(source_job.get('audio_master',{}).get('policy','')).startswith('protected-pauses-')
                and source_job.get('audio_master',{}).get('decision',{}).get('status')=='preserved_uncertain'):
            raise HTTPException(409,{'code':'server_audio_processing_incomplete',
                'message':'源配音的停顿保护未完成，请先用 tts + source_audio_job_id 重新处理；原任务和媒体保留。'})
    if mode not in ("pipeline", "tts", "video"):
        raise HTTPException(400, "未知的生成模式。")
    if tts_conditioning not in ('auto', 'reference_only', 'reference_plus_continuation'):
        raise HTTPException(400, '未知的声音参考模式。')
    old_recipe = (source_job or {}).get('tts_recipe', {})
    old_conditioning = old_recipe.get('conditioning')
    if old_conditioning in (None, 'auto') and source_job:
        old_conditioning = ('reference_plus_continuation' if source_job.get('reference_audio') and source_job.get('prompt_text') else
                            'reference_only' if source_job.get('reference_audio') else 'unconditioned')
    resolved_recipe = {'version': old_recipe.get('version', 'historical') if source_job else TTS_RECIPE_VERSION,
                       'generation_fingerprint': old_recipe.get('generation_fingerprint') if source_job else accepted_generation_fingerprint if mode!='video' else None,
                       'generation_version': old_recipe.get('generation_version') if source_job else TTS_GENERATION_VERSION if mode!='video' else None,
                       'generation_requested': mode in ('tts','pipeline') and not source_job,
                       'segmentation': old_recipe.get('segmentation', 'sentences') if source_job else 'sentences',
                       'seed': tts_seed if tts_seed is not None else old_recipe.get('seed', 42),
                       'inference_timesteps': (tts_inference_timesteps if tts_inference_timesteps is not None
                                              else old_recipe.get('inference_timesteps', 10)), 'cfg_value': 2.0,
                       'conditioning': tts_conditioning if tts_conditioning != 'auto' else old_conditioning or 'auto'}
    if source_job:
        resolved_recipe = {**old_recipe, **resolved_recipe}
        if old_recipe.get("style_prompt_sha256") and resolved_recipe["conditioning"] != old_conditioning:
            raise HTTPException(400, "复用风格配音不能改变声音参考模式。")
    if source_job and mode == 'tts' and (
            resolved_recipe['seed'] != old_recipe.get('seed', 42) or
            resolved_recipe['inference_timesteps'] != old_recipe.get('inference_timesteps', 10) or
            resolved_recipe['conditioning'] != old_conditioning or
            resolved_recipe['segmentation'] != old_recipe.get('segmentation', 'sentences')):
        raise HTTPException(400, '改变语音生成参数需要新建语音任务，不能复用旧配音。')
    if mode != "video" and (not text or len(text) > MAX_TEXT_CHARS or raw_text_chars > MAX_TEXT_CHARS):
        raise HTTPException(400, f"请输入 1～{MAX_TEXT_CHARS} 字的朗读文本。")
    if mode in ('tts', 'pipeline') and not source_job:
        try:
            segment_plan = plan_segments(text)
            tts_style.check_script(style_prompt, text, segment_plan)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        resolved_recipe.update(segment_count_expected=len(segment_plan), generation_calls_expected=len(segment_plan),
                               generation_calls=None, concat_performed=None, concat_expected=len(segment_plan)>1,
                               segment_max_chars=SEGMENT_MAX_CHARS, segments_planned=segment_plan,
                               segmentation_plan_fingerprint=segmentation_fingerprint(segment_plan))
    if len(prompt_text) > MAX_TRANSCRIPT_CHARS:
        raise HTTPException(400, "参考音频转写文本过长。")
    if voice_id and (reference_audio is not None or prompt_text):
        raise HTTPException(400, "已选择声音档案，请移除临时参考音频和参考转写后提交。")
    if avatar_id and video is not None:
        raise HTTPException(400, "已选择数字人档案，请移除临时视频后提交。")
    source_picture = None
    if source_video_job_id:
        if mode!='video' or not source_job or video is not None or audio is not None:
            raise HTTPException(400, '复用画面仅支持 video + source_audio_job_id，不接受同时上传素材。')
        source_picture = _get_job(source_video_job_id.strip())
        if avatar_id and avatar_id != source_picture.get('avatar_id'):
            raise HTTPException(400, '复用画面不能更换人物。')
        avatar_id = source_picture.get('avatar_id') or ''
    avatar_record = profiles.get("avatars", avatar_id)[0] if avatar_id and not source_picture else None
    # A saved avatar may bind a voice. Explicit reference uploads and selected
    # voices still take precedence, preserving the original upload workflow.
    if (mode == "pipeline" and not voice_id and reference_audio is None
            and avatar_record and avatar_record.get("default_voice_id")):
        voice_id = avatar_record["default_voice_id"]
    if style_prompt:
        try:
            resolved_recipe["conditioning"] = tts_style.resolve_conditioning(
                style_prompt, tts_conditioning, bool(voice_id) or reference_audio is not None, prompt_text)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    try:
        resolved_audio_policy = audio_policy_for(audio_processing, voice_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    accepted_processing_identity=processing_identity_for(HOME)
    accepted_processing_fingerprint=processing_identity_fingerprint(accepted_processing_identity)
    if (accepted_processing_fingerprint and audio_processing_fingerprint and
            audio_processing_fingerprint!=accepted_processing_fingerprint):
        raise HTTPException(409,{'code':'audio_processing_fingerprint_mismatch',
            'message':'音频处理策略实现已改变，请刷新配置并重新准备任务。',
            'processing_fingerprint':accepted_processing_fingerprint})
    needs_analysis = (resolved_audio_policy in (NATIVE_AUDIO_VERSION,AUDIO_MASTER_VERSION, 'protected-pauses-v1', 'protected-pauses-v2') or
                      (resolved_recipe['version'] in (TTS_RECIPE_VERSION, 'voxcpm2-whole-text-v3')) or
                      (resolved_recipe['segmentation'] == 'single' and len(text) > 500))
    if mode != 'video' and needs_analysis and not audio_capabilities(HOME)['ready']:
        raise HTTPException(503, '停顿保护模型尚未准备好。')
    if voice_id and not source_job:
        try:
            profiles.get("voices", voice_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                raise HTTPException(400, "选中的声音档案不可用。请从回收站恢复，或为数字人重新选择声音。") from exc
            raise
    if mode != 'video' and not source_job and tts_conditioning != 'auto':
        if not voice_id and reference_audio is None:
            raise HTTPException(400, '指定声音参考模式需要选择声音档案或上传参考音频。')
        if tts_conditioning == 'reference_plus_continuation' and not voice_id and not prompt_text:
            raise HTTPException(400, '续写参考模式需要对应的参考转写。')
    if prompt_text and reference_audio is None:
        raise HTTPException(400, "填写参考转写时需要上传对应的参考音频。")
    if mode != "tts" and video is None and not avatar_id and not source_picture:
        raise HTTPException(400, "请上传真人出镜的视频模板。")
    if mode == "video" and audio is None and source_job is None:
        raise HTTPException(400, "请上传要驱动视频的 WAV 音频。")
    if mode != "video" and not source_job and not _model_ready():
        raise HTTPException(503, 'VoxCPM2 模型尚未下载完整，请等待模型准备就绪后再生成语音。')
    job_id = uuid.uuid4().hex
    with state_lock:
        if active_job is not None:
            raise HTTPException(409, "已有任务正在运行，请等待它完成后再提交。")
        active_job = job_id
    created_files: list[Path] = []
    try:
        job: dict[str, Any] = {
            "id": job_id, "mode": mode, "status": "queued", "stage": "queued",
            "stage_label": "素材已上传，等待生成", "progress": 0,
            "created_at": time.time(), "updated_at": time.time(), "files": {},
            "text_preview": text[:80], "prompt_text": prompt_text, "error": None,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if mode != "video" else None,
            "text_chars": len(text) if mode != "video" else 0,
            "text_raw_sha256": text_raw_sha256 if mode != "video" else None,
            "text_hash_normalization": "strip" if mode != "video" else None,
            "voice_id": None, "voice_name": None, "avatar_id": None, "avatar_name": None,
            'audio_processing': resolved_audio_policy,
            'audio_processing_requested': audio_processing,
            'source_audio_job_id': source_job['id'] if source_job else None,
            'source_video_job_id': source_picture['id'] if source_picture else None,
            'tts_generation_context': {'current_policy_fingerprint':accepted_generation_fingerprint,
                                       'generation_performed':False if mode=='video' or source_job else True,
                                       'source_generation_fingerprint':old_recipe.get('generation_fingerprint') if source_job else None},
            'tts_recipe': resolved_recipe,
            'audio_processing_fingerprint':accepted_processing_fingerprint,
            'audio_processing_identity':accepted_processing_identity,
            'delivery': delivery,
        }
        if avatar_id and not source_picture:
            path = TEMP_DIR / f"{job_id}_template.mp4"
            avatar_record = profiles.snapshot("avatars", avatar_id, path)
            created_files.append(path)
            job.update(input_video=str(path), avatar_id=avatar_id, avatar_name=avatar_record["name"])
        if voice_id and not source_job:
            path = TEMP_DIR / f"{job_id}_reference.wav"
            voice_record = profiles.snapshot("voices", voice_id, path)
            created_files.append(path)
            job.update(reference_audio=str(path), prompt_text=voice_record["transcript"],
                       voice_id=voice_id, voice_name=voice_record["name"])
        if source_job and mode == 'tts':
            original = Path(source_job.get('original_generated_audio', ''))
            cleaned = Path(source_job.get('files', {}).get('cleaned_audio') or
                           str(TEMP_DIR / f"{source_job['id']}_speech_clean.wav"))
            for path in (original, cleaned):
                if not path.resolve().is_relative_to(TEMP_DIR.resolve()) or not path.is_file():
                    raise HTTPException(409, '原始配音或降噪配音已不可用，未修改原任务。')
            if recheck_audio:
                expected_original=source_job.get('tts_recipe',{}).get('output_sha256')
                expected_cleaned=source_job.get('audio_cleanup',{}).get('output_sha256')
                if (not expected_original or not expected_cleaned or _sha256_file(original)!=expected_original
                        or _sha256_file(cleaned)!=expected_cleaned):
                    raise HTTPException(409,'原音或降噪音与原任务回执不一致，不能重新核对。')
            job.update(voice_id=source_job.get('voice_id'), voice_name=source_job.get('voice_name'),
                       reuse_tts={'original': str(original), 'cleaned': str(cleaned),
                                  'original_sha256': _sha256_file(original),
                                  'cleaned_sha256': _sha256_file(cleaned),
                                  'audio_cleanup': source_job.get('audio_cleanup')})
        if source_job and mode == 'video':
            import shutil
            source = Path(source_job.get('files', {}).get('final_audio', ''))
            master = source_job['audio_master']
            if (not source.resolve().is_relative_to(TEMP_DIR.resolve()) or not source.is_file()
                    or _sha256_file(source) != master['final']['sha256']):
                raise HTTPException(409, '最终配音校验失败，未创建视频任务。')
            path = TEMP_DIR / f'{job_id}_input.wav'
            shutil.copyfile(source, path)
            created_files.append(path)
            if _sha256_file(path) != master['final']['sha256']:
                raise RuntimeError('服务器配音快照校验失败。')
            job.update(input_audio=str(path), input_audio_sha256=master['final']['sha256'], audio_master=master)
            if source_job.get('audio_gate'):job['audio_gate_source']=json.loads(json.dumps(source_job['audio_gate']))
            job.update(voice_id=source_job.get('voice_id'), voice_name=source_job.get('voice_name'))
            job['files']['final_audio'] = str(path)
        if source_picture:
            try:
                picture=freeze_picture_source(source_picture,job['input_audio_sha256'],TEMP_DIR)
                storage=plan_repack(Path(job['input_audio']),Path(picture['path']),TEMP_DIR)
            except RenderStorageError as error:
                raise HTTPException(507, {'code':'insufficient_repack_space','receipt':error.receipt}) from error
            except ValueError as error:
                raise HTTPException(409, {'code':'picture_reuse_not_verified','message':str(error)}) from error
            path=TEMP_DIR/f'{job_id}_picture_source.mp4'
            import shutil
            shutil.copyfile(picture['path'],path);created_files.append(path)
            if _sha256_file(path)!=picture['source_video_sha256']:raise RuntimeError('复用画面快照校验失败。')
            picture=dict(picture,path=str(path),source_renderer_context=source_picture.get('renderer_audio'))
            context=source_picture.get('renderer_audio')
            job.update(input_video=str(path),avatar_id=avatar_id,avatar_name=source_picture.get('avatar_name'),
                       picture_reuse=picture,render_storage=storage,
                       renderer_audio=dict(context,reused_picture_provenance=True,original_render_job_id=context.get('original_render_job_id',source_picture['id'])) if context else None)
        for upload, key, suffix, limit, extensions in (
            (video if mode != "tts" else None, "input_video", "template.mp4", MAX_VIDEO_BYTES, {".mp4"}),
            (reference_audio if mode != "video" else None, "reference_audio", "reference.wav", MAX_AUDIO_BYTES, {".wav"}),
            (audio if mode == "video" else None, "input_audio", "input.wav", MAX_AUDIO_BYTES, {".wav"}),
        ):
            if upload is not None:
                path = TEMP_DIR / f"{job_id}_{suffix}"
                await _save_upload(upload, path, limit, extensions)
                created_files.append(path)
                job[key] = str(path)
                if key == "input_audio":
                    job["input_audio_sha256"] = _sha256_file(path)
        if source_job:
            identity = dict(source_job.get('voice_identity') or {
                'status': 'known' if source_job.get('voice_id') else 'unknown',
                'voice_id': source_job.get('voice_id'),
                'reference_sha256': source_job.get('reference_audio_sha256') or
                    (source_job.get('tts_recipe') or {}).get('reference_sha256')})
            # Historical tasks predate identity snapshots; use their saved input,
            # never a mutable current voice profile or avatar default binding.
            if not identity.get('reference_sha256') and source_job.get('reference_audio'):
                frozen_reference = Path(source_job['reference_audio'])
                if frozen_reference.is_file(): identity['reference_sha256'] = _sha256_file(frozen_reference)
            ancestor = source_job
            visited = set()
            while not identity.get('reference_sha256') and ancestor.get('source_audio_job_id') not in visited:
                parent_id = ancestor.get('source_audio_job_id')
                if not parent_id or parent_id not in jobs: break
                visited.add(parent_id)
                ancestor = jobs[parent_id]
                if ancestor.get('voice_id') != source_job.get('voice_id'): break
                identity['reference_sha256'] = (ancestor.get('voice_identity', {}).get('reference_sha256') or
                                                ancestor.get('tts_recipe', {}).get('reference_sha256'))
            identity['original_audio_sha256'] = (source_job.get('reuse_tts', {}).get('original_sha256') or
                                                source_job.get('tts_recipe', {}).get('output_sha256') or
                                                identity.get('original_audio_sha256'))
            identity['source_job_id'] = source_job['id']
            identity['source_master_sha256'] = source_job.get('audio_master', {}).get('final', {}).get('sha256')
        else:
            reference_path = job.get('reference_audio')
            identity = {'status': 'known' if job.get('voice_id') else 'reference_upload' if reference_path else 'unknown',
                        'voice_id': job.get('voice_id'),
                        'reference_sha256': _sha256_file(Path(reference_path)) if reference_path else None,
                        'source_audio_sha256': job.get('input_audio_sha256')}
        job['voice_identity'] = identity
        if style_prompt:
            job["style_prompt"] = style_prompt
            resolved_recipe.update(tts_style.binding(style_prompt, resolved_recipe,
                                                     job["text_sha256"], identity["reference_sha256"]))
        job['av_sync'] = receipt_for(mode, job.get('voice_id'), avatar_id, accepted_sync_policy, voice_identity=identity,
                                    picture_identity=job.get('picture_reuse',{}).get('identity'))
        if mode=='video' and source_job:
            source_text=TEMP_DIR/f"{source_job['id']}_text.txt"
            if source_text.is_file():text=source_text.read_text(encoding='utf8')
        if mode != "video" or text:
            path = TEMP_DIR / f"{job_id}_text.txt"
            path.write_text(text, encoding="utf-8", newline="\n")
            created_files.append(path)
        with state_lock:
            jobs[job_id] = job
            _persist(job)
        _launch_job(job_id)
        with state_lock:
            return _public_job(job)
    except BaseException:
        for path in created_files:
            path.unlink(missing_ok=True)
        with state_lock:
            active_job = None
            jobs.pop(job_id, None)
        raise


@app.post("/api/demo", status_code=202)
async def demo_job(text: str = Form("你好，数字人已经准备好了。")) -> dict[str, Any]:
    demo = _demo_path()
    if demo is None:
        raise HTTPException(404, "官方示例视频尚未下载，请上传自己的视频模板。")
    upload = UploadFile(file=demo.open("rb"), filename=demo.name)
    try:
        return await create_job(mode="pipeline", text=text, prompt_text="", video=upload,
                                reference_audio=None, audio=None, voice_id="", avatar_id="",
                                audio_processing='auto', source_audio_job_id='',
                                tts_seed=None, tts_inference_timesteps=None, tts_conditioning='auto', delivery='legacy', tts_segmentation='auto', av_sync_policy_fingerprint='', tts_generation_fingerprint='', source_video_job_id='', audio_processing_fingerprint='')
    finally:
        await upload.close()


def _restore_jobs() -> None:
    selected = {}
    for path in [*JOB_DIR.glob('*.json'), *JOB_RECOVERY_DIR.glob('*.json')]:
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            _job_path(job["id"])
            previous = selected.get(job['id'])
            if previous is None or job.get('updated_at', 0) >= previous[0].get('updated_at', 0):
                selected[job['id']] = (job, path.parent == JOB_RECOVERY_DIR)
        except Exception:
            logger.warning('忽略损坏的任务记录：%s', path.name)
    for job, from_recovery in selected.values():
        try:
            if job.get("status") in ("running", "queued"):
                job.update(status="failed", stage="failed", stage_label="服务重启，任务已中断",
                           error="控制台在任务完成前退出。请检查现有输出后重新提交。", finished_at=time.time())
                _persist(job)
            elif from_recovery:
                _persist(job)
            jobs[job["id"]] = job
        except Exception:
            logger.warning('无法恢复任务记录：%s', job.get('id'))


_restore_jobs()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get('DIGITAL_HUMAN_PORT', "7860")))
