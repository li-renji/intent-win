# -*- coding: utf-8 -*-
"""Quiet Minimal 真机渲染验收 —— 计算样式断言 + 深色/浅色/侧栏三张截图"""
import sys, os, time, socket, subprocess, json, base64, tempfile, urllib.request
ROOT = r"D:\INTENT-win"
OUT = os.path.join(ROOT, "tests")
sys.path.insert(0, ROOT)
from mybrowser.net.cdp import CDPClient
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not os.path.exists(EDGE):
    EDGE = r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"
HTML = "file:///" + ROOT.replace("\\", "/") + "/ui/index.html"

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p
PORT = free_port()
def wait_ws(timeout=25):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            tabs = json.loads(opener.open("http://127.0.0.1:%d/json/list" % PORT, timeout=2).read())
            for t in tabs:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.3)
    return None

prof = tempfile.mkdtemp(prefix="quiet-")
proc = subprocess.Popen(
    [EDGE, "--headless=new", "--disable-gpu", "--no-first-run", "--no-sandbox",
     "--window-size=1280,800", "--proxy-bypass-list=127.0.0.1;localhost",
     "--remote-debugging-port=%d" % PORT, "--user-data-dir=" + prof, HTML],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
cdp = None
fails = 0
def check(name, cond, detail=""):
    global fails
    ok = bool(cond)
    print(("[PASS]" if ok else "[FAIL]") + " " + name + ("  " + str(detail) if detail else ""))
    if not ok: fails += 1

def lum(rgb):
    try:
        r, g, b = [int(x) for x in rgb.replace("rgba(", "").replace("rgb(", "").split(")")[0].split(",")[:3]]
        return 0.2126*r + 0.7152*g + 0.0722*b
    except Exception:
        return -1

try:
    ws = wait_ws(); assert ws, "CDP 未就绪"
    cdp = CDPClient(ws, timeout=20)
    cdp.send("Page.enable", timeout=8); cdp.send("Runtime.enable", timeout=8)
    time.sleep(1.5)
    def ev(expr, await_p=False, timeout=8):
        return cdp.evaluate(expr, await_promise=await_p, timeout=timeout)

    def force_visible():
        ev(r"""(()=>{
            let st=document.getElementById('__shotFix');
            if(!st){st=document.createElement('style');st.id='__shotFix';
              st.textContent='html::-webkit-scrollbar,body::-webkit-scrollbar{display:none!important}';
              document.head.appendChild(st);}
            document.documentElement.removeAttribute('data-booting');
            const vis=el=>{if(!el)return; el.style.visibility='visible'; el.style.opacity='1';};
            ['html','body','.side','.main','.topbar','#msgs','.input-bar','.input-box',
             '.conv-list','.side-head','.side-quick','.side-foot','.logo','.dp-core',
             '.tb-left','.tb-center','.tb-right','.ib-top','.ib-foot'].forEach(s=>{
              document.querySelectorAll(s).forEach(vis);});
            ['#msgs','.input-bar','.main','.side','.topbar'].forEach(s=>{
              let e=document.querySelector(s); while(e){vis(e); e=e.parentElement;}});
            document.querySelectorAll('[class*="mask"],[class*="splash"],[class*="boot"],[class*="loading"]')
              .forEach(e=>e.style.display='none');
            const em=document.querySelector('.empty'); if(em) em.style.display='none';
            const mk=document.getElementById('mktMask'); if(mk) mk.style.display='none';
            ['#plusMenu','#modelMenu','#ctxPop','#morePop','.pop','.att-row','.search-sug'].forEach(s=>{
              document.querySelectorAll(s).forEach(e=>{if(e)e.style.display='none';});});
            const cl=document.getElementById('convList');
            if(cl && !cl.children.length){
              cl.innerHTML='<div class="conv on"><span>打开此电脑</span></div>'
                +'<div class="conv"><span>额度接口排查</span></div>'
                +'<div class="conv"><span>桌宠素材整理</span></div>'
                +'<div class="conv"><span>报告生成与预览</span></div>';
            }
          })()""")

    def inject():
        ev(r"""(()=>{
            const m=document.getElementById('msgs');
            if(document.getElementById('demoSeed')) return;
            const box=document.createElement('div'); box.id='demoSeed';
            box.innerHTML =
              '<div class="msg me"><div class="bubble">帮我打开「此电脑」，看看 C 盘根目录</div></div>'
              +'<div class="msg ai">'
              +'<div class="trace-row"><span class="tr-ico">·</span><span class="tr-sum">思考 · 判断需调用系统工具</span><span class="tr-meta">0.4s</span><span class="tr-state ok">完成</span></div>'
              +'<div class="trace-row"><span class="tr-ico">·</span><span class="tr-sum">工具 · 文件读取 / 列目录</span><span class="tr-meta">第1轮</span><span class="tr-state ok">完成</span></div>'
              +'<div class="trace-row"><span class="tr-ico">·</span><span class="tr-sum">修改 · 传入 explorer 参数</span><span class="tr-meta">已应用</span><span class="tr-state ok">完成</span></div>'
              +'<div class="bubble"><p class="md-p">已为你打开「此电脑」，并列出 C 盘根目录：</p>'
              +'<p class="md-p">Program Files · Users · Windows</p></div></div>';
            m.appendChild(box);
            m.scrollTop=m.scrollHeight;
          })()""")

    def shot(name):
        force_visible(); inject(); time.sleep(0.5)
        s = cdp.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}, timeout=10)
        with open(os.path.join(OUT, name), "wb") as f:
            f.write(base64.b64decode(s["data"]))
        print("  截图 ->", name)

    force_visible(); inject()

    # ---- 1) 样式块确实被解析 ----
    r = ev(r"""(()=>{
      const el=document.getElementById('uiQuietMinimal');
      let rules=0; try{rules=el?el.sheet.cssRules.length:-1;}catch(e){rules=-2;}
      const cs=s=>{const e=document.querySelector(s);return e?getComputedStyle(e):null;};
      const core=cs('.dp-core'), t=cs('.dp-t'), ic=cs('.dp-ic'), dot=cs('.ms-dot'), bub=cs('.bubble');
      return {exists:!!el, rules, coreBg:core?core.backgroundColor:'?', coreBorder:core?core.borderTopWidth:'?',
              tOpacity:t?t.opacity:'?', tText:t?t.textContent:'?', icDisplay:ic?ic.display:'?',
              dotDisplay:dot?dot.display:'?', bubFont:bub?bub.fontSize:'?', bubLine:bub?bub.lineHeight:'?'};
    })()""")
    print("【Quiet 计算样式】", json.dumps(r, ensure_ascii=False))
    check("uiQuietMinimal 样式块存在且被解析", r["exists"] and r["rules"] > 5, r)
    check("快捷任务改为纯文字标签（文字默认可见）", r.get("tOpacity") == "1", "opacity=" + str(r.get("tOpacity")))
    check("快捷任务去渐变实心底", "rgba(0, 0, 0, 0)" in r["coreBg"] or "transparent" in r["coreBg"], r["coreBg"])
    check("装饰图标已省略", r["icDisplay"] == "none" and r["dotDisplay"] == "none", (r["icDisplay"], r["dotDisplay"]))
    check("正文模块化字号（用户15.5/AI16）", r["bubFont"] in ("15.5px", "16px") and r["bubLine"] != "normal", (r["bubFont"], r["bubLine"]))

    # ---- 2) 三层配色红线不回归（深色）----
    ev("document.documentElement.removeAttribute('data-theme');document.documentElement.setAttribute('data-glass','off');1")
    time.sleep(0.4)
    r = ev(r"""(()=>{const c=s=>getComputedStyle(document.querySelector(s)).backgroundColor;
      return {side:c('.side'),main:c('.main'),top:c('.topbar'),input:c('.input-box')};})()""")
    print("【深色三档】", json.dumps(r, ensure_ascii=False))
    check("深色·工作栏与输入框严格同色", r["side"] == r["input"], (r["side"], r["input"]))
    check("深色·对话窗与顶栏同色", r["main"] == r["top"], (r["main"], r["top"]))
    check("深色·对话窗比工作栏暗约15", abs(lum(r["side"]) - lum(r["main"]) - 15) < 1.5,
          (round(lum(r["side"]), 1), round(lum(r["main"]), 1)))
    shot("ui_quiet_dark.png")

    # ---- 3) 浅色 ----
    ev("document.documentElement.setAttribute('data-theme','light');1")
    time.sleep(0.4)
    r = ev(r"""(()=>{const c=s=>getComputedStyle(document.querySelector(s)).backgroundColor;
      return {side:c('.side'),main:c('.main'),input:c('.input-box')};})()""")
    print("【浅色三档】", json.dumps(r, ensure_ascii=False))
    check("浅色·工作栏与输入框严格同色", r["side"] == r["input"], (r["side"], r["input"]))
    check("浅色·对话窗比工作栏暗约15", abs(lum(r["side"]) - lum(r["main"]) - 15) < 1.5,
          (round(lum(r["side"]), 1), round(lum(r["main"]), 1)))
    shot("ui_quiet_light.png")

    # ---- 4) 侧栏拉出态（真实点击开关）----
    ev("document.documentElement.removeAttribute('data-theme');1")
    time.sleep(0.3)
    ev("(()=>{const b=document.getElementById('sideToggleBtn'); if(b) b.click(); return !!b;})()")
    time.sleep(0.7)
    r = ev(r"""(()=>{const b=document.getElementById('sideToggleBtn');
      const p=document.getElementById('sidePanel');
      return {btnVisible:b?getComputedStyle(b).visibility:'?',
              panelOpen:p?p.classList.contains('open'):false,
              bg:getComputedStyle(document.querySelector('.more-pop')).backgroundColor};})()""")
    print("【侧栏态】", json.dumps(r, ensure_ascii=False))
    check("侧栏已真实打开", r["panelOpen"], r)
    check("侧栏打开后开关仍可见", r["btnVisible"] == "visible", r["btnVisible"])
    check("弹窗仍不透明", not r["bg"].startswith("rgba") or r["bg"].endswith(", 1)"), r["bg"])
    shot("ui_quiet_panel.png")

    # ---- 5) 首屏空状态（用户打开界面第一眼看到的，此前脚本一直把它隐藏）----
    ev("(()=>{const p=document.getElementById('sidePanel');if(p&&p.classList.contains('open'))"
       "document.getElementById('sideToggleBtn').click();return 1;})()")
    time.sleep(0.5)
    def show_empty():
        force_visible()
        ev(r"""(()=>{
            const d=document.getElementById('demoSeed'); if(d) d.remove();
            let e=document.getElementById('emptyHint');
            if(!e){
              e=document.createElement('div'); e.className='empty'; e.id='emptyHint';
              e.innerHTML='<h2>intent</h2><p>本地 AI 智能体 · 与奇点 OS 对齐</p>'
                +'<p class="empty-sub">在下方输入，或点击左下角「设置」配置模型接口</p>';
              document.getElementById('msgs').appendChild(e);
            }
            e.style.display='flex'; e.style.visibility='visible'; e.style.opacity='1';
            return true;})()""")
        time.sleep(0.4)
    show_empty()
    r = ev(r"""(()=>{const h=document.querySelector('.empty h2'),p=document.querySelector('.empty p');
        return {hFont:h?getComputedStyle(h).fontSize:'?',hWeight:h?getComputedStyle(h).fontWeight:'?',
                pFont:p?getComputedStyle(p).fontSize:'?',
                visible:getComputedStyle(document.getElementById('emptyHint')).display};})()""")
    print("【首屏空状态】", json.dumps(r, ensure_ascii=False))
    check("首屏大标题 44px 焦点", r["hFont"] == "44px" and r["hWeight"] == "300", r)
    check("副标题 16px 层次", r["pFont"] == "16px", r["pFont"])
    s = cdp.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}, timeout=10)
    with open(os.path.join(OUT, "ui_quiet_empty.png"), "wb") as f:
        f.write(base64.b64decode(s["data"]))
    print("  截图 -> ui_quiet_empty.png")

    print("\n=== 结果：%d 失败 ===" % fails)
finally:
    try: cdp.close()
    except Exception: pass
    try: proc.terminate()
    except Exception: pass
