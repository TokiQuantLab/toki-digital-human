"""Optional HTTPS gateway. Invoke from the same Ubuntu account as the launcher."""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

import doctor
from paths import WINDOWS_PS, owned, resolve_home, runtime, validate_location, write_atomic


def address(value):
    ip = ipaddress.IPv4Address(value)
    if not any(ip in ipaddress.ip_network((n,b)) for n,b in
               ((0x0A000000,8),(0xAC100000,12),(0xC0A80000,16))):
        raise ValueError("需要服务器在局域网内的私网 IPv4 地址")
    return str(ip)


def caddyfile(ip, storage, nonce):
    ip = address(ip)
    if any(c in storage for c in '"\r\n{}') or not nonce.replace("_","").replace("-","").isalnum():
        raise ValueError("网关配置中存在异常字符")
    return """{
    admin off
    persist_config off
    auto_https disable_redirects
    skip_install_trust
    storage file_system {
        root "STORAGE_PATH"
    }
    servers {
        protocols h1 h2
    }
}
https://LAN_ADDRESS:8443 {
    bind LAN_ADDRESS
    tls internal
    header {
        X-Content-Type-Options nosniff
        Referrer-Policy same-origin
        X-Frame-Options DENY
        Permissions-Policy "camera=(), geolocation=(), microphone=(self)"
        Cache-Control "private, no-store"
    }
    reverse_proxy 127.0.0.1:7860 {
        header_up Host {http.request.hostport}
        header_up X-Digital-Human-Gateway PRIVATE_NONCE
    }
}
""".replace("LAN_ADDRESS",ip).replace("PRIVATE_NONCE",nonce).replace("STORAGE_PATH",storage)


def settings(private,ip,rotate):
    auth = private/"remote-auth.json"
    credentials = private/"credentials.env"
    if (auth.exists() or credentials.exists()) and not rotate:
        if not (auth.is_file() and credentials.is_file()):
            raise ValueError("凭据不完整，需要显式轮换。")
        previous = json.loads(auth.read_text(encoding="utf8"))
        token = next((s.split("=",1)[1] for s in credentials.read_text(encoding="utf8").splitlines()
                      if s.startswith("DIGITAL_HUMAN_TOKEN=")), "")
        if not token or hashlib.sha256(token.encode()).hexdigest()!=previous["access_token_sha256"]:
            raise ValueError("私有文件不一致，请先检查并显式轮换。")
    else:
        previous = {}
        token = secrets.token_urlsafe(32)
    host = f"{address(ip)}:8443"
    payload = {"allowed_hosts":[host],"allowed_origins":["https://"+host],
               "access_token_sha256":hashlib.sha256(token.encode()).hexdigest(),
               "cookie_secret":previous.get("cookie_secret") or secrets.token_hex(32),
               "gateway_token":previous.get("gateway_token") or secrets.token_urlsafe(48)}
    client = (f"DIGITAL_HUMAN_URL=https://{host}\nDIGITAL_HUMAN_TOKEN={token}\n"
              "DIGITAL_HUMAN_CA=./digital-human-ca.crt\n")
    return payload, client


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--home")
    p.add_argument("--server-ip",type=address,required=True)
    p.add_argument("--windows", action="store_true", help="从 WSL 调用 Windows PATH 中的 caddy.exe")
    p.add_argument("--caddy", type=Path, help="可信的 Caddy 二进制文件绝对路径，Windows 程序使用 WSL 路径")
    p.add_argument("--rotate-token", action="store_true")
    args = p.parse_args()
    os.umask(0o077)
    home = resolve_home(args.home)
    validate_location(home)
    rt = runtime(home)
    if not owned(home) or not owned(rt):
        raise ValueError("请先完成本地安装")
    # No secrets are sent during discovery. Never point the gateway at another deployment.
    status = doctor.local_json("/api/config", timeout=240)
    if status.get("data_path") != str(home/"data/face2face"):
        raise ValueError("本地服务与当前安装的数据目录不一致")
    if status.get("active_job"):
        raise ValueError("请在没有进行中任务时配置入口")
    binary = args.caddy if args.caddy else shutil.which("caddy.exe" if args.windows else "caddy")
    if not binary or not Path(binary).is_absolute() or not Path(binary).is_file():
        raise ValueError("未找到 Caddy 2，请查看 REMOTE-GUIDE.md")
    private = rt/"private"
    private.mkdir(exist_ok=True, mode=0o700)
    private.chmod(0o700)
    if args.windows:
        directory = subprocess.check_output([str(WINDOWS_PS),"-NoProfile","-NonInteractive","-Command",
              "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
              "[Environment]::GetFolderPath('LocalApplicationData')"],encoding="utf8").strip()
        if not directory or not directory[1:3]==":\\":
            raise ValueError("无法确定 Windows 用户数据目录")
        storage = directory.replace("\\","/")+"/DigitalHumanLocal/caddy/"+rt.name
    else:
        storage = str(private/"caddy")
    config, credentials = settings(private,args.server_ip,args.rotate_token)
    data = caddyfile(args.server_ip,storage,config["gateway_token"]).encode()
    def call(command):
        return subprocess.run([binary,command,"--config","-","--adapter","caddyfile"],
                              input=data,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode
    if call("adapt"):
        raise RuntimeError("Caddy 不能识别网关配置，请检查版本")
    write_atomic(private/"credentials.env",credentials)
    write_atomic(private/"remote-auth.json",json.dumps(config)+"\n")
    print("私有连接文件（仅安全复制到本人的电脑）",private/"credentials.env")
    print("网关首次启动后，公开根证书位于",storage+"/pki/authorities/local/root.crt")
    print(f"启动 HTTPS 入口 https://{args.server_ip}:8443 ，按 Ctrl+C 停止。",flush=True)
    if call("run"):
        raise RuntimeError("网关启动失败。请检查网卡地址、8443 端口占用和存储目录权限。")


if __name__=="__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError,ValueError,KeyError,RuntimeError,subprocess.SubprocessError):
        sys.exit("网关未启动。请确认本机工作台空闲、地址和安装目录一致、凭据完整、Caddy 可用。")
