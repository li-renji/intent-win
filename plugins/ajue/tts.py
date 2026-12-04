# -*- coding: utf-8 -*-
"""阿觉的「声音」：文本转语音（TTS）。

这一版重点解决两件事
--------------------
1. **播不出来**：旧实现在 Windows 上用 ``System.Media.SoundPlayer`` 去放 mp3，
   而 SoundPlayer **只认 wav**，所以「合成成功、但听不见」。现在改成优先用
   ``winmm`` 的 MCI 接口播放（支持 mp3），中文路径也不会被截断。
2. **音色太单一**：除了微软 Edge 的免费在线音色，新增了一类通用通道——
   **OpenAI 兼容的 /v1/audio/speech**（硅基流动、火山方舟、302.AI、OpenAI…
   都提供这种接口，很多还有免费额度），填好地址/密钥/模型/音色即可用。

配置落在 ``plugin_data/ajue/tts.json``，桌宠的「语音」面板可以直接改。

典型用法：
    import tts
    tts.set_data_dir(DATA_DIR)
    tts.speak("今天也要照顾好自己呀。")
    tts.speak_async("好的，我记下来了。")
"""
import io
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time

# 项目根目录与本地 TTS 模型目录：全部由本文件位置推导，换盘符/U 盘也能用。
# tts.py 位于 <root>/plugins/ajue/tts.py，往上三层就是项目根。
_INTENT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
_TTS_MODEL_DIR = os.path.join(_INTENT_ROOT, ".tts-models", "kokoro")

# 微软 Edge 在线音色（免费，音质最自然）
DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"

_lock = threading.Lock()
_http_lock = threading.Lock()

_DATA_DIR = None
_cfg_cache = None

# HTTP 超时（秒）
HTTP_TIMEOUT = 60


# --------------------------------------------------------------------------
# 供应商预设：都是「免费或有大额免费额度、便宜」的一档。
# base_url 填到能拼出 `<base_url>/audio/speech` 的那一级（通常是以 /v1 结尾）。
# 具体可用的 model / voice 以厂商当期文档为准，填错时错误信息会原样带回。
# --------------------------------------------------------------------------
PRESETS = [
    {
        "id": "edge",
        "name": "微软 Edge 在线语音（免费）",
        "kind": "edge",
        "base_url": "",
        "model": "",
        "voice": DEFAULT_VOICE,
        "note": "免密钥、免注册，音色最自然；需要联网。",
    },
    {
        "id": "siliconflow",
        "name": "硅基流动 SiliconFlow（有免费额度）",
        "kind": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "FunAudioLLM/CosyVoice2-0.5B",
        "voice": "anna",
        "voices": ["anna", "alex", "bella", "benjamin", "charles", "claire",
                   "david", "diana"],
        "note": "注册即送额度，音色偏日常口语。",
    },
    {
        "id": "volcark",
        "name": "火山方舟 · 豆包语音",
        "kind": "openai",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-tts",
        "voice": "zh_female_wanwanxiaohe_mars_bigtts",
        "note": "豆包同款语音，按量计费很便宜；model 需填方舟上的接入点 ID。",
    },
    {
        "id": "openai",
        "name": "OpenAI 官方 TTS",
        "kind": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini-tts",
        "voice": "alloy",
        "voices": ["alloy", "ash", "coral", "echo", "fable", "onyx",
                   "nova", "sage", "shimmer"],
        "note": "效果最好，但需付费且需自行解决网络可达。",
    },
    {
        "id": "custom",
        "name": "自定义（其他 OpenAI 兼容厂商）",
        "kind": "openai",
        "base_url": "",
        "model": "",
        "voice": "",
        "note": "任何提供 POST <base>/audio/speech 的服务都能填进来。",
    },
    {
        "id": "sapi",
        "name": "Windows 系统语音（离线兜底）",
        "kind": "sapi",
        "base_url": "",
        "model": "",
        "voice": "",
        "note": "不联网也能说话，音色偏机械；仅在 Windows 上可用。",
    },
    {
        "id": "local",
        "name": "本地 Kokoro（离线 · 永久免费）",
        "kind": "local",
        "base_url": "",
        "model": "kokoro-v1.0.onnx",
        "voice": "zm_yunjian",
        "voices": ["zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang",
                   "zf_xiaoxiao", "zf_xiaobei", "zf_xiaoni", "zf_xiaoyi"],
        "note": "模型放在项目内 .tts-models/kokoro，完全离线可用；"
                "需要 onnxruntime + numpy，首次加载约 1~6 秒。",
    },
]

# edge-tts 里比较常用、且中文友好的一批音色
EDGE_ZH_VOICES = [
    "zh-CN-XiaoxiaoNeural", "zh-CN-YunxiNeural", "zh-CN-YunjianNeural",
    "zh-CN-YunxiaNeural", "zh-CN-YunyangNeural", "zh-CN-liaoning-XiaobeiNeural",
    "zh-CN-shaanxi-XiaoniNeural", "zh-HK-WanLungNeural", "zh-TW-HsiaoChenNeural",
    "zh-CN-XiaoyiNeural", "zh-CN-YunyeNeural",
]


