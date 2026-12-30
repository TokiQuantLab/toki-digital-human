# 在 Mac 上创作

服务器按项目的 REMOTE-GUIDE.md 启用 HTTPS 后，在此目录准备服务器独立生成的 credentials.env 和已核实的 digital-human-ca.crt。口令和证书不会随代码下载，不能上传仓库。需要 Python 3.10 或更高版本。打开终端，进入客户端目录。

```bash
sh install-mac.sh
.venv/bin/python client.py health
.venv/bin/python client.py config
.venv/bin/python client.py voices
.venv/bin/python client.py avatars
```

使用自己的素材创建档案。reference.txt 是对录音内容的准确逐字稿，使用 UTF-8。以下示例采用 zsh 或 bash。

```bash
.venv/bin/python client.py voice create --name "我的声音" --audio ./reference.wav --transcript-file ./reference.txt
printf '刚才返回的声音 ID  '
read -r VOICE
.venv/bin/python client.py avatar create --name "工作室" --video ./template.mp4 --default-voice "$VOICE"
printf '刚才返回的数字人 ID  '
read -r AVATAR
```

平时只要准备 script.txt，复用已保存的数字人和默认声音即可。--out-dir 会等待任务完成并下载到指定目录。

```bash
.venv/bin/python client.py generate --avatar "$AVATAR" --text-file ./script.txt --out-dir "$HOME/Movies/DigitalHuman"
.venv/bin/python client.py tts --voice "$VOICE" --style-prompt "轻松自然" --text "今天我们去海边走走。" --out-dir "$HOME/Movies/DigitalHuman"
.venv/bin/python client.py drive --avatar "$AVATAR" --audio ./finished.wav --out-dir "$HOME/Movies/DigitalHuman"
```

另开终端后，可通过 voices 和 avatars 查询并重新设置 VOICE、AVATAR。已有任务可用 jobs 查询，watch 等待，download 下载。以下命令可以继续接收一条已有任务的结果。

```bash
.venv/bin/python client.py jobs
printf '任务 ID  '
read -r JOB
.venv/bin/python client.py watch "$JOB" --out-dir "$HOME/Movies/DigitalHuman"
```

更多参数见 `client.py --help` 和各子命令的 --help。请让其他工具调用此客户端，保留受信任的 HTTPS 校验。不要让工具打印、上传或代填密钥到公开文件。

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
