# -*- coding: utf-8 -*-
"""商汤 SenseNova Token Plan 官方额度读取（控制台 pool-usage 接口）。

为什么需要这个模块
------------------
推理网关 ``token.sensenova.cn/v1`` 不提供任何余额 / 配额接口（实测 33+ 端点
全 404、OpenAI 与 Anthropic 两种协议的响应头都只有 X-Request-Id、body 只有
标准 usage）。但控制台有官方额度接口::

    GET https://platform.sensenova.cn/lite/console/v1/tokenplan/pool-usage

它返回各积分池 5 小时 / 7 天滚动窗口的 limit / used / remaining / reset_at，
以及返赠余额。这个接口只认**网页登录的 JWT**，用 sk- API Key 调用会返回
401 ``Authentication type 'apikey' is not enabled``。

所以走社区已验证的做法：复用 INTENT 本体已有的持久化 Chromium profile
（``workbench/data/usage-profile``，``_page_text``/``open_login`` 用的同一个），
在控制台页面的**同源上下文**里 fetch 官方接口 —— 页面自己的 cookie / JWT
会自动带上，不需要 INTENT 保存账号密码，也不需要逆向 OIDC / JWE。

用户只需点一次「连接商汤控制台」，用自己的账号在官方页面登录；登录态留在
profile 里，此后后台自动刷新，全程无需再操作。未连接时如实给出状态，并让
界面继续显示本机真实用量，绝不用估算数字冒充官方余额。
"""

import datetime
import html
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WB = os.path.join(ROOT, "workbench")
PROFILE = os.path.join(WB, "data", "usage-profile")
CACHE = os.path.join(WB, "quota_console_cache.json")

CONSOLE_BASE = os.environ.get("INTENT_QUOTA_CONSOLE_BASE",
                              "https://platform.sensenova.cn").rstrip("/")
# 必须用 /console：/token-plan 会被页面 JS 跳到 www.sensenova.cn 营销页，
# 那里 fetch 同源接口只会得到 404。/console 未登录时跳到 platform 域的 /login，
# 域名不变，登录后也留在 platform 域，pool-usage 才是同源可带登录态的。
PAGE_PATH = os.environ.get("INTENT_QUOTA_CONSOLE_PAGE", "/console")
POOL_PATH = "/lite/console/v1/tokenplan/pool-usage"
PAGE_URL = CONSOLE_BASE + PAGE_PATH

# 官方读数 3 分钟刷新一次；前端胶囊每 10 秒读的是这份缓存，不重复启浏览器。
REFRESH_TTL = 180.0
LOGIN_PAUSE = 120.0        # 打开有头登录窗口期间暂停后台 headless，避免 profile 冲突
                           # 2 分钟后自动恢复：用户登录完关掉窗口，数字自己出现，
                           # 不需要再点一次「立即同步」。

_LOCK = threading.RLock()
_STATE = {"running": False, "ts": 0.0, "pause_until": 0.0, "model": ""}
_CACHE_MEM = None


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _chromium_exe():
    exe = os.path.join(ROOT, "runtime", "chromium", "chrome.exe")
    if os.path.isfile(exe):
        return exe
    try:
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        from mybrowser.runtime_paths import chromium_exe
        return chromium_exe() or ""
    except Exception:
        return ""


def _num(v):
    try:
        return float(str(v).replace(",", "").strip() or 0)
    except Exception:
        return 0.0


def _epoch(v):
    """控制台时间字段是 decimal 字符串秒；兼容毫秒与 ISO 8601。"""
    if v in (None, "", 0, "0"):
        return None
    try:
        n = float(str(v).replace(",", "").strip())
        if n > 1e12:
            n /= 1000.0
        return int(n)
    except Exception:
        pass
    try:
        s = str(v).strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return None


def _window(w):
    w = w if isinstance(w, dict) else {}
    return {"limit": _num(w.get("limit")),
            "used": _num(w.get("used")),
            "remaining": _num(w.get("remaining")),
            "reset_at": _epoch(w.get("reset_at"))}


def parse_pools(data):
    """把 pool-usage 原始 JSON 归一成积分池列表；只认官方返回的字段。"""
    if not isinstance(data, dict):
        return [], "返回不是 JSON 对象"
    src = data.get("pools")
    if src is None and isinstance(data.get("data"), dict):
        src = data["data"].get("pools")
    if src is None and isinstance(data.get("plan"), dict):
        src = data["plan"].get("pools")
    if not isinstance(src, list):
        return [], "返回里没有 pools 数组（控制台字段可能已改名）"
    out = []
    for p in src:
        if not isinstance(p, dict):
            continue
        w5 = _window(p.get("window_5h") or p.get("w5h"))
        w7 = _window(p.get("window_7d") or p.get("w7d"))
        out.append({
            "name": str(p.get("name") or p.get("id") or "积分池"),
            "id": str(p.get("id") or ""),
            "pool_type": str(p.get("pool_type") or "default"),
            "model_ids": [str(m) for m in (p.get("model_ids") or [])],
            "w5h": w5,
            "w7d": w7,
            "grant_balance": _num(p.get("grant_balance")),
            "nearest_grant_expiry": _epoch(p.get("nearest_grant_expiry")),
            "nearest_grant_expiring_balance": _num(
                p.get("nearest_grant_expiring_balance")),
        })
    if not out:
        return [], "pools 数组为空（控制台字段可能已改名）"
    return out, ""


def pick_pool(pools, model=""):
    """当前模型先吃专属池，专属池用完/不存在再落通用池。

    没传模型时也必须选专属池：缓存里同一个 pools 若在不同调用点选出
    不同池，界面会出现「胶囊一个数、面板另一个数」的错位。
    """
    m = (model or "").lower()
    if m:
        for prefer in ("dedicated", "default"):
            for p in pools:
                if p["pool_type"] != prefer:
                    continue
                ids = [x.lower() for x in p["model_ids"]]
                if any(m in x or x in m for x in ids):
                    return p
    for prefer in ("dedicated", "default"):
        for p in pools:
            if p["pool_type"] == prefer:
                return p
    return pools[0]


# 页面内执行的 JS：同源 fetch，自动带控制台自己的登录态。
# 先扫 localStorage / sessionStorage 里的 JWT（有些版本放在 JSON 里），
# 找不到就只靠 cookie，两条路都试，任何一种生效即可。
_JS_FETCH = r"""
(async function(){
  const PATH = %s;
  function findToken(){
    for (const s of [localStorage, sessionStorage]){
      try{
        for (let i=0;i<s.length;i++){
          const v = s.getItem(s.key(i)) || '';
          if (/^eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+/.test(v)) return v;
          try{
            const j = JSON.parse(v);
            const c = j.access_token || j.accessToken || j.id_token ||
                      j.token || (j.data && j.data.access_token);
            if (c && /^eyJ/.test(String(c))) return String(c);
          }catch(e){}
        }
      }catch(e){}
    }
    return '';
  }
  const tok = findToken();
  const h = {'Accept':'application/json'};
  if (tok) h['Authorization'] = 'Bearer ' + tok;
  let res;
  try{
    res = await fetch(location.origin + PATH, {headers:h, credentials:'include'});
  }catch(e){
    return {status:0, body:String(e), token:!!tok,
            href:location.href, host:location.hostname};
  }
  let body = '';
  try{ body = await res.text(); }catch(e){}
  return {status:res.status, body:body.slice(0,300000), token:!!tok,
          href:location.href, host:location.hostname,
          text:(document.body ? document.body.innerText.slice(0,8000) : '')};
})()
"""


def _cdp_once(timeout=40):
    """启一次 headless Chromium（复用登录 profile），在控制台同源页里取官方 JSON。"""
    exe = _chromium_exe()
    if not exe:
        return {"state": "error", "detail": "未找到内置 Chromium"}
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    try:
        from mybrowser.net.cdp import CDPClient
    except Exception as e:
        return {"state": "error", "detail": "内置浏览器控制层不可用: %s" % type(e).__name__}

    os.makedirs(PROFILE, exist_ok=True)
    port = _free_port()
    endpoint = "http://127.0.0.1:%d" % port
    proc = subprocess.Popen(
        [exe, "--headless=new", "--disable-gpu", "--no-first-run",
         "--no-default-browser-check", "--no-sandbox", "--disable-dev-shm-usage",
         # 只显式豁免回环（Chrome 本来也默认绕过）；不能加 --no-proxy-server，
         # 否则国内机器上真实控制台域名会失去系统代理而连不上。
         "--proxy-bypass-list=127.0.0.1;localhost",
         "--remote-debugging-port=%d" % port,
         "--user-data-dir=" + PROFILE, "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp = None
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        tabs = None
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with opener.open(endpoint + "/json/list", timeout=1.5) as r:
                    tabs = json.loads(r.read().decode("utf-8"))
                if any(t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                       for t in tabs):
                    break
            except Exception:
                pass
            # 不能用 proc.poll() 判存活：Windows 上 runtime/chromium/chrome.exe
            # 是启动器，拉起真正浏览器后自己 exit=0。只以 CDP 端口是否就绪为准。
            time.sleep(0.3)
        target = next((t for t in (tabs or []) if t.get("type") == "page"
                       and t.get("webSocketDebuggerUrl")), None)
        if not target:
            return {"state": "error", "detail": "浏览器调试端口未就绪"}
        cdp = CDPClient(target["webSocketDebuggerUrl"], timeout=15)
        cdp.send("Page.enable", timeout=8)
        cdp.send("Page.navigate", {"url": PAGE_URL}, timeout=8)

        # 等页面落到控制台域名且加载完成；被踢到登录域就立刻判 needs_login
        info, end = None, time.time() + min(timeout, 22)
        while time.time() < end:
            time.sleep(0.5)
            try:
                st = cdp.evaluate("document.readyState", timeout=6) or ""
                href = cdp.evaluate("location.href", timeout=6) or ""
            except Exception:
                continue
            if st != "complete" or href == "about:blank":
                continue
            host = ""
            try:
                host = cdp.evaluate("location.hostname", timeout=6) or ""
            except Exception:
                pass
            low = (href + " " + host).lower()
            expected = CONSOLE_BASE.split("//")[-1].split("/")[0].split(":")[0].lower()
            # 域名必须精确匹配：同一个 sensenova 的 www 营销页上没有额度接口，
            # 在那里 fetch 只会得到 404，不能拿它当"接口不可用"。
            if host != expected and host not in ("127.0.0.1", "localhost"):
                return {"state": "needs_login",
                        "detail": "控制台页面不在 %s（当前 %s）" % (expected, host)}
            if any(k in low for k in ("signin", "/login", "passport", "/oauth2/auth")):
                return {"state": "needs_login", "detail": "控制台跳到了登录页"}
            info = cdp.evaluate(_JS_FETCH % json.dumps(POOL_PATH),
                                await_promise=True, timeout=25)
            break
        if not info:
            return {"state": "needs_login", "detail": "未能进入控制台额度页"}
        if not isinstance(info, dict):
            return {"state": "error", "detail": "页面内取数返回了非预期结构"}
        return _interpret(info)
    except Exception as e:
        return {"state": "error", "detail": "读取控制台额度失败: %s: %s"
                                             % (type(e).__name__, e)}
    finally:
        if cdp is not None:
            # 启动器可能已退出，terminate 打不到真正的浏览器进程；用 CDP
            # 让浏览器自己关，避免每轮刷新残留一个 headless 实例占住 profile。
            try:
                cdp.send("Browser.close", timeout=3)
            except Exception:
                pass
            try:
                cdp.close()
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=6)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _interpret(info):
    status = int(info.get("status") or 0)
    body = info.get("body") or ""
    href = str(info.get("href") or "")
    if status in (401, 403) or any(k in href.lower() for k in
                                   ("signin", "/login", "passport")):
        return {"state": "needs_login",
                "detail": "控制台未登录或登录态已过期，点「连接商汤控制台」登录一次"}
    if status != 200:
        return {"state": "error",
                "detail": "控制台额度接口 HTTP %s" % (status or "无响应")}
    try:
        data = json.loads(body)
    except Exception:
        return {"state": "error", "detail": "额度接口返回的不是 JSON"}
    pools, warn = parse_pools(data)
    if warn:
        return {"state": "error", "detail": warn}
    return {"state": "ok", "pools": pools, "warning": "",
            "detail": "商汤控制台 pool-usage 官方读数"}


def _empty(state="pending", detail="正在连接商汤控制台…"):
    return {"ok": False, "state": state, "pools": [], "current": None,
            "remaining": None, "unit": "积分", "limit": None, "used": None,
            "reset_at": None, "reset_in": None, "ts": 0, "detail": detail,
            "source": "商汤控制台 pool-usage"}


def _finalize(res, model=""):
    if res.get("state") != "ok":
        out = _empty(res.get("state", "error"), res.get("detail", ""))
        out["ts"] = int(time.time())
        return out
    pools = res["pools"]
    cur = pick_pool(pools, model)
    w5, w7 = cur["w5h"], cur["w7d"]
    now = int(time.time())
    reset_at = w5.get("reset_at")
    return {
        "ok": True, "state": "ok", "pools": pools, "current": cur,
        "remaining": w5["remaining"], "unit": "积分",
        "limit": w5["limit"], "used": w5["used"],
        "week_remaining": w7["remaining"], "week_limit": w7["limit"],
        "week_used": w7["used"], "week_reset_at": w7.get("reset_at"),
        "reset_at": reset_at,
        "reset_in": max(0, reset_at - now) if reset_at else None,
        "grant_balance": cur.get("grant_balance", 0),
        "ts": now, "detail": res.get("detail", ""),
        "source": "商汤控制台 pool-usage 官方读数",
    }


def snapshot(model=None):
    """读缓存（不触发任何网络 / 浏览器）；前端每 10 秒调的就是这个。

    model 省略时沿用最近一次 kick() 的模型，保证所有调用点选中同一个池。
    """
    global _CACHE_MEM
    with _LOCK:
        if _CACHE_MEM is None:
            _CACHE_MEM = _read_json(CACHE, None)
        raw = _CACHE_MEM
        if model is None:
            model = _STATE.get("model", "")
    model = model or ""
    if not isinstance(raw, dict) or not raw.get("pools"):
        return _empty("needs_login" if raw else "pending",
                      (raw or {}).get("detail") or "尚未连接商汤控制台")
    return _finalize({"state": "ok", "pools": raw["pools"]}, model)


def kick(force=False, model=""):
    """后台刷新；TTL 内不重复启浏览器。返回是否真的启动了任务。"""
    now = time.time()
    with _LOCK:
        if _STATE["running"]:
            return False
        if now < _STATE["pause_until"] and not force:
            return False
        if not force and now - _STATE["ts"] < REFRESH_TTL:
            return False
        _STATE["running"] = True
        _STATE["ts"] = now
        _STATE["model"] = model or ""
        if force:
            _STATE["pause_until"] = 0.0

    def work():
        try:
            res = _cdp_once()
            out = _finalize(res, model)
            # 失败时保留上一次成功的 pools，避免网络抖动把界面打回空白
            if out["ok"]:
                _write_json(CACHE, {"pools": out["pools"], "ts": out["ts"],
                                    "detail": out["detail"]})
                with _LOCK:
                    global _CACHE_MEM
                    _CACHE_MEM = _read_json(CACHE, None)
            else:
                prev = _read_json(CACHE, None)
                if isinstance(prev, dict) and prev.get("pools"):
                    with _LOCK:
                        _CACHE_MEM = prev
                else:
                    _write_json(CACHE, {"pools": [], "ts": int(time.time()),
                                        "state": out["state"],
                                        "detail": out["detail"]})
                    with _LOCK:
                        _CACHE_MEM = _read_json(CACHE, None)
        except Exception:
            pass
        finally:
            with _LOCK:
                _STATE["running"] = False

    try:
        threading.Thread(target=work, name="intent-quota-console",
                         daemon=True).start()
        return True
    except Exception:
        with _LOCK:
            _STATE["running"] = False
        return False


def status():
    s = snapshot()
    with _LOCK:
        running, paused = _STATE["running"], time.time() < _STATE["pause_until"]
    return {"connected": s["ok"], "state": s["state"], "detail": s["detail"],
            "ts": s["ts"], "running": running, "login_window_paused": paused,
            "profile": PROFILE, "page": PAGE_URL}


def connect():
    """打开官方登录页（有头），用户用自己的账号登录一次，登录态留在 profile。"""
    exe = _chromium_exe()
    if not exe:
        return {"ok": False, "error": "未找到内置 Chromium"}
    os.makedirs(PROFILE, exist_ok=True)
    with _LOCK:
        _STATE["pause_until"] = time.time() + LOGIN_PAUSE
    try:
        subprocess.Popen([exe, "--no-first-run", "--no-default-browser-check",
                          "--user-data-dir=" + PROFILE, PAGE_URL],
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return {"ok": True,
                "detail": "已打开商汤控制台登录页。用自己的账号登录，完成后关掉"
                          "这个浏览器窗口即可 —— 约 2 分钟内额度数字会自动出现；"
                          "想立刻看到可点「立即同步」。登录态只留在本机，"
                          "INTENT 不接触账号密码。"}
    except Exception as e:
        with _LOCK:
            _STATE["pause_until"] = 0.0
        return {"ok": False, "error": str(e)}


def refresh(model=""):
    """强制立刻同步一次（用户登录完 / 面板点刷新时用），异步返回。"""
    started = kick(force=True, model=model)
    return {"ok": True, "started": started,
            "detail": "已开始同步，稍后自动更新" if started else "同步正在进行中"}
