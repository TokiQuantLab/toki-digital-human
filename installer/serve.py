"""Started only by bootstrap.py with a checked, isolated environment."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import doctor
from paths import PROJECT


def announce(server, failed):
    while not server.started:
        if server.should_exit:
            return
        time.sleep(.25)
    try:
        result = doctor.local_json("/api/health", timeout=10)
        if not result.get("ok") or not result.get("model_ready"):
            raise ValueError("模型未就绪")
    except Exception as exc:
        print("本地自检未通过", type(exc).__name__, file=sys.stderr, flush=True)
        failed.set()
        server.should_exit = True
        return
    url = "http://127.0.0.1:7860/"
    print(f"\n工作台已就绪  {url}\n请保持窗口开启。任务结束后可按 Ctrl+C 退出。", flush=True)
    if "--open-browser" in sys.argv:
        try:
            explorer = Path("/mnt/c/Windows/explorer.exe")
            if os.environ.get("WSL_DISTRO_NAME") and explorer.is_file():
                subprocess.Popen([str(explorer), url], start_new_session=True)
            elif os.environ.get("DISPLAY"):
                import webbrowser
                webbrowser.open(url)
        except OSError:
            print("请手动打开上方地址。", flush=True)


def run_server(server, failed):
    try:
        server.run()
    except KeyboardInterrupt:
        # Uvicorn propagates SIGINT again after its graceful shutdown.
        if not server.started or not server.should_exit:
            raise SystemExit(130) from None
    if failed.is_set() or not server.started:
        raise SystemExit(2)


def main():
    sys.path.insert(0,str(PROJECT))
    import uvicorn
    from app import app
    try:
        subprocess.run([sys.executable, "-B", "render_gc.py", "--apply-offline"],
                       cwd=PROJECT,timeout=15,check=True)
    except (OSError,subprocess.SubprocessError):
        print("渲染临时文件检查已推迟，未影响启动。")
    config = uvicorn.Config(app,host="127.0.0.1",port=7860,proxy_headers=False,access_log=False)
    server = uvicorn.Server(config)
    failed = threading.Event()
    threading.Thread(target=announce,args=(server,failed),daemon=True).start()
    run_server(server, failed)


if __name__ == "__main__":
    main()
