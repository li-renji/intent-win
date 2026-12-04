# -*- coding: utf-8 -*-
"""Token 用量中心 + 免费额度雷达（纯标准库，零外部依赖）。

Agent 与工作台通过本体内 JSON 解耦，不需要进程间通信：
  workbench/providers.example.json  供应商模板（随盘，不含密钥）
  workbench/providers.json          实际配置（含用户自己填的 Key，已 gitignore）
  workbench/free_tiers.json        官方免费层目录（随盘，不含密钥）
  workbench/usage.json             按天累计用量（运行时生成）
  workbench/quota_report.json      每日巡检报告（运行时生成）

用量取数三档，取到哪档就如实标哪档，绝不把本地计数冒充官方余额：
  api   —— 厂商官方用量接口（精确）
  page  —— 内置 Chromium 带登录态读控制台页面（半精确，页面改版会失效）
  local —— 本机累计每次调用 token（精确的是"已用"，不是"剩余"）
"""
import hashlib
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
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WB = os.path.join(ROOT, "workbench")
PROVIDERS = os.path.join(WB, "providers.json")
PROVIDERS_TPL = os.path.join(WB, "providers.example.json")
FREE_TIERS = os.path.join(WB, "free_tiers.json")
USAGE = os.path.join(WB, "usage.json")
REPORT = os.path.join(WB, "quota_report.json")
QUOTA_CACHE = os.path.join(WB, "quota_cache.json")
QDAI = os.path.join(ROOT, "配置.qdai")

_LOCK = threading.RLock()
_PROBE_CACHE = {}          # id -> (ts, result)
PROBE_TTL = 60.0

# 滚动窗口：商汤等 Token Plan 用 5 小时 / 7 天双滚动配额，没有「账户余额」概念。
# 没有厂商余额接口时，用逐次真实调用日志算窗口内用量（社区 QuotaBar 同款做法）。
WINDOW_5H = 5 * 3600
WINDOW_7D = 7 * 86400


