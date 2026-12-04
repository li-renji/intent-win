# -*- coding: utf-8 -*-
"""本体自适配（一份代码本机/U盘通用）真机验收。

不碰本体目录：把需要的文件拷到临时目录模拟「换盘符的 U 盘」，
用 --force-portable --dry-run 验证环境重定向，用纯 Python 模块加载验证写死路径已相对化。
"""
import os, sys, shutil, tempfile, subprocess, json, hashlib

ROOT = r"D:\INTENT-win"
PY = os.path.join(ROOT, "runtime", "python", "python.exe")
if not os.path.isfile(PY):
    PY = sys.executable
fails = 0
def check(name, cond, detail=""):
    global fails
    ok = bool(cond)
    print(("[PASS]" if ok else "[FAIL]") + " " + name + ("  " + str(detail) if detail else ""))
    if not ok: fails += 1

def cfg_hash(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]

# 运行时读取本体配置基线（不用历史硬编码哈希，配置合法更新后仍可验收）
root_cfg_hash = cfg_hash(os.path.join(ROOT, "配置.qdai"))

def run_py(code, cwd=None, env=None):
    r = subprocess.run([PY, "-c", code], cwd=cwd, env=env,
                       capture_output=True, text=True, timeout=60)
    return r.stdout.strip(), r.stderr.strip(), r.returncode

print("=== A) 本机行为不变 ===")
out, err, rc = run_py(
    "import bootstrap,json;"
    "p=bootstrap.is_portable(False);"
    "env,ports=bootstrap.prepare(p,True);"
    "print(json.dumps({'portable':p,'home':env.get('USERPROFILE'),'temp':env.get('TEMP'),'port':env.get('INTENT_PORT_6800')}))",
    cwd=ROOT)
a = json.loads(out)
print("  ", a)
check("本机判定为非便携", a["portable"] is False, a)
check("本机 USERPROFILE 未被重定向", a["home"] != os.path.join(ROOT, "data", "home"), a["home"])
check("本机不设置便携端口", a["port"] is None, a["port"])

print("\n=== B) 拷贝到临时目录模拟 U 盘：环境重定向 ===")
tmp = tempfile.mkdtemp(prefix="intent-u-")
# 拷最小可运行集：bootstrap.py + 配置 + 三个改过的业务文件所在包结构
shutil.copy2(os.path.join(ROOT, "bootstrap.py"), os.path.join(tmp, "bootstrap.py"))
shutil.copy2(os.path.join(ROOT, "配置.qdai"), os.path.join(tmp, "配置.qdai"))
for sub in ("plugins/ajue", "extension-hub", "browser-upgrade"):
    os.makedirs(os.path.join(tmp, sub), exist_ok=True)
for rel in ("plugins/ajue/tts.py", "extension-hub/install.py", "browser-upgrade/fetch.py"):
    shutil.copy2(os.path.join(ROOT, rel), os.path.join(tmp, rel))

before_hash = cfg_hash(os.path.join(tmp, "配置.qdai"))
out, err, rc = run_py(
    "import bootstrap,json;"
    "p=bootstrap.is_portable(True);"   # 模拟 U 盘（真实环境 drive_type=2 也返回 True）
    "env,ports=bootstrap.prepare(p,True);"  # dry-run：不建目录不写配置
    "print(json.dumps({'portable':p,'home':env.get('USERPROFILE'),"
    "'appdata':env.get('APPDATA'),'temp':env.get('TEMP'),'tmpdir':env.get('TMPDIR'),"
    "'root':env.get('INTENT_ROOT'),'port':env.get('INTENT_PORT_6800'),'ports':ports}))",
    cwd=tmp)
b = json.loads(out)
print("  ", b)
check("U盘判定为便携", b["portable"] is True, b["portable"])
check("home 重定向到 U 盘内 data/home", b["home"] == os.path.join(tmp, "data", "home"), b["home"])
check("APPDATA 重定向到 U 盘内", b["appdata"] == os.path.join(tmp, "data", "home", "AppData", "Roaming"), b["appdata"])
check("TEMP/TMPDIR 都重定向到 U 盘内",
      b["temp"] == os.path.join(tmp, "data", "temp") and b["tmpdir"] == os.path.join(tmp, "data", "temp"),
      (b["temp"], b["tmpdir"]))
check("INTENT_ROOT 指向 U 盘目录", b["root"] == tmp, b["root"])
check("端口换到 16800 段", b["port"] == "16800", b["port"])
check("dry-run 不改写配置", cfg_hash(os.path.join(tmp, "配置.qdai")) == before_hash,
      (before_hash, cfg_hash(os.path.join(tmp, "配置.qdai"))))

print("\n=== C) 写死路径已相对化：拷到 U 盘后路径自动跟着走 ===")
# tts.py：从 U 盘副本加载，模型目录应指向 U 盘副本而非 D:/INTENT-win
out, err, rc = run_py(
    "import sys;sys.path.insert(0,r'%s');"
    "import importlib.util;"
    "spec=importlib.util.spec_from_file_location('tts',r'%s');"
    "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
    "print(m.DEFAULTS['local']['model_path']);"
    "print(m.DEFAULTS['local']['voices_path'])" % (tmp, os.path.join(tmp, "plugins", "ajue", "tts.py")),
    cwd=tmp)
lines = out.splitlines() if out else []
print("   tts 模型路径:", lines)
check("TTS 模型路径跟随 U 盘目录",
      len(lines) >= 2 and lines[0].startswith(tmp) and lines[1].startswith(tmp), lines)

# install.py find_root：无显式参数时应从脚本位置找到 U 盘根目录
out, err, rc = run_py(
    "import sys,os;sys.path.insert(0,r'%s');"
    "import importlib.util;"
    "spec=importlib.util.spec_from_file_location('inst',r'%s');"
    "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
    "os.chdir('C:/');"  # cwd 切到别处，证明不靠 cwd
    "os.makedirs(r'%s/agent',exist_ok=True);os.makedirs(r'%s/plugins',exist_ok=True);"
    "print(m.find_root())" % (tmp, os.path.join(tmp, "extension-hub", "install.py"), tmp, tmp),
    cwd=tmp)
print("   install.find_root():", repr(out), " stderr:", repr(err), " rc:", rc)
check("installer 根目录跟随脚本位置（非 cwd、非 D 盘）", out == tmp, (out, err))

# fetch.py：输出路径基于脚本目录
out, err, rc = run_py(
    "import re;"
    "s=open(r'%s',encoding='utf-8').read();"
    "print('os.path.dirname' in s and 'browser-upgrade.zip' in s and 'D:/INTENT-win' not in s)" %
    os.path.join(tmp, "browser-upgrade", "fetch.py"),
    cwd=tmp)
check("fetch.py 输出路径相对脚本目录", out == "True", out)

print("\n=== D) 本体配置零污染 ===")
# 基线在脚本开头读取（见 root_cfg_hash），不用历史硬编码值：
# 配置会随用户换模型/网关正常更新，硬编码哈希会把合法更新误报成污染。
after_hash = cfg_hash(os.path.join(ROOT, "配置.qdai"))
check("本体 配置.qdai 未被本次验收改动", after_hash == root_cfg_hash,
      (after_hash, root_cfg_hash))

shutil.rmtree(tmp, ignore_errors=True)
print("\n自验结果:", "全部通过" if fails == 0 else ("%d 项未通过" % fails))
