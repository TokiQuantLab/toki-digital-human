@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
echo [1/3] 正在检查 WSL 和 Ubuntu，首次打开时请按提示创建 Linux 用户。
if not defined DH_DISTRO set "DH_DISTRO=Ubuntu-24.04"
powershell.exe -NoProfile -NonInteractive -Command "if ($env:DH_DISTRO -cmatch '^[a-zA-Z0-9][a-zA-Z0-9._-]*$') {exit 0}; exit 1"
if not "%errorlevel%"=="0" (
  echo DH_DISTRO 只允许英文字母、数字、点、短横线和下划线。
  pause
  exit /b 2
)
where wsl.exe >nul 2>&1
if not "%errorlevel%"=="0" goto :manual
wsl.exe --distribution %DH_DISTRO% --exec /bin/true
if not "%errorlevel%"=="0" goto :missing
:launch
if defined DH_DATA (
  set "DIGITAL_HUMAN_HOME=%DH_DATA%"
  set "WSLENV=DIGITAL_HUMAN_HOME/p:%WSLENV%"
)
echo [2/3] 正在检查磁盘路径、端口和系统组件。
wsl.exe --distribution %DH_DISTRO% --cd "%~dp0." --exec bash installer/prepare-ubuntu.sh
if not "%errorlevel%"=="0" (
  echo 环境检查未通过。请按上方提示和 README.md 处理，原有服务没有被接管。
  pause
  exit /b 2
)
echo [3/3] 正在安装运行环境、模型和视频引擎。建议预留 80 GiB。中断后可以重新双击安装。
wsl.exe --distribution %DH_DISTRO% --cd "%~dp0." --exec python3 -B installer/bootstrap.py install --open-browser
set "result=%errorlevel%"
if not "%result%"=="0" echo 请按上方提示和 README.md 排查问题。
if not "%result%"=="0" pause
exit /b %result%
:missing
if /I not "%DH_DISTRO%"=="Ubuntu-24.04" goto :manual
powershell.exe -NoProfile -NonInteractive -Command "$d=(wsl.exe --list --quiet 2>$null | Out-String).Replace([string][char]0,''); if ($d -match '(?im)^\s*Ubuntu-24\.04\s*$') {exit 1}; exit 0"
if not "%errorlevel%"=="0" goto :manual
echo 找不到 Ubuntu 24.04。Windows 安装过程中可能要求管理员确认或重启。
echo 安装器不会自动重启电脑。
set "DH_WSL_PATH="
if not exist "E:\" goto :offer
if exist "E:\DigitalHumanWSL" goto :offer
powershell.exe -NoProfile -NonInteractive -Command "$h=(wsl.exe --help 2>$null | Out-String).Replace([string][char]0,''); if ($h -match '--location') {exit 0}; exit 1"
if "%errorlevel%"=="0" set "DH_WSL_PATH=--location E:\DigitalHumanWSL"
:offer
echo wsl.exe --install -d Ubuntu-24.04 %DH_WSL_PATH%
choice /C YN /M "是否运行微软 WSL 安装程序"
if errorlevel 2 exit /b 2
if not errorlevel 1 exit /b 2
wsl.exe --install -d Ubuntu-24.04 %DH_WSL_PATH%
if not "%errorlevel%"=="0" goto :manual
wsl.exe --distribution Ubuntu-24.04 --exec /bin/true
if "%errorlevel%"=="0" goto :launch
:manual
echo 需要 WSL2 和 Ubuntu 24.04。请参阅 README.md。
echo 请按系统提示重启或完成首次 Ubuntu 用户设置，再双击 Install.cmd。
pause
exit /b 2