# --------------------------------------------------------------------------- #
# 基础 IO
# --------------------------------------------------------------------------- #
def _read(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def qdai():
    """读 配置.qdai 的 key=value（忽略注释/空行）。"""
    out = {}
    try:
        with open(QDAI, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------- #
# 供应商配置
# --------------------------------------------------------------------------- #
def _defaults():
    return {
        "routing": {
            "auto": False,
            "simple_max_chars": 160,
            "complex_keywords": ["代码", "重构", "分析", "长文", "写一篇", "翻译全文", "debug"],
            "note": "自动路由只影响无工具调用的短问答；Agent 多轮/工具任务始终走主力套餐。"
        },
        "providers": [
            {
                "id": "main", "name": "当前主力套餐", "vendor": "自定义",
                "source": "qdai", "enabled": True, "tier": "paid",
                "budget": None, "mode": "local",
                "query": {}, "note": "端点/Key/模型直接读 配置.qdai，不在这里重复存密钥。"
            }
        ]
    }


def load_providers():
    with _LOCK:
        p = _read(PROVIDERS, None)
        if not isinstance(p, dict) or not p.get("providers"):
            p = _read(PROVIDERS_TPL, None) or _defaults()
            try:
                _write(PROVIDERS, p)
            except Exception:
                pass
        p.setdefault("routing", _defaults()["routing"])
        return p


def save_providers(p):
    with _LOCK:
        _write(PROVIDERS, p)
        _PROBE_CACHE.clear()
        return True


def public_providers():
    """给前端的版本：Key 只留末四位。"""
    p = load_providers()
    rows = []
    for x in p.get("providers", []):
        d = dict(x)
        if d.get("source") == "qdai":
            d["masked_key"] = _mask(qdai().get("api_key", ""))
            d["endpoint"] = qdai().get("base_url", "")
            d["model"] = qdai().get("model", "")
        else:
            d["masked_key"] = _mask(d.get("api_key", ""))
            d.pop("api_key", None)
            d["endpoint"] = d.get("base_url", "")
        rows.append(d)
    return {"providers": rows, "routing": p.get("routing", {})}


def _mask(key):
    k = str(key or "")
    return ("****" + k[-4:]) if len(k) > 4 else ("已配置" if k else "未配置")


def _credentials(provider):
    """返回 (base_url, model, api_key)。"""
    src = provider.get("source", "inline")
    if src == "qdai":
        c = qdai()
        return c.get("base_url", ""), c.get("model", ""), c.get("api_key", "")
    if src == "env":
        return (provider.get("base_url", ""), provider.get("model", ""),
                os.environ.get(provider.get("key_env", ""), ""))
    return (provider.get("base_url", ""), provider.get("model", ""),
            provider.get("api_key", ""))


# --------------------------------------------------------------------------- #
# 用量累计
# --------------------------------------------------------------------------- #
def _day():
    return time.strftime("%Y-%m-%d")


def record(usage, provider_id="main", model="", estimated=False):
    """累计一次调用的 token。usage 是上游的 {prompt_tokens, completion_tokens}。"""
    if not isinstance(usage, dict):
        return False
    p = int(usage.get("prompt_tokens") or 0)
    if "completion_tokens" in usage:
        c = int(usage.get("completion_tokens") or 0)
    elif "total_tokens" in usage:
        c = max(0, int(usage.get("total_tokens") or 0) - p)
    else:
        c = 0
    if p <= 0 and c <= 0:
        return False
    with _LOCK:
        db = _read(USAGE, {"days": {}})
        d = db.setdefault("days", {}).setdefault(_day(), {})
        pr = d.setdefault("providers", {}).setdefault(provider_id,
                                                      {"prompt": 0, "completion": 0,
                                                       "requests": 0, "estimated": 0})
        pr["prompt"] += p
        pr["completion"] += c
        pr["requests"] += 1
        if estimated:
            pr["estimated"] += 1
        d["model"] = model or d.get("model", "")
        # 逐次事件日志：5h / 7d 滚动窗口计量的唯一数据源。
        # 只保留最近 7 天、最多 4000 条，文件不会无限增长；老的 usage.json
        # 没有这个字段时从空开始，历史按天聚合数据完全不受影响。
        try:
            evs = db.setdefault("events", [])
            evs.append({"ts": int(time.time()), "p": p, "c": c,
                        "provider": provider_id, "model": model or ""})
            cutoff = time.time() - WINDOW_7D - 3600
            if evs[0].get("ts", 0) < cutoff or len(evs) > 4000:
                db["events"] = [e for e in evs if e.get("ts", 0) >= cutoff][-4000:]
        except Exception:
            pass
        db["updated"] = int(time.time())
        try:
            _write(USAGE, db)
        except Exception:
            return False
    return True


def estimate(text):
    """粗略 token 估算：中文约 1 字 1 token，其余 4 字符 1 token。"""
    s = str(text or "")
    zh = len(re.findall(r"[\u4e00-\u9fff]", s))
    return int(zh + (len(s) - zh) / 4.0)


def usage_summary(days=7):
    db = _read(USAGE, {"days": {}})
    all_days = db.get("days", {})
    items = []
    for key in sorted(all_days.keys())[-days:]:
        d = all_days[key]
        tot = {"prompt": 0, "completion": 0, "requests": 0}
        by = {}
        for pid, v in (d.get("providers") or {}).items():
            by[pid] = dict(v)
            for k in tot:
                tot[k] += int(v.get(k, 0))
        items.append({"date": key, "total": tot, "providers": by})
    today = all_days.get(_day(), {})
    today_total = {"prompt": 0, "completion": 0, "requests": 0}
    for v in (today.get("providers") or {}).values():
        for k in today_total:
            today_total[k] += int(v.get(k, 0))
    return {"trend": items, "today": today_total,
            "all_time": sum(x["total"]["prompt"] + x["total"]["completion"]
                            for x in items),
            "updated": db.get("updated", 0)}


# --------------------------------------------------------------------------- #
# 滚动窗口计量：没有厂商余额接口时，照样给出自动更新的真实额度数字。
#
# 依据：Coding Quota Bar / QuotaBar 对 Z.ai、MiniMax、OpenCode Go 这类
# 「只有 5h / 周滚动配额、没有账户余额」的平台，就是直接展示窗口内真实
# 用量与重置倒计时。数据来自每次调用响应体里的 usage，不依赖任何接口，
# 也绝不会凭空编造一个「剩余 X」。
# --------------------------------------------------------------------------- #
def quota_windows(now=None):
    """按逐次真实调用日志，算 5 小时 / 7 天滚动窗口内的 token 与请求数。"""
    now = float(now or time.time())
    db = _read(USAGE, {"days": {}})
    evs = [e for e in (db.get("events") or []) if isinstance(e, dict)]
    out = {}
    for label, span in (("w5h", WINDOW_5H), ("w7d", WINDOW_7D)):
        inside = [e for e in evs
                  if 0 <= now - float(e.get("ts") or 0) <= span]
        oldest = min((float(e.get("ts") or now) for e in inside), default=None)
        rel = (oldest + span) if oldest is not None else None
        out[label] = {
            "tokens": sum(int(e.get("p") or 0) + int(e.get("c") or 0)
                          for e in inside),
            "requests": len(inside),
            "span": span,
            "release_at": int(rel) if rel is not None else None,
            "release_in": max(0, int(rel - now)) if rel is not None else None,
        }
    out["events"] = len(evs)
    out["has_events"] = bool(evs)
    out["since"] = int(min(float(e.get("ts") or now) for e in evs)) if evs else None
    out["source"] = "local"
    return out


def _flatten_numeric(obj, prefix, out, depth=0):
    """收集 JSON 里所有数值叶子，路径形如 balance_infos.0.total_balance。"""
    if depth > 6 or len(out) >= 200:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = (prefix + "." + str(k)) if prefix else str(k)
            if isinstance(v, (dict, list)):
                _flatten_numeric(v, p, out, depth + 1)
            elif isinstance(v, bool):
                continue
            elif isinstance(v, (int, float)):
                out[p] = float(v)
            elif isinstance(v, str):
                s = v.strip().replace(",", "")
                if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
                    out[p] = float(s)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:12]):
            _flatten_numeric(v, "%s.%d" % (prefix, i), out, depth + 1)


