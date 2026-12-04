# -*- coding: utf-8 -*-
"""INTENT 本体自适配启动引导（一份代码，本机 / U 盘通用）。

设计目标
--------
用户把整个本体目录拷到 U 盘，插到任意电脑、任意盘符，双击同一个入口即可运行；
同时本机原样双击的行为与以前完全一致。不需要再单独维护一个「U 盘版」镜像。

它做什么（只在「检测到便携运行环境」时才生效）
------------------------------------------------
1. 把 USERPROFILE / APPDATA / LOCALAPPDATA / TEMP / TMP / TMPDIR 重定向到
   随盘目录 data\\home 与 data\\temp —— 不写宿主电脑的注册表/AppData。
2. 挑一组未占用的端口，写回随盘的 配置.qdai，并设置 INTENT_PORT_6800，
   避免和宿主电脑上已装的 INTENT(6800/6801/6802) 抢端口。
3. 设置 INTENT_PORTABLE=1 / INTENT_ROOT=<本目录>，供 kb.py 等已有便携分支使用。
4. 用随盘 runtime\\python\\python.exe 启动真正的主程序（chat.py 或 agent.app）。

本机固定盘运行时：上面全部跳过，直接用当前 python 启动，行为与过去完全相同。

用法（一般由 _intent_boot.cmd 调用，用户不必手动敲）
----------------------------------------------------
    python bootstrap.py           终端对话（启动 chat.py）
    python bootstrap.py --gui     桌面窗口（启动 agent.app）
    python bootstrap.py --print-env  验收用：打印当前判定与将设置的环境
    python bootstrap.py --force-portable  强制便携模式（移动硬盘被识别成固定盘时兜底）
"""
import ctypes
import json
import os
import socket
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
HOME = os.path.join(DATA, "home")
CONFIG = os.path.join(ROOT, "配置.qdai")
PY = os.path.join(ROOT, "runtime", "python", "python.exe")

# 便携端口段：整组平移，避免只改一个端口造成半组冲突
BASE_PORTS = {
    "port_6800": 16800,
    "port_6801": 16801,
    "http_port": 16802,
    "mybrowser_cdp_port": 19700,
    "local_engine_port": 18099,
    "mybrowser_serve_port": 19223,
    "pc_bridge_port": 18899,
}


def drive_type(path):
    """返回 Windows 盘型：2=可移动(U盘) 3=固定盘 其它见 MSDN。非 Windows 返回 None。"""
    try:
        drive, _ = os.path.splitdrive(os.path.abspath(path))
        if not drive:
            return None
        return int(ctypes.windll.kernel32.GetDriveTypeW(drive + os.sep))
    except Exception:
        return None


def is_portable(force=False):
    """判定是否处于便携运行环境。

    优先级：命令行 --force-portable / 环境变量 INTENT_FORCE_PORTABLE=1
            > 程序所在盘为可移动盘(DRIVE_REMOVABLE=2)。
    本机固定盘(3)默认不是便携模式，行为保持不变。
    """
    if force or os.environ.get("INTENT_FORCE_PORTABLE") == "1":
        return True
    return drive_type(ROOT) == 2


def _port_busy(port):
    s = socket.socket()
    s.settimeout(0.15)
    try:
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    finally:
        s.close()


def _our_engine(port):
    """端口上已是自己人(STATUS 应答)就复用，不重复拉起第二份引擎。"""
    try:
        s = socket.create_connection(("127.0.0.1", int(port)), timeout=0.4)
        try:
            s.settimeout(0.8)
            s.sendall(b"STATUS\n")
            return s.recv(256).startswith(b"STATUS|")
        finally:
            s.close()
    except OSError:
        return False


def pick_ports():
    if _our_engine(BASE_PORTS["port_6800"]):
        return dict(BASE_PORTS)
    for off in range(0, 21):
        cand = {k: v + off for k, v in BASE_PORTS.items()}
        if not any(_port_busy(p) for p in cand.values()):
            return cand
    return dict(BASE_PORTS)


def _rewrite_config(updates):
    """只替换指定键，保留注释、顺序和其余设置；内容无变化就不写盘。"""
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return False
    seen = set()
    out = []
    for line in lines:
        s = line.strip()
        key = s.partition("=")[0].strip() if ("=" in s and not s.startswith("#")) else None
        if key in updates:
            out.append("%s=%s" % (key, updates[key]))
            seen.add(key)
        else:
            out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append("%s=%s" % (k, v))
    text = "\n".join(out) + "\n"
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            if f.read() == text:
                return True
    except OSError:
        pass
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, CONFIG)
    return True


