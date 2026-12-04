# -*- coding: utf-8 -*-
"""三端口服务（语义钉死，对齐 ai_service §4.4.1）：

  6800 裸文本行   人/程序对话入口（STATUS/HELLO/ECHO/HELP/SKILLS/CHAT/BROWSER）
  6801 JSON 行    内部工具转发（消息总线起点：唯一工具执行通道）
  6802 HTTP       对外 OpenAI 兼容 API（/v1/models、/v1/chat/completions SSE）
"""
import asyncio
import json
import os
import queue
import time
import urllib.parse

from . import llm
from .local_engine import LocalEngine, resolve_llm
from .loop import AgentLoop
from .prompts import build_system_prompt

_LOOPBACK = ("127.0.0.1", "::1")

# companion（如阿觉）走 agent 模式时，只给它这组「安全工具」：
# 联网搜索 / 浏览器读取 / 屏幕读取 / 技能列表 / 提醒。
# 绝不暴露 fs、code、organize 等会改本机文件或执行代码的强力工具——
# 一个生活助手桌宠不该拥有这些能力。
_COMPANION_TOOLS = ("web", "browser", "screen", "skills", "remind")


class _ToolSubset:
    """ToolBus 的只读视图：只暴露 allow 里的工具，其余一律拒绝。

    用于给 companion（阿觉）一套受限的工具集，避免它拿到 fs/code 等危险工具。
    """

    def __init__(self, bus, allow):
        self._bus = bus
        self._allow = set(allow)

    def enabled(self):
        return [n for n in self._bus.enabled() if n in self._allow]

    def openai_schemas(self):
        out = []
        for s in self._bus.openai_schemas():
            n = (s.get("function") or {}).get("name")
            if n in self._allow:
                out.append(s)
        return out

    def invoke(self, name, args):
        if name not in self._allow:
            return False, "companion 不可使用该工具：%s" % name
        return self._bus.invoke(name, args)


def _run_companion_agent(ctx, base, model, key, messages):
    """companion（阿觉）走 AgentLoop：保留其自带的人格 system prompt，
    但只给它一组安全工具（web/browser/screen/skills/remind）。

    返回最终正文；过程中工具调用、错误都由 AgentLoop 内部处理。
    """
    safe = _ToolSubset(ctx.bus, _COMPANION_TOOLS)
    loop = AgentLoop(ctx.cfg, safe, ctx.browser, ctx.history)
    final = ""
    for kind, payload in loop.run(base, model, key, messages):
        if kind == "done":
            final = payload.get("content", "")
        elif kind == "error" and not final:
            final = "[错误] " + str(payload)
    return final or ""


class Context:
    """装配好的运行时（config + ToolBus + 浏览器 + 会话历史）。"""

    def __init__(self, cfg, bus, browser, history, engine=None):
        self.cfg = cfg
        self.bus = bus
        self.browser = browser
        self.history = history
        self.agent = AgentLoop(cfg, bus, browser, history)
        # 桌面端(agent/app.py)会注入自己的 LocalEngine 实例，好让 GUI 面板
        # 控制同一个引擎；无界面入口(agent/main.py)不传，这里自建一个。
        self.engine = engine if engine is not None else LocalEngine(cfg)

    def endpoint(self):
        """解析本次请求实际端点：本地引擎优先，不可用时按策略降级。"""
        base, model, key, source = resolve_llm(self.cfg, self.engine)
        self._last_source = source
        return base, model, key


# ---------- 6800 ----------

async def serve_6800(ctx):
    host, port = ctx.cfg["host"], ctx.cfg["port_6800"]

    async def handle(reader, writer):
        peer = writer.get_extra_info("peername")
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                cmd = line.decode("utf-8", "replace").strip()
                if not cmd:
                    continue
                head, _, rest = cmd.partition(" ")
                if head.upper() == "CHATS":
                    # 流式对话：边生成边推，结束后关闭连接（客户端按 EOF 判定结束）
                    if not rest:
                        writer.write(b"usage: CHATS <message>\n")
                        continue
                    await chat_stream(ctx, writer, rest)
                    return
                reply = await _dispatch_6800(ctx, cmd)
                writer.write((reply + "\n").encode("utf-8"))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, host, port)
    print("[6800] 对话入口就绪 %s:%s" % (host, port))
    return server