_BAL_PREFER = ("remaining_quota", "remaining", "remain", "total_available",
               "available_credits", "grant_balance", "total_balance", "balance",
               "available", "left_quota", "left", "quota", "remain_quota")
_BAL_SECOND = ("total_credits", "hard_limit_usd", "credits", "credit",
               "points", "point")
# 这些是「已用 / 上限 / 单位 / 计数」，不是余额，别拿来冒充
_BAL_SKIP = ("used_quota", "total_usage", "usage", "request_count",
             "quota_per_unit", "created", "expires_at", "expire", "id",
             "count", "limit", "used", "spend", "cost", "rate", "timestamp")


def _unit_of(path):
    p = str(path or "").lower()
    if "usd" in p or "dollar" in p or "billing" in p:
        return "USD"
    if "cny" in p or "rmb" in p or "yuan" in p:
        return "CNY"
    if "credit" in p or "point" in p or "quota" in p:
        return "积分"
    if "balance" in p:
        return "余额"
    return "token"


def _interpret_balance(data, calibration=0.0):
    """从任意厂商/中转面板响应里解析剩余额度。

    社区 dsh-balance / dsh-provider-quote 的做法：不写死某一家 schema，
    按字段名优先级自适应提取；OpenAI billing 与 OpenRouter 需要两字段相减。
    解析不出来就返回 None，绝不猜一个数字。
    """
    if not isinstance(data, dict):
        return None
    flat = {}
    _flatten_numeric(data, "", flat)
    if not flat:
        return None

    def leaf(p):
        return p.rsplit(".", 1)[-1].lower()

    def find(name):
        for p, v in flat.items():
            if leaf(p) == name:
                return p, v
        return None, None

    def clean(v):
        # New API 用 100000000 表示「无限额度」，不是余额
        return v is not None and 0 <= v < 1e14 and v not in (100000000.0, 1e8)

    # 1) OpenAI 系 billing：总额度 − 已用（美分）
    hp, hard = find("hard_limit_usd")
    up, used = find("total_usage")
    if clean(hard) and hard > 0:
        rem = hard - (used / 100.0 if used else 0.0)
        return {"remaining": round(max(0.0, rem), 4), "unit": "USD",
                "field": hp + (" - " + up + "/100" if up else ""),
                "basis": "official" if up else "total"}
    # 2) OpenRouter：total_credits − total_usage
    cp, credits = find("total_credits")
    cu, used2 = find("total_usage")
    if clean(credits) and credits > 0 and used2 is not None:
        return {"remaining": round(max(0.0, credits - used2), 4), "unit": "USD",
                "field": cp + " - " + cu, "basis": "official"}
    # 3) 通用字段，优先级递减
    for group, basis in ((_BAL_PREFER, "official"), (_BAL_SECOND, "total")):
        for name in group:
            p, v = find(name)
            if not clean(v):
                continue
            if v == 0 and name not in ("remaining", "balance", "total_balance"):
                continue
            unit = _unit_of(p)
            # DeepSeek balance_infos 带 currency，尽量还原币种
            try:
                for bi in (data.get("balance_infos") or []):
                    c = str((bi or {}).get("currency") or "").upper()
                    if c in ("CNY", "USD"):
                        unit = c
                        break
            except Exception:
                pass
            # one-api / new-api 的 quota 以面板 quota_per_unit 为单位，需校准
            if name == "quota" and calibration and calibration > 0:
                v = v / calibration
                unit = "USD"
            return {"remaining": round(float(v), 4), "unit": unit,
                    "field": p, "basis": basis}
    return None


# --------------------------------------------------------------------------- #
# 余额探测
# --------------------------------------------------------------------------- #
def _json_path(data, path):
    cur = data
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(cur, list) and part.isdigit():
            cur = cur[int(part)]
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


# --------------------------------------------------------------------------- #
# 自动余额探测：系统自己向当前网关查询剩余额度，用户无需填任何数字。
# 只读 GET、后台线程、结果缓存、失败静默 —— 绝不阻塞 all_usage() / 界面。
# 换成任何提供余额接口的网关时会自动生效，不需要改配置。
# --------------------------------------------------------------------------- #
_AUTO_BAL = {"ts": 0.0, "running": False, "result": None, "endpoint": ""}
_AUTO_BAL_TTL = 120.0
_BAL_LOCK = threading.Lock()