# --------------------------------------------------------------------------
# 配置读写
# --------------------------------------------------------------------------
DEFAULTS = {
    "provider": "auto",        # auto | edge | openai | sapi | off
    "preset": "edge",          # 当前套用的预设（只是为了方便回填）
    "voice": DEFAULT_VOICE,
    "rate": "+0%",             # edge 专用语速
    "volume": "+0%",           # edge 专用音量
    "openai": {
        "base_url": "",
        "api_key": "",
        "model": "",
        "voice": "",
        "format": "mp3",
        "speed": 1.0,
    },
    "local": {
        "model_path": os.path.join(_TTS_MODEL_DIR, "kokoro-v1.0.onnx"),
        "voices_path": os.path.join(_TTS_MODEL_DIR, "voices-v1.0.bin"),
        "model": "kokoro-v1.0.onnx",
        "voice": "zm_yunjian",
        "speed": 1.0,
    },
}


def set_data_dir(path):
    """指定插件数据目录（tts.json 存在这里）。"""
    global _DATA_DIR, _cfg_cache
    _DATA_DIR = path
    _cfg_cache = None


def _cfg_path():
    d = _DATA_DIR or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "data")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, "tts.json")


def _deep_merge(base, patch):
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(refresh=False):
    global _cfg_cache
    if _cfg_cache is not None and not refresh:
        return _cfg_cache
    cfg = json.loads(json.dumps(DEFAULTS))          # 深拷贝
    try:
        with open(_cfg_path(), encoding="utf-8") as f:
            cfg = _deep_merge(cfg, json.load(f))
    except Exception:
        pass
    _cfg_cache = cfg
    return cfg