async def _dispatch_6800(ctx, cmd):
    head, _, rest = cmd.partition(" ")
    head = head.upper()
    if head == "STATUS":
        eng = ctx.cfg["llm_mode"]
        ok = bool(ctx.endpoint()[0])
        return "STATUS|引擎=%s|端点=%s|浏览器=%s|工具=%s" % (
            eng, "已配置" if ok else "未配置",
            "就绪" if ctx.browser.available() else ("未启用" if ctx.browser.error else "未启动"),
            ",".join(ctx.bus.enabled()) or "无")
    if head == "HELLO":
        return "你好，这里是 intent（Windows Agent）。能力摘要：%s" % ", ".join(ctx.bus.enabled())
    if head == "ECHO":
        return rest
    if head == "HELP":
        return "STATUS|HELLO|ECHO <文本>|HELP|SKILLS LIST|CHAT <消息>|BROWSER <指令>|QUIT"
    if head == "SKILLS":
        if rest.strip().upper() == "LIST":
            return ctx.bus.dispatch(json.dumps({"tool": "skills", "args": {}}))
        return "用法: SKILLS LIST"
    if head == "BROWSER":
        if "browser" not in ctx.bus.enabled():
            return "浏览器工具未启用（配置 tools 未含 browser）"
        return await asyncio.to_thread(ctx.browser.execute, rest)
    if head == "CHAT":
        if not rest:
            return "用法: CHAT <消息>"
        return await chat_once(ctx, rest)
    return "未知指令（HELP 查看列表）"


async def chat_once(ctx, user_text, scenario="chat"):
    """一次完整对话：最小 system 片段 + 事实摘要注入 + LLM 调用 + 轮末压缩。

    agent_enabled=on 时走 AgentLoop：模型可自主调用工具，多轮直到给出最终答复。
    """
    base, model, key = ctx.endpoint()
    if not base:
        return "LLM 未配置（检查 配置.qdai 的 base_url / api_key）"
    system = build_system_prompt(
        ctx.bus.enabled(), scenario=scenario,
        skills_dir=os.path.join(ctx.cfg["project_root"], "skills"))
    facts = ctx.history.inject()
    messages = [{"role": "system", "content": (system + ("\n" + facts if facts else ""))},
                {"role": "user", "content": user_text}]

    if not ctx.cfg.get("agent_enabled", True):
        ok, out = await asyncio.to_thread(llm.chat, base, model, key, messages, False)
        if not ok:
            return "[错误] " + out
        ctx.history.add_turn(user_text, out)   # TurnFact：只留摘要，不留全量
        return out

    # agent 模式：多轮工具调用循环
    final = ""
    tool_names = []
    loop = ctx.agent

    def _run():
        nonlocal final, tool_names
        for kind, payload in loop.run(base, model, key, messages):
            if kind == "done":
                final = payload.get("content", "")
                tool_names = payload.get("tools", [])
            elif kind == "error":
                # payload 可能是 dict（含 kind/msg）或纯字符串
                if isinstance(payload, dict):
                    final = "[错误] " + str(payload.get("msg", payload))
                else:
                    final = "[错误] " + str(payload)

    await asyncio.to_thread(_run)
    ctx.history.add_turn(user_text, final, tool_names)
    return final


async def chat_stream(ctx, writer, user_text, scenario="chat"):
    """流式对话：把 AgentLoop 产出的 text/tool 事件实时推给 6800 客户端，
    结束后由调用方关闭连接（客户端按 EOF 判定结束）。

    与 chat_once 共用 system/facts 注入与历史压缩，只是把「整段返回」
    改成「逐 token 推送」，让终端能即时显示首字。
    """
    base, model, key = ctx.endpoint()
    if not base:
        writer.write("LLM 未配置（检查 配置.qdai 的 base_url / api_key）\n".encode("utf-8"))
        return
    system = build_system_prompt(
        ctx.bus.enabled(), scenario=scenario,
        skills_dir=os.path.join(ctx.cfg["project_root"], "skills"))
    facts = ctx.history.inject()
    messages = [{"role": "system", "content": (system + ("\n" + facts if facts else ""))},
                {"role": "user", "content": user_text}]

    if not ctx.cfg.get("agent_enabled", True):
        ok, gen = await asyncio.to_thread(llm.chat, base, model, key, messages, True)
        if not ok:
            writer.write(("[错误] " + gen + "\n").encode("utf-8"))
            return
        try:
            for tok in gen:
                writer.write(tok.encode("utf-8"))
                await writer.drain()
        except (ConnectionError, BrokenPipeError):
            return
        return

    # agent 模式：跨线程把 AgentLoop 事件转成网络写入
    q: "queue.Queue" = queue.Queue()

    def _run():
        try:
            for kind, payload in ctx.agent.run(base, model, key, messages):
                q.put((kind, payload))
        except Exception as e:  # 线程内异常不能上抛到事件循环，转成事件
            q.put(("error", str(e)))
        q.put(None)

    async def pump():
        while True:
            item = await asyncio.to_thread(q.get)
            if item is None:
                break
            kind, payload = item
            try:
                if kind == "text":
                    writer.write(payload.encode("utf-8"))
                    await writer.drain()
                elif kind == "tool_start":
                    name = payload.get("name") if isinstance(payload, dict) else payload
                    writer.write(("\n[调用工具: %s]\n" % name).encode("utf-8"))
                    await writer.drain()
                elif kind == "notice":
                    writer.write(("\n[%s]\n" % payload).encode("utf-8"))
                    await writer.drain()
                # thinking 等其它事件在终端不展示，避免输出噪杂
            except (ConnectionError, BrokenPipeError):
                return

    await asyncio.gather(asyncio.to_thread(_run), pump())



