#!/usr/bin/env bash
# Prepare only missing OS components. Never change or restart an existing Docker daemon.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ "$#" -gt 1 || ("$#" -eq 1 && "$1" != "--plan") ]]; then exit 2; fi
source /etc/os-release
if [[ "$ID" != ubuntu || "$VERSION_ID" != 24.04 || "$(uname -m)" != x86_64 ]]; then
  echo "需要 Ubuntu 24.04 x86_64。已有兼容环境可直接运行 installer/bootstrap.py doctor。"
  exit 2
fi
python3 -B - <<'PY'
import os, shutil, sys
sys.path.insert(0, "installer")
from paths import resolve_home, validate_location
from doctor import guard_ports, docker_problem
try:
    validate_location(resolve_home())
    guard_ports()
    if shutil.which("docker"):
        issue = docker_problem(os.environ)
        if issue:
            sys.exit(issue)
except (RuntimeError, ValueError) as exc:
    sys.exit(str(exc))
PY
if ! nvidia-smi -L >/dev/null 2>&1 && ! /usr/lib/wsl/lib/nvidia-smi -L >/dev/null 2>&1; then
  echo "找不到 NVIDIA GPU。请先安装主机 NVIDIA 驱动并确认 WSL2 能访问 GPU。"
  exit 2
fi
missing=()
for package in python3-venv python3-dev build-essential ffmpeg libsndfile1 sox libsox-fmt-base libgl1 libglib2.0-0t64 ca-certificates curl gnupg; do
  if ! dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q 'install ok installed'; then
    missing+=("$package")
  fi
done
fresh=no
if ! command -v docker >/dev/null; then
  if [[ -e /var/lib/docker || -e /etc/docker/daemon.json || -S /var/run/docker.sock || ! -d /run/systemd/system ]]; then
    echo "已有 Docker 配置或未开启 systemd，安装器不会接管。请按 README 准备 Docker。"
    exit 2
  fi
  fresh=yes
  missing+=(docker.io docker-compose-v2)
else
  if ! docker info >/dev/null 2>&1; then
    echo "本机 Docker 无响应，请检查 Docker 服务状态。"
    exit 2
  fi
  if ! docker compose version >/dev/null 2>&1 || ! docker info --format '{{json .Runtimes}}' | grep -q '"nvidia"'; then
    echo "现有 Docker 需配置 Compose v2 和 NVIDIA Container Toolkit。未重启 Docker。"
    exit 2
  fi
fi
if [[ "${#missing[@]}" -eq 0 ]]; then echo "系统依赖已就绪。"; exit 0; fi
printf '缺少系统依赖  %s\n' "${missing[*]}"
if [[ "$fresh" == yes ]]; then
  echo "首次安装还会配置 NVIDIA Container Toolkit 并启动新 Docker 服务。"
fi
if [[ "$#" -eq 1 ]]; then exit 0; fi
read -r -p "是否用 sudo 安装以上缺失项？[y/N] " answer
if [[ "$answer" != y && "$answer" != Y ]]; then exit 2; fi
sudo apt-get update
sudo apt-get install -y --no-install-recommends "${missing[@]}"
if [[ "$fresh" == yes ]]; then
  temp=$(mktemp -d)
  trap 'rm -f "$temp/key" "$temp/key.gpg" "$temp/nvidia.list"; rmdir "$temp"' EXIT
  curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 https://nvidia.github.io/libnvidia-container/gpgkey -o "$temp/key"
  fingerprint=$(gpg --batch --show-keys --with-colons "$temp/key" | awk -F: '$1=="pub"{n++} $1=="fpr" && want==1{print $10;want=0} $1=="pub"{want=1}')
  [[ "$fingerprint" == C95B321B61E88C1809C4F759DDCAE044F796ECB0 ]] || { echo "NVIDIA 签名密钥已变化，请核实官方文档。"; exit 2; }
  gpg --batch --dearmor --output "$temp/key.gpg" "$temp/key"
  echo 'deb [signed-by=/usr/share/keyrings/digital-human-nvidia.gpg] https://nvidia.github.io/libnvidia-container/stable/deb/amd64 /' > "$temp/nvidia.list"
  sudo install -m 0644 "$temp/key.gpg" /usr/share/keyrings/digital-human-nvidia.gpg
  sudo install -m 0644 "$temp/nvidia.list" /etc/apt/sources.list.d/digital-human-nvidia.list
  sudo apt-get update
  sudo apt-get install -y nvidia-container-toolkit
  sudo systemctl start docker
  running=$(sudo docker ps -aq)
  if [[ -n "$running" ]]; then echo "检测到其他容器，未重启 Docker。"; exit 2; fi
  sudo nvidia-ctk runtime configure --runtime=docker
  sudo systemctl restart docker
  if [[ "$(id -u)" != 0 ]] && ! docker info >/dev/null 2>&1; then
    echo "加入 docker 组会让当前 Linux 用户获得相当于 root 的 Docker 权限。"
    read -r -p "允许当前用户直接使用新安装的 Docker？[y/N] " group_ok
    if [[ "$group_ok" != y && "$group_ok" != Y ]]; then exit 2; fi
    sudo usermod -aG docker "$(id -un)"
    echo "请在新会话中继续。如提示 Docker 权限不足，请重新登录 Ubuntu。"
  fi
fi
echo "系统组件检查完成。"