def save_config(patch):
    """合并写入并返回最新配置。找不到数据目录也不抛异常。"""
    global _cfg_cache
    cfg = _deep_merge(load_config(refresh=True), patch or {})
    _cfg_cache = cfg
    try:
        with open(_cfg_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return cfg


def _host_api_key():
    """OpenAI 兼容通道没填密钥时，借用宿主 Agent 已配好的那把（同一个生态）。"""
    try:
        from agent.config import load_config as _host_cfg
        return str(_host_cfg().get("api_key") or "")
    except Exception:
        return ""


def openai_cfg():
    """返回 OpenAI 兼容通道的完整参数（含密钥补全）。"""
    cfg = load_config()
    oa = dict(cfg.get("openai") or {})
    key = (oa.get("api_key") or "").strip()
    if not key:
        key = _host_api_key()
    return {
        "base_url": (oa.get("base_url") or "").strip().rstrip("/"),
        "api_key": key,
        "model": (oa.get("model") or "").strip(),
        "voice": (oa.get("voice") or "").strip(),
        "format": (oa.get("format") or "mp3").strip() or "mp3",
        "speed": float(oa.get("speed") or 1.0),
        "key_source": "plugin" if (oa.get("api_key") or "").strip()
                      else ("host" if key else "none"),
    }


# --------------------------------------------------------------------------
# 可用性
# --------------------------------------------------------------------------
def edge_available():
    try:
        import importlib
        importlib.import_module("edge_tts")
        return True
    except Exception:
        return False


def _find_powershell():
    import shutil
    exe = shutil.which("powershell") or shutil.which("powershell.exe")
    if exe:
        return exe
    windir = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    for cand in (os.path.join(windir, "System32", "WindowsPowerShell", "v1.0",
                              "powershell.exe"),
                 os.path.join(windir, "SysNative", "WindowsPowerShell", "v1.0",
                              "powershell.exe")):
        if os.path.exists(cand):
            return cand
    return None


def sapi_available():
    return sys.platform == "win32" and _find_powershell() is not None


def openai_available():
    c = openai_cfg()
    return bool(c["base_url"] and c["api_key"] and c["model"])


def provider_chain():
    """按当前 provider 设置，返回真正会依次尝试的通道列表。"""
    p = (load_config().get("provider") or "auto").strip().lower()
    if p in ("off", "none", "disable"):
        return []
    if p == "edge":
        return ["edge", "sapi"]
    if p == "openai":
        return ["openai", "edge", "sapi"]
    if p == "local":
        return (["local"] if local_available() else []) + ["edge", "sapi"]
    if p == "sapi":
        return ["sapi"]
    # auto：本地模型已就位时优先走离线通道，其次才联网
    chain = []
    if local_available():
        chain.append("local")
    if openai_available():
        chain.append("openai")
    if edge_available():
        chain.append("edge")
    if sapi_available():
        chain.append("sapi")
    return chain


def available():
    return bool(provider_chain())


def info():
    """给 UI 用的一份快照。"""
    cfg = load_config()
    oa = openai_cfg()
    return {
        "available": available(),
        "provider": cfg.get("provider", "auto"),
        "preset": cfg.get("preset", "edge"),
        "voice": cfg.get("voice", DEFAULT_VOICE),
        "rate": cfg.get("rate", "+0%"),
        "volume": cfg.get("volume", "+0%"),
        "presets": PRESETS,
        "openai": {k: v for k, v in oa.items() if k != "api_key"},
        "openai_has_key": bool(oa.get("api_key")),
        "edge": edge_available(),
        "sapi": sapi_available(),
        "openai_ready": openai_available(),
        "local": {
            "available": local_available(),
            "voice": (cfg.get("local") or {}).get("voice") or "zm_yunjian",
            "model_path": local_cfg()["model_path"],
            "voices_path": local_cfg()["voices_path"],
        },
        "chain": provider_chain(),
        "config_path": _cfg_path(),
    }


# --------------------------------------------------------------------------
# 播放：Windows 走 winmm MCI（支持 mp3 + 中文路径），其它平台尽力而为
# --------------------------------------------------------------------------
def _ext_for(fmt):
    fmt = (fmt or "mp3").lower()
    return "." + ("mp3" if fmt in ("mp3", "mpeg") else fmt)


def _write_temp(data, ext):
    fd, path = tempfile.mkstemp(suffix=ext, prefix="ajue_tts_")
    os.close(fd)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _play_mci(path):
    """Windows：用 winmm 的 MCI 播放 mp3/wav。返回 (ok, detail)。"""
    if sys.platform != "win32":
        return False, "MCI 仅支持 Windows"
    try:
        import ctypes
        winmm = ctypes.windll.winmm
        winmm.mciSendStringW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p,
                                         ctypes.c_uint, ctypes.c_void_p]
        winmm.mciSendStringW.restype = ctypes.c_uint

        alias = "ajue_%d_%d" % (os.getpid(), int(time.time() * 1000) % 100000)

        def cmd(s):
            buf = ctypes.create_unicode_buffer(512)
            code = winmm.mciSendStringW(s, buf, 511, None)
            return code, buf.value

        ext = os.path.splitext(path)[1].lower()
        mci_type = "waveaudio" if ext == ".wav" else "mpegvideo"
        code, msg = cmd('open "%s" type %s alias %s' % (path, mci_type, alias))
        if code:
            return False, "MCI 打不开音频（%d %s）" % (code, msg)
        try:
            winmm.mciSendStringW("set %s time format milliseconds" % alias,
                                 None, 0, None)
            _dur = ctypes.create_unicode_buffer(64)
            winmm.mciSendStringW("status %s length" % alias, _dur, 63, None)
            try:
                length_ms = int(_dur.value or 0)
            except ValueError:
                length_ms = 0
            limit = 240000 if not length_ms else int(length_ms * 3 + 15000)

            code, msg = cmd("play %s from 0 notify" % alias)
            if code:
                return False, "MCI 播放失败（%d %s）" % (code, msg)

            # 轮询播放状态：既知道什么时候放完，也能在卡住时超时退出
            waited, step = 0, 100
            while waited < limit:
                buf = ctypes.create_unicode_buffer(64)
                winmm.mciSendStringW("status %s mode" % alias, buf, 63, None)
                mode = (buf.value or "").strip().lower()
                if mode in ("stopped", "not ready", "") and waited > 300:
                    break
                time.sleep(step / 1000.0)
                waited += step
            return True, "已播放"
        finally:
            try:
                cmd("stop %s" % alias)
            except Exception:
                pass
            cmd("close %s" % alias)
    except Exception as e:
        return False, "MCI 播放异常：%s" % e


