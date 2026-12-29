#!/bin/sh
set -eu
cd "$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
if ! command -v python3 >/dev/null 2>&1; then
  echo '需要 Python 3.10 或更新版本。请先安装 Python，再执行本脚本。' >&2
  exit 1
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else "需要 Python 3.10 或更新版本")'
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
if [ -f credentials.env ]; then chmod 600 credentials.env; fi
if [ -f .env ]; then chmod 600 .env; fi
echo '客户端安装完成。执行 .venv/bin/python client.py health 验证连接。'
