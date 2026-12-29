# 局域网 HTTPS 与 API

默认工作台只监听本机。以下配置用于同一局域网内的 Mac 或其他创作工具，不会启用公网转发。入口使用服务器本机的私网 IPv4，客户端地址可以随 DHCP 变化。

## 启动入口

先启动工作台，等待本机就绪。Windows 使用者在 Windows 安装 [Caddy 2](https://caddyserver.com/download)，确保从同一 Ubuntu 账户可以运行 `caddy.exe version`。在 Windows 上用 ipconfig 查出实际局域网地址。在 Ubuntu 中进入源码目录，运行以下命令。原生 Linux 用户安装 Linux 版 Caddy，并去掉 --windows。

```bash
read -rp '服务器的局域网 IPv4 地址  ' SERVER_IP
python3 -B installer/lan.py --windows --server-ip "$SERVER_IP"
```

如果 WSL 没有继承 Windows PATH，请在命令末尾加上 --caddy，并提供可信 caddy.exe 的 WSL 绝对路径。带空格的路径用双引号包围。

入口以前台进程运行，保持这个窗口开启。需要其他设备连接时，仅在服务器的受信任局域网接口允许 Caddy 的 TCP 8443。请保留 7860 和 8383 的本机绑定。使用新安装器时不需要向路由器添加任何端口映射。

第一次启动会提示两个本地文件位置。Linux 私有目录下的 credentials.env 包含访问口令，只通过安全渠道传给自己的工作机。Windows 上可用 Ubuntu 文件管理入口访问该目录。另一项 root.crt 是 Caddy 首次签发证书时生成的公开根证书。将其复制到 Mac 客户端目录并命名为 digital-human-ca.crt。不得复制根私钥、整个 Caddy 目录或 remote-auth.json。确认两端根证书 SHA-256 一致再使用。浏览器访问时须在本人设备上核对并信任该 CA。命令行客户端直接使用指定文件做证书验证。

- 入口地址为 credentials.env 中的 DIGITAL_HUMAN_URL。浏览器登录使用 DIGITAL_HUMAN_TOKEN 值，默认 12 小时，勾选保持登录为 30 天，退出撤销当前会话。
- 服务地址改变时停止此入口，换新地址重新运行，再同步客户端配置。需要换密钥时等任务结束，停止该入口，使用同一命令加 --rotate-token。旧密钥和旧会话会失效。更新所有受信任客户端。
- 访问程序使用 Authorization 请求头，格式为 Bearer 加空格再加令牌。不要把令牌放到 URL、截图、命令历史、仓库或客户端分发 ZIP。浏览器请求保留同源 Origin 或 Referer 校验。
- 客户端工具包可从已认证的 /remote/client-kit.zip 下载，网页源码包为 /remote/web-source.zip。两者都不带证书或凭据。当前接口文档可从 /remote/guide 和 /openapi.json 获取。

## 文本生成视频

先在工作台保存声音和形象，也可以按 Mac 客户端目录里的 README.md 建档。以下 Python 代码在 Mac 客户端目录内执行，由客户端读取本机私有配置并检查 HTTPS 证书。

```python
from client import DigitalHumanClient, load_settings

client = DigitalHumanClient(load_settings())
print(client.json("GET", "/api/health"))
avatar = input("数字人 ID  ").strip()
job = client.json("POST", "/api/jobs", data={
    "mode": "pipeline",
    "avatar_id": avatar,
    "text": "今天我们去海边走走。",
    "style_prompt": "自然亲切，像在和朋友聊天",
})
print(job["id"])
```

示例使用该形象的默认声音。可传 voice_id 改用其他声音。提交成功后保存任务 ID，轮询 GET /api/jobs/{id}。若提交连接超时，先检查任务列表，避免重复提交。任务进行时语音可先试听，正常情况会自动合成视频。若质检未通过，请查阅任务详情与日志，根据实际问题修改文案或参考录音。

| 接口 | 用途 |
| --- | --- |
| GET /api/health、GET /api/config | 查看任务占用、模型基本状态、支持的参数和能力 |
| GET /api/voices、GET /api/avatars | 查询声音和形象 |
| POST /api/voices | 以 multipart/form-data 提交 name、audio、transcript |
| POST /api/avatars | 提交 name、video，可选 default_voice_id |
| POST /api/jobs | 提交表单，支持 tts、pipeline、video |
| GET /api/jobs | 最近任务 |
| GET /api/jobs/{id}、GET /api/jobs/{id}/logs | 状态、可下载文件、诊断信息 |
| GET /api/jobs/{id}/files/{kind} | 按该任务实际返回的文件类型下载。常见值有 audio、video |

### 合成参数

- tts 只生成配音。pipeline 使用文字和形象合成视频。video 使用形象和已录制的 WAV。上传文件用 multipart/form-data。临时视频用 video 字段，临时参考录音用 reference_audio，对应逐字稿用 prompt_text。
- text 只写朗读正文，英文直接写英文。上限和服务端分段规则以 GET /api/config 为准。不要把提示词拼接进正文。
- 可选 style_prompt 使用最多 120 字符的单行自然语言，不带括号或控制字符。使用声音档案时 tts_conditioning=auto 会在有风格要求时采用 reference_only。风格与高保真续读 reference_plus_continuation、临时录音逐字稿及旧配音复用不能同时使用。留空沿用默认配音策略。
- 可以使用 source_audio_job_id 复用已有音频，不能借此换词或更换声音。使用 mode=video 复用已有配音制作视频时仍须选择数字人或提供模板。
- 401 通常需要更新凭据，403 请核对入口地址和浏览器来源，409 常见于有活动任务或素材版本不匹配。以实际响应的 detail 为准。

视频引擎按需启动。音频阶段或任务完成后为节省显存而停止视频容器属于正常情况。
