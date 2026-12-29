"""Install and run one private, local digital-human instance on Ubuntu 24.04."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import doctor
import models
import packages
from paths import (CONFIG, PROJECT, IMAGE, claim, environment, owned, resolve_home,
                   runtime, validate_location, write_atomic, wsl_volume)

GIB = 1024**3


@contextlib.contextmanager
def exclusive(rt):
    import fcntl
    path = models.checked_path(rt, "setup.lock")
    with path.open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("另一个安装或服务实例正在运行") from None
        # Inherit the lock when replacing this process with serve.py.
        os.set_inheritable(file.fileno(), True)
        yield


def space(home, rt, rows, env, full):
    files = [models.checked_path(home, r["relative"]) for r in rows]
    remaining = 0
    for row, path in zip(rows, files):
        if not path.is_file():
            part = models.checked_path(home, row["relative"]+"."+row["sha256"][:12]+".part")
            remaining += row["bytes"] - min(row["bytes"], part.stat().st_size if part.exists() else 0)
    needs = [(home, remaining + 2*GIB)]
    if full:
        if not all(packages.ready(rt,g) for g in packages.GROUPS):
            needs.append((rt, 22*GIB))
        if not doctor.probe(["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE], env):
            docker_path = doctor.probe(["docker", "info", "--format", "{{.DockerRootDir}}"], env)
            needs.append((Path(docker_path or "/var/lib/docker"), 24*GIB))
    by_device = {}
    backing = wsl_volume()
    if os.environ.get("WSL_DISTRO_NAME") and not backing:
        print("无法自动识别 WSL 虚拟磁盘所在分区，请同时核对 Windows 的物理可用空间。")
    linux_device = Path("/").stat().st_dev
    for base, required in needs:
        p = base
        while not p.exists():
            p = p.parent
        device = p.stat().st_dev
        item = by_device.setdefault(device, [p,0])
        item[1] += required
        if backing and device == linux_device and backing.stat().st_dev != device:
            volume = by_device.setdefault(backing.stat().st_dev, [backing,0])
            volume[0] = backing
            volume[1] += required
    for base, required in by_device.values():
        free = shutil.disk_usage(base).free
        print(f"  {base}  可用 {free/GIB:.1f} GiB，本次预留 {required/GIB:.1f} GiB")
        if free < required:
            raise RuntimeError("空间不足。WSL 虚拟盘还要确认 Windows 所在分区实际可用空间。")


def export_clients(home):
    groups = {
        "DigitalHuman-MacBook.zip": {
            **{name: "mac-client/"+name for name in ("README.md","requirements.txt","client.py","install-mac.sh")},
            "REMOTE-GUIDE.md": "REMOTE-GUIDE.md"},
        "DigitalHuman-WebSource.zip": {
            "static/"+name:"static/"+name for name in ("index.html","brand.css","logo.png","remote-login.html")}
    }
    for name, files in groups.items():
        target = models.checked_path(home, "remote-access/"+name)
        part = models.checked_path(home, "remote-access/"+name+".new")
        target.parent.mkdir(parents=True,exist_ok=True)
        with zipfile.ZipFile(part,"w",compression=zipfile.ZIP_DEFLATED) as archive:
            for arc, rel in files.items():
                source = PROJECT/rel
                if source.resolve() != source or not source.is_file():
                    raise RuntimeError("客户端源文件异常")
                archive.write(source,arc)
        part.replace(target)


def basic_model_check(home, rows):
    for row in rows:
        p = models.checked_path(home,row["relative"])
        if not p.is_file() or p.stat().st_size != row["bytes"]:
            raise RuntimeError(f"模型缺失或不完整 {row['relative']}，请重新运行安装。")
    if not (home/"models/speech-analysis/provenance.json").is_file():
        raise RuntimeError("缺少语音识别的校验清单，请重新运行安装。")


def run(args):
    rows = models.inventory()
    home = resolve_home(args.home)
    rt = runtime(home)
    env = environment(home)
    print(f"数据目录  {home}\nLinux 运行环境  {rt}",flush=True)
    if args.action == "plan":
        for repo in dict.fromkeys(r["repo"] for r in rows):
            selected = [r for r in rows if r["repo"]==repo]
            print(f"  {repo:<46} {sum(r['bytes'] for r in selected)/(1<<20):8.1f} MiB")
        print(f"模型共 {sum(r['bytes'] for r in rows)/GIB:.2f} GiB，{len(rows)} 个文件。")
        print("视频镜像  "+IMAGE)
        print("运行环境、Docker 镜像及处理空间另计。未下载或安装任何内容。")
        return 0
    if sys.platform != "linux":
        raise RuntimeError("请从 Ubuntu 24.04 或 Windows 提供的 .cmd 入口运行")
    if args.action == "doctor":
        checks = doctor.host_checks(env, require_image=owned(rt))
        checks.append(("独立安装目录",owned(home) and owned(rt),"未找到本安装的数据或环境"))
        checks += [(f"环境 {name}",packages.ready(rt,name),"请运行安装") for name in packages.GROUPS]
        try:
            basic_model_check(home,rows)
            check_models = True
        except (RuntimeError,ValueError):
            check_models = False
        checks.append(("模型文件大小",check_models,"请运行安装，或用 verify 全量检查"))
        if doctor.busy(7860):
            print("本机 7860 正在使用，未更改该服务。")
        return 0 if doctor.display(checks) else 2
    validate_location(home)
    if args.action == "verify":
        models.process(home, rows, verify=True)
        return 0
    if args.action == "start" and not (owned(home) and owned(rt)):
        raise RuntimeError("未找到独立安装记录，请先运行 Install.cmd 或 install。")
    full = args.action in ("install","start")
    if full:
        doctor.guard_ports()
        if not doctor.display(doctor.host_checks(env, require_image=args.action=="start")):
            raise RuntimeError("请按 README 完成环境准备后重试。")
        doctor.guard_container(env,home)
    if args.action in ("models","install"):
        space(home,rt,rows,env,full)
    claim(home)
    claim(rt)
    with exclusive(rt):
        if args.action == "models":
            models.process(home,rows)
            return 0
        for parent, sub in [(rt,"tmp"), (rt,"private"), (home,"data/face2face/temp"),
                            (home,"scratch/heygem"), (home,"scratch/recovery"),
                            (home,"logs/jobs"), (home,"cache"), (home,"profiles")]:
            models.checked_path(parent,sub+"/.check")
            (parent/sub).mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.action == "install":
            packages.install(rt,env)
            packages.smoke(env)
            models.process(home,rows)
            if not doctor.probe(["docker","image","inspect","--format","{{.Id}}",IMAGE],env):
                subprocess.run(["docker","pull","--platform","linux/amd64",IMAGE],env=env,check=True)
            if not doctor.probe(["docker","image","inspect","--format","{{.Id}}",IMAGE],env):
                raise RuntimeError("镜像未通过摘要检查")
            export_clients(home)
            write_atomic(CONFIG, json.dumps({"home":str(home)}, ensure_ascii=False)+"\n")
            print("安装完成。未生成媒体、开放局域网端口或配置开机任务。",flush=True)
            if args.no_start:
                return 0
        basic_model_check(home,rows)
        for group in packages.GROUPS:
            if not packages.ready(rt,group):
                raise RuntimeError("运行环境需要安装或更新，请运行 install。")
        doctor.guard_ports()
        doctor.guard_container(env,home)
        python = env["DIGITAL_HUMAN_PYTHON"]
        server = [python,"-B",str(PROJECT/"installer/serve.py")]
        if args.open_browser:
            server.append("--open-browser")
        os.chdir(PROJECT)
        sys.stdout.flush()
        os.execve(python,server,env)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("plan","doctor","models","verify","install","start"))
    p.add_argument("--home",help="数据根目录，必须是独立的新目录或安装器管理的目录")
    p.add_argument("--no-start",action="store_true",help="完成安装后不自动启动")
    p.add_argument("--open-browser",action="store_true",help="服务就绪后打开本机工作台")
    try:
        return run(p.parse_args())
    except KeyboardInterrupt:
        print("操作已中断。重试会复用已校验的模型文件。",file=sys.stderr)
        return 130
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as exc:
        print(f"未完成  {exc}",file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
