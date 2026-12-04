# -*- coding: utf-8 -*-
"""设备联邦：一台电脑管理多台电脑，会话与任务可跨设备转移。

设计前提（必须先说清的技术事实）
--------------------------------
Windows 上**不存在**「把一个活着的窗口搬到另一台机器继续跑」的字面实现：
窗口背后是进程、句柄、显存与 DLL 地址空间，跨机器搬迁只有虚拟机/容器热迁移
做得到，代价是整台机器一起搬。真正能迁的是**会话与任务状态**——窗口只是外壳。
本模块实现的就是这个「外壳之下的连续性」：

    会话迁移  这台聊到一半 → 打包上下文 → 那台落地成新会话，接着聊
    任务委派  这台派活 → 那台用它自己的工具与模型执行 → 进度流式回传
    设备管理  一台主控看到所有受控机的状态，逐台派活

与既有架构的关系
----------------
- 复用 pc_bridge 的 token 鉴权模型与 workbench 的配对码模型，不另造一套。
- **绝不暴露 6801 工具总线**：它无鉴权，暴露局域网等于开放远程任意代码执行。
  远程任务走本模块自己的受限通道（独立端口 + 强制 Bearer + 能力协商 + 工具白名单）。
- 纯标准库，延续本项目风格。

安全模型
--------
1. 默认关闭（federation_enabled=off），显式开启才监听。
2. 配对码 6 位十六进制、15 分钟有效、**一次性**；换取长期 device token。
3. 除 /fed/hello 与 /fed/pair 外，所有端点强制 Bearer + compare_digest。
4. 受控端只存 token 的 sha256，不存明文（明文只在配对响应里出现一次）。
5. 能力（caps）分级：status / session / task。task 默认不授予。
6. 远程任务的工具集是白名单，默认只含只读与交互类，不含 code / fs 写。
7. 请求体有大小上限；配对失败有频率限制；审计日志不记会话原文。

hooks 协议（由 app.py 注入，保持本模块与 UI/宿主解耦）
----------------------------------------------------
    apply_session(payload) -> {"ok":bool, "session_id":str, "title":str}
    run_task(task, tools)  -> 迭代 ("text"|"tool"|"done"|"error", data)
    status()               -> dict（本机附加状态，如引擎/会话数）
"""
import hashlib
import hmac
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

FED_VERSION = 1
DEFAULT_PORT = 6803

CAP_STATUS = "status"
CAP_SESSION = "session"
CAP_TASK = "task"
ALL_CAPS = (CAP_STATUS, CAP_SESSION, CAP_TASK)

# 远程任务默认允许的工具：只读 + 交互，不含执行代码与写文件。
# 受控端可用 federation_task_tools 显式放宽（自负其责）。
DEFAULT_TASK_TOOLS = ("web", "browser", "screen", "skills", "kb", "memo", "remind")

PAIR_TTL = 15 * 60          # 配对码有效期
MAX_BODY = 8 * 1024 * 1024  # 请求体上限（会话包可能较大）
PAIR_MAX_FAILS = 20         # 每 IP 每窗口最多失败次数
PAIR_WINDOW = 300

