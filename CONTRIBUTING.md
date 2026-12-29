# 开发说明

先按 [安装说明](README.md) 完成本机环境准备。仓库可以放在任意独立的源码目录。安装或运行不会把个人素材放进仓库。维护时请使用合成测试数据，提交前检查暂存文件，尤其留意体积异常的文件、真实连接配置、原始文稿和个人媒体。

## 入口和模块

| 目标 | 从这里读 |
| --- | --- |
| 安装、检查、运行 | Install.cmd、Check.cmd、Start.cmd → installer/bootstrap.py。路径和环境变量集中在 installer/paths.py |
| 网页与 HTTP 服务 | static/index.html、app.py。接口见 [远程调用说明](REMOTE-GUIDE.md) 和运行中的 /openapi.json |
| 访问保护 | remote_auth.py、installer/lan.py。后者负责可选的 HTTPS 入口 |
| 档案、任务、临时文件 | profile_store.py、profile_snapshots.py、job_persistence.py、job_media_clear.py、render_gc.py |
| 语音生成、风格与分段 | tts_worker.py、tts_style.py、tts_style_worker.py、semantic_tts.py |
| 声音处理与内容复核 | audio_cleanup.py、mossformer2_worker.py、audio_gate.py、tts_coverage.py、speech_analysis_worker.py、whisper_review.py |
| 视频渲染与交付 | compose.yaml、app.py 中的 _render_video、av_sync.py、media_finish.py、video_delivery.py |
| 远程客户端 | mac-client/client.py 和 [客户端说明](mac-client/README.md) |

一次文字口播由服务接收表单、校验档案、登记任务并生成素材快照。语音推理与视频渲染分阶段占用 GPU。声音生成后进行降噪、内容覆盖与时序检查。检查通过的口播自动进入视频合成，完成后核对音画并交付。任务详情的 artifacts 只列出可用成品，排查问题时另看 diagnostics。客户端应根据服务端状态显示进度，无需自行猜测文件类型或反复提交。

## 数据与升级

- installer/models.lock.json 记录下载源、上游提交、长度和 SHA-256。只加入实际读取的文件。更新模型时还要同步检查工作进程中的模型身份、依赖兼容性、回执与质量测试。
- installer/locks 下分别锁定安装工具、主服务、CPU 降噪、语音对齐和独立复核环境。对齐环境叠加到主解释器。独立复核使用隔离的模块搜索路径。修改依赖时请在 Linux x86_64 和 Python 3.12 上做全新安装与断点恢复验证。
- compose.yaml 和 installer/paths.py 的镜像摘要要一致。更换视频镜像前先在隔离环境核对挂载、健康接口、任务结果路径和音画交付。
- 在开发机上使用独立数据目录。不要把生产环境的凭据、测试回执或模型复制进源码。历史任务元数据、可下载成品和仍被引用的素材必须一起保留。不要通过整目录清空来恢复渲染临时空间。
- 更换源代码后重新执行 install，会重建受认证下载的网页源码包和 Mac 客户端包。HTTPS 配置、客户凭据和证书单独保管。

## 不生成媒体的检查

在源码根目录、Ubuntu 终端运行。以下安装器测试仅需系统 Python，使用临时目录，下载与安装步骤由测试数据模拟。

```bash
python3 -B installer/bootstrap.py plan
python3 -B -m unittest discover -s tests -p test_installer.py
bash -n installer/prepare-ubuntu.sh
```

完整回归需先安装。以下命令使用默认或最近一次成功安装对应的解释器，给测试单独分配临时数据目录，屏蔽 GPU 和在线模型访问。使用自定义数据目录时，可先设置 DIGITAL_HUMAN_HOME 指向该安装。

```bash
python3 -B - <<'PY'
import os, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, "installer")
from paths import resolve_home, runtime

python = runtime(resolve_home()) / "main/bin/python"
if not python.is_file():
    sys.exit("请先按 README 完成安装")
with tempfile.TemporaryDirectory() as folder:
    t = Path(folder)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DIGITAL_HUMAN_", "HEYGEM_", "VOXCPM_"))}
    env.update(HOME=folder, TMPDIR=folder, CUDA_VISIBLE_DEVICES="",
               DIGITAL_HUMAN_HOME=str(t / "empty"), DIGITAL_HUMAN_REMOTE_AUTH=str(t / "auth.json"),
               HF_HUB_OFFLINE="1", MODELSCOPE_OFFLINE="1", PYTHONNOUSERSITE="1")
    for args in (["discover", "-s", "tests"], ["test_remote_auth"]):
        subprocess.run([str(python), "-B", "-m", "unittest", *args], env=env, check=True)
PY
```

Mac 客户端装好依赖后，可在 mac-client 内执行 `.venv/bin/python -B -m unittest test_client`。自动测试通过后，真实硬件上的语音和视频质量仍需以本人授权的素材单独验收。