# ---------- 6801 ----------

async def serve_6801(ctx):
    host, port = ctx.cfg["host"], ctx.cfg["port_6801"]

    async def handle(reader, writer):
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                out = await asyncio.to_thread(ctx.bus.dispatch, line.decode("utf-8", "replace"))
                writer.write((out + "\n").encode("utf-8"))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, host, port)
    print("[6801] 内部工具总线就绪 %s:%s（总线起点）" % (host, port))
    return server


# ---------- 6802 ----------

async def serve_6802(ctx):
    host = ctx.cfg["http_host"]
    port = ctx.cfg["http_port"]
    if not ctx.cfg["http_enabled"]:
        print("[6802] HTTP API 已关闭（http_enabled=off）")
        return None
    external = host not in _LOOPBACK

    async def handle(reader, writer):
        try:
            req_line = await reader.readline()
            if not req_line:
                return
            method, path, _ = req_line.decode("latin1").split(" ", 2)
            headers = {}
            while True:
                h = await reader.readline()
                if h in (b"\r\n", b"\n", b""):
                    break
                k, _, v = h.decode("latin1").partition(":")
                headers[k.strip().lower()] = v.strip()
            body = b""
            n = int(headers.get("content-length", 0) or 0)
            if n:
                body = await reader.readexactly(n)

            # 对外监听强制 Bearer 鉴权（对齐 §4.4.3）
            if external:
                auth = headers.get("authorization", "")
                if auth != "Bearer " + ctx.cfg.get("api_key", "\x00"):
                    await _http(writer, 401, {"error": "unauthorized"})
                    return

            parsed = urllib.parse.urlparse(path)
            if method == "GET" and parsed.path == "/v1/models":
                _, model, _ = ctx.endpoint()
                await _http(writer, 200, {"object": "list", "data": [
                    {"id": model, "object": "model", "owned_by": "qd"}]}, method="GET")
            elif method == "POST" and parsed.path == "/v1/chat/completions":
                await _chat_completions(ctx, writer, body)
            else:
                await _http(writer, 404, {"error": "not found"})
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, host, port)
    print("[6802] OpenAI兼容API就绪 %s:%s%s" % (host, port, "（对外：强制Bearer）" if external else ""))
    return server


async def _chat_completions(ctx, writer, body):
    try:
        req = json.loads(body.decode("utf-8"))
        messages = req.get("messages")
        if not req.get("model") or not messages:
            return await _http(writer, 400, {"error": "缺 model 或 messages"})
    except Exception:
        return await _http(writer, 400, {"error": "请求体非法"})

    base, model, key = ctx.endpoint()
    if not base:
        return await _http(writer, 502, {"error": "上游未配置"})

    # companion（如阿觉）请求走 agent 模式：可调用联网/浏览器等安全工具。
    # 注意：agent 模式下走 AgentLoop（带工具），非 agent 才是裸透传——
    # 裸透传给模型的是「训练知识」，没有实时联网能力。
    if req.get("agent"):
        try:
            final = await asyncio.to_thread(
                _run_companion_agent, ctx, base, req.get("model", model), key, messages)
        except Exception as e:
            final = "[错误] " + str(e)
        if not final:
            final = "[宿主没有返回内容，阿觉一时说不上话。]"
        cid = "chatcmpl-qd-%d" % int(time.time())
        return await _http(writer, 200, {
            "id": cid, "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": final},
                         "finish_reason": "stop"}]})

    stream = bool(req.get("stream"))
    # 对外 API 透传给模型；内部工具调用不经 6802（那是 6801 的职责）
    ok, out = await asyncio.to_thread(llm.chat, base, req.get("model", model), key, messages, stream)
    if not ok:
        code = 504 if "timed out" in str(out).lower() else 502
        return await _http(writer, code, {"error": out})

    cid = "chatcmpl-qd-%d" % int(time.time())
    if not stream:
        return await _http(writer, 200, {
            "id": cid, "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": out},
                         "finish_reason": "stop"}]})

    # SSE 流式
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                 b"Cache-Control: no-cache\r\nConnection: close\r\n\r\n")
    try:
        for chunk in out:
            data = json.dumps({"id": cid, "object": "chat.completion.chunk",
                               "choices": [{"index": 0, "delta": {"content": chunk}}]},
                              ensure_ascii=False)
            writer.write(("data: %s\n\n" % data).encode("utf-8"))
            await writer.drain()
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()
    except ConnectionError:
        pass


async def _http(writer, code, obj, method="POST"):
    payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized",
              404: "Not Found", 502: "Bad Gateway", 504: "Gateway Timeout"}[code]
    head = ("HTTP/1.1 %d %s\r\nContent-Type: application/json\r\n"
            "Content-Length: %d\r\nConnection: close\r\n\r\n") % (code, reason, len(payload))
    writer.write(head.encode("latin1") + payload)
    await writer.drain()