# 局域网请求一律绕过系统代理：国内机器常设 http_proxy，
# 默认 opener 会把 192.168.x.x 也丢给代理，导致设备明明在线却连不上。
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _log(msg):
    sys.stdout.write("[federation %s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def lan_ip():
    """本机局域网 IP（用于展示配对地址）。取不到回落回环。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass


def _hash(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _atomic_write(path, obj):
    """先写临时文件再替换，避免掉电/并发把设备表写坏。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# 本机身份
# --------------------------------------------------------------------------- #

class Identity:
    """持久设备身份。device_id 一旦生成就不再变（换名字不换 id）。"""

    def __init__(self, root, name=""):
        self.path = os.path.join(root, "device.json")
        self._lock = threading.Lock()
        self.data = self._load(name)

    def _load(self, name):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if d.get("device_id"):
                if name and d.get("name") != name:
                    d["name"] = name
                    self._save(d)
                return d
        except Exception:
            pass
        d = {"device_id": secrets.token_hex(6),
             "name": name or socket.gethostname() or "intent-device",
             "created_at": time.time()}
        self._save(d)
        return d

    def _save(self, d):
        try:
            _atomic_write(self.path, d)
        except Exception as e:
            _log("身份落盘失败：%s" % e)

    @property
    def device_id(self):
        return self.data["device_id"]

    @property
    def name(self):
        return self.data.get("name") or "intent-device"

    def rename(self, name):
        with self._lock:
            self.data["name"] = str(name)[:64]
            self._save(self.data)
        return self.data["name"]


# --------------------------------------------------------------------------- #
# 配对表
# --------------------------------------------------------------------------- #

class PeerStore:
    """已配对设备。两个方向分开存：

    outbound  我主动配对的远端（我是主控）—— 必须存明文 token，因为要发出去
    inbound   配对过我的远端（我是受控）—— 只存 token 的 sha256
    """

    def __init__(self, root):
        self.path = os.path.join(root, "devices.json")
        self._lock = threading.Lock()
        self.data = self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            d.setdefault("outbound", [])
            d.setdefault("inbound", [])
            return d
        except Exception:
            return {"outbound": [], "inbound": []}

    def _save(self):
        try:
            _atomic_write(self.path, self.data)
        except Exception as e:
            _log("设备表落盘失败：%s" % e)

    # ---- outbound（我管别人）----
    def add_outbound(self, device_id, name, host, port, token, caps):
        with self._lock:
            self.data["outbound"] = [
                p for p in self.data["outbound"] if p.get("device_id") != device_id]
            self.data["outbound"].append({
                "device_id": device_id, "name": name, "host": host,
                "port": int(port), "token": token,
                "caps": list(caps), "paired_at": time.time(), "last_seen": 0})
            self._save()

    def outbound(self):
        with self._lock:
            return [dict(p) for p in self.data["outbound"]]

    def find_outbound(self, key):
        """按 device_id / 名称 / host 找远端。"""
        key = str(key or "").strip()
        for p in self.outbound():
            if key in (p.get("device_id"), p.get("name"), p.get("host")):
                return p
        return None

    def touch(self, device_id, ok=True):
        with self._lock:
            for p in self.data["outbound"]:
                if p.get("device_id") == device_id:
                    p["last_seen"] = time.time()
                    p["last_ok"] = bool(ok)
            self._save()

    def drop_outbound(self, device_id):
        with self._lock:
            n = len(self.data["outbound"])
            self.data["outbound"] = [p for p in self.data["outbound"]
                                     if p.get("device_id") != device_id]
            self._save()
            return n - len(self.data["outbound"])

    # ---- inbound（别人管我）----
    def add_inbound(self, device_id, name, token, caps):
        with self._lock:
            self.data["inbound"] = [
                p for p in self.data["inbound"] if p.get("device_id") != device_id]
            self.data["inbound"].append({
                "device_id": device_id, "name": name,
                "token_hash": _hash(token), "caps": list(caps),
                "paired_at": time.time()})
            self._save()

    def match_inbound(self, token):
        """按 token 找入站配对，返回记录或 None。"""
        if not token:
            return None
        h = _hash(token)
        with self._lock:
            for p in self.data["inbound"]:
                if hmac.compare_digest(p.get("token_hash", ""), h):
                    return dict(p)
        return None

    def inbound(self):
        with self._lock:
            return [{k: v for k, v in p.items() if k != "token_hash"}
                    for p in self.data["inbound"]]

    def drop_inbound(self, device_id):
        with self._lock:
            n = len(self.data["inbound"])
            self.data["inbound"] = [p for p in self.data["inbound"]
                                    if p.get("device_id") != device_id]
            self._save()
            return n - len(self.data["inbound"])


# --------------------------------------------------------------------------- #
# 迁移载荷
# --------------------------------------------------------------------------- #

def build_payload(identity, session, memories=None, reminders=None, note=""):
    """把会话打包成可跨设备传输的载荷。

    只带**能迁的东西**：会话正文、事实摘要、长期记忆、未完成提醒。
    本机绝对路径、进程句柄、浏览器会话、kb 索引天生迁不了，不打包。
    """
    return {
        "fed_version": FED_VERSION,
        "from": {"device_id": identity.device_id, "name": identity.name},
        "sent_at": time.time(),
        "note": str(note or "")[:500],
        "session": {
            "id": session.get("id", ""),
            "title": session.get("title", "迁移会话"),
            "messages": session.get("messages", []),
            "facts": session.get("facts", []),
            "updated": session.get("updated", time.time()),
        },
        "memories": list(memories or []),
        "reminders": list(reminders or []),
    }


def validate_payload(p):
    """返回 (ok, err)。只校验结构与版本，不猜内容。"""
    if not isinstance(p, dict):
        return False, "载荷不是对象"
    if int(p.get("fed_version", 0) or 0) != FED_VERSION:
        return False, "联邦协议版本不匹配（本机 v%d）" % FED_VERSION
    s = p.get("session")
    if not isinstance(s, dict):
        return False, "缺少 session"
    if not isinstance(s.get("messages", []), list):
        return False, "session.messages 必须是数组"
    return True, ""


# --------------------------------------------------------------------------- #
# 服务端
# --------------------------------------------------------------------------- #

class _TooLarge(Exception):
    pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "IntentFederation/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # 审计由 federation 自己记，不打印请求原文

    # ---- 基础 ----
    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionError, BrokenPipeError):
            pass

    def _fed(self):
        return self.server.fed

    def _bearer(self):
        auth = self.headers.get("authorization", "")
        return auth[7:].strip() if auth.lower().startswith("bearer ") else ""

    def _peer(self):
        """鉴权：返回入站配对记录或 None。"""
        return self._fed().peers.match_inbound(self._bearer())

    def _body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > MAX_BODY:
            raise _TooLarge("请求体超过上限 %d 字节" % MAX_BODY)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("请求体不是合法 JSON")

    def _client_ip(self):
        try:
            return self.client_address[0]
        except Exception:
            return "?"

    # ---- 路由 ----
    def do_GET(self):
        path = urlparse(self.path).path
        fed = self._fed()
        if path == "/fed/hello":
            # 唯一的无鉴权端点：只报身份与能力，不泄露任何业务数据
            return self._json(200, {
                "ok": True, "fed_version": FED_VERSION,
                "device_id": fed.identity.device_id, "name": fed.identity.name,
                "caps": list(fed.grantable_caps()), "pairing": True})
        peer = self._peer()
        if peer is None:
            return self._json(401, {"ok": False, "error": "未配对或 token 无效"})
        if path == "/fed/status":
            if CAP_STATUS not in peer.get("caps", []):
                return self._json(403, {"ok": False, "error": "未授予 status 能力"})
            return self._json(200, {"ok": True, **fed.status()})
        if path == "/fed/peers":
            if CAP_STATUS not in peer.get("caps", []):
                return self._json(403, {"ok": False, "error": "未授予 status 能力"})
            return self._json(200, {"ok": True, "inbound": fed.peers.inbound()})
        return self._json(404, {"ok": False, "error": "未知端点 " + path})

    def do_POST(self):
        path = urlparse(self.path).path
        fed = self._fed()
        try:
            if path == "/fed/pair":
                return self._pair()
            peer = self._peer()
            if peer is None:
                return self._json(401, {"ok": False, "error": "未配对或 token 无效"})
            body = self._body()
            if path == "/fed/session/push":
                return self._session_push(peer, body)
            if path == "/fed/task/run":
                return self._task_run(peer, body)
            if path == "/fed/revoke":
                return self._revoke(peer, body)
            return self._json(404, {"ok": False, "error": "未知端点 " + path})
        except _TooLarge as e:
            return self._json(413, {"ok": False, "error": str(e)})
        except ValueError as e:
            return self._json(400, {"ok": False, "error": str(e)})
        except Exception as e:
            return self._json(500, {"ok": False, "error": str(e)})

    # ---- 配对 ----
    def _pair(self):
        fed = self._fed()
        ip = self._client_ip()
        if not fed.pair_allowed(ip):
            return self._json(429, {"ok": False, "error": "配对尝试过于频繁，请稍后再试"})
        body = self._body()
        code = str(body.get("code", "")).strip().upper()
        hub_id = str(body.get("device_id", "")).strip()[:64]
        hub_name = str(body.get("name", "")).strip()[:64] or "未命名设备"
        if not hub_id:
            return self._json(400, {"ok": False, "error": "缺少 device_id"})
        if not fed.consume_code(code):
            fed.pair_failed(ip)
            return self._json(403, {"ok": False, "error": "配对码无效或已过期"})
        caps = fed.grantable_caps()
        token = secrets.token_hex(24)
        fed.peers.add_inbound(hub_id, hub_name, token, caps)
        fed.audit("配对成功", "%s(%s) caps=%s" % (hub_name, hub_id, ",".join(caps)))
        # 明文 token 只在这里出现一次；本机只留 sha256
        return self._json(200, {
            "ok": True, "token": token, "caps": list(caps),
            "device_id": fed.identity.device_id, "name": fed.identity.name,
            "fed_version": FED_VERSION})

    # ---- 会话迁移 ----
    def _session_push(self, peer, body):
        if CAP_SESSION not in peer.get("caps", []):
            return self._json(403, {"ok": False, "error": "未授予 session 能力"})
        ok, err = validate_payload(body)
        if not ok:
            return self._json(400, {"ok": False, "error": err})
        fed = self._fed()
        if fed.hooks is None or not hasattr(fed.hooks, "apply_session"):
            return self._json(501, {"ok": False, "error": "本机未接入会话落地能力"})
        res = fed.hooks.apply_session(body)
        if not res.get("ok"):
            return self._json(500, {"ok": False, "error": res.get("error", "落地失败")})
        fed.audit("收到会话", "来自 %s，%d 条消息 → %s" % (
            peer.get("name", "?"), len(body["session"].get("messages", [])),
            res.get("session_id", "?")))
        return self._json(200, {"ok": True, **res})

    # ---- 远程任务（SSE 流式）----
    def _task_run(self, peer, body):
        if CAP_TASK not in peer.get("caps", []):
            return self._json(403, {"ok": False,
                                    "error": "未授予 task 能力（受控端需开启 federation_allow_task）"})
        task = str(body.get("task", "")).strip()
        if not task:
            return self._json(400, {"ok": False, "error": "缺少 task"})
        fed = self._fed()
        if fed.hooks is None or not hasattr(fed.hooks, "run_task"):
            return self._json(501, {"ok": False, "error": "本机未接入任务执行能力"})
        tools = fed.task_tools()
        fed.audit("执行远程任务", "来自 %s，工具=%s" % (peer.get("name", "?"), ",".join(tools)))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def emit(kind, data):
            line = "data: " + json.dumps({"kind": kind, "data": data},
                                         ensure_ascii=False) + "\n\n"
            self.wfile.write(line.encode("utf-8"))
            self.wfile.flush()

        try:
            emit("start", {"device_id": fed.identity.device_id,
                           "name": fed.identity.name, "tools": list(tools)})
            for kind, data in fed.hooks.run_task(task, tools):
                emit(kind, data)
            emit("end", {})
        except (ConnectionError, BrokenPipeError):
            fed.audit("远程任务中断", "主控断开连接")
        except Exception as e:
            try:
                emit("error", str(e))
            except Exception:
                pass

    def _revoke(self, peer, body):
        target = str(body.get("device_id", "")).strip()
        # 只能撤销自己的配对：否则任一已配对设备都能踢掉别的设备
        if target != peer.get("device_id"):
            return self._json(403, {"ok": False, "error": "只能撤销自己的配对"})
        n = self._fed().peers.drop_inbound(target)
        self._fed().audit("撤销配对", target)
        return self._json(200, {"ok": True, "removed": n})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, fed):
        self.fed = fed
        super().__init__(addr, _Handler)


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #

