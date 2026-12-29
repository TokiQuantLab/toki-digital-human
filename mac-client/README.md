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
