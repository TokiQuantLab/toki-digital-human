"""Keep the checkout read-only, with explicit model/media and Linux runtime roots."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from models import checked_path

PROJECT = Path(__file__).resolve().parents[1]
CONFIG = Path.home()/".config/digital-human/local.json"
MARKER = ".digital-human-local-v1"
IMAGE = "guiji2025/duix.avatar@sha256:1970424d219cbb6aebc7566f069041f057ccad618a395139dce002e1fb25d5ed"
CONTAINER = "digital-human-local-heygem"
WINDOWS_PS = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")


def wsl_volume():
    """Resolve this user's current distro to a volume, without returning its full path."""
    distro = os.environ.get("WSL_DISTRO_NAME")
    if not distro or not WINDOWS_PS.is_file():
        return None
    script = r"""$letters = @{}
Get-ChildItem -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss' | ForEach-Object {
    $d = Get-ItemProperty -LiteralPath $_.PSPath
    if ($d.BasePath -match '([a-zA-Z]):\\') { $letters[$d.DistributionName] = $Matches[1] }
}
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
ConvertTo-Json -InputObject $letters -Compress"""
    try:
        output = subprocess.check_output([str(WINDOWS_PS), "-NoLogo", "-NoProfile", "-NonInteractive",
                                          "-Command", script], stderr=subprocess.DEVNULL, timeout=12)
        letter = json.loads(output).get(distro, "")
        if re.fullmatch("[A-Za-z]", letter):
            path = Path("/mnt")/letter.lower()
            if path.is_mount():
                return path
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        pass
    return None


def resolve_home(raw=None):
    if not raw:
        raw = os.environ.get("DIGITAL_HUMAN_HOME")
    if not raw and CONFIG.is_file():
        raw = json.loads(CONFIG.read_text(encoding="utf8"))["home"]
    if not raw:
        raw = "/mnt/e/DigitalHumanData" if Path("/mnt/e").is_mount() else str(Path.home()/"DigitalHumanData")
    if re.match(r"^[A-Za-z]:[\\/]", raw) and os.name != "nt":
        raw = subprocess.check_output(["wslpath", "-a", "-u", raw], text=True).strip()
    return Path(raw).expanduser().absolute()


def validate_location(home, project=PROJECT):
    if (not home.is_absolute() or any(x in str(home) for x in ("\n", "\r", "\x00", "$", ":"))
            or ".." in home.parts or home == Path.home() or len(home.parts) < 3
            or re.fullmatch(r"/mnt/[a-z]", str(home))
            or home.resolve().is_relative_to(project.resolve())
            or project.resolve().is_relative_to(home.resolve())):
        raise ValueError("请选择独立的数据子目录，不能是盘符根目录、源码目录或其上下级。")
    checked_path(home, MARKER)
    if home.exists() and any(home.iterdir()) and not owned(home):
        raise ValueError("该目录已有其他数据。为保护已有部署，请改用新的空目录。")


def owned(home):
    marker = checked_path(home, MARKER)
    return marker.is_file() and marker.read_text(encoding="utf8").strip() == MARKER


def claim(root):
    marker = checked_path(root, MARKER)
    if owned(root):
        return
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("不能接管已有目录")
    with marker.open("x", encoding="utf8") as stream:
        stream.write(MARKER+"\n")


def write_atomic(path, text, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    checked_path(path.parent, path.name)
    checked_path(path.parent, tmp.name)
    with tmp.open("w", encoding="utf8", newline="\n") as stream:
        stream.write(text)
    tmp.chmod(mode)
    tmp.replace(path)


def runtime(home):
    key = hashlib.sha256(str(home).encode()).hexdigest()[:16]
    return Path.home()/".local/share/digital-human"/key


def environment(home):
    rt = runtime(home)
    cache = home/"cache"
    paths = {
        "DIGITAL_HUMAN_HOME": home,
        "DIGITAL_HUMAN_ROOT": home,
        "DIGITAL_HUMAN_DATA_ROOT": home,
        "DIGITAL_HUMAN_PYTHON": rt/"main/bin/python",
        "DIGITAL_HUMAN_MOSSFORMER_PYTHON": rt/"denoise/bin/python",
        "DIGITAL_HUMAN_ALIGNER_MODEL": home/"models/speech-analysis/qwen3-forced-aligner",
        "DIGITAL_HUMAN_ALIGNER_RUNTIME": rt/"aligner",
        "DIGITAL_HUMAN_WHISPER_RUNTIME": rt/"whisper",
        "DIGITAL_HUMAN_RENDER_TEMP": home/"scratch/heygem",
        "DIGITAL_HUMAN_JOB_RECOVERY": home/"scratch/recovery",
        "DIGITAL_HUMAN_COMPOSE": PROJECT/"compose.yaml",
        "DIGITAL_HUMAN_REMOTE_AUTH": rt/"private/remote-auth.json",
        "VOXCPM_MODEL_DIR": home/"models/VoxCPM2",
        "HF_HOME": cache/"huggingface", "TORCH_HOME": cache/"torch",
        "HF_HUB_CACHE": cache/"huggingface/hub", "MODELSCOPE_CACHE": cache/"modelscope",
        "XDG_CACHE_HOME": cache/"xdg", "NUMBA_CACHE_DIR": cache/"numba",
        "TORCHINDUCTOR_CACHE_DIR": cache/"torchinductor", "TMPDIR": rt/"tmp"
    }
    env = {k: v for k,v in os.environ.items() if not k.startswith(
        ("DIGITAL_HUMAN_", "COMPOSE_", "PYTHON", "PIP_", "HEYGEM_", "VOXCPM_"))}
    env.update({k: str(v) for k, v in paths.items()})
    env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
               HF_HUB_OFFLINE="1", MODELSCOPE_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
               OMP_NUM_THREADS="4", MKL_NUM_THREADS="4", NO_PROXY="localhost,127.0.0.1,::1",
               no_proxy="localhost,127.0.0.1,::1", COMPOSE_DISABLE_ENV_FILE="1",
               HEYGEM_URL="http://127.0.0.1:8383")
    return env