def _play_file(path):
    """跨平台播放音频文件：优先能同步等待的方式（避免还没放完就被删）。"""
    try:
        if sys.platform == "win32":
            ok, detail = _play_mci(path)
            if ok:
                return ok, detail
            # 兜底：wav 还能用 SoundPlayer
            if os.path.splitext(path)[1].lower() == ".wav":
                try:
                    p = subprocess.Popen(
                        ["powershell", "-NoProfile", "-NonInteractive",
                         "-Command",
                         "(New-Object Media.SoundPlayer '%s').PlaySync()"
                         % path.replace("'", "''")],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    p.wait(timeout=180)
                    return True, "已播放（SoundPlayer 兜底）"
                except Exception as e:
                    return False, "%s；SoundPlayer 兜底也失败：%s" % (detail, e)
            return False, detail
        elif sys.platform == "darwin":
            subprocess.run(["afplay", path], check=False, timeout=180,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, "已播放"
        else:
            for cmd in (["ffplay", "-nodisp", "-autoexit", "-loglevel",
                         "quiet", path],
                        ["mpg123", "-q", path],
                        ["paplay", path],
                        ["xdg-open", path]):
                try:
                    subprocess.run(cmd, check=False, timeout=180,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
                    return True, "已播放（%s）" % cmd[0]
                except Exception:
                    continue
            return False, "没有可用的播放器（可安装 ffmpeg / mpg123）"
    except Exception as e:
        return False, "播放失败：%s" % e


# --------------------------------------------------------------------------
# 合成：edge / openai / sapi
# --------------------------------------------------------------------------
def _synth_edge(text, voice, rate, volume):
    """合成到内存字节：成功返回 (data, ext, detail)，失败返回 (None, '', msg)。"""
    try:
        import asyncio
        import edge_tts
    except Exception as e:
        return None, "", "未安装 edge-tts：pip install edge-tts（%s）" % e
    try:
        async def _run():
            comm = edge_tts.Communicate(text, voice, rate=rate, volume=volume)
            chunks = []
            async for chunk in comm.stream():
                if chunk.get("type") == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        with _http_lock:
            data = asyncio.run(_run())
        if not data:
            return None, "", "edge-tts 没有返回音频数据"
        return data, ".mp3", "edge-tts"
    except Exception as e:
        return None, "", "edge-tts 合成失败：%s" % e


def _synth_openai(text):
    """OpenAI 兼容 /v1/audio/speech。"""
    c = openai_cfg()
    if not (c["base_url"] and c["model"]):
        return None, "", "还没填 接口地址 / 模型"
    key = c["api_key"]
    if not key:
        return None, "", "还没填 API Key（可留空借用宿主 Agent 的密钥）"
    import urllib.request

    url = c["base_url"] + "/audio/speech"
    payload = {
        "model": c["model"],
        "input": text,
        "voice": c["voice"] or "alloy",
        "response_format": c["format"],
    }
    try:
        sp = float(c["speed"])
        if abs(sp - 1.0) > 1e-6:
            payload["speed"] = sp
    except Exception:
        pass
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer %s" % key,
                 "Accept": "audio/*"})
    # 走厂商外网时**不要**绕过代理：国内访问海外接口常常需要环境变量里的代理
    try:
        with _http_lock:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                data = resp.read()
                ctype = (resp.headers.get("Content-Type") or "").lower()
    except Exception as e:
        detail = getattr(e, "read", None)
        extra = ""
        if detail:
            try:
                extra = " · " + detail().decode("utf-8", "ignore")[:200]
            except Exception:
                extra = ""
        return None, "", "TTS 接口报错：%s%s" % (e, extra)

    if not data:
        return None, "", "TTS 接口返回空内容"
    if b"<html" in data[:200].lower() or data[:1] == b"{":
        return None, "", "TTS 接口返回的不是音频（多半是地址/模型/密钥不对）：%s" \
                         % data[:120].decode("utf-8", "ignore")

    if "wav" in ctype:
        ext = ".wav"
    elif "ogg" in ctype or "opus" in ctype:
        ext = ".ogg"
    elif "flac" in ctype:
        ext = ".flac"
    else:
        ext = _ext_for(c["format"])
    return data, ext, "TTS 接口"


def _speak_sapi(text):
    """Windows 离线兜底：System.Speech 直接朗读（不产生文件）。"""
    if sys.platform != "win32":
        return False, "SAPI 仅支持 Windows"
    ps = _find_powershell()
    if not ps:
        return False, "找不到 powershell.exe"
    safe = (text or "").replace("'", "''").replace('"', "'")
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "try { $s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::Female,"
        " [System.Speech.Synthesis.VoiceAge]::Adult, 0,"
        " (New-Object System.Globalization.CultureInfo('zh-CN'))) } catch {} ; "
        "$s.Rate = 1; "
        "$s.Speak('%s')" % safe
    )
    try:
        p = subprocess.Popen([ps, "-NoProfile", "-NonInteractive", "-Command",
                              script],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        p.wait(timeout=180)
        return True, "已用系统语音朗读"
    except Exception as e:
        return False, "SAPI 朗读失败：%s" % e


# --------------------------------------------------------------------------
# 本地 Kokoro：onnxruntime + pypinyin，模型随项目走，完全离线
#
# 模型输入：tokens [1,N]（首尾补 0）、style [1,256]、speed [1]；
# 输出 24kHz float32 波形。音色向量来自 voices-v1.0.bin（实为 npz，
# 每个音色是 [510,1,256]，按音素个数取第 n-1 行）。
# --------------------------------------------------------------------------
_LOCAL_VOCAB = {
    ";": 1, ":": 2, ",": 3, ".": 4, "!": 5, "?": 6, "—": 9, "…": 10,
    '"': 11, "(": 12, ")": 13, "“": 14, "”": 15, " ": 16,
    "\u0303": 17, "ʣ": 18, "ʥ": 19, "ʦ": 20, "ʨ": 21, "ᵝ": 22,
    "\uAB67": 23, "A": 24, "I": 25, "O": 31, "Q": 33, "S": 35, "T": 36,
    "W": 39, "Y": 41, "ᵊ": 42, "a": 43, "b": 44, "c": 45, "d": 46,
    "e": 47, "f": 48, "h": 50, "i": 51, "j": 52, "k": 53, "l": 54,
    "m": 55, "n": 56, "o": 57, "p": 58, "q": 59, "r": 60, "s": 61,
    "t": 62, "u": 63, "v": 64, "w": 65, "x": 66, "y": 67, "z": 68,
    "ɑ": 69, "ɐ": 70, "ɒ": 71, "æ": 72, "β": 75, "ɔ": 76, "ɕ": 77,
    "ç": 78, "ɖ": 80, "ð": 81, "ʤ": 82, "ə": 83, "ɚ": 85, "ɛ": 86,
    "ɜ": 87, "ɟ": 90, "ɡ": 92, "ɥ": 99, "ɨ": 101, "ɪ": 102, "ʝ": 103,
    "ɯ": 110, "ɰ": 111, "ŋ": 112, "ɳ": 113, "ɲ": 114, "ɴ": 115,
    "ø": 116, "ɸ": 118, "θ": 119, "œ": 120, "ɹ": 123, "ɾ": 125,
    "ɻ": 126, "ʁ": 128, "ɽ": 129, "ʂ": 130, "ʃ": 131, "ʈ": 132,
    "ʧ": 133, "ʊ": 135, "ʋ": 136, "ʌ": 138, "ɣ": 139, "ɤ": 140,
    "χ": 142, "ʎ": 143, "ʒ": 147, "ʔ": 148, "ˈ": 156, "ˌ": 157,
    "ː": 158, "ʰ": 162, "ʲ": 164, "↓": 169, "→": 171, "↗": 172,
    "↘": 173, "ᵻ": 177,
}

# 拼音声母 -> IPA（字符串按字符拆成词表 token）
_PINYIN_INITIALS = {
    "b": "p", "p": "pʰ", "m": "m", "f": "f",
    "d": "t", "t": "tʰ", "n": "n", "l": "l",
    "g": "k", "k": "kʰ", "h": "x",
    "j": "ʨ", "q": "ʨʰ", "x": "ɕ",
    "zh": "ʈʂ", "ch": "ʈʂʰ", "sh": "ʂ", "r": "ɻ",
    "z": "ʦ", "c": "ʦʰ", "s": "s",
    "y": "j", "w": "w",
}
_PINYIN_FINALS = {
    "a": "a", "o": "o", "e": "ɤ", "i": "i", "u": "u",
    "ü": "y", "v": "y", "er": "ɚ",
    "ai": "aɪ", "ei": "eɪ", "ui": "uɪ", "ao": "aʊ", "ou": "oʊ",
    "iu": "iʊ", "ie": "iɛ", "üe": "yɛ", "ue": "yɛ",
    "an": "an", "en": "ən", "in": "in", "un": "un", "ün": "yn",
    "ang": "ɑŋ", "eng": "əŋ", "ing": "iŋ", "ong": "ʊŋ",
    "ia": "ia", "iao": "iaʊ", "ian": "iɛn", "iang": "iɑŋ",
    "iong": "iʊŋ", "ua": "ua", "uai": "uaɪ", "uan": "uan",
    "uang": "uɑŋ", "uo": "uo", "üan": "yɛn",
}
_FINAL_KEYS = sorted(_PINYIN_FINALS, key=len, reverse=True)
_PUNCT_TO_PHONEME = {
    "，": ",", ",": ",", "。": ".", ".": ".", "？": "?", "?": "?",
    "！": "!", "!": "!", "；": ";", ";": ";", "：": ":", ":": ":",
    "—": "—", "…": "…", "“": "“", "”": "”", '"': '"',
    "（": "(", "(": "(", "）": ")", ")": ")",
}
_LATIN_TO_PHONEME = {
    "a": "a", "b": "b", "c": "s", "d": "d", "e": "e", "f": "f",
    "g": "ɡ", "h": "h", "i": "i", "j": "ʤ", "k": "k", "l": "l",
    "m": "m", "n": "n", "o": "o", "p": "p", "q": "k", "r": "ɹ",
    "s": "s", "t": "t", "u": "u", "v": "v", "w": "w", "x": "x",
    "y": "j", "z": "z",
}
_DIGIT_HAN = "零一二三四五六七八九"
_LOCAL_SAMPLE_RATE = 24000
_LOCAL_MODEL = None          # {"session": ..., "voices": ...}
_local_lock = threading.Lock()


def local_cfg():
    """本地通道参数（路径永远来自模块位置，配置只可覆盖为绝对路径）。"""
    cfg = load_config()
    lc = dict(DEFAULTS["local"])
    lc.update(cfg.get("local") or {})
    for key in ("model_path", "voices_path"):
        if not os.path.isabs(lc.get(key) or ""):
            lc[key] = DEFAULTS["local"][key]
    return lc


def _voice_for(provider):
    """按通道取当前配置里的音色（verify_tts_pipeline 等脚本会调用）。"""
    p = (provider or "").strip().lower()
    if p == "local":
        return local_cfg().get("voice") or "zm_yunjian"
    if p == "edge":
        return (load_config().get("voice") or "").strip() or DEFAULT_VOICE
    return ""


def local_available():
    """模型文件齐备且装了 onnxruntime + numpy 才算可用。"""
    c = local_cfg()
    if not (os.path.isfile(c["model_path"]) and os.path.isfile(c["voices_path"])):
        return False
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
        return True
    except ImportError:
        return False


def _local_session():
    """加载（并缓存）ONNX 会话与音色表；缺依赖时明确报错。"""
    global _LOCAL_MODEL
    with _local_lock:
        if _LOCAL_MODEL is not None:
            return _LOCAL_MODEL["session"], _LOCAL_MODEL["voices"]
        c = local_cfg()
        try:
            import numpy as np
            import onnxruntime as ort
        except ImportError as e:
            raise RuntimeError(
                "本地 Kokoro 缺少依赖 %s，请安装 onnxruntime 和 numpy" % e)
        for key in ("model_path", "voices_path"):
            if not os.path.isfile(c[key]):
                raise RuntimeError("本地 Kokoro 缺少模型文件：%s" % c[key])
        session = ort.InferenceSession(c["model_path"],
                                       providers=["CPUExecutionProvider"])
        voices = np.load(c["voices_path"], allow_pickle=False)
        _LOCAL_MODEL = {"session": session, "voices": voices}
        return session, voices


def preload_local():
    """预热本地模型（桌宠启动时调用，避免第一句话卡住）。"""
    try:
        _local_session()
        return True
    except Exception:
        return False


def preload_edge():
    """预热在线通道（本地通道不依赖它，保留给旧调用方）。"""
    return edge_available()


def reset_channels():
    """丢弃缓存的模型/会话（换模型路径或测试回退时调用）。"""
    global _LOCAL_MODEL
    with _local_lock:
        _LOCAL_MODEL = None


def _is_han(ch):
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def _syllable_to_ipa(syllable):
    """一个拼音音节 -> IPA token 列表；声调数字只用来放重音标记。"""
    s = (syllable or "").strip().lower().replace("ü", "v")
    tone = ""
    if s and s[-1] in "12345":
        tone, s = s[-1], s[:-1]
    initial = ""
    for cand in ("zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n",
                 "l", "g", "k", "h", "j", "q", "x", "r", "z", "c", "s",
                 "y", "w"):
        if s.startswith(cand) and (len(s) > len(cand) or cand in ("m", "n")):
            initial, s = cand, s[len(cand):]
            break
    final = s or "ə"
    ipa = ""
    for key in _FINAL_KEYS:
        if final == key or final.startswith(key):
            ipa = _PINYIN_FINALS[key]
            rest = final[len(key):]
            ipa += "".join(_PINYIN_FINALS.get(c, c) for c in rest)
            break
    if not ipa:
        ipa = "".join(_PINYIN_FINALS.get(c, c) for c in final)
    head = ("ˈ" if tone in ("1", "2", "5") else "ˌ") if tone else ""
    return list(head + _PINYIN_INITIALS.get(initial, "") + ipa)


def _text_to_phonemes(text):
    """文本 -> Kokoro 词表字符序列。中文走 pypinyin，标点/拉丁字母直映。"""
    try:
        from pypinyin import Style, lazy_pinyin
    except ImportError:
        raise RuntimeError("本地 Kokoro 缺少 pypinyin，请 pip install pypinyin")
    out = []
    han = []

    def flush():
        if not han:
            return
        for syl in lazy_pinyin("".join(han), style=Style.TONE3,
                               neutral_tone_with_five=True):
            out.extend(_syllable_to_ipa(syl))
        del han[:]

    for ch in (text or ""):
        if _is_han(ch):
            han.append(ch)
            continue
        flush()
        if ch in _PUNCT_TO_PHONEME:
            out.append(_PUNCT_TO_PHONEME[ch])
        elif ch.isspace():
            out.append(" ")
        elif ch.isdigit():
            for d in ch:
                out.extend(_syllable_to_ipa(_DIGIT_HAN[int(d)]))
        elif "a" <= ch.lower() <= "z":
            out.extend(_LATIN_TO_PHONEME[ch.lower()])
        # 其它符号直接忽略，不喂给模型
    flush()
    return "".join(p for p in out if p in _LOCAL_VOCAB)


def _audio_to_wav(audio):
    """24kHz float32 波形 -> 16bit PCM WAV 字节（标准库 wave）。"""
    import wave
    import numpy as np
    pcm = np.clip(np.asarray(audio, dtype=np.float32), -1.0, 1.0)
    pcm = (pcm * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_LOCAL_SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def _synth_local(text, voice=None):
    """本地合成：成功返回 (wav_bytes, 'wav', who)，失败返回 (None, '', msg)。"""
    try:
        import numpy as np
        session, voices = _local_session()
    except Exception as e:
        return None, "", "本地 Kokoro 不可用：%s" % e
    c = local_cfg()
    name = voice or c.get("voice") or "zm_yunjian"
    try:
        phonemes = _text_to_phonemes(text)
    except Exception as e:
        return None, "", "本地 Kokoro 文本转音素失败：%s" % e
    tokens = [_LOCAL_VOCAB[p] for p in phonemes if p in _LOCAL_VOCAB]
    if not tokens:
        return None, "", "本地 Kokoro：这段文本没有可合成的音素"
    # 模型最多接受 510 个音素，首尾各补一个 0（pad）
    tokens = tokens[:498]
    try:
        style = voices[name]
    except KeyError:
        return None, "", "本地 Kokoro 没有音色 %s" % name
    style = style[min(len(tokens), len(style)) - 1]
    try:
        speed = float(c.get("speed") or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    speed = min(2.0, max(0.5, speed))
    feed = {
        "tokens": np.array([[0] + tokens + [0]], dtype=np.int64),
        "style": np.asarray(style, dtype=np.float32),
        "speed": np.array([speed], dtype=np.float32),
    }
    try:
        with _local_lock:
            audio = session.run(None, feed)[0].ravel()
    except Exception as e:
        return None, "", "本地 Kokoro 推理失败：%s" % e
    if audio.size == 0 or not np.isfinite(audio).any():
        return None, "", "本地 Kokoro 没有产出有效音频"
    return _audio_to_wav(audio), "wav", "本地 Kokoro · %s" % name


def _play_bytes(data, ext, who=""):
    """把内存音频写临时文件并同步播放（供本地通道/流式调用）。"""
    path = _write_temp(data, _ext_for(ext))
    try:
        return _play_file(path)
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


_HARD_CUT = "。！？!?；;\n"
_SOFT_CUT = "，,、：:—-"


class _Stream:
    """边收文本边切句合成播放；feed/finish/join 接口与原实现一致。"""

    def __init__(self, voice=None, provider=None):
        self.voice = voice
        self.provider = provider or (load_config().get("provider") or "auto")
        self._buf = ""
        self._q = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def feed(self, text):
        self._buf += text or ""
        while True:
            cut = -1
            for i, ch in enumerate(self._buf):
                if ch in _HARD_CUT:
                    cut = i
                    break
            if cut < 0 and len(self._buf) >= 24:
                for i, ch in enumerate(self._buf[:24]):
                    if ch in _SOFT_CUT:
                        cut = i
                        break
                if cut < 0:
                    cut = 23
            if cut < 0:
                break
            seg = self._buf[:cut + 1].strip()
            self._buf = self._buf[cut + 1:]
            if seg:
                self._q.put(seg)

    def finish(self):
        if self._buf.strip():
            self._q.put(self._buf.strip())
        self._buf = ""
        self._q.put(None)

    def join(self, timeout=None):
        self._thread.join(timeout=timeout)

    def _run(self):
        cfg = load_config()
        while True:
            seg = self._q.get()
            if seg is None:
                break
            clean = _strip_md(seg)
            for ch in provider_chain():
                if ch == "local":
                    data, ext, who = _synth_local(clean, self.voice)
                elif ch == "edge":
                    data, ext, who = _synth_edge(
                        clean, self.voice or cfg.get("voice") or DEFAULT_VOICE,
                        cfg.get("rate") or "+0%", cfg.get("volume") or "+0%")
                else:
                    continue
                if data:
                    _play_bytes(data, ext, who)
                    break


def BeginStream(voice=None, provider=None):
    return _Stream(voice, provider)


# --------------------------------------------------------------------------
# 对外主入口
# --------------------------------------------------------------------------
def _strip_md(text):
    """去掉 markdown 噪音，让朗读不像在读代码。"""
    t = text
    t = re.sub(r"```[\s\S]*?```", "。", t)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"\*(.+?)\*", r"\1", t)
    t = re.sub(r"#{1,6}\s*", "", t)
    t = re.sub(r"\[(.*?)\]\(.*?\)", r"\1", t)
    t = re.sub(r"^\s*[>#*\-|]+\s*", "", t, flags=re.M)
    t = re.sub(r"\n{2,}", "。", t)
    t = t.replace("\n", "，")
    return t.strip() or text


def speak(text, voice=None):
    """朗读一段文本。返回 (ok, detail)。

    内部按 provider_chain() 依次尝试：配置里的厂商 → edge-tts → 系统语音。
    """
    text = (text or "").strip()
    if not text:
        return False, "空文本"
    clean = _strip_md(text)[:1500]
    cfg = load_config()
    voice = voice or cfg.get("voice") or DEFAULT_VOICE

    errors = []
    for ch in provider_chain():
        if ch == "local":
            lv = voice if voice and voice != DEFAULT_VOICE else None
            data, ext, who = _synth_local(clean, lv)
            if data:
                ok, detail = _play_bytes(data, ext, who)
                if ok:
                    return True, "%s 合成并播放成功" % who
                errors.append("%s：%s" % (who, detail))
                continue
            errors.append(who)
            continue
        if ch == "openai":
            data, ext, who = _synth_openai(clean)
            if data:
                path = _write_temp(data, ext)
                try:
                    ok, detail = _play_file(path)
                finally:
                    try:
                        os.remove(path)
                    except Exception:
                        pass
                if ok:
                    return True, "%s 合成并播放成功" % who
                errors.append("%s：%s" % (who, detail))
                continue
            errors.append("OpenAI 兼容通道：%s" % who)
            continue
        if ch == "edge":
            data, ext, who = _synth_edge(clean, voice,
                                         cfg.get("rate") or "+0%",
                                         cfg.get("volume") or "+0%")
            if data:
                path = _write_temp(data, ext)
                try:
                    ok, detail = _play_file(path)
                finally:
                    try:
                        os.remove(path)
                    except Exception:
                        pass
                if ok:
                    return True, "已用「%s」开口（%s）" % (voice, who)
                errors.append("%s：%s" % (who, detail))
                continue
            errors.append(who)
            continue
        if ch == "sapi":
            ok, detail = _speak_sapi(clean)
            if ok:
                return True, detail
            errors.append(detail)

    if not errors:
        return False, ("当前没有任何可用 TTS：本地 Kokoro 模型/依赖缺失，"
                       "Windows 系统语音也不可用。可 pip install edge-tts，"
                       "或在桌宠「语音」里填一家 OpenAI 兼容厂商。")
    return False, "；".join(errors)


def speak_async(text, voice=None):
    threading.Thread(target=lambda: speak(text, voice), daemon=True).start()
    return True, "已在后台朗读"


# --------------------------------------------------------------------------
# 音色列表
# --------------------------------------------------------------------------
def list_voices():
    """给 UI 用：[{id, name, note}]。"""
    out = []
    chain = provider_chain()
    if "local" in chain:
        for p in PRESETS:
            if p.get("id") == "local":
                for v in (p.get("voices") or []):
                    out.append({"id": v, "name": v, "kind": "本地"})
    if "openai" in chain:
        for v in _openai_voices():
            out.append({"id": v, "name": v, "kind": "API"})
    edge_online = False
    if "edge" in chain or edge_available():
        if edge_available():
            try:
                import asyncio
                import edge_tts

                async def _run():
                    vs = await edge_tts.list_voices()
                    return [{"id": v["ShortName"],
                             "name": v.get("FriendlyName", v["ShortName"]),
                             "kind": "Edge"}
                            for v in vs if str(v.get("Locale", ""))
                            .lower().startswith("zh")]
                out.extend(asyncio.run(_run()))
                edge_online = True
            except Exception:
                pass
        if not edge_online:
            for v in EDGE_ZH_VOICES:
                out.append({"id": v, "name": v, "kind": "Edge"})
    if not out and sapi_available():
        out.append({"id": "sapi", "name": "系统默认语音", "kind": "系统"})
    return out


def _openai_voices():
    c = openai_cfg()
    vs = []
    for p in PRESETS:
        if p.get("kind") == "openai" and p.get("base_url") \
                and c["base_url"].rstrip("/") == p["base_url"].rstrip("/"):
            vs.extend(p.get("voices") or [])
    cur = c.get("voice")
    if cur and cur not in vs:
        vs.insert(0, cur)
    return vs


# --------------------------------------------------------------------------
def apply_preset(preset_id):
    """套用一个预设（只覆盖通道相关的几个字段）。"""
    pid = (preset_id or "").strip()
    for p in PRESETS:
        if p.get("id") == pid:
            kind = p.get("kind")
            if kind == "openai":
                patch = {
                    "preset": pid,
                    "provider": "openai",
                    "openai": {
                        "base_url": p.get("base_url", ""),
                        "model": p.get("model", ""),
                        "voice": p.get("voice", ""),
                        "format": "mp3",
                    },
                }
            elif kind == "sapi":
                patch = {"preset": pid, "provider": "sapi"}
            elif kind == "local":
                lv = p.get("voice") or "zm_yunjian"
                patch = {"preset": pid, "provider": "local", "voice": lv,
                         "local": {"voice": lv}}
            else:
                patch = {"preset": pid, "provider": "edge",
                         "voice": p.get("voice") or DEFAULT_VOICE}
            return {"ok": True, "config": save_config(patch)}
    return {"ok": False, "error": "没有这个预设：%s" % pid}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="阿觉 TTS 自检")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--say", default=None)
    ap.add_argument("--info", action="store_true")
    a = ap.parse_args()
    set_data_dir(a.data_dir or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "plugin_data", "ajue"))
    if a.info:
        print(json.dumps(info(), ensure_ascii=False, indent=2))
    elif a.say:
        print(speak(a.say))
    else:
        print(json.dumps({"available": available(), "chain": provider_chain()},
                         ensure_ascii=False))
