"""Non-generating host and runtime checks. No prompts, secrets or service mutations."""
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
from urllib.request import build_opener, ProxyHandler

from paths import CONTAINER, PROJECT, IMAGE


def probe(cmd, env=None, timeout=15):
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, env=env, timeout=timeout)
        if result.returncode == 0:
            return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def busy(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def local_json(endpoint, timeout=5):
    with build_opener(ProxyHandler({})).open("http://127.0.0.1:7860"+endpoint, timeout=timeout) as r:
        if r.url != "http://127.0.0.1:7860"+endpoint or r.status != 200:
            raise ValueError("本地服务返回异常")
        return json.load(r)


def guard_ports():
    for port in [7860, 8383]:
        if busy(port):
            raise RuntimeError(f"本机 {port} 端口正在使用。不会停止、接管或覆盖其他服务。")


def docker_problem(env):
    if not shutil.which("docker"):
        return "未安装 Docker CLI"
    endpoint = env.get("DOCKER_HOST") if not env.get("DOCKER_CONTEXT") else None
    endpoint = endpoint or probe(["docker","context","inspect","--format","{{.Endpoints.docker.Host}}"],env)
    if not endpoint or not endpoint.startswith("unix:///"):
        return "需要可验证的本机 Docker Unix 套接字，不会操作远程 Docker 上下文"
    sock = Path(endpoint[7:])
    if not sock.is_socket():
        return "未找到本地 Docker 套接字，请启动 Docker 并确认所选上下文"
    if not os.access(sock,os.W_OK):
        return "Docker 套接字存在，当前 Ubuntu 账户没有访问权限。请检查授权或重新登录，无需重装"
    return ""


def host_checks(env, *, require_image=False):
    checks = []
    def add(name, ok, hint):
        checks.append((name, bool(ok), hint))

    add("Linux x86_64 / Python 3.12", sys.platform == "linux" and platform.machine() == "x86_64"
        and sys.version_info[:2] == (3, 12), "请用 Ubuntu 24.04 的系统 Python 3.12")
    add("venv", probe([sys.executable, "-c", "import venv, ensurepip"]) is not None,
        "按安装说明准备 python3-venv")
    missing = [x for x in ("ffmpeg","ffprobe","sox") if not shutil.which(x)]
    add("FFmpeg / ffprobe / SoX", not missing, "缺少 "+", ".join(missing))
    smi = shutil.which("nvidia-smi") or "/usr/lib/wsl/lib/nvidia-smi"
    mem = probe([smi, "--query-gpu=memory.total", "--format=csv,noheader,nounits", "-i", "0"])
    add("NVIDIA GPU 0" + (f" ({mem} MiB)" if mem and mem.isdecimal() else ""),
        mem and mem.isdecimal(), "检查 NVIDIA 驱动和 WSL2 GPU 支持")
    add("Docker Compose v2", probe(["docker", "compose", "version"], env) is not None,
        "安装 Docker Compose 插件")
    problem = docker_problem(env)
    runtimes = None if problem else probe(["docker", "info", "--format", "{{json .Runtimes}}"], env)
    add("Docker Engine", runtimes is not None, problem or "本机 Docker 无响应，请检查服务状态")
    if runtimes is not None:
        add("NVIDIA Container Toolkit", '"nvidia"' in runtimes,
            "请检查 docker info 的 Runtimes 中是否有 nvidia")
    spec = probe(["docker", "compose", "-f", str(PROJECT/"compose.yaml"), "config", "--images"], env)
    add("Compose 镜像摘要", spec == IMAGE, "检查 compose.yaml 和数据目录配置")
    if require_image and runtimes is not None:
        add("视频引擎镜像", probe(["docker","image","inspect","--format","{{.Id}}",IMAGE],env),
            "请重新运行安装")
    return checks


def display(checks):
    for name, ok, hint in checks:
        print(("  [OK] " if ok else "  [--] ")+name+("" if ok else "  "+hint), flush=True)
    return all(ok for _, ok, _ in checks)


def guard_container(env, home):
    found = probe(["docker","ps","-a","--format","{{.Names}}"],env)
    if found is None:
        raise RuntimeError("无法检查 Docker 容器")
    if CONTAINER not in found.splitlines():
        return
    details = probe(["docker","inspect","--format","{{json .}}",CONTAINER],env)
    if not details:
        raise RuntimeError("不能验证已有容器")
    obj = json.loads(details)
    mounts = {x["Destination"]:x["Source"] for x in obj["Mounts"]}
    if (obj["State"]["Running"] or obj["Config"]["Image"] != IMAGE
        or obj["Config"].get("Labels",{}).get("com.docker.compose.project") != "digital-human-local"
        or mounts.get("/code/data") != str(home/"data/face2face")
        or mounts.get("/code/data/temp") != env["DIGITAL_HUMAN_RENDER_TEMP"]):
        raise RuntimeError("同名视频容器正在使用或属于其他安装，已停止操作。")