# 社区预设端点探测链（dsh-dsh-balance Preset endpoint probing /
# dsh-provider-quote 厂商适配器 / dsh-api-meter 余额适配器 同款）：
# 不假定某一家网关，把业界通用的余额端点挨个试，第一个能解析出数字的胜出。
# 当前商汤网关这些端点全部 404 —— 探测链会静默降级到滚动窗口计量，
# 但换成 DeepSeek / one-api / New API / OpenRouter 等任何有余额接口的
# 网关时，右上角会立刻显示厂商返回的真实余额，无需改一行代码。
_BAL_PRESETS = (
    "{origin}/api/usage/token/",                 # New API >= 0.9 令牌额度
    "{root}/user/balance",                       # DeepSeek / 通用中转
    "{base}/user/balance",
    "{origin}/dashboard/billing/credit_grants",  # CloseAI
    "{base}/dashboard/billing/credit_grants",
    "{base}/dashboard/billing/subscription",     # OpenAI / one-api 计费
    "{origin}/dashboard/billing/subscription",
    "{origin}/api/v1/credits",                   # OpenRouter
    "{origin}/api/v1/me/quota",                  # claude-code-hub
    "{origin}/api/user/self",                    # one-api / New API
    "{base}/usage",                              # sub2api
    "{origin}/v1/usage",
    "{origin}/api/v1/quota",
    "{base}/quota",
)


def _bal_opener(url):
    """回环地址必须免代理：本机 mock/本地网关不能被 http_proxy 劫持。"""
    host = urllib.parse.urlparse(url).hostname or ""
    if host in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _bal_get(url, api_key, timeout=2.5):
    req = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer " + api_key,
                 "Accept": "application/json",
                 "User-Agent": "intent-quota/1.0"},
        method="GET")
    with _bal_opener(url).open(req, timeout=timeout) as resp:
        raw = resp.read(16384).decode("utf-8", "ignore")
        status = resp.status
    try:
        return status, json.loads(raw or "{}")
    except Exception:
        return status, None


def _auto_balance_snapshot():
    """读缓存结果（可能为 None），不触发任何网络请求。"""
    r = _AUTO_BAL.get("result")
    if not r:
        r = _read(QUOTA_CACHE, None)
        if isinstance(r, dict):
            _AUTO_BAL["result"] = r
    return dict(r) if isinstance(r, dict) else None


def _auto_balance_kick(base_url, api_key, force=False):
    """后台异步跑完整预设链：缓存命中不重探、失败 5 分钟冷却、全程不阻塞。"""
    if not base_url or not api_key:
        return
    with _BAL_LOCK:
        if _AUTO_BAL["running"]:
            return
        cached = _AUTO_BAL.get("result")
        if cached is None:
            cached = _read(QUOTA_CACHE, None)
            if isinstance(cached, dict):
                _AUTO_BAL["result"] = cached
        now = time.time()
        last = float((cached or {}).get("ts") or 0)
        cool = _AUTO_BAL_TTL if (cached or {}).get("ok") else 300.0
        if not force and cached and last and now - last < cool:
            return
        _AUTO_BAL["running"] = True
        _AUTO_BAL["ts"] = now
        _AUTO_BAL["endpoint"] = base_url

    def work():
        found = None
        try:
            parsed = urllib.parse.urlparse(base_url.rstrip("/"))
            origin = parsed.scheme + "://" + parsed.netloc
            root = base_url.rstrip("/")
            if root.endswith("/v1"):
                root = root[:-3]
            base = base_url.rstrip("/")

            # 先读面板自己的计量单位（New API 运营者可改，硬编码会差几个数量级）
            calibration = 0.0
            try:
                st, sd = _bal_get(origin + "/api/status", api_key)
                if st == 200 and isinstance(sd, dict):
                    d = sd.get("data") if isinstance(sd.get("data"), dict) else sd
                    calibration = float(d.get("quota_per_unit") or 0)
            except Exception:
                pass

            urls = []
            for tpl in _BAL_PRESETS:
                u = tpl.format(origin=origin, root=root, base=base)
                if u not in urls:
                    urls.append(u)

            def one(u):
                try:
                    return u, _bal_get(u, api_key)
                except urllib.error.HTTPError as e:
                    return u, (e.code, None)
                except Exception:
                    return u, (0, None)

            with ThreadPoolExecutor(max_workers=6) as ex:
                results = list(ex.map(one, urls))
            # 401/403 短路：同一把凭证，其余端点不会突然可用
            auth_fail = any(s in (401, 403) for _, (s, _) in results)

            if not auth_fail:
                for u, (st, data) in results:
                    if st != 200 or not isinstance(data, dict):
                        continue
                    # OpenAI 计费是「总额度 − 已用」两个端点，补一个 usage
                    if "hard_limit_usd" in json.dumps(data)[:4000]:
                        try:
                            _, ud = _bal_get(u.replace("/subscription", "/usage"),
                                             api_key)
                            if isinstance(ud, dict) and "total_usage" in ud:
                                data = dict(data)
                                data["total_usage"] = ud["total_usage"]
                        except Exception:
                            pass
                    got = _interpret_balance(data, calibration)
                    if got:
                        got.update({
                            "ok": True,
                            "endpoint": urllib.parse.urlparse(u).path,
                            "source": "official" if got.get("basis") == "official" else "relay",
                            "ts": int(time.time()),
                        })
                        found = got
                        break
            if not found:
                found = {"ok": False, "ts": int(time.time()), "tried": len(urls),
                         "reason": "网关要求登录态" if auth_fail else "网关未提供余额接口"}
        except Exception as e:
            found = {"ok": False, "ts": int(time.time()),
                     "reason": type(e).__name__}
        finally:
            with _BAL_LOCK:
                _AUTO_BAL["result"] = found
                _AUTO_BAL["running"] = False
            try:
                _write(QUOTA_CACHE, found)
            except Exception:
                pass

    try:
        threading.Thread(target=work, name="intent-auto-balance", daemon=True).start()
    except Exception:
        with _BAL_LOCK:
            _AUTO_BAL["running"] = False


def _free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _page_text(url, timeout=30):
    """用本体 Chromium 的调试协议带登录态读页面文本。

    不用 --dump-dom：Windows 上 Chrome 158 是 GUI 子系统程序，headless 下
    stdout 会被吞掉（实测文件句柄也拿不到）。改走 CDP：
    启一个临时 headless 实例 → Page.navigate → Runtime.evaluate 取 innerText。
    profile 固定在盘内 data/usage-profile，登录一次即可持续复用。
    """
    exe = os.path.join(ROOT, "runtime", "chromium", "chrome.exe")
    if not os.path.isfile(exe):
        try:
            if ROOT not in sys.path:
                sys.path.insert(0, ROOT)
            from mybrowser.runtime_paths import chromium_exe
            exe = chromium_exe() or exe
        except Exception:
            pass
    if not os.path.isfile(exe):
        return None, "未找到内置 Chromium"
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    try:
        from mybrowser.net.cdp import CDPClient
    except Exception as e:
        return None, "内置浏览器控制层不可用: %s" % type(e).__name__

    profile = os.path.join(WB, "data", "usage-profile")
    os.makedirs(profile, exist_ok=True)
    port = _free_port()
    endpoint = "http://127.0.0.1:%d" % port
    proc = subprocess.Popen(
        [exe, "--headless=new", "--disable-gpu", "--no-first-run",
         "--no-default-browser-check", "--no-sandbox", "--disable-dev-shm-usage",
         "--remote-debugging-port=%d" % port, "--user-data-dir=" + profile, "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp = None
    try:
        # 绕过系统代理，否则 127.0.0.1 可能走到代理返回 502
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        tabs = None
        deadline = time.time() + min(timeout, 15)
        while time.time() < deadline:
            if proc.poll() is not None:
                return None, "浏览器启动即退出（登录窗口可能还开着，请关掉后重试）"
            try:
                with opener.open(endpoint + "/json/list", timeout=1.5) as r:
                    tabs = json.loads(r.read().decode("utf-8"))
                if any(t.get("type") == "page" and t.get("webSocketDebuggerUrl") for t in tabs):
                    break
            except Exception:
                pass
            time.sleep(0.35)
        if not tabs:
            return None, "浏览器调试端口未就绪（登录窗口可能还开着）"
        target = next((t for t in tabs if t.get("type") == "page"
                       and t.get("webSocketDebuggerUrl")), None)
        if not target:
            return None, "没有可用的页面标签"
        cdp = CDPClient(target["webSocketDebuggerUrl"], timeout=12)
        cdp.send("Page.enable", timeout=8)
        cdp.send("Page.navigate", {"url": url}, timeout=8)

        href, text = "", ""
        end = time.time() + max(6, timeout - 8)
        stable = 0
        while time.time() < end:
            time.sleep(0.4)
            try:
                h = cdp.evaluate("location.href", timeout=6) or ""
                st = cdp.evaluate("document.readyState", timeout=6) or ""
                t = cdp.evaluate("document.body ? document.body.innerText : ''", timeout=6) or ""
            except Exception:
                continue
            if h and h != "about:blank" and st == "complete" and t == text and t.strip():
                stable += 1
                if stable >= 3:
                    href, text = h, t
                    break
            else:
                stable = 0
            href, text = h, t
        if not text:
            return None, "页面没有取到文本（可能需要先登录，或页面加载超时）"
        low = (href or "").lower()
        if any(k in low for k in ("login", "signin", "passport", "/auth")) \
                and not any(k in url.lower() for k in ("login", "signin", "passport", "/auth")):
            return None, "跳到了登录页：请点「登录用量页」用自己的账号登录一次"
        plain = html.unescape(re.sub(r"<[^>]+>", " ", text))
        return re.sub(r"\s+", " ", plain).strip(), None
    except Exception as e:
        return None, "读取用量页失败: %s" % type(e).__name__
    finally:
        if cdp is not None:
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


def open_login(url):
    """打开有头浏览器让用户登录一次用量页；登录态留在盘内 profile。"""
    exe = os.path.join(ROOT, "runtime", "chromium", "chrome.exe")
    if not os.path.isfile(exe):
        return False, "未找到内置 Chromium"
    profile = os.path.join(WB, "data", "usage-profile")
    os.makedirs(profile, exist_ok=True)
    try:
        subprocess.Popen([exe, "--no-first-run", "--no-default-browser-check",
                          "--user-data-dir=" + profile, url],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, "已打开登录窗口，登录完成后回工作台点「刷新余额」"
    except Exception as e:
        return False, str(e)


def probe(provider, force=False):
    """返回统一结构：{remaining, used, total, unit, source,可信度, status, detail}。"""
    pid = provider.get("id", "?")
    if not force:
        hit = _PROBE_CACHE.get(pid)
        if hit and time.time() - hit[0] < PROBE_TTL:
            # 必须返回副本：all_usage() 会往结果里补官方余额/窗口字段，
            # 直接改缓存对象会让网关换掉后仍显示上一次的过期余额。
            return dict(hit[1])

    mode = provider.get("mode", "local")
    out = {"id": pid, "remaining": None, "used": None, "total": None,
           "unit": provider.get("unit", "token"), "source": mode,
           "trust": "local", "status": "unknown", "detail": ""}

    # 本机累计（所有模式都叠加，用来显示"已用"）
    db = _read(USAGE, {"days": {}})
    used_tokens = 0
    for d in db.get("days", {}).values():
        v = (d.get("providers") or {}).get(pid) or {}
        used_tokens += int(v.get("prompt", 0)) + int(v.get("completion", 0))
    out["used"] = used_tokens

    if mode == "local":
        budget = provider.get("budget")
        out["status"] = "ok" if provider.get("source") == "qdai" or used_tokens else "idle"
        out["detail"] = "本机累计；未在厂商侧核对"
        if budget:
            try:
                total = float(budget)
                consumed = used_tokens / 1000.0 if provider.get("unit") == "Ktoken" else used_tokens
                out["total"] = total
                out["remaining"] = max(0.0, total - consumed)
                out["status"] = "ok"
                out["detail"] = "按已存套餐总量减去本机已用（估算剩余）"
            except Exception:
                pass
        else:
            out["detail"] = "系统自动统计每次调用的真实 token 用量；网关未提供余额接口"
    elif mode == "api":
        q = provider.get("query") or {}
        url = q.get("url", "")
        if not url:
            out.update(status="unconfigured", detail="未配置官方用量接口 URL")
        else:
            try:
                _, _, key = _credentials(provider)
                headers = {k: str(v).replace("${KEY}", key or "")
                           for k, v in (q.get("headers") or {}).items()}
                req = urllib.request.Request(url, headers=headers, method=q.get("method", "GET"))
                with urllib.request.urlopen(req, timeout=float(q.get("timeout", 8))) as r:
                    data = json.loads(r.read().decode("utf-8", "ignore"))
                rem = _json_path(data, q.get("remaining_path", ""))
                tot = _json_path(data, q.get("total_path", ""))
                if rem is None:
                    out.update(status="parse_error", detail="接口返回里没找到剩余额度字段")
                else:
                    out.update(remaining=float(rem), total=float(tot) if tot is not None else None,
                               trust="official", status="ok", detail="厂商官方接口")
            except Exception as e:
                out.update(status="error", detail="查询失败: %s" % type(e).__name__)
    elif mode == "page":
        url = provider.get("page_url", "")
        regex = provider.get("remaining_regex", "")
        if not url or not regex:
            out.update(status="unconfigured", detail="未配置用量页 URL 或提取规则")
        else:
            text, err = _page_text(url)
            if err:
                out.update(status="error", detail=err)
            else:
                try:
                    m = re.search(regex, text or "")
                    if not m:
                        out.update(status="needs_login",
                                   detail="页面里没匹配到额度数字：可能未登录或页面改版，点「登录用量页」")
                    else:
                        val = float((m.group(1) if m.groups() else m.group(0)).replace(",", ""))
                        out.update(remaining=val, trust="page", status="ok",
                                   detail="内置浏览器读用量页（需保持登录态）")
                except Exception as e:
                    out.update(status="parse_error", detail="提取规则有误: %s" % e)
    else:
        out.update(status="unconfigured", detail="未知取数方式: %s" % mode)

    _PROBE_CACHE[pid] = (time.time(), out)
    return out


def _stable_id(base_url, model):
    """配置派生行的稳定 id：按端点+模型哈希，profiles 重排不会把用量串到别的模型上。"""
    h = hashlib.sha1(("%s|%s" % (base_url or "", model or "")).encode("utf-8")).hexdigest()
    return "qdai-" + h[:8]


def _vendor_of(url):
    try:
        return urllib.parse.urlparse(url).hostname or (url or "本机")
    except Exception:
        return url or "本机"


def qdai_providers():
    """把 配置.qdai 里的其他模型也派生成行：备用云端 profile + 本地引擎。

    只读配置，**绝不写 providers.json** —— 用户手工配的额度源（官方接口 /
    用量页 / 套餐总量）必须原样保留。当前激活的那条已由 providers.json 的
    main 代表，这里不重复派生。
    """
    cfg = qdai()
    active = (cfg.get("base_url", ""), cfg.get("model", ""))
    rows = []
    try:
        profiles = json.loads(cfg.get("profiles") or "[]")
    except Exception:
        profiles = []
    for p in (profiles if isinstance(profiles, list) else []):
        if not isinstance(p, dict):
            continue
        base, model = p.get("base_url", ""), p.get("model", "")
        if (base, model) == active:
            continue
        rows.append({
            "id": _stable_id(base, model),
            "name": p.get("name") or model or base,
            "vendor": _vendor_of(base),
            "source": "qdai-profile", "enabled": True, "tier": p.get("tier", ""),
            "mode": "local", "budget": None, "query": {},
            "kind": "cloud", "endpoint": base, "model": model,
            "masked_key": _mask(p.get("api_key", "")),
            "placeholder": "<" in base,
            "note": "配置.qdai 里的备用模型",
        })
    gguf = cfg.get("local_engine_model", "")
    if gguf:
        rows.append({
            "id": "local-engine",
            "name": "本地引擎 · " + os.path.basename(gguf),
            "vendor": "本机 llama.cpp", "source": "qdai-local", "enabled": True,
            "tier": "free", "mode": "local", "budget": None, "query": {},
            "kind": "local-engine", "endpoint": "127.0.0.1", "model": gguf,
            "masked_key": "无需 Key",
            "note": "本地推理没有额度概念：不限量，只受本机内存与速度限制",
        })
    return rows


_AUTO_DETAIL = ("网关未提供余额接口；系统已自动按 5 小时 / 7 天滚动窗口统计每次调用的"
                "真实 token 用量，实时同步，全程无需手工配置")


def all_usage(force=False):
    p = load_providers()
    cfg = qdai()
    local_mode = (cfg.get("llm_mode") or "cloud").strip() == "local"
    rows = []
    for x in p.get("providers", []):
        if not x.get("enabled", True):
            continue
        r = dict(probe(x, force=force))
        r["name"] = x.get("name", x.get("id"))
        r["vendor"] = x.get("vendor", "")
        r["tier"] = x.get("tier", "")
        r["budget"] = x.get("budget")
        r["note"] = x.get("note", "")
        r["kind"] = x.get("kind", "cloud")
        if x.get("source") == "qdai":
            r["active"] = not local_mode
            r["endpoint"] = cfg.get("base_url", "")
            r["model"] = cfg.get("model", "")
            r["masked_key"] = _mask(cfg.get("api_key", ""))
        rows.append(r)
    have = {r["id"] for r in rows}
    for x in qdai_providers():
        if x["id"] in have:
            continue
        r = dict(probe(x, force=force))
        for k in ("name", "vendor", "tier", "budget", "note", "kind",
                  "endpoint", "model", "masked_key", "placeholder"):
            if k in x:
                r[k] = x[k]
        r["active"] = local_mode and x["id"] == "local-engine"
        rows.append(r)

    # 取数两层，全部自动、零用户输入：
    #   L1 完整预设端点探测链 → 网关有余额接口时拿厂商真实余额
    #   L2 本地 5h / 7d 滚动窗口计量 → 没有接口时给真实、实时的用量数字
    windows = quota_windows()
    balance = None
    try:
        if not local_mode:
            _auto_balance_kick(cfg.get("base_url", ""), cfg.get("api_key", ""))
            snap = _auto_balance_snapshot()
            if snap and snap.get("ok") and snap.get("remaining") is not None:
                balance = snap
                for r in rows:
                    if r.get("id") == "main":
                        r["remaining"] = snap["remaining"]
                        r["unit"] = snap.get("unit", r.get("unit"))
                        r["status"] = "ok"
                        r["trust"] = ("official" if snap.get("source") == "official"
                                      else "page")
                        r["detail"] = "网关余额接口自动查询（%s · %s）" % (
                            snap.get("endpoint", ""), snap.get("field", ""))
    except Exception:
        pass

    for r in rows:
        r["windows"] = windows if r.get("id") == "main" else None
        # route() 在未开自动路由时一律把用量记到 main 名下（本地端点也是），
        # 所以别的行「已用 0」不代表真没用过，前端要如实标「未单独统计」。
        r["used_tracked"] = r["id"] == "main"
        if r.get("kind") == "local-engine":
            r["status"] = "ok"
            r["remaining"] = None
            r["unlimited"] = True
            r["detail"] = "本地推理不限量，没有额度上限"
        elif r.get("placeholder"):
            r["status"] = "unconfigured"
            r["detail"] = "端点仍是占位符，该行额度不参与统计"
        elif r.get("remaining") is None and r.get("status") != "error":
            # 网关没给余额接口时不把配置责任推给用户：如实说明，继续自动统计用量。
            r["status"] = "auto"
            r["detail"] = _AUTO_DETAIL
            r["no_source"] = False
    s = usage_summary()
    return {"providers": rows, "today": s["today"], "trend": s["trend"],
            "all_time": s["all_time"], "updated": int(time.time()),
            "windows": windows, "balance": balance,
            "llm_mode": cfg.get("llm_mode", "cloud"),
            "routing": p.get("routing", {})}


# --------------------------------------------------------------------------- #
# 免费额度雷达（只做官方免费层，不搜刮他人 Key）
# --------------------------------------------------------------------------- #
def free_tiers():
    return _read(FREE_TIERS, {"items": [], "policy": ""})


def _check_tier(it):
    url = it.get("check_url") or it.get("signup_url") or ""
    row = dict(it)
    row["reachable"] = False
    row["checked_at"] = int(time.time())
    if not url:
        return row
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 INTENT-QuotaRadar"})
        with urllib.request.urlopen(req, timeout=5) as r:
            row["reachable"] = r.status < 400
            row["http"] = r.status
    except urllib.error.HTTPError as e:
        row["reachable"] = e.code < 500
        row["http"] = e.code
    except Exception as e:
        row["detail"] = type(e).__name__
    return row


def daily_scan():
    """巡检官方免费层入口连通性 + 生成今日可用清单。并发跑，不抓取/存储任何 Key。"""
    from concurrent.futures import ThreadPoolExecutor
    data = free_tiers()
    src = list(data.get("items", []))
    try:
        with ThreadPoolExecutor(max_workers=6) as ex:
            items = list(ex.map(_check_tier, src))
    except Exception:
        items = [_check_tier(x) for x in src]
    report = {"date": _day(), "scanned_at": int(time.time()),
              "items": items,
              "available": sum(1 for x in items if x.get("reachable")),
              "note": "只检查官方入口是否可达；额度以各家官网为准，请用自己的账号领取。"}
    try:
        _write(REPORT, report)
    except Exception:
        pass
    return report


def quota_report():
    r = _read(REPORT, None)
    if not r:
        r = {"date": "", "scanned_at": 0, "items": [], "available": 0,
             "note": "尚未巡检，点「立即巡检」运行一次。"}
    r["catalog"] = free_tiers()
    r["routing"] = load_providers().get("routing", {})
    r["providers"] = public_providers()["providers"]
    return r


def set_routing(auto):
    p = load_providers()
    p.setdefault("routing", {})["auto"] = bool(auto)
    save_providers(p)
    return p["routing"]


def attach_free(tier_id, api_key, base_url="", model=""):
    """把用户自己领到的官方免费额度写入供应商表。不接收来路不明的 Key。"""
    if not api_key or len(api_key) < 8:
        return False, "Key 看起来不完整（至少 8 位）"
    data = free_tiers()
    t = next((x for x in data.get("items", []) if x.get("id") == tier_id), None)
    if not t:
        return False, "目录里没有这个免费层"
    p = load_providers()
    pid = "free-" + tier_id
    row = next((x for x in p["providers"] if x.get("id") == pid), None)
    if row is None:
        row = {"id": pid, "name": t.get("name", tier_id), "vendor": t.get("vendor", ""),
               "source": "inline", "enabled": True, "tier": "free", "mode": "local",
               "budget": None, "note": "官方免费层 · 由额度雷达接入"}
        p["providers"].append(row)
    row["api_key"] = api_key
    row["base_url"] = base_url or t.get("base_url", "")
    row["model"] = model or t.get("model", "")
    row["attached_at"] = int(time.time())
    save_providers(p)
    return True, row["name"]


# --------------------------------------------------------------------------- #
# 自动路由：只有"短、无工具"的任务才走免费额度
# --------------------------------------------------------------------------- #
def _is_local_endpoint(endpoint):
    """判断端点是否指向本机（本地推理引擎）。

    本地引擎是用户显式配置的运行目标，绝不能被「免费额度自动路由」悄悄换成
    云厂商 —— 那会让用户以为在用本地模型，其实请求早就发到云上去了，
    既浪费本地算力，也让「离线可用」这个卖点形同虚设。
    """
    s = str(endpoint or "").strip().lower()
    if not s:
        return False
    return any(h in s for h in ("127.0.0.1", "localhost", "0.0.0.0", "[::1]", "::1"))


def route(endpoint, model, key, messages, tools=None, strict=False):
    """返回 (endpoint, model, key, provider_id)。任何异常都原样返回，绝不影响聊天。"""
    try:
        # 本地引擎优先：本地端点一律不参与自动路由
        if _is_local_endpoint(endpoint):
            return endpoint, model, key, "main"
        p = load_providers()
        r = p.get("routing") or {}
        if not r.get("auto"):
            return endpoint, model, key, "main"
        if tools or strict:
            return endpoint, model, key, "main"
        text = ""
        for m in reversed(messages or []):
            if m.get("role") == "user":
                text = str(m.get("content") or "")
                break
        if not text or len(text) > int(r.get("simple_max_chars", 160)):
            return endpoint, model, key, "main"
        if any(k in text for k in r.get("complex_keywords", [])):
            return endpoint, model, key, "main"
        cands = [x for x in p.get("providers", [])
                 if x.get("enabled") and x.get("tier") == "free"]
        for x in cands:
            b, mo, k = _credentials(x)
            if b and k:
                return b, (mo or model), k, x["id"]
    except Exception:
        pass
    return endpoint, model, key, "main"