class FedClient:
    """主控侧调用远端。所有请求免代理（局域网不该走代理）。"""

    def __init__(self, host, port, token="", timeout=20):
        self.base = "http://%s:%d" % (host, int(port))
        self.token = token
        self.timeout = timeout

    def _req(self, method, path, body=None, timeout=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        with _NO_PROXY.open(req, timeout=timeout or self.timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def hello(self):
        return self._req("GET", "/fed/hello", timeout=6)

    def pair(self, code, device_id, name):
        return self._req("POST", "/fed/pair",
                         {"code": code, "device_id": device_id, "name": name}, timeout=10)

    def status(self):
        return self._req("GET", "/fed/status")

    def push_session(self, payload):
        return self._req("POST", "/fed/session/push", payload, timeout=60)

    def revoke(self, device_id):
        return self._req("POST", "/fed/revoke", {"device_id": device_id})

    def run_task(self, task):
        """派任务并流式产出 (kind, data)。"""
        data = json.dumps({"task": task}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + "/fed/task/run", data=data,
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + self.token}, method="POST")
        with _NO_PROXY.open(req, timeout=max(self.timeout, 300)) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except Exception:
                    continue
                yield ev.get("kind", ""), ev.get("data")


# --------------------------------------------------------------------------- #
# 管理器
# --------------------------------------------------------------------------- #

class Federation:
    """设备联邦总管：身份 + 配对表 + 服务 + 主控操作。"""

    def __init__(self, cfg, hooks=None):
        self.cfg = cfg
        self.root = cfg.get("project_root", ".")
        self.enabled = bool(cfg.get("federation_enabled", False))
        self.host = cfg.get("federation_host", "0.0.0.0")
        self.port = int(cfg.get("federation_port", DEFAULT_PORT) or DEFAULT_PORT)
        self.allow_task = bool(cfg.get("federation_allow_task", False))
        self.identity = Identity(self.root, cfg.get("federation_name", ""))
        self.peers = PeerStore(self.root)
        self.hooks = hooks
        self.server = None
        self._thread = None
        self._code = None
        self._code_exp = 0.0
        self._pair_fails = {}
        self._lock = threading.Lock()
        self._audit_path = os.path.join(self.root, "federation.log")

    # ---- 能力与工具 ----
    def grantable_caps(self):
        caps = [CAP_STATUS, CAP_SESSION]
        if self.allow_task:
            caps.append(CAP_TASK)
        return caps

    def task_tools(self):
        raw = str(self.cfg.get("federation_task_tools", "") or "").strip()
        if raw:
            return tuple(t.strip() for t in raw.split(",") if t.strip())
        return DEFAULT_TASK_TOOLS

    # ---- 配对码 ----
    def new_code(self):
        with self._lock:
            self._code = secrets.token_hex(3).upper()
            self._code_exp = time.time() + PAIR_TTL
            return self._code

    def peek_code(self):
        with self._lock:
            if not self._code or time.time() > self._code_exp:
                self._code = secrets.token_hex(3).upper()
                self._code_exp = time.time() + PAIR_TTL
            return self._code

    def consume_code(self, code):
        """校验并**作废**配对码（一次性）。"""
        with self._lock:
            if not self._code or time.time() > self._code_exp:
                return False
            if not hmac.compare_digest(self._code, str(code or "").strip().upper()):
                return False
            self._code = None
            self._code_exp = 0.0
            return True

    def pair_allowed(self, ip):
        now = time.time()
        with self._lock:
            hits = [t for t in self._pair_fails.get(ip, []) if now - t < PAIR_WINDOW]
            self._pair_fails[ip] = hits
            return len(hits) < PAIR_MAX_FAILS

    def pair_failed(self, ip):
        with self._lock:
            self._pair_fails.setdefault(ip, []).append(time.time())

    # ---- 审计 ----
    def audit(self, action, detail):
        line = "%s\t%s\t%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), action, detail)
        try:
            with open(self._audit_path, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass
        _log("%s：%s" % (action, detail))

    # ---- 服务生命周期 ----
    def start(self):
        if self.server is not None:
            return True, "已在运行"
        if not self.enabled:
            return False, "设备联邦未启用（federation_enabled=off）"
        try:
            self.server = _Server((self.host, self.port), self)
        except OSError as e:
            self.server = None
            return False, "监听 %s:%d 失败：%s" % (self.host, self.port, e)
        self._thread = threading.Thread(target=self.server.serve_forever,
                                        daemon=True, name="federation")
        self._thread.start()
        where = "%s:%d" % (self.host, self.port)
        if self.host not in ("127.0.0.1", "::1", "localhost"):
            _log("已监听 %s（局域网可达，配对地址 %s:%d）" % (where, lan_ip(), self.port))
        else:
            _log("已监听 %s（仅本机）" % where)
        return True, "已启动 " + where

    def stop(self):
        srv, self.server = self.server, None
        if srv is None:
            return True
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        _log("已停止")
        return True

    def running(self):
        return self.server is not None

    # ---- 本机状态 ----
    def status(self):
        d = {"device_id": self.identity.device_id, "name": self.identity.name,
             "fed_version": FED_VERSION, "running": self.running(),
             "port": self.port, "caps": self.grantable_caps(),
             "task_tools": list(self.task_tools()),
             "paired_inbound": len(self.peers.inbound()),
             "paired_outbound": len(self.peers.outbound())}
        if self.hooks is not None and hasattr(self.hooks, "status"):
            try:
                d.update(self.hooks.status() or {})
            except Exception:
                pass
        return d

    # ---- 主控操作 ----
    def pair_with(self, host, code, port=None):
        """主动配对远端：拿配对码换长期 token 并记入设备表。"""
        port = int(port or self.port)
        cli = FedClient(host, port)
        try:
            hello = cli.hello()
        except Exception as e:
            return {"ok": False, "error": "连不上 %s:%d：%s" % (host, port, e)}
        if not hello.get("ok"):
            return {"ok": False, "error": "对端不是 intent 联邦服务"}
        try:
            res = cli.pair(code, self.identity.device_id, self.identity.name)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode("utf-8")).get("error", "")
            except Exception:
                pass
            return {"ok": False, "error": detail or ("配对被拒（HTTP %d）" % e.code)}
        except Exception as e:
            return {"ok": False, "error": "配对失败：%s" % e}
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error", "配对失败")}
        self.peers.add_outbound(res["device_id"], res.get("name", host),
                                host, port, res["token"], res.get("caps", []))
        self.audit("已配对远端", "%s(%s) caps=%s" % (
            res.get("name", host), res["device_id"], ",".join(res.get("caps", []))))
        return {"ok": True, "device_id": res["device_id"],
                "name": res.get("name", host), "caps": res.get("caps", [])}

    def _client_for(self, key):
        p = self.peers.find_outbound(key)
        if p is None:
            return None, None
        return p, FedClient(p["host"], p["port"], p["token"])

    def remote_status(self, key):
        p, cli = self._client_for(key)
        if cli is None:
            return {"ok": False, "error": "没有这台设备：%s" % key}
        try:
            res = cli.status()
            self.peers.touch(p["device_id"], True)
            return res
        except Exception as e:
            self.peers.touch(p["device_id"], False)
            return {"ok": False, "error": str(e)}

    def send_session(self, key, payload):
        p, cli = self._client_for(key)
        if cli is None:
            return {"ok": False, "error": "没有这台设备：%s" % key}
        ok, err = validate_payload(payload)
        if not ok:
            return {"ok": False, "error": err}
        try:
            res = cli.push_session(payload)
            self.peers.touch(p["device_id"], bool(res.get("ok")))
            if res.get("ok"):
                self.audit("会话已送出", "→ %s，会话 %s" % (
                    p.get("name", key), res.get("session_id", "?")))
            return res
        except Exception as e:
            self.peers.touch(p["device_id"], False)
            return {"ok": False, "error": str(e)}

    def dispatch(self, key, task):
        """派任务到远端，产出 (kind, data) 流。"""
        p, cli = self._client_for(key)
        if cli is None:
            yield "error", "没有这台设备：%s" % key
            return
        if CAP_TASK not in p.get("caps", []):
            yield "error", "该设备未授予 task 能力（受控端需开 federation_allow_task 后重新配对）"
            return
        self.audit("派任务", "→ %s" % p.get("name", key))
        try:
            for kind, data in cli.run_task(task):
                yield kind, data
            self.peers.touch(p["device_id"], True)
        except Exception as e:
            self.peers.touch(p["device_id"], False)
            yield "error", str(e)

    def forget(self, key):
        p = self.peers.find_outbound(key)
        if p is None:
            return {"ok": False, "error": "没有这台设备：%s" % key}
        try:
            FedClient(p["host"], p["port"], p["token"]).revoke(self.identity.device_id)
        except Exception:
            pass  # 对端离线也要能本地忘掉
        self.peers.drop_outbound(p["device_id"])
        self.audit("忘掉设备", p.get("name", key))
        return {"ok": True}

    def discover(self, subnet_hint="", timeout=0.4, limit=254):
        """在本网段扫 /fed/hello 找未配对的 intent 设备。

        并发探测，只认联邦指纹，不做端口扫描式的广谱探测。
        """
        base = subnet_hint or lan_ip()
        parts = str(base).split(".")
        if len(parts) != 4:
            return []
        prefix = ".".join(parts[:3])
        found = []
        lock = threading.Lock()

        def probe(i):
            host = "%s.%d" % (prefix, i)
            try:
                res = FedClient(host, self.port, timeout=timeout).hello()
                if res.get("ok") and res.get("fed_version") == FED_VERSION:
                    with lock:
                        found.append({"host": host, "port": self.port,
                                      "device_id": res.get("device_id"),
                                      "name": res.get("name"),
                                      "caps": res.get("caps", [])})
            except Exception:
                pass

        threads = []
        for i in range(1, limit + 1):
            t = threading.Thread(target=probe, args=(i,), daemon=True)
            t.start()
            threads.append(t)
            if len(threads) >= 64:
                for t in threads:
                    t.join(timeout + 0.6)
                threads = []
        for t in threads:
            t.join(timeout + 0.6)
        known = {p["device_id"] for p in self.peers.outbound()}
        for f in found:
            f["paired"] = f["device_id"] in known
        found.sort(key=lambda x: x["host"])
        return found