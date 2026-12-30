<p align="center">
  <img src="./static/logo.png" alt="TokiQuantLab" width="68">
</p>

<h1 align="center">Toki Digital Human Studio</h1>

<p align="center"><a href="./README.md" lang="zh-CN">简体中文</a> · <strong>English</strong></p>

<p align="center"><strong>Record your voice and a short video once. Turn each new script into a talking-head video on your own hardware.</strong></p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#your-first-video">First video</a> ·
  <a href="#how-it-works">Workflow</a> ·
  <a href="#work-from-a-mac">Mac client</a> ·
  <a href="./REMOTE-GUIDE.md">API</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="#contact">Contact</a> ·
  <a href="#follow-tokiquantlab">Follow</a>
</p>

**Toki Digital Human Studio** (Toki 数字人工作室) is an open-source, self-hosted **talking-head video generator** by [TokiQuantLab](https://github.com/TokiQuantLab). VoxCPM2 reads a script in your reference voice. HeyGem syncs the lips in your video to that speech. Download the MP4, export just the WAV narration, or use audio you already recorded.

<p align="center">
  <a href="./docs/images/workbench.png">
    <picture>
      <source media="(max-width: 600px)" srcset="./docs/images/workbench-mobile.png">
      <img src="./docs/images/workbench.png" alt="Toki Digital Human Studio with an avatar, voice and script selected, alongside the video preview and recent jobs" width="100%">
    </picture>
  </a>
  <br><sub>The Chinese web interface before submission, using fictional profiles and an illustrated avatar. <a href="./docs/images/workbench.png">Desktop</a> · <a href="./docs/images/workbench-mobile.png">Mobile</a></sub>
</p>

## Quick start

Run the service on an **NVIDIA GPU** workstation with Windows 11 and WSL2 or Ubuntu 24.04 x86_64. We recommend at least 12 GiB of VRAM and 80 GiB of free disk space. The first install needs internet access. If your server is ready, you can [work from a Mac](#work-from-a-mac).

### Windows

1. Install the NVIDIA driver. [Download the studio ZIP](https://github.com/TokiQuantLab/toki-digital-human/releases/latest/download/toki-digital-human.zip), extract it, and double-click **`Install.cmd`**.
2. Follow the prompts to set up Ubuntu 24.04 and Docker. If Windows asks you to restart, open Ubuntu after reboot, create your Linux account, and run the installer again.
3. Keep the terminal open and go to the [local studio](http://127.0.0.1:7860/). Use **`Start.cmd`** for later sessions and **`Check.cmd`** for diagnostics.

If drive E is mounted, the installer prefers a new `DigitalHumanData` folder there. To choose a different drive, set `$env:DH_DATA = 'F:\StudioData'` in PowerShell and run `.\Install.cmd` in that session. Keep the data folder separate from your checkout. [Releases and checksums](https://github.com/TokiQuantLab/toki-digital-human/releases)

### Ubuntu

```bash
git clone https://github.com/TokiQuantLab/toki-digital-human.git
cd toki-digital-human
python3 -B installer/bootstrap.py plan
bash installer/prepare-ubuntu.sh
```

If you just joined the Docker group, sign out and back in, then return to the project directory before running the next command.

```bash
python3 -B installer/bootstrap.py install --home "$HOME/DigitalHumanData" --open-browser
```

For later sessions, run `python3 -B installer/bootstrap.py start`. The Linux service uses Python 3.12, Docker Engine, Compose v2 and the NVIDIA Container Toolkit. If Docker is already installed, check GPU support and local socket access first. [Installation guide in Chinese](./docs/INSTALL.md#ubuntu-快速开始)

## Your first video

Only use voices and footage you own or have permission to use. The interface is in Chinese. The labels below match the controls on screen.

1. Open **我的声音** (Voices). Record or upload 2–60 seconds of clear speech from one person, ideally 5–30 seconds. Type exactly what the speaker said in **录音逐字稿** and select **保存个人声音** (Save voice).
2. Open **我的数字人** (Avatars). Upload a well-lit, front-facing clip of one person, ideally 10–30 seconds. Choose the saved voice as the default and select **保存我的数字人** (Save avatar).

<p align="center">
  <a href="./docs/images/voice.png"><img src="./docs/images/voice.png" width="42%" alt="Voice profile form with a recording control and a field for the verbatim transcript"></a>
  <a href="./docs/images/avatar.png"><img src="./docs/images/avatar.png" width="48%" alt="Avatar profile form with a video upload field and the saved voice selected as the default"></a>
  <br><sub><a href="./docs/images/voice.png">Voice profile</a> · <a href="./docs/images/avatar.png">Avatar profile</a> · Select either screenshot to enlarge it.</sub>
</p>

Return to **创作工作台** (Studio). Select **我的档案 → 文本转视频** (My profiles → Text to video), choose the avatar, paste new lines into **口播文稿** (Script), then select **生成数字人视频** (Generate). Try this short opening.

> The first ferry is pulling in just after sunrise. Let's follow the first bicycle off the pier and see how the city wakes up.

Video rendering starts once the audio passes its checks. Listening first is optional. Preview and download the MP4 under **生成结果** (Results) or reopen the job in **最近任务** (Recent jobs). For the next episode, choose the same profile and replace the script.

## How it works

<picture>
  <source media="(max-width: 600px)" srcset="./docs/images/flow-mobile.svg">
  <img src="./docs/images/flow.svg" width="100%" alt="VoxCPM2 synthesizes a WAV from text and a reference voice. After noise reduction and speech checks, HeyGem syncs the video to the WAV. The studio checks audio and video timing and delivers an MP4.">
</picture>

| Mode | Inputs | Output | API mode |
| --- | --- | --- | --- |
| Text to video | Script, avatar and voice | MP4 and WAV | `pipeline` |
| Speech only | Script and voice | WAV | `tts` |
| Audio to video | Avatar and an existing WAV | MP4 | `video` |

The FastAPI service accepts jobs at `POST /api/jobs`. Use `GET /api/jobs/{job_id}` to check progress and find available downloads. [API requests, status and access setup in Chinese](./REMOTE-GUIDE.md#文本生成视频)

## Work from a Mac

The Mac client submits scripts and downloads completed videos. Your NVIDIA workstation runs inference. Set up [LAN HTTPS](./REMOTE-GUIDE.md) on the workstation, then follow the [Mac client guide](./mac-client/README.md) to install and verify the connection. Both guides are in Chinese.

Run the following from the repository root. Enter the ID of an avatar that has a default voice.

```bash
cd mac-client
.venv/bin/python client.py avatars
printf 'Avatar ID  '
read -r AVATAR
.venv/bin/python client.py generate --avatar "$AVATAR" \
  --text "The first ferry is pulling in just after sunrise." \
  --out-dir "$HOME/Movies/DigitalHuman"
```

## FAQ

### Do I need to train a voice or an avatar for each script?

No. The studio reuses the saved recording, transcript and video clip. For a one-off job, choose **临时上传** (Temporary upload). Select **仅生成语音** (Speech only) if you only need narration. It requires no video.

### Can I use my own narration?

Yes. Choose **音频转视频** (Audio to video), select an avatar and upload a WAV. The studio uses your recording for lip sync. When generating speech from a script with a saved voice, you can set **口播风格** (Speaking style) to “Calm morning radio host, speaking slowly”. Keep the prompt on one line, up to 120 characters, without parentheses.

### How long can a script be? What if a job needs review?

Scripts can contain up to 20,000 characters. The service splits them at sentence boundaries into segments of up to 500 characters. Break up longer sentences with terminal punctuation. If the job needs review, listen to the retained audio and check the job log before revising your script or recording.

### Where do recordings and videos go?

The default service listens on localhost. Profiles, output files and temporary render data live on the workstation, outside the source directory. A Mac client sends input over the LAN to your configured workstation. [Storage locations in Chinese](./docs/INSTALL.md#安装前)

## Models and license

The studio uses [VoxCPM2](https://github.com/OpenBMB/VoxCPM) for voice cloning and text-to-speech, [MossFormer2](https://huggingface.co/alibabasglab/MossFormer2_SE_48K) for noise reduction and [HeyGem / Duix-Avatar](https://github.com/duixcom/Duix-Avatar) for lip sync.

The installer fetches seven model and configuration groups from a [pinned manifest](./installer/models.lock.json), about 10.63 GiB. It resumes interrupted downloads and verifies SHA-256 checksums. Docker pulls the [video engine](./compose.yaml) by digest, about 4.66 GiB of compressed layers. The source package excludes weights, container images, personal profiles and credentials.

Toki releases the original project code under the [MIT License](./LICENSE). Third-party models, container images and dependencies retain their own terms. [Model sources](./docs/INSTALL.md#下载复用和检查) · [Architecture and tests](./CONTRIBUTING.md) · [Cite this software](./CITATION.cff)

<picture>
  <source media="(max-width: 600px)" srcset="./docs/images/skyline-mobile.png">
  <img src="./docs/images/skyline.png" alt="A pixel train crosses the skyline below the setting sun and a cinema sign" width="100%">
</picture>

## Contact

If the studio helped you make your first video, consider giving it a star. For help with installation or rendering, [open an issue](https://github.com/TokiQuantLab/toki-digital-human/issues) with your OS version, GPU model and a redacted error message. Keep personal recordings, credentials and certificates private.

**Email** · [toki.lai@outlook.com](mailto:toki.lai@outlook.com) · Scan the code below to reach me on WeChat.

<p><a href="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/wechat-qr.png"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/wechat-qr.png" alt="TokiQuantLab public WeChat contact QR code, select to view full size" width="220"></a></p>

## Related projects

- [Toki Finance Daily](https://github.com/TokiQuantLab/toki-finance-daily) turns financial news, an economic calendar and market data into a daily briefing image and a research page with source links.
- [TokiQuantLab EA](https://github.com/TokiQuantLab/toki-mt5-trading-assistant) provides chart tools, batch orders and risk management in MetaTrader 5, with a demo for hedging-mode demo accounts.

## Follow TokiQuantLab

<p align="center">
  <kbd><a href="https://space.bilibili.com/3747569207347394" title="Bilibili · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/bilibili.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Bilibili</a></kbd>&nbsp;
  <kbd><a href="https://www.douyin.com/user/MS4wLjABAAAAow_MNvMKcLRH-HYJAa6gq2dOIw-Liuk1AJFRV6nOzZA" title="Douyin · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/douyin.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Douyin</a></kbd>&nbsp;
  <kbd><a href="https://www.kuaishou.com/profile/3x9zh9ybd2se929" title="Kuaishou · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/kuaishou.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Kuaishou</a></kbd>&nbsp;
  <kbd><a href="https://www.xiaohongshu.com/user/profile/6ac60af20000000013031001" title="Xiaohongshu · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/xiaohongshu.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;RedNote</a></kbd>&nbsp;
  <kbd><a href="https://weibo.com/u/9160987478" title="Weibo · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/weibo.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Weibo</a></kbd>&nbsp;
  <kbd><a href="https://www.zhihu.com/people/zhicdn9do2q" title="Zhihu · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/zhihu.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Zhihu</a></kbd>&nbsp;
  <kbd><a href="https://www.toutiao.com/c/user/1958695689532571/" title="Toutiao · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/toutiao.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Toutiao</a></kbd>&nbsp;
  <kbd><a href="https://author.baidu.com/home?app_id=1878384603898302" title="Baijiahao · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/baijiahao.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Baijiahao</a></kbd>&nbsp;
  <kbd><a href="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/weixin-video.jpg" title="WeChat Channels · Open QR code to follow on WeChat"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/channels.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;WeChat Channels</a></kbd>&nbsp;
  <kbd><a href="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/weixin-official.jpg" title="WeChat Official Account · Open QR code to follow on WeChat"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/weixin.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;WeChat</a></kbd>
</p>

<p align="center">
  <kbd><a href="https://www.youtube.com/channel/UCK9r6sMiiBGEtDs6uxThi6Q/" title="YouTube · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/youtube.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;YouTube</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.tiktok.com/@tokiquantlab" title="TikTok · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/tiktok.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;TikTok</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://x.com/TokiQuantLab" title="X · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/x.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;X</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.instagram.com/tokiquantlab2/" title="Instagram · @tokiquantlab2"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/instagram.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Instagram</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.threads.com/@tokiquantlab2" title="Threads · @tokiquantlab2"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/threads.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Threads</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.facebook.com/tokiquantlab2/" title="Facebook · @tokiquantlab2"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/facebook.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Facebook</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://www.linkedin.com/in/tokiquantlab/" title="LinkedIn · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/linkedin.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;LinkedIn</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://substack.com/@tokiquantlab" title="Substack · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/substack.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;Substack</a></kbd> &nbsp;&nbsp;
  <kbd><a href="https://blog.csdn.net/TokiQuantLab" title="CSDN · TokiQuantLab"><img src="https://raw.githubusercontent.com/TokiQuantLab/TokiQuantLab/main/assets/social/csdn.svg" alt="" width="17" height="17" align="absmiddle">&nbsp;CSDN</a></kbd>
</p>