def prepare(portable, dry_run=False):
    """返回要传给主程序的 env。非便携时原样返回 os.environ 的拷贝。

    dry_run=True 时只算环境、不建目录、不改写配置.qdai（供验收用，杜绝污染本体）。
    """
    env = dict(os.environ)
    if not portable:
        return env, None

    if not dry_run:
        for p in (DATA, HOME,
                  os.path.join(HOME, "AppData", "Roaming"),
                  os.path.join(HOME, "AppData", "Local"),
                  os.path.join(HOME, "Desktop"),
                  os.path.join(HOME, "Documents"),
                  os.path.join(DATA, "temp"),
                  os.path.join(DATA, "资料")):
            try:
                os.makedirs(p, exist_ok=True)
            except OSError:
                pass

    ports = pick_ports()
    if not dry_run:
        _rewrite_config({k: str(v) for k, v in ports.items()})

    drive, tail = os.path.splitdrive(HOME)
    env["USERPROFILE"] = HOME
    env["HOME"] = HOME
    env["HOMEDRIVE"] = drive
    env["HOMEPATH"] = tail
    env["APPDATA"] = os.path.join(HOME, "AppData", "Roaming")
    env["LOCALAPPDATA"] = os.path.join(HOME, "AppData", "Local")
    env["TEMP"] = os.path.join(DATA, "temp")
    env["TMP"] = env["TEMP"]
    # tempfile 候选顺序 TMPDIR -> TEMP -> TMP；宿主常设 TMPDIR=D:\Temp，
    # 漏设这一条缓存就会悄悄写回插上的那台电脑。
    env["TMPDIR"] = env["TEMP"]
    env["INTENT_PORTABLE"] = "1"
    env["INTENT_ROOT"] = ROOT
    env["INTENT_PORT_6800"] = str(ports["port_6800"])
    env["INTENT_PYTHON"] = PY
    env["INTENT_WEBVIEW2_DIR"] = os.path.join(ROOT, "runtime", "webview2")
    env["INTENT_CHROMIUM_DIR"] = os.path.join(ROOT, "runtime", "chromium")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PATH"] = (os.path.dirname(PY) + os.pathsep
                   + os.path.join(os.path.dirname(PY), "Scripts") + os.pathsep
                   + env.get("PATH", ""))
    # 宿主残留的覆盖变量不能把运行时指回本机
    env.pop("INTENT_CONFIG", None)
    return env, ports


def _python():
    return PY if os.path.isfile(PY) else sys.executable


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    force = "--force-portable" in argv
    dry_run = "--dry-run" in argv
    portable = is_portable(force)
    env, ports = prepare(portable, dry_run)

    if "--print-env" in argv:
        probe = []
        try:
            out = subprocess.check_output(
                [_python(), "-c",
                 "import os,sys,tempfile;print(os.path.expanduser('~'));"
                 "print(tempfile.gettempdir());print(sys.executable)"],
                cwd=ROOT, env=env, stderr=subprocess.STDOUT
            ).decode("utf-8", "replace").splitlines()
            probe = out
        except Exception:
            pass
        print(json.dumps({
            "root": ROOT,
            "drive_type": drive_type(ROOT),
            "portable": portable,
            "home_actual": probe[0] if len(probe) > 0 else "",
            "temp_actual": probe[1] if len(probe) > 1 else "",
            "python_actual": probe[2] if len(probe) > 2 else "",
            "userprofile": env.get("USERPROFILE"),
            "appdata": env.get("APPDATA"),
            "temp": env.get("TEMP"),
            "port_6800": env.get("INTENT_PORT_6800"),
            "ports": ports,
        }, ensure_ascii=False, indent=1))
        return 0

    gui = "--gui" in argv
    passthrough = [a for a in argv if a not in ("--gui", "--force-portable", "--print-env", "--dry-run")]
    if gui:
        cmd = [_python(), "-m", "agent.app"] + passthrough
    else:
        cmd = [_python(), os.path.join(ROOT, "chat.py")] + passthrough
    try:
        return subprocess.call(cmd, cwd=ROOT, env=env)
    except OSError as e:
        print("[bootstrap] 启动失败：%s" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
