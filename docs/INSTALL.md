# 安装与维护

[返回项目首页](../README.md) · [English quick start](../README_EN.md#quick-start) · [Windows](#windows-快速开始) · [Ubuntu](#ubuntu-快速开始) · [模型下载](#下载复用和检查) · [常见问题](#排错与维护)

本文中的命令都在仓库根目录执行。Windows 新用户先双击 **Install.cmd**，Linux 用户从 Ubuntu 快速开始。如果只在 Mac 上写稿、取回成片，直接看[客户端配置](../mac-client/README.md)。

## 安装前

推荐 Windows 11 + WSL2 Ubuntu 24.04，或原生 Ubuntu 24.04 x86_64。使用系统 Python 3.12、NVIDIA GPU、Docker Engine、Compose v2 和 NVIDIA Container Toolkit。建议使用 12 GiB 或更多显存，先预留约 80 GiB 磁盘空间。这是容量规划建议。Mac 可作为远程创作客户端。

| 存储内容 | 默认位置 | 下载或使用时机 |
| --- | --- | --- |
| 网页、服务、测试、安装器 | 当前源码目录 | 下载源码或拉取 Git |
| 7 组模型和配置，共约 10.63 GiB | 数据目录下的 models | 首次安装，从上游按固定版本下载 |
| 虚拟环境和私有访问配置 | Linux 用户目录的 .local/share/digital-human 下 | 首次安装，依赖按哈希锁定 |
| 视频引擎，镜像分层下载约 4.66 GiB | Docker 的镜像存储 | 首次安装按镜像摘要下载，生成视频时启动 |
| 个人资料、作品、运行日志、临时渲染文件 | 数据目录下的 profiles、data、logs、scratch | 使用时生成 |

首次安装需要联网访问 Ubuntu 软件源、NVIDIA、PyPI、PyTorch、Hugging Face 和 Docker Hub。下载包、镜像解压和视频渲染会占用额外空间。处理个人素材时使用本机推理。请只使用已获授权的声音和视频。需要了解代码结构、离线测试和维护方式，参阅[开发说明](../CONTRIBUTING.md)。

## Windows 快速开始

1. 确认 Windows 已安装 NVIDIA 驱动并有足够磁盘空间。下载 GitHub 的源码 ZIP 并解压，或克隆仓库。
2. 进入包含 README.md 的源码目录，双击 **Install.cmd**。已有 WSL2 和 Ubuntu 24.04 的用户会直接进入环境检查。
3. 如缺少 Ubuntu，按提示选择是否调用微软 WSL 安装程序。支持 `--location` 且挂载了 E 盘时，安装器优先使用全新的 E 盘 DigitalHumanWSL 目录。如需手动安装，可在管理员 PowerShell 中执行 `wsl --install -d Ubuntu-24.04`。系统要求时自行重启，首次打开 Ubuntu 时设置 Linux 用户名与密码，输入 `exit` 返回，必要时再次双击 Install.cmd。详见 [WSL 安装说明](https://learn.microsoft.com/windows/wsl/install) 和 [命令参考](https://learn.microsoft.com/windows/wsl/basic-commands)。
4. 如果提示缺少 Ubuntu 基础包，核对终端列出的项目后按需输入 Linux 的 sudo 密码。全新安装 Docker 后，加入 docker 组会单独提示。该组有很高的主机权限，见 [Docker 官方说明](https://docs.docker.com/engine/install/linux-postinstall/)。权限未刷新时请重新登录 Ubuntu 后重试。
5. 等待脚本安装 Python 依赖、校验模型并拉取视频镜像。服务就绪后会打开[本地工作台](http://127.0.0.1:7860/)。保持运行窗口开启，任务全部结束后可按 Ctrl+C 退出。下次双击 **Start.cmd**，检查环境用 **Check.cmd**。

Windows 启动器默认使用 Ubuntu-24.04。在有 E 盘挂载的机器上优先选择 E 盘下的新目录 DigitalHumanData，否则使用 Linux 用户目录下的 DigitalHumanData。可以在解压目录打开 PowerShell 指定另一个磁盘或发行版。下面的设置只影响当前终端的启动器。安装成功后，数据目录会记录到 Linux 用户配置，后续启动也可复用。

```powershell
$env:DH_DISTRO = 'Ubuntu-24.04'
$env:DH_DATA = 'F:\StudioData'
.\Install.cmd
```

源码目录和数据目录要分开。WSL 原生 Docker 的虚拟磁盘位置由发行版决定，模型目录的选择不会移动已有 WSL 或 Docker 存储。自定义发行版时，每次运行入口均需指定 DH_DISTRO。

## Ubuntu 快速开始

在源码根目录运行。准备脚本仅针对 Ubuntu 24.04。已有 Docker 时它不修改和重启该守护进程，请预先确认普通用户能运行 `docker info`、`docker compose version`，且 Runtimes 包含 nvidia。参阅 [Docker 安装说明](https://docs.docker.com/engine/install/ubuntu/) 和 [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)。建议使用独立 Linux Docker Engine。

```bash
python3 -B installer/bootstrap.py plan
bash installer/prepare-ubuntu.sh
python3 -B installer/bootstrap.py install --home "$HOME/DigitalHumanData" --open-browser
```

如果新加入了 docker 组，请在重新登录后执行最后一条。后续使用 `python3 -B installer/bootstrap.py start`。只需安装时给 install 加 `--no-start`。

## 下载、复用和检查

| 命令结尾 | 用途 |
| --- | --- |
| plan | 列出模型、安装目录和容量，不写入数据 |
| doctor | 查看环境和组件状态。首次安装前缺项会返回非零值 |
| models | 仅下载模型，支持断点续传。预下载和正式安装请指定同一个 --home |
| verify | 逐文件重新计算 SHA-256，核对识别来源记录 |
| install | 安装并启动。重复安装会跳过校验通过的模型和已安装环境 |
| start | 检查已有环境、镜像和模型大小后启动，不触发安装 |

在 Ubuntu 中单独下载并校验模型。Windows 可以在源码目录打开 PowerShell，将命令前缀换成 `wsl.exe -d Ubuntu-24.04 --exec python3 -B installer/bootstrap.py`。

```bash
python3 -B installer/bootstrap.py models --home "$HOME/DigitalHumanData"
python3 -B installer/bootstrap.py verify --home "$HOME/DigitalHumanData"
```

[模型清单](../installer/models.lock.json) 只记录仓库、固定提交、相对路径、长度和 SHA-256。模型来自 [VoxCPM2](https://huggingface.co/openbmb/VoxCPM2)、[MossFormer2](https://huggingface.co/alibabasglab/MossFormer2_SE_48K)、[Qwen3-ASR](https://huggingface.co/Qwen/Qwen3-ASR-0.6B)、[Qwen3-ForcedAligner](https://huggingface.co/Qwen/Qwen3-ForcedAligner-0.6B)、[Paraformer](https://huggingface.co/funasr/paraformer-zh)、[FSMN-VAD](https://huggingface.co/funasr/fsmn-vad) 和 [Faster Whisper](https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo)。[视频服务](https://github.com/duixcom/Duix-Avatar) 由 [Compose](../compose.yaml) 以固定摘要引用。没有随仓库分发模型、虚拟机或镜像。

## 第一次创作

- 在声音档案页上传 2 至 60 秒的清晰录音和准确逐字稿，建议 5 至 30 秒。档案保存参考素材，供以后直接选择。
- 在数字人档案页上传单人正脸视频，绑定默认声音。先用短台词测试。配音通过内容与完整性检查后自动继续口型合成。
- 需要远程创作时，按 [HTTPS 配置与接口说明](../REMOTE-GUIDE.md) 启用入口，再在 Mac 安装 [命令行客户端](../mac-client/README.md)。本地安装不会自动开放防火墙，也不会创建开机任务。

## 排错与维护

- **端口占用**。工作台和渲染器使用 7860、8383。本安装器不会接管正在运行的服务。同一宿主机请避免并行运行多套实例。
- **Docker 权限**。在 Ubuntu 终端运行 `docker info`。若套接字存在但当前账号无权限，请先核实管理员已授权该用户。刚授权过可重新登录。仅支持本机 Unix 套接字连接，避免误将素材目录挂载到其他服务器。
- **网络中断时重跑安装**。模型按文件续传，临时文件带有哈希前缀，只有校验通过才会成为正式文件。若已有正式文件内容不符，先移走报错文件再重试，不要删整个数据目录。Python 依赖下载中断时，安装器会在当前进程内尝试续传或重下。再次安装可复用单独缓存中已经完成的包。四个环境安装后自动清理本次安装的下载缓存，不清理用户的其他 pip 缓存。
- **更新或迁移**。先等任务完成并停止当前实例，备份数据目录、Linux 私有配置和网关证书。用新检出的源码运行安装并指定旧数据目录。只识别本安装器创建的目录。依赖锁变化时，按提示将对应环境改名备份再重装。未受管理的旧版服务器要先做迁移评估，不要把原数据直接覆盖到新目录。
- **私有数据**。使用独立的私人磁盘目录。不要提交模型、访问配置、密钥、日志、个人音视频或任务记录。临时目录仅在确认渲染器停止后处理。
- **验证**。安装器不执行语音克隆或视频生成。/api/health 反映 API 和主模型基本状态，完整能力请查看 /api/config。新机器没有旧机器的实测交付回执，video_delivery.ready 可能为 false。请用自己的授权素材验收第一条成片。

在 Ubuntu 中运行离线安装器测试可使用 `python3 -B -m unittest discover -s tests -p test_installer.py`。在主环境内运行完整服务测试可使用 `python -B -m unittest discover -s tests` 和 `python -B -m unittest test_remote_auth`。测试所需 FFmpeg、ffprobe 由准备脚本安装。
