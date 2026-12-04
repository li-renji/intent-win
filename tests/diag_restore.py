# -*- coding: utf-8 -*-
"""诊断恢复后 UI：注入的 uiSideToggleFix 样式是否真的生效。"""
import sys, os, time, socket, subprocess, json, tempfile, urllib.request, base64
ROOT = r"D:\INTENT-win"
sys.path.insert(0, ROOT)
from mybrowser.net.cdp import CDPClient
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not os.path.exists(EDGE):
    EDGE = r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"
HTML = "file:///" + ROOT.replace("\\", "/") + "/ui/index.html"

s = socket.socket(); s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]; s.close()
def wait_ws(timeout=25):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    end = time.time() + timeout
    while time.time() < end:
        try:
            tabs = json.loads(op.open("http://127.0.0.1:%d/json/list" % PORT, timeout=2).read())
            for t in tabs:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.3)
    return None

prof = tempfile.mkdtemp(prefix="diagrestore-")
proc = subprocess.Popen(
    [EDGE, "--headless=new", "--disable-gpu", "--no-first-run", "--no-sandbox",
     "--window-size=1280,800", "--proxy-bypass-list=127.0.0.1;localhost",
     "--remote-debugging-port=%d" % PORT, "--user-data-dir=" + prof, HTML],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    ws = wait_ws(); assert ws, "CDP 未就绪"
    c = CDPClient(ws, timeout=20)
    c.send("Page.enable", timeout=8); c.send("Runtime.enable", timeout=8)
    time.sleep(1.5)
    expr = r"""(()=>{
      const st=document.getElementById('uiSideToggleFix');
      const mp=document.getElementById('morePop');
      const tab=document.getElementById('sideTab');
      const btn=document.getElementById('sideToggleBtn');
      const cs=mp?getComputedStyle(mp):null;
      return {
        styleExists: !!st,
        styleLen: st?st.textContent.length:0,
        styleHead: st?st.textContent.slice(0,60):'',
        styleDisabled: st?st.disabled:null,
        sheetRules: st&&st.sheet?st.sheet.cssRules.length:null,
        morePopBg: cs?cs.backgroundColor:null,
        tabDisplay: tab?getComputedStyle(tab).display:null,
        btnExists: !!btn,
        btnDisplay: btn?getComputedStyle(btn).display:null,
        urBright: getComputedStyle(document.documentElement).getPropertyValue('--ur-bright'),
        bodyTag: document.body?document.body.className:'',
        dataGlass: document.documentElement.getAttribute('data-glass')
      };
    })()"""
    r = c.send("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=10)
    print("RAW:", json.dumps(r, ensure_ascii=False)[:1500])
finally:
    try:
        proc.terminate(); proc.wait(timeout=4)
    except Exception:
        proc.kill()
