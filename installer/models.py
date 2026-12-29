"""Fetch only the immutable, individually verified public files in models.lock.json."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import time
from urllib import error, parse, request

LOCK = Path(__file__).with_name("models.lock.json")
GIB = 1 << 30


def file_hash(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 << 20), b""):
            value.update(block)
    return value.hexdigest()


def inventory(path=LOCK):
    data = json.loads(path.read_text(encoding="utf8"))
    if data.get("schema") != 1 or not data.get("sources"):
        raise ValueError("无效的模型清单")
    result = []
    seen = set()
    for entry in data["sources"]:
        repo, commit, folder = (entry[k] for k in ("repo", "revision", "directory"))
        if not (re.fullmatch(r"[\w-]+/[\w][\w.-]*", repo, re.ASCII)
                and re.fullmatch("[a-f0-9]{40}", commit)
                and re.fullmatch(r"models(?:/[\w-][\w.-]*)+", folder, re.ASCII)
                and entry["files"]):
            raise ValueError("无效的模型来源")
        for item in entry["files"]:
            name = item["file"]
            relative = PurePosixPath(folder, name)
            if not (re.fullmatch(r"[\w-][\w.-]*", name, re.ASCII)
                    and type(item["bytes"]) is int and item["bytes"] > 0
                    and re.fullmatch("[a-f0-9]{64}", item["sha256"])
                    and str(relative).lower() not in seen):
                raise ValueError("无效或重复的模型文件")
            seen.add(str(relative).lower())
            result.append({**item, "repo": repo, "revision": commit,
                           "relative": str(relative)})
    return result


def checked_path(root, relative):
    """Reject links in both final and partial download paths."""
    root = Path(root).absolute()
    dest = root / relative
    if ".." in Path(relative).parts or not dest.is_relative_to(root) or dest == root:
        raise ValueError("非法存储路径")
    for part in [*reversed(dest.parents), dest]:
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise ValueError(f"不允许链接路径 {part.name}")
        if part.exists():
            st = part.stat()
            if part == dest:
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise ValueError(f"拒绝覆盖共享文件或非普通文件 {part.name}")
            elif not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"不是目录 {part.name}")
    return dest


def allowed(url):
    u = parse.urlsplit(url)
    host = u.hostname or ""
    return (u.scheme == "https" and u.port in (None, 443) and u.username is None
            and (host == "huggingface.co" or host.endswith((".huggingface.co", ".hf.co"))))


class HubRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl):
            raise ValueError("下载重定向到了非预期地址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url, offset):
    if not allowed(url):
        raise ValueError("下载地址不合法")
    headers = {"Accept-Encoding": "identity", "User-Agent": "DigitalHuman-Installer/1"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    return request.build_opener(HubRedirect()).open(request.Request(url, headers=headers), timeout=60)


def matches(path, row):
    return path.is_file() and path.stat().st_size == row["bytes"] and file_hash(path) == row["sha256"]


def transfer(row, part, opener):
    offset = part.stat().st_size if part.exists() else 0
    total = row["bytes"]
    if offset == total:
        return
    if offset > total:
        raise ValueError(f"临时文件长度异常 {part}")
    if offset:
        print(f"  从 {offset:,} 字节处请求续传",flush=True)
    url = f"https://huggingface.co/{row['repo']}/resolve/{row['revision']}/{row['file']}"
    with opener(url, offset) as response:
        if response.status == 206:
            if response.headers.get("Content-Range") != f"bytes {offset}-{total-1}/{total}":
                raise ValueError("下载服务器的断点位置或文件长度不符")
        elif response.status == 200:
            if offset:
                print("  上游返回完整文件，本文件将从头下载。",flush=True)
            offset = 0
        else:
            raise ValueError(f"服务器返回异常状态 {response.status}")
        length = response.headers.get("Content-Length")
        if length is not None and int(length) != total - offset:
            raise ValueError("下载文件长度与版本清单不符")
        if response.headers.get("Content-Encoding", "identity") != "identity":
            raise ValueError("不支持压缩传输")
        last = time.monotonic()
        with part.open("ab" if offset else "wb") as stream:
            while block := response.read(1 << 20):
                if offset + len(block) > total:
                    raise ValueError("下载文件超长")
                stream.write(block)
                offset += len(block)
                if time.monotonic() - last > 8:
                    print(f"  {offset/total:.0%}  {offset/2**20:.1f}/{total/2**20:.1f} MiB", flush=True)
                    last = time.monotonic()
            stream.flush()
            os.fsync(stream.fileno())
    if offset != total:
        raise ConnectionError("下载中断")


def fetch_one(root, row, opener=open_url, attempts=5):
    dest = checked_path(root, row["relative"])
    if dest.exists():
        if matches(dest, row):
            return "reused"
        raise ValueError(f"现有文件和清单不符，请先移走再重试，未覆盖 {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = checked_path(root, row["relative"] + "." + row["sha256"][:12] + ".part")
    for attempt in range(attempts):
        try:
            transfer(row, part, opener)
            break
        except (OSError, error.URLError, http.client.HTTPException) as exc:
            status = getattr(exc, "code", None)
            if attempt + 1 == attempts or status in (400, 401, 403, 404):
                raise RuntimeError(f"下载失败 {row['relative']} ({status or type(exc).__name__})。可重新运行安装。") from None
            print(f"  下载中断 ({status or type(exc).__name__})，{2**attempt} 秒后重试 ({attempt+2}/{attempts})",flush=True)
            time.sleep(2 ** attempt)
    if row["bytes"]>128*(1<<20):
        print("  下载完成，正在核对 SHA-256。",flush=True)
    if not matches(part, row):
        # Remove only the failed, hash-namespaced partial. Never replace a user's file.
        part.unlink()
        raise ValueError(f"SHA-256 不符，已丢弃未完成文件 {row['relative']}")
    if dest.exists():
        raise ValueError("安装过程中目标文件已改变")
    os.replace(part, dest)
    return "downloaded"


def provenance(rows):
    return [{k: row[k] for k in ("repo", "revision", "file", "bytes", "sha256")}
            for row in rows if row["repo"].startswith("funasr/")]


def process(root, rows, *, verify=False):
    for index, row in enumerate(rows, 1):
        print(f"[{index}/{len(rows)}] {row['relative']}", flush=True)
        if verify:
            if not matches(checked_path(root, row["relative"]), row):
                raise ValueError(f"模型缺失或校验失败 {row['relative']}")
        else:
            if fetch_one(root, row)=="reused":
                print("  校验通过，已复用。",flush=True)
    record = checked_path(root, "models/speech-analysis/provenance.json")
    expected = provenance(rows)
    if verify:
        if not record.is_file() or json.loads(record.read_text(encoding="utf8")) != expected:
            raise ValueError("语音识别来源记录缺失或与锁定版本不一致")
    else:
        tmp = checked_path(root, "models/speech-analysis/provenance.json.tmp")
        tmp.write_text(json.dumps(expected, indent=2)+"\n", encoding="utf8")
        os.replace(tmp, record)
    print(f"校验通过，共 {len(rows)} 个文件，{sum(row['bytes'] for row in rows)/GIB:.2f} GiB。")
