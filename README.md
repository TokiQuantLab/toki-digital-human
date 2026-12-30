<p align="center">
  <img src="./static/logo.png" alt="TokiQuantLab" width="68">
</p>

<h1 align="center">Toki 数字人工作室</h1>

<p align="center"><strong>简体中文</strong> · <a href="./README_EN.md" lang="en">English</a></p>

<p align="center"><strong>录一次声音，拍一段出镜视频。下次换一篇文稿，就能在本机做出口播。</strong></p>

<p align="center">
  <a href="#安装与快速上手">安装与快速上手</a> ·
  <a href="#第一条口播">第一条口播</a> ·
  <a href="#生成流程">生成流程</a> ·
  <a href="#在-mac-上创作">Mac 客户端</a> ·
  <a href="./REMOTE-GUIDE.md">API</a> ·
  <a href="#常见问题">常见问题</a> ·
  <a href="#联系作者">联系作者</a> ·
  <a href="#关注-tokiquantlab">关注我</a>
</p>

**Toki Digital Human Studio** 是 [TokiQuantLab](https://github.com/TokiQuantLab) 开发的开源**本地数字人口播工具**。它用 VoxCPM2 克隆声音、朗读文稿，再用 HeyGem 让视频里的人物对上口型。你可以直接下载 MP4 成片，也可以只导出 WAV 配音，或用已有录音驱动数字人。

<p align="center">
  <a href="./docs/images/workbench.png">
    <picture>
      <source media="(max-width: 600px)" srcset="./docs/images/workbench-mobile.png">
      <img src="./docs/images/workbench.png" alt="Toki 数字人工作室的文本转视频界面，左侧选择数字人、声音并填写口播文稿，右侧预览成片和查看最近任务" width="100%">
    </picture>
  </a>
  <br><sub>工作台实际截图，使用虚构档案和插画头像，画面停在提交前。<a href="./docs/images/workbench.png">桌面原图</a> · <a href="./docs/images/workbench-mobile.png">手机原图</a></sub>
</p>

## 安装与快速上手

在有 **NVIDIA 显卡** 的电脑上运行服务。推荐 Windows 11 + WSL2 或 Ubuntu 24.04 x86_64，建议至少 12 GiB 显存、80 GiB 可用磁盘空间。首次安装需要联网。已有工作站的 Mac 用户可直接看[远程创作](#在-mac-上创作)。

### Windows

1. 安装 NVIDIA 驱动，[下载工作室 ZIP](https://github.com/TokiQuantLab/toki-digital-human/releases/latest/download/toki-digital-human.zip)，完整解压后双击 **`Install.cmd`**。
2. 按提示准备 Ubuntu 24.04 和 Docker。如果系统要求重启，重启后先打开 Ubuntu 创建 Linux 账户，再运行一次安装器。
3. 保持启动窗口开启，进入[本地工作台](http://127.0.0.1:7860/)。以后双击 **`Start.cmd`** 启动。无法打开时先运行 **`Check.cmd`**。

[安装与维护](./docs/INSTALL.md) 介绍了数据盘选择、驱动、断点续传和迁移。[版本记录与校验值](https://github.com/TokiQuantLab/toki-digital-human/releases)

### Ubuntu

```bash
git clone https://github.com/TokiQuantLab/toki-digital-human.git
cd toki-digital-human
python3 -B installer/bootstrap.py plan
bash installer/prepare-ubuntu.sh
```

如果刚加入 Docker 用户组，请重新登录并回到项目目录，再执行安装命令。

```bash
python3 -B installer/bootstrap.py install --home "$HOME/DigitalHumanData" --open-browser
```

下次执行 `python3 -B installer/bootstrap.py start`。已有 Docker 的工作站请先核对 [GPU 容器环境](./docs/INSTALL.md#ubuntu-快速开始)。

## 第一条口播

只使用本人或已获授权的声音和视频。下面用「晨间旁白」和「小满 · 窗边工作室」演示怎样保存可复用的档案。

1. 打开 **我的声音**，录制或上传 2–60 秒的单人清晰录音，建议 5–30 秒。在 **录音逐字稿** 中照实写下这段录音说了什么，点击 **保存个人声音**。
2. 打开 **我的数字人**，上传光线稳定的单人正脸视频，建议 10–30 秒。把刚保存的声音设为默认声音，点击 **保存我的数字人**。

<p align="center">
  <a href="./docs/images/voice.png"><img src="./docs/images/voice.png" width="42%" alt="创建声音，填写晨间旁白名称、参考录音和对应的录音逐字稿"></a>
  <a href="./docs/images/avatar.png"><img src="./docs/images/avatar.png" width="48%" alt="创建数字人，为小满上传出镜视频并选择晨间旁白作为默认声音"></a>
  <br><sub><a href="./docs/images/voice.png">我的声音</a> · <a href="./docs/images/avatar.png">我的数字人</a> · 点击图片可放大</sub>
</p>

回到 **创作工作台**，选择 **我的档案 → 文本转视频**，选好数字人，把这次要说的内容粘贴到 **口播文稿**，点击 **生成数字人视频**。例如，试试图里的这段开场白。

> 天刚亮，第一班渡轮就靠岸了。今天，我们跟着码头上的第一辆单车，去看看这座城市醒来的样子。

配音通过检查后会自动合成视频，试听可选。在 **生成结果** 预览并下载 MP4，离开网页后可从 **最近任务** 找回。下一期只需选中同一档案、换掉文稿。

## 生成流程

<picture>
  <source media="(max-width: 600px)" srcset="./docs/images/flow-mobile.svg">
  <img src="./docs/images/flow.svg" width="100%" alt="文稿和声音经 VoxCPM2 配音、降噪和内容核对生成 WAV。出镜视频和 WAV 经 HeyGem 口型合成与音画检查生成 MP4。">
</picture>

| 工作台模式 | 准备素材 | 输出 | API 模式 |
| --- | --- | --- | --- |
| 文本转视频 | 文稿、数字人和声音 | MP4 和 WAV | `pipeline` |
| 仅生成语音 | 文稿和声音 | WAV | `tts` |
| 音频转视频 | 数字人和现成的 WAV | MP4 | `video` |

工作台通过 FastAPI 提供接口。向 `POST /api/jobs` 提交任务，用 `GET /api/jobs/{job_id}` 查看进度和可下载的文件。[请求示例、任务状态与访问配置](./REMOTE-GUIDE.md#文本生成视频)

## 在 Mac 上创作

Mac 可以写稿、提交任务、下载成片，推理由局域网里的 NVIDIA 工作站完成。先在工作站配置 [HTTPS 入口](./REMOTE-GUIDE.md)，再按 [Mac 客户端说明](./mac-client/README.md) 安装并验证连接。以下命令从项目根目录执行，选用已关联默认声音的数字人。

```bash
cd mac-client
.venv/bin/python client.py avatars
printf '数字人 ID  '
read -r AVATAR
.venv/bin/python client.py generate --avatar "$AVATAR" \
  --text "天刚亮，第一班渡轮就靠岸了。" \
  --out-dir "$HOME/Movies/DigitalHuman"
```

## 常见问题

### 每次换稿都要重新训练声音和形象吗？

不需要。工作室会复用保存的参考录音、录音逐字稿和出镜视频。只用一次的素材可以选择 **临时上传**。只做配音时选择 **仅生成语音**，无需准备出镜视频。

### 能直接用录好的旁白吗？

可以。选择 **音频转视频**，指定数字人并上传 WAV，工作室直接根据这段音频合成口型。如果想让工作室配音，选好已保存的声音后，可以在 **口播风格** 中填写「像清晨的电台主持人，语速稍慢」。风格提示限单行 120 个字符，不加括号。

### 长稿怎么处理？任务提示需要复核怎么办？

单次文稿最多 20,000 个字符。服务按句末分段，每段最多 500 个字符。超长单句请补上句号、问号或感叹号。若任务提示需要复核，先试听保留的配音，查看任务日志，再核对文稿和参考录音。

### 录音和视频存在哪里？

服务默认只监听本机。个人档案、作品与临时文件保存在运行服务的工作站上，和源码分开。使用 Mac 客户端时，素材会经局域网传给你配置的工作站。[数据位置与安装说明](./docs/INSTALL.md#安装前)

## 模型与许可

语音合成使用 [VoxCPM2](https://github.com/OpenBMB/VoxCPM)，降噪使用 [MossFormer2](https://huggingface.co/alibabasglab/MossFormer2_SE_48K)，口型合成使用 [HeyGem / Duix-Avatar](https://github.com/duixcom/Duix-Avatar)。

安装器按[固定清单](./installer/models.lock.json)下载 7 组模型和配置，约 10.63 GiB，支持续传和 SHA-256 校验。Docker 按摘要拉取[视频引擎](./compose.yaml)，镜像层下载约 4.66 GiB。源码包不含模型权重、容器镜像、个人档案或访问凭据。

本项目的原创代码由 Toki 以 [MIT 许可证](./LICENSE) 发布。第三方模型、镜像及依赖各自适用上游条款。[模型来源](./docs/INSTALL.md#下载复用和检查) · [代码结构与测试](./CONTRIBUTING.md) · [引用本项目](./CITATION.cff)

<picture>
  <source media="(max-width: 600px)" srcset="./docs/images/skyline-mobile.png">
  <img src="./docs/images/skyline.png" alt="像素夜城，列车驶过落日和电影灯牌" width="100%">
</picture>

## 联系作者

如果这个工作室帮你做出了第一条口播，欢迎点亮一颗 Star。遇到安装或生成问题，可以在 [Issues](https://github.com/TokiQuantLab/toki-digital-human/issues) 留下系统版本、显卡型号和已脱敏的错误信息。请勿上传个人音视频、连接凭据或证书。

**邮箱** · [toki.lai@outlook.com](mailto:toki.lai@outlook.com) · 微信交流与合作可扫描下方二维码。

<p><a href="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/wechat-qr.png"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/wechat-qr.png" alt="TokiQuantLab 作者公开微信二维码，点击查看原图" width="220"></a></p>

## 其他项目

- [Toki Finance Daily · 财经日报](https://github.com/TokiQuantLab/toki-finance-daily) 把新闻、财经日历和市场数据整理成日报长图与可追溯来源的研究网页。
- [TokiQuantLab EA · MT5 交易助手](https://github.com/TokiQuantLab/toki-mt5-trading-assistant) 在 MT5 图表上画出交易区间，预览批量挂单与持仓风险，提供对冲模式模拟账户体验版。

## 关注 TokiQuantLab

<p align="center">
  <kbd><a href="https://space.bilibili.com/3747569207347394" title="哔哩哔哩 · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/bilibili.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;哔哩哔哩</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.douyin.com/user/MS4wLjABAAAAow_MNvMKcLRH-HYJAa6gq2dOIw-Liuk1AJFRV6nOzZA" title="抖音 · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/douyin.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;抖音</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.kuaishou.com/profile/3x9zh9ybd2se929" title="快手 · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/kuaishou.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;快手</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.xiaohongshu.com/user/profile/6ac60af20000000013031001" title="小红书 · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/xiaohongshu.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;小红书</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://weibo.com/u/9160987478" title="微博 · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/weibo.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;微博</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.zhihu.com/people/zhicdn9do2q" title="知乎 · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/zhihu.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;知乎</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.toutiao.com/c/user/1958695689532571/" title="今日头条 · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/toutiao.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;今日头条</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://author.baidu.com/home?app_id=1878384603898302" title="百家号 · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/baijiahao.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;百家号</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/weixin-video.jpg" title="视频号 · 打开微信关注码"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/channels.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;视频号</a></kbd>&#8288;&nbsp;&nbsp;&nbsp;&nbsp;&#8288;<kbd><a href="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/weixin-official.jpg" title="微信公众号 · 打开微信关注码"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/weixin.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;公众号</a></kbd>
</p>

<p align="center">
  <kbd><a href="https://www.youtube.com/channel/UCK9r6sMiiBGEtDs6uxThi6Q/" title="YouTube · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/youtube.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;YouTube</a></kbd> &nbsp;
  <kbd><a href="https://www.tiktok.com/@tokiquantlab" title="TikTok · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/tiktok.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;TikTok</a></kbd> &nbsp;
  <kbd><a href="https://x.com/TokiQuantLab" title="X · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/x.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;X</a></kbd> &nbsp;
  <kbd><a href="https://www.instagram.com/tokiquantlab2/" title="Instagram · @tokiquantlab2"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/instagram.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;Instagram</a></kbd> &nbsp;
  <kbd><a href="https://www.threads.com/@tokiquantlab2" title="Threads · @tokiquantlab2"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/threads.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;Threads</a></kbd> &nbsp;
  <kbd><a href="https://www.facebook.com/tokiquantlab2/" title="Facebook · @tokiquantlab2"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/facebook.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;Facebook</a></kbd> &nbsp;
  <kbd><a href="https://www.linkedin.com/in/tokiquantlab/" title="LinkedIn · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/linkedin.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;LinkedIn</a></kbd> &nbsp;
  <kbd><a href="https://substack.com/@tokiquantlab" title="Substack · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/substack.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;Substack</a></kbd> &nbsp;
  <kbd><a href="https://blog.csdn.net/TokiQuantLab" title="CSDN · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/csdn.svg" alt="" width="18" height="18" align="absmiddle">&nbsp;CSDN</a></kbd>
</p>
