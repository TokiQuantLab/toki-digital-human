#!/usr/bin/env python3
"""Digital Human LAN client. Credentials stay in local files; TLS stays verified."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.parse import unquote, urlsplit
import uuid

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder

HERE = Path(__file__).resolve().parent
CONFIG_KEYS = {"DIGITAL_HUMAN_URL", "DIGITAL_HUMAN_TOKEN", "DIGITAL_HUMAN_CA"}
ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")


class ClientError(Exception):
    """An actionable error safe to print without exposing credentials."""


def read_env(path: Path) -> dict[str, str]:
    """Parse literal KEY=value pairs; never execute or expand shell expressions."""
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or key not in CONFIG_KEYS:
            raise ClientError(f"配置文件第 {number} 行不支持；只接受 DIGITAL_HUMAN_URL/TOKEN/CA 的 KEY=value。")
        if value[:1] in ("'", '"'):
            if len(value) < 2 or value[-1] != value[0]:
                raise ClientError(f"配置文件第 {number} 行引号不匹配。")
            value = value[1:-1]
        if key in values:
            raise ClientError(f"配置文件第 {number} 行重复定义 {key}。")
        values[key] = value
    return values


def load_settings(directory: Path = HERE) -> dict[str, str]:
    values: dict[str, str] = {}
    # The private bootstrap package contains credentials.env. Do not silently
    # merge a stale .env with it. Explicit process environment overrides both.
    for name in ("credentials.env", ".env"):
        candidate = directory / name
        if candidate.is_file():
            values.update(read_env(candidate))
            break
    for key in CONFIG_KEYS:
        if key in os.environ:
            values[key] = os.environ[key]
    metadata = directory / "server.json"
    if "DIGITAL_HUMAN_URL" not in values and metadata.is_file():
        try:
            values["DIGITAL_HUMAN_URL"] = json.loads(metadata.read_text(encoding="utf-8"))["base_url"]
        except (ValueError, KeyError, TypeError):
            raise ClientError("server.json 无效，请重新复制服务器发布的连接包。")
    values.setdefault("DIGITAL_HUMAN_URL", "")
    values.setdefault("DIGITAL_HUMAN_CA", "digital-human-ca.crt")
    ca = Path(values["DIGITAL_HUMAN_CA"]).expanduser()
    values["DIGITAL_HUMAN_CA"] = str((directory / ca).resolve() if not ca.is_absolute() else ca.resolve())
    return values


def checked_id(value: str) -> str:
    if not ID_PATTERN.fullmatch(value):
        raise ClientError("ID 必须是服务返回的 32 位小写十六进制 ID。先运行 voices / avatars / jobs 查看。")
    return value


def checked_api_path(path: str) -> str:
    # Only relative paths on the configured origin. Repeated decoding rejects
    # encoded separators/traversal before Requests performs URL normalization.
    decoded = path
    for _ in range(3):
        decoded = unquote(decoded)
    parsed = urlsplit(decoded)
    if (parsed.scheme or parsed.netloc or parsed.fragment or "\\" in decoded
            or any(part in (".", "..") for part in parsed.path.split("/"))
            or "//" in parsed.path or not re.fullmatch(r"/[A-Za-z0-9_./-]+", parsed.path)
            or not (parsed.path.startswith("/api/") or parsed.path == "/openapi.json")):
        raise ClientError("只允许当前服务器的 /api/... 或 /openapi.json 路径，不接受完整网址或路径跳转。")
    return path


class DigitalHumanClient:
    def __init__(self, settings: dict[str, str]):
        base = settings.get("DIGITAL_HUMAN_URL", "").rstrip("/")
        parsed = urlsplit(base)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise ClientError("DIGITAL_HUMAN_URL 必须是 HTTPS 根地址，如 https://studio.example:8443。")
        try:
            parsed.port
        except ValueError:
            raise ClientError("服务器端口无效。")
        token = settings.get("DIGITAL_HUMAN_TOKEN", "").strip()
        if not token or token.startswith(("REPLACE_", "YOUR_", "<")):
            raise ClientError("尚未配置令牌。将私有连接包的 credentials.env 放到 client.py 旁边。不要把令牌贴进聊天。")
        if any(ord(char) < 33 or ord(char) > 126 for char in token):
            raise ClientError("令牌格式无效，不能含空格、换行或非 ASCII 字符。")
        self.base = base
        self.ca = Path(settings["DIGITAL_HUMAN_CA"])
        if not self.ca.is_file():
            raise ClientError("找不到 CA 证书。请复制 digital-human-ca.crt 或设置 DIGITAL_HUMAN_CA。")
        self._token = token
        self.session = requests.Session()
        # LAN traffic must not accidentally pass through environment proxies.
        self.session.trust_env = False
        self.session.headers.update({"Authorization": f"Bearer {token}",
                                     "User-Agent": "DigitalHuman-MacClient/1.0"})

    def _safe_text(self, value: object) -> str:
        return str(value).replace(self._token, "[令牌已隐藏]")[:2000]

    def request(self, method: str, path: str, **kwargs) -> requests.Response:
        target = self.base + checked_api_path(path)
        try:
            response = self.session.request(method, target, verify=str(self.ca),
                                            allow_redirects=False, timeout=kwargs.pop("timeout", (10, 120)),
                                            **kwargs)
        except requests.exceptions.SSLError:
            raise ClientError("TLS 证书验证失败。核对 CA 指纹、电脑时间和服务器地址；地址变更时请重新导出含新地址的证书。")
        except requests.exceptions.Timeout:
            raise ClientError("连接或响应超时。提交任务超时时先运行 jobs 查看是否已受理，避免重复生成。")
        except requests.exceptions.RequestException:
            raise ClientError("无法连接服务器。检查台式机服务、同一局域网、地址和防火墙。")
        if 300 <= response.status_code < 400:
            response.close()
            raise ClientError("服务器返回重定向；客户端为保护令牌已拒绝跟随。请使用连接包提供的 HTTPS 根地址。")
        if not response.ok:
            try:
                message = response.json().get("detail", response.reason)
            except (ValueError, AttributeError):
                message = response.reason
            status = response.status_code
            response.close()
            hints = {401: "令牌缺失、错误或已被轮换。重新复制私有 credentials.env。",
                     403: "访问被拒绝，请检查令牌和服务访问策略。",
                     409: "单张 GPU 当前已有任务，等待完成后再提交；客户端不会自动重试或排队。"}
            raise ClientError(f"HTTP {status}: {self._safe_text(message)}" + (f" {hints[status]}" if status in hints else ""))
        return response

    def json(self, method: str, path: str, **kwargs):
        with self.request(method, path, **kwargs) as response:
            try:
                return response.json()
            except ValueError:
                raise ClientError("服务器未返回 JSON；请核对 API 路径。")

    def upload(self, path: str, fields: dict[str, str], files: dict[str, Path]):
        with ExitStack() as stack:
            parts = dict(fields)
            for name, path_value in files.items():
                media = path_value.expanduser().resolve()
                if not media.is_file():
                    raise ClientError(f"找不到本地素材文件：{media}")
                handle = stack.enter_context(media.open("rb"))
                parts[name] = (media.name, handle, mimetypes.guess_type(media.name)[0] or "application/octet-stream")
            encoder = MultipartEncoder(fields=parts)
            return self.json("POST", path, data=encoder,
                             headers={"Content-Type": encoder.content_type}, timeout=(10, 1850))

    def save(self, path: str, target: Path, overwrite: bool = False) -> Path:
        target = target.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not overwrite:
            raise ClientError(f"文件已存在：{target}。使用 --overwrite 或换一个输出目录。")
        temporary = target.with_name(target.name + "." + uuid.uuid4().hex + ".part")
        try:
            with self.request("GET", path, stream=True, timeout=(10, 300)) as response:
                with temporary.open("xb") as handle:
                    for block in response.iter_content(chunk_size=1024 * 1024):
                        if block:
                            handle.write(block)
            if not overwrite and target.exists():
                raise ClientError(f"下载时目标文件已出现：{target}。")
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        return target

    def watch(self, job_id: str, timeout: float = 7500, interval: float = 3):
        job_id = checked_id(job_id)
        deadline = time.monotonic() + timeout
        last = None
        while True:
            job = self.json("GET", f"/api/jobs/{job_id}")
            state = (job.get("status"), job.get("stage_label"), job.get("progress"))
            if state != last:
                print(f"{job_id} | {state[0]} | {state[1]} | {state[2]}%", file=sys.stderr)
                last = state
            if job.get("status") in ("succeeded", "completed"):
                return job
            if job.get("status") == "audio_review_required":
                print("这是旧版暂停任务；使用 resume JOB_ID 直接继续生成，试听不是必需步骤。", file=sys.stderr)
                return job
            if job.get("status") in ("failed", "interrupted", "cancelled"):
                raise ClientError(f"任务 {job_id} 失败：{self._safe_text(job.get('error') or '查看 logs 获取详情')}。")
            if time.monotonic() >= deadline:
                raise ClientError(f"等待超时，服务器任务不会被取消。可继续运行 watch {job_id}。")
            time.sleep(max(0.2, min(interval, deadline - time.monotonic())))

    def download_job(self, job_id: str, directory: Path, kind: str = "all", overwrite: bool = False):
        job_id = checked_id(job_id)
        job = self.json("GET", f"/api/jobs/{job_id}")
        available = {**job.get("diagnostics", {}), **job.get("artifacts", {})}
        kinds = [key for key in ("audio", "video", "audio_gate") if key in available] if kind == "all" else [kind]
        if kind == 'all' and 'audio' not in available and 'final_audio' in available:kinds.insert(0,'final_audio')
        if not kinds:
            raise ClientError("任务还没有可下载的文件，先用 watch 等待。")
        outputs = {}
        for key in kinds:
            if key not in available:
                raise ClientError(f"任务尚未生成 {key} 文件。")
            # Construct known routes instead of following URLs returned by a
            # server response. The bearer token cannot be sent to another host.
            suffix = {'audio':'.wav','final_audio':'_final.wav','video':'.mp4',
                      'audio_gate':'_audio_gate.json','audio_manifest':'_audio_manifest.json'}[key]
            outputs[key] = str(self.save(f"/api/jobs/{job_id}/files/{key}?download=true",
                                         directory / (job_id + suffix), overwrite))
        return outputs


def text_argument(arguments, key: str = "text") -> str:
    inline = getattr(arguments, key, None)
    filename = getattr(arguments, key + "_file", None)
    text = Path(filename).expanduser().read_text(encoding="utf-8-sig") if filename else inline
    if not text or not text.strip():
        raise ClientError("文本不能为空。")
    return text.strip()


def print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def add_text(parser, key="text", required=True):
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument("--" + key.replace("_", "-"))
    group.add_argument("--" + key.replace("_", "-") + "-file", help="UTF-8 文本文件路径")


def add_wait(parser):
    parser.add_argument("--wait", action="store_true", help="提交后等待任务完成")
    parser.add_argument("--out-dir", type=Path, help="完成后把 WAV/MP4 下载到 Mac 这个目录，隐含 --wait")
    parser.add_argument("--timeout", type=float, default=7500, help="轮询总超时秒数，默认 7500")
    parser.add_argument("--overwrite", action="store_true")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="局域网数字人 HTTPS 客户端；自动读取旁边的 credentials.env 或 .env")
    commands = root.add_subparsers(dest="command", required=True)
    for simple in ("health", "config", "jobs"):
        commands.add_parser(simple)
    for collection in ("voices", "avatars"):
        item = commands.add_parser(collection)
        item.add_argument("--include-deleted", action="store_true")
    for singular in ("voice", "avatar"):
        item = commands.add_parser(singular)
        actions = item.add_subparsers(dest="action", required=True)
        create = actions.add_parser("create")
        create.add_argument("--name", required=True)
        create.add_argument("--description", default="")
        if singular == "voice":
            create.add_argument("--audio", type=Path, required=True)
            add_text(create, "transcript")
        else:
            create.add_argument("--video", type=Path, required=True)
            create.add_argument("--default-voice", default="")
        for action in ("show", "delete", "restore"):
            sub = actions.add_parser(action)
            sub.add_argument("id")
        update = actions.add_parser("update")
        update.add_argument("id")
        update.add_argument("--name")
        update.add_argument("--description")
        if singular == "avatar":
            update.add_argument("--default-voice", help="绑定声音 ID，传空字符串可解绑")
        media = actions.add_parser("media")
        media.add_argument("id")
        if singular == "avatar":
            media.add_argument("--kind", choices=("video", "thumbnail"), default="video")
        media.add_argument("--output", type=Path, required=True)
        media.add_argument("--overwrite", action="store_true")
    for name in ("generate", "tts", "drive"):
        item = commands.add_parser(name)
        if name != "drive":
            add_text(item)
            item.add_argument("--voice", help="保存的声音 ID；generate 可用数字人绑定的默认声音")
            item.add_argument("--style-prompt", default="", help="单行口播风格，不加括号。留空沿用原配音方式")
            item.add_argument("--tts-conditioning", choices=("auto", "reference_only", "reference_plus_continuation"),
                              default="auto", help="使用同一声音做风格对照时，两次都选 reference_only")
        if name == "generate":
            item.add_argument("--avatar", required=True)
        elif name == "drive":
            item.add_argument("--audio", type=Path, required=True, help="已有 WAV 配音")
            group = item.add_mutually_exclusive_group(required=True)
            group.add_argument("--avatar", help="保存的数字人 ID")
            group.add_argument("--video", type=Path, help="临时 MP4 视频")
        add_wait(item)
    for name in ("job", "logs", "watch"):
        item = commands.add_parser(name)
        item.add_argument("id")
        if name == "watch":
            item.add_argument("--timeout", type=float, default=7500)
            item.add_argument("--interval", type=float, default=3)
            item.add_argument("--out-dir", type=Path)
            item.add_argument("--overwrite", action="store_true")
    item = commands.add_parser("download")
    item.add_argument("id")
    item.add_argument("--kind", choices=("audio", "video", "final_audio", "audio_gate", "audio_manifest", "all"), default="all")
    item.add_argument("--out-dir", type=Path, required=True)
    item.add_argument("--overwrite", action="store_true")
    item = commands.add_parser('audio-review', help='试听后明确继续或停止，绑定指定音频与检查回执')
    item.add_argument('id')
    item.add_argument('action', choices=('approve','reject'))
    item.add_argument('--audio-sha256', required=True)
    item.add_argument('--receipt-fingerprint', required=True)
    add_wait(item)
    item=commands.add_parser('resume',help='直接继续旧版暂停任务；自动复核，不要求试听或人工批准')
    item.add_argument('id')
    add_wait(item)
    item = commands.add_parser("schema")
    item.add_argument("--output", type=Path)
    item = commands.add_parser("request", help="调用当前服务器额外 API；仅允许相对路径")
    item.add_argument("method", choices=("GET", "POST", "PATCH", "DELETE"))
    item.add_argument("path")
    item.add_argument("--json-file", type=Path)
    item.add_argument("--field", action="append", default=[], metavar="KEY=VALUE")
    item.add_argument("--file", action="append", default=[], metavar="KEY=PATH")
    item.add_argument("--output", type=Path, help="GET 流式保存响应")
    item.add_argument("--overwrite", action="store_true")
    return root


def pairs(entries: list[str]) -> dict[str, str]:
    result = {}
    for entry in entries:
        key, separator, value = entry.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key in result:
            raise ClientError("字段需为不重复的 KEY=VALUE。")
        result[key] = value
    return result


def dispatch(client: DigitalHumanClient, arguments):
    command = arguments.command
    if command=='resume':
        job_id=checked_id(arguments.id)
        job=client.json('POST',f'/api/jobs/{job_id}/resume')
        if arguments.wait or arguments.out_dir:job=client.watch(job_id,arguments.timeout)
        if arguments.out_dir:job['local_outputs']=client.download_job(job_id,arguments.out_dir,overwrite=arguments.overwrite)
        return job
    if command=='audio-review':
        job_id=checked_id(arguments.id)
        body={'action':arguments.action,'audio_sha256':arguments.audio_sha256,'receipt_fingerprint':arguments.receipt_fingerprint}
        if not all(re.fullmatch(r'[0-9a-f]{64}',body[k]) for k in ('audio_sha256','receipt_fingerprint')):
            raise ClientError('音频SHA和检查回执指纹必须是64位小写十六进制。')
        current=client.json('GET',f'/api/jobs/{job_id}');gate=current.get('audio_gate') or {}
        if current.get('status')!='audio_review_required' or any(gate.get(k)!=body[k] for k in ('audio_sha256','receipt_fingerprint')):
            raise ClientError('任务不是待审状态，或指定的音频／回执已改变；未提交确认。')
        job=client.json('POST',f'/api/jobs/{job_id}/audio-review',json=body)
        if arguments.action=='approve' and (arguments.wait or arguments.out_dir):job=client.watch(job_id,arguments.timeout)
        if arguments.out_dir:job['local_outputs']=client.download_job(job_id,arguments.out_dir,overwrite=arguments.overwrite)
        return job
    if command in ("health", "config", "jobs"):
        return client.json("GET", f"/api/{command}")
    if command in ("voices", "avatars"):
        return client.json("GET", f"/api/{command}" + ("?include_deleted=true" if arguments.include_deleted else ""))
    if command in ("voice", "avatar"):
        collection = "voices" if command == "voice" else "avatars"
        path = "/api/" + collection
        action = arguments.action
        if action == "create":
            fields = {"name": arguments.name, "description": arguments.description}
            if command == "voice":
                fields["transcript"] = text_argument(arguments, "transcript")
                files = {"audio": arguments.audio}
            else:
                fields["default_voice_id"] = checked_id(arguments.default_voice) if arguments.default_voice else ""
                files = {"video": arguments.video}
            return client.upload(path, fields, files)
        path += "/" + checked_id(arguments.id)
        if action == "show":
            return client.json("GET", path)
        if action == "delete":
            return client.json("DELETE", path)
        if action == "restore":
            return client.json("POST", path + "/restore")
        if action == "media":
            kind = "audio" if command == "voice" else arguments.kind
            return {"output": str(client.save(path + "/" + kind, arguments.output, arguments.overwrite))}
        changes = {key: getattr(arguments, key) for key in ("name", "description") if getattr(arguments, key) is not None}
        if command == "avatar" and arguments.default_voice is not None:
            changes["default_voice_id"] = checked_id(arguments.default_voice) if arguments.default_voice else None
        if not changes:
            raise ClientError("update 至少要指定 --name / --description / --default-voice。")
        return client.json("PATCH", path, json=changes)
    if command in ("generate", "tts", "drive"):
        fields = {"mode": {"generate": "pipeline", "tts": "tts", "drive": "video"}[command]}
        files = {}
        if command != "drive":
            fields["text"] = text_argument(arguments).strip()
            config = client.json("GET", "/api/config")
            try:
                limit = min(20000, int(config["max_text_chars"]))
            except (KeyError, TypeError, ValueError):
                raise ClientError("服务器未返回有效的文案长度限制。")
            if limit < 1 or not fields["text"] or len(fields["text"]) > limit:
                raise ClientError(f"每条文案需为 1～{limit} 个字符；请把超长脚本拆成多个片段逐条提交。")
            if arguments.voice:
                fields["voice_id"] = checked_id(arguments.voice)
            raw_style = arguments.style_prompt
            if arguments.tts_conditioning != "auto":
                choices = config.get("tts_generation", {}).get("conditioning_choices", [])
                if arguments.tts_conditioning not in choices:
                    raise ClientError("服务器未声明支持所选的声音参考模式，已停止提交。")
                if command == "tts" and not arguments.voice:
                    raise ClientError("指定声音参考模式时请用 --voice 选择已保存的声音。")
                if raw_style.strip() and arguments.tts_conditioning == "reference_plus_continuation":
                    raise ClientError("高保真续读不支持口播风格，请改用 auto 或 reference_only。")
                fields["tts_conditioning"] = arguments.tts_conditioning
            if raw_style.strip():
                policy = config.get("tts_generation", {}).get("style_prompt") or {}
                if (policy.get("supported") is not True or fields["mode"] not in policy.get("modes", [])
                        or type(policy.get("max_chars")) is not int):
                    raise ClientError("服务器未声明支持口播风格，已停止提交。")
                if len(raw_style) > policy["max_chars"]:
                    raise ClientError(f"口播风格最多 {policy['max_chars']} 个字符。")
                if any(unicodedata.category(c) in {"Ps","Pe","Cc","Cf","Cs","Zl","Zp"} or c in "<>|"
                       for c in unicodedata.normalize("NFKC", raw_style)) or not any(c.isalnum() for c in raw_style):
                    raise ClientError("请用单行文字描述口播风格，不要填写括号、换行或控制符。")
                fields["style_prompt"] = " ".join(raw_style.split())
        if command != "tts" and arguments.avatar:
            fields["avatar_id"] = checked_id(arguments.avatar)
        if command == "drive":
            files["audio"] = arguments.audio
            if arguments.video:
                files["video"] = arguments.video
        job = client.upload("/api/jobs", fields, files) if files else client.json("POST", "/api/jobs", data=fields)
        # A job ID is enough to resume after closing this CLI process.
        print(f"已受理任务 {job['id']}", file=sys.stderr)
        if arguments.wait or arguments.out_dir:
            job = client.watch(job["id"], arguments.timeout)
        if arguments.out_dir:
            job["local_outputs"] = client.download_job(job["id"], arguments.out_dir, overwrite=arguments.overwrite)
        return job
    if command in ("job", "logs", "watch", "download"):
        job_id = checked_id(arguments.id)
        if command == "download":
            return client.download_job(job_id, arguments.out_dir, arguments.kind, arguments.overwrite)
        if command == "watch":
            job = client.watch(job_id, arguments.timeout, arguments.interval)
            if arguments.out_dir:
                job["local_outputs"] = client.download_job(job_id, arguments.out_dir, overwrite=arguments.overwrite)
            return job
        result = client.json("GET", f"/api/jobs/{job_id}" + ("/logs" if command == "logs" else ""))
        if command == "logs":
            print(result.get("text", ""))
            return None
        return result
    if command == "schema":
        if arguments.output:
            return {"output": str(client.save("/openapi.json", arguments.output))}
        return client.json("GET", "/openapi.json")
    if command == "request":
        if arguments.output:
            if arguments.method != "GET" or arguments.json_file or arguments.field or arguments.file:
                raise ClientError("--output 只支持不含请求体的 GET。")
            return {"output": str(client.save(arguments.path, arguments.output, arguments.overwrite))}
        if arguments.json_file:
            if arguments.field or arguments.file:
                raise ClientError("--json-file 与 --field / --file 不能混用。")
            body = json.loads(arguments.json_file.expanduser().read_text(encoding="utf-8-sig"))
            return client.json(arguments.method, arguments.path, json=body)
        fields, files = pairs(arguments.field), pairs(arguments.file)
        if files:
            if arguments.method != "POST":
                raise ClientError("流式素材上传只支持 POST。")
            return client.upload(arguments.path, fields, {key: Path(value) for key, value in files.items()})
        return client.json(arguments.method, arguments.path, data=fields or None)
    raise ClientError("不支持的命令。")


def main() -> int:
    arguments = parser().parse_args()
    try:
        client = DigitalHumanClient(load_settings())
        result = dispatch(client, arguments)
        if result is not None:
            print_json(result)
        return 0
    except (ClientError, OSError, ValueError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("客户端已停止等待；服务器上的任务仍会继续，可用 jobs / watch 恢复查看。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
