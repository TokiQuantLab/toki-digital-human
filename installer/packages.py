"""Install the four inference environments without touching system Python."""
import subprocess

from models import checked_path, file_hash
from paths import claim, owned, write_atomic, PROJECT

LOCKS = PROJECT/"installer/locks"
GROUPS = ("main", "denoise", "aligner", "whisper")


def ready(rt, group):
    dest = rt/group
    stamp = dest/".installed"
    return (stamp.is_file() and stamp.read_text().strip() == file_hash(LOCKS/(group+".txt"))
            and (dest/("bin/python" if group in ("main","denoise") else
                       "qwen_asr/__init__.py" if group == "aligner" else "faster_whisper/__init__.py")).is_file())


def install(rt, env):
    import venv
    cache = rt/"setup-downloads"
    checked_path(cache, ".check")
    for group in GROUPS:
        if ready(rt, group):
            print(f"复用环境 {group}", flush=True)
            continue
        lock = LOCKS/(group+".txt")
        dest = rt/group
        standalone = group in ("main","denoise")
        if (dest/".installed").exists():
            raise RuntimeError(f"{group} 依赖锁已变化。请停止本安装后先将 {dest} 改名留存，再重新安装。")
        print(f"安装隔离环境 {group}", flush=True)
        claim(cache)
        checked_path(dest, ".installed")
        if standalone:
            venv.EnvBuilder(with_pip=True, symlinks=False).create(dest)
        python = dest/"bin/python" if standalone else rt/"main/bin/python"
        pip = [str(python), "-I", "-m", "pip", "--isolated", "--disable-pip-version-check"]
        options = ["install", "--cache-dir", str(cache), "--no-compile", "--retries", "5", "--timeout", "65",
                   "--require-hashes", "--no-deps", "--index-url", "https://pypi.org/simple"]
        if standalone:
            # Ubuntu 24.04's bundled pip cannot resume interrupted GPU wheels.
            subprocess.run(pip+options+["--only-binary=:all:", "-r", str(LOCKS/"pip.txt")],env=env,check=True)
        cmd = pip+options+["--resume-retries", "8", "-r", str(lock)]
        if not standalone:
            cmd += ["--target", str(dest), "--upgrade"]
        subprocess.run(cmd, env=env, check=True)
        if standalone:
            subprocess.run(pip+["check"], env=env, check=True)
        write_atomic(dest/".installed", file_hash(lock)+"\n")
    # An interrupted installation can reuse this dedicated cache. Never purge a user's global cache.
    if owned(cache):
        subprocess.run([str(rt/"main/bin/python"), "-I", "-m", "pip", "--isolated",
                        "--disable-pip-version-check", "--cache-dir", str(cache), "cache", "purge"],
                       env=env, check=True)


def smoke(env):
    # One process per runtime. No loading model weights, inference or downloads.
    tests = [
        ("主程序", "DIGITAL_HUMAN_PYTHON", [],
         "import torch,torchaudio,torchcodec,voxcpm,funasr,jieba,uvicorn,fastapi; "
         "assert torch.cuda.is_available(), 'CUDA unavailable'"),
        ("降噪", "DIGITAL_HUMAN_MOSSFORMER_PYTHON", [],
         "import torch,torchaudio,pyloudnorm; from clearvoice.network_wrapper import network_wrapper; "
         "from clearvoice.models.mossformer2_se.mossformer2_se_wrapper import MossFormer2_SE_48K"),
        ("自动识别与对齐", "DIGITAL_HUMAN_PYTHON", [],
         "import os,sys; sys.path.insert(0,os.environ['DIGITAL_HUMAN_ALIGNER_RUNTIME']); "
         "from qwen_asr import Qwen3ASRModel,Qwen3ForcedAligner; import transformers; "
         "assert transformers.__version__ == '4.57.6'"),
        ("独立复核", "DIGITAL_HUMAN_PYTHON", ["-S"],
         "import os,sys; sys.path.insert(0,os.environ['DIGITAL_HUMAN_WHISPER_RUNTIME']); "
         "import av,ctranslate2,faster_whisper; "
         "assert (av.__version__,ctranslate2.__version__,faster_whisper.__version__)==('18.1.1','4.6.3','1.2.1')")]
    for label, key, flags, code in tests:
        print(f"检查 {label}", flush=True)
        subprocess.run([env[key], "-B", "-I", *flags, "-c", code], env=env, check=True, timeout=480)
