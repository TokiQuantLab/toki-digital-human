@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
echo 正在启动数字人工作台，请保持此窗口开启。
where wsl.exe >nul 2>&1
if not "%errorlevel%"=="0" goto :missing
if not defined DH_DISTRO set "DH_DISTRO=Ubuntu-24.04"
powershell.exe -NoProfile -NonInteractive -Command "if ($env:DH_DISTRO -cmatch '^[a-zA-Z0-9][a-zA-Z0-9._-]*$') {exit 0}; exit 1"
if not "%errorlevel%"=="0" (
  echo DH_DISTRO 只允许英文字母、数字、点、短横线和下划线。
  pause
  exit /b 2
)
wsl.exe --distribution %DH_DISTRO% --exec /bin/true
if not "%errorlevel%"=="0" goto :missing
if defined DH_DATA (
  set "DIGITAL_HUMAN_HOME=%DH_DATA%"
  set "WSLENV=DIGITAL_HUMAN_HOME/p:%WSLENV%"
)
wsl.exe --distribution %DH_DISTRO% --cd "%~dp0." --exec python3 -B installer/bootstrap.py start --open-browser
set "result=%errorlevel%"
if not "%result%"=="0" echo 请按上方提示和 README.md 排查问题。
if not "%result%"=="0" pause
exit /b %result%
:missing
echo 需要 WSL2 和 Ubuntu 24.04。请参阅 README.md。
echo 安装命令  wsl.exe --install -d Ubuntu-24.04
echo 完成首次 Ubuntu 用户设置后，请重新运行此文件。
pause
exit /b 2
