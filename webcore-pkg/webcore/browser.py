"""浏览器兜底层：本机 Edge 原生驱动为核心。

- 默认：Playwright channel="msedge" 直接驱动 Windows 自带 Edge（零下载、原生指纹）
- --cdp：CDP 接管真实 Edge（探测路径、调试端口递增、复用用户配置与登录态）
- 反检测：--disable-blink-features=AutomationControlled + stealth init_script
  （融合 MediaCrawler stealth.min.js / CrawlerTutorial 进阶05 / browser_launcher）

Chromium 仅在 Edge 不可用时作为最后回退。
"""
from __future__ import annotations

import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from .http import pick_ua

# Playwright 同步 API 绑定创建它的线程：--workers>1 时兜底可能落到任意 worker 线程，
# 直接用模块级 _browser 会跨线程使用同一 playwright 对象（崩溃/卡死）。
# 所有浏览器操作统一投递到这一个专用线程，签名与返回值不变。
_browser_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wc-browser")
_browser_tid: int | None = None


def _on_browser_thread(fn, *args, **kwargs):
    """在当前线程就是浏览器线程时直接执行，否则投递并等结果。"""
    if threading.get_ident() == _browser_tid:
        return fn(*args, **kwargs)

    def _task():
        global _browser_tid
        _browser_tid = threading.get_ident()
        return fn(*args, **kwargs)

    return _browser_executor.submit(_task).result()

_pw = None
_browser = None          # channel 模式下的浏览器实例
_cdp_context = None      # CDP 接管模式下的上下文
_cdp_proc = None         # CDP 模式拉起的 Edge 进程
CDP_MODE = False         # 由 CLI --cdp 设置
ALLOW_CAPTCHA = True     # 由 CLI --no-captcha 设置

STALEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || {runtime: {}};
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
const q = navigator.permissions && navigator.permissions.query;
if (q) navigator.permissions.query = (p) => p && p.name === 'notifications'
    ? Promise.resolve({state: Notification.permission}) : q(p);
"""

# Playwright 拒绝接管的请求头：由浏览器自行生成，硬塞反而失真
BANNED_HEADERS = frozenset({"host", "content-length", "connection", "upgrade-insecure-requests"})

EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def _start_pw():
    global _pw
    if _pw is None:
        from playwright.sync_api import sync_playwright
        _pw = sync_playwright().start()
    return _pw


def _launch_kwargs() -> dict:
    return {
        "headless": True,
        "args": ["--disable-blink-features=AutomationControlled"],
    }


def _launch_channel():
    """优先本机 Edge，其次 Chromium 回退。"""
    pw = _start_pw()
    try:
        return pw.chromium.launch(channel="msedge", **_launch_kwargs())
    except Exception:
        return pw.chromium.launch(**_launch_kwargs())


def _free_port(start: int = 9222) -> int:
    port = start
    while True:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                port += 1


def _cdp_launch() -> str:
    """以本机 Edge 用户配置启动调试端口，返回 CDP 端点。"""
    exe = next((p for p in EDGE_PATHS if Path(p).exists()), None)
    if exe is None:
        raise RuntimeError("未找到本机 Edge，CDP 接管不可用")
    port = _free_port()
    global _cdp_proc
    _cdp_proc = subprocess.Popen(
        [exe, f"--remote-debugging-port={port}", "--restore-last-session"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(2.5)  # 等 DevTools 端点就绪
    return f"http://127.0.0.1:{port}"


def _new_context(browser, user_agent: str | None = None,
                 extra_headers: dict | None = None):
    ctx = browser.new_context(
        user_agent=user_agent or pick_ua("https://www.example.com/"),
        locale="zh-CN", viewport={"width": 1366, "height": 900},
        extra_http_headers=extra_headers or None,
    )
    ctx.add_init_script(STALEALTH_JS)
    return ctx


def _cookie_specs(cookies: dict | None, url: str) -> list[dict]:
    """把规则/会话 Cookie 变成 Playwright 的注入格式（域取当前主机名）。"""
    host = (urlsplit(url).hostname or "").lstrip(".")
    if not host or not cookies:
        return []
    return [{"name": str(k), "value": str(v), "domain": host, "path": "/"}
            for k, v in cookies.items()]


def _browser_html_sync(url: str, timeout_ms: int = 30000, cdp: bool | None = None,
                       allow_captcha: bool | None = True, scroll: bool = False,
                       extra_headers: dict | None = None,
                       cookies: dict | None = None) -> tuple[int, str, list]:
    """渲染页面返回 HTML。CDP 模式接管真实 Edge（带登录态），页面留给用户看。
    scroll=True：滚动到底反复触发懒加载（飞书块编辑器等虚拟化页面）。
    extra_headers/cookies：请求塑形结果——兜底路径与直连路径受同一套规则约束。"""
    global _browser, _cdp_context
    cdp = CDP_MODE if cdp is None else cdp
    pw = _start_pw()
    hdrs = {k: str(v) for k, v in (extra_headers or {}).items()
            if str(k).lower() not in BANNED_HEADERS}

    if cdp:
        if _cdp_context is None:
            endpoint = _cdp_launch()
            _cdp_context = pw.chromium.connect_over_cdp(endpoint).contexts[0]
        page = _cdp_context.new_page()
    else:
        if _browser is None:
            _browser = _launch_channel()
        page = _new_context(_browser,
                           user_agent=(extra_headers or {}).get("User-Agent"),
                           extra_headers=hdrs).new_page()
    specs = _cookie_specs(cookies, url)
    if specs:
        try:
            page.context.add_cookies(specs)
        except Exception:
            pass
    if hdrs and cdp:
        try:
            page.set_extra_http_headers(hdrs)
        except Exception:
            pass

    try:
        _install_same_origin_guard(page, url)   # 站外文档级导航一律中止（防加载即跳广告站）
        _install_redirect_lock(page, url)   # 锁死 JS 自我跳转（站外导航改写为 no-op）
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        _wait_for_content(page)
        if scroll:
            _scroll_to_render(page)
        if allow_captcha and ALLOW_CAPTCHA:
            _try_captcha(page)
        return 200, page.content(), page.context.cookies()  # cookies 供轻量客户端复用（clearance 回收）
    finally:
        if not cdp:
            page.close()  # CDP 页面留给用户看


def browser_html(url: str, timeout_ms: int = 30000, cdp: bool | None = None,
                 allow_captcha: bool | None = True, scroll: bool = False,
                 extra_headers: dict | None = None,
                 cookies: dict | None = None) -> tuple[int, str, list]:
    """渲染页面（公开入口）：统一在浏览器专用线程执行，线程安全。"""
    return _on_browser_thread(_browser_html_sync, url, timeout_ms=timeout_ms, cdp=cdp,
                              allow_captcha=allow_captcha, scroll=scroll,
                              extra_headers=extra_headers, cookies=cookies)


# 内容就绪判定：正文可见字符数达到该阈值即认为 JS 已渲染出正文。
_READY_TEXT_CHARS = 200
# 短轮询预算：每轮 250ms、最多 8 轮（2 秒），避免固定 3s + networkidle 8s 的恒定卡顿。
_READY_POLL_MS = 250
_READY_MAX_ROUNDS = 8
_READY_MIN_TEXT_EXPR = "() => document.body ? (document.body.innerText || '').trim().length : 0"


def _wait_for_content(page, *, min_chars: int = _READY_TEXT_CHARS,
                      poll_ms: int = _READY_POLL_MS,
                      max_rounds: int = _READY_MAX_ROUNDS) -> None:
    """短轮询内容就绪：正文够了就立即返回，壳页/挑战页也只等固定预算。

    不再无条件等 3s 再赌 8s networkidle（长连接/埋点会让 networkidle 必然超时）。
    轮询中页面被导航销毁时提前退出，交回上层处理。
    """
    for _ in range(max(1, int(max_rounds))):
        try:
            n = page.evaluate(_READY_MIN_TEXT_EXPR)
        except Exception:
            return
        if int(n or 0) >= min_chars:
            return
        page.wait_for_timeout(int(poll_ms))


def _scroll_to_render(page, max_rounds: int = 15, stable_limit: int = 2) -> None:
    """滚动到底触发虚拟化渲染，高度连续多轮不再增长即停。"""
    stable = 0
    for _ in range(max_rounds):
        height = page.evaluate("document.body.scrollHeight")
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(900)
        new_height = page.evaluate("document.body.scrollHeight")
        stable = stable + 1 if new_height <= height else 0
        if stable >= stable_limit:
            break
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(500)


def _try_captcha(page) -> None:
    """图片验证码自动识别（ddddocr），失败静默跳过。"""
    try:
        from ddddocr import DdddOcr
    except ImportError:
        return
    for img in page.query_selector_all("img[src*='captcha'], img[id*='captcha'], img[class*='captcha']"):
        try:
            ocr = DdddOcr(show_ad=False)
            code = ocr.classification(img.screenshot())
            inp = page.query_selector("input[name*='captcha'], input[id*='captcha'], input[placeholder*='验证码']")
            if inp and code:
                inp.fill(code)
                page.keyboard.press("Enter")
                page.wait_for_timeout(1500)
                return
        except Exception:
            return


# ---------------------------------------------------------------- 页面内执行 --
# 外部算法（签名/加密）有两种通用执行后端：本地 Node 沙箱（快、但只能靠桩件模拟宿主）
# 与真实浏览器页面（慢一点、但算法跑在它原生环境里，输出与服务端期望完全一致）。
# 选哪个由规则声明，代码两侧都不含站点知识。

_EVAL_PAGES: dict[str, object] = {}


def js_call(page_url: str, function: str, args: list | None = None,
            timeout_ms: int = 30000, cookies: dict | None = None,
            extra_headers: dict | None = None) -> object:
    """在真实浏览器里调用页面上的全局函数并返回结果（供规则引擎的外部算法执行使用）。

    同一 page_url 复用同一个页面实例：首次导航后，后续调用只是 evaluate，
    因此逐页循环里的百次调用不会反复启动浏览器。
    """
    page = _ensure_page(page_url, cookies=cookies, extra_headers=extra_headers,
                        timeout_ms=timeout_ms)
    # 解析 "name" / "Class.method" / "a.b.c"，且必须同时支持两类全局声明：
    #   · var/function 声明 → 挂在 window 上；
    #   · class/let/const 声明 → 只进全局词法环境，window 上取不到，只能按裸标识符求值。
    # 实测教训：站点把签名函数写成 class md_sign，且其静态方法内部用 this 调同类方法，
    # 因此**必须用 C.method(args) 这种属性访问调用**（owner 保持为 class），
    # 先取出函数再 apply(window, ...) 会把 this 绑错、直接报 "is not a function"。
    # 注意：这段会被拼成单行 JS 执行，不能写 // 注释（会把后半段吞掉）。
    expr = (
        "(function(path, args){"
        "var parts = String(path).split('.');"
        "var fn = null, owner = window;"
        "if (parts.length === 1) {"
        "  try { if (typeof window[parts[0]] === 'function') { fn = window[parts[0]]; owner = window; } } catch (e) {}"
        "  if (fn == null) { try { var v = (0, eval)(parts[0]); if (typeof v === 'function') { fn = v; owner = window; } } catch (e) {} }"
        "} else {"
        "  for (var k = parts.length - 1; k >= 1 && fn == null; k--) {"
        "    var head = parts.slice(0, k).join('.'), tail = parts.slice(k);"
        "    var obj = null;"
        "    try { obj = (0, eval)(head); } catch (e) { continue; }"
        "    if (obj == null) { continue; }"
        "    var cur = obj, anc = obj;"
        "    for (var j = 0; j < tail.length && cur != null; j++) { anc = cur; cur = cur[tail[j]]; }"
        "    if (typeof cur === 'function') { fn = cur; owner = anc; }"
        "  }"
        "}"
        "if (typeof fn !== 'function') { return {__err: 'no such function: ' + path}; }"
        "try { return {__ok: fn.apply(owner, args)}; } catch (e) { return {__err: String(e && e.stack || e)}; }"
        "})(%s, %s)")
    js = expr % (_js_literal(function), _js_literal(list(args or [])))
    try:
        out = _eval_with_reload(page_url, page, js, cookies=cookies, timeout_ms=timeout_ms)
    except Exception as e:
        raise RuntimeError("浏览器内执行 " + str(function) + " 失败：" + str(e)[:300]) from e
    if isinstance(out, dict) and "__err" in out:
        raise RuntimeError("浏览器内执行 " + str(function) + " 报错：" + str(out["__err"])[:300])
    return out.get("__ok") if isinstance(out, dict) else out


def _js_literal(value) -> str:
    import json
    return json.dumps(value, ensure_ascii=False)



def fetch_in_page(page_url: str, target: str, *, method: str = "POST",
                  headers: dict | None = None, body=None, is_binary: bool = True,
                  cookies: dict | None = None, timeout_ms: int = 45000
                  ) -> tuple[int, str, dict]:
    """在真实页面环境里用 fetch 发请求，返回 (状态码, 响应体文本, 响应头)。

    为什么需要它：有些站点在**传输层**判爬虫（TLS/HTTP2 指纹），同 body、同头、同 cookie
    的请求，外面发 405、浏览器里发 200。此时唯一通用且诚实的做法就是让请求真的从浏览器发出。
    响应体按 latin-1 无损回传，二进制（protobuf 等）由调用方自行解码。
    """
    import base64
    page = _ensure_page(page_url, cookies=cookies, timeout_ms=timeout_ms)
    import json as _json
    payload: dict = {
        "method": str(method).upper(),
        "headers": {str(k): str(v) for k, v in (headers or {}).items()},
    }
    if body is not None:
        raw = body if isinstance(body, (bytes, bytearray)) else str(body).encode()
        payload["b64"] = base64.b64encode(bytes(raw)).decode()
    expr = (
        "(async function(cfg){"
        "try {"
        "  var opt = {method: cfg.method, headers: cfg.headers, credentials: 'include'};"
        "  if (cfg.b64 !== undefined) {"
        "    var bin = atob(cfg.b64); var arr = new Uint8Array(bin.length);"
        "    for (var i=0;i<bin.length;i++) arr[i] = bin.charCodeAt(i);"
        "    opt.body = arr;"
        "  }"
        "  var r = await fetch(cfg.url, opt);"
        "  var buf = new Uint8Array(await r.arrayBuffer());"
        "  var s = '';"
        "  for (var i=0;i<buf.length;i++) s += String.fromCharCode(buf[i]);"
        "  var hdrs = {}; r.headers.forEach(function(v,k){ hdrs[k] = v; });"
        "  return {__ok: {status: r.status, body: s, headers: hdrs}};"
        "} catch (e) { return {__err: String(e)}; }"
        "})(%s)")
    payload["url"] = target
    js = expr % (_js_literal(payload),)
    out = _eval_with_reload(page_url, page, js, cookies=cookies, timeout_ms=timeout_ms)
    if isinstance(out, dict) and "__err" in out:
        raise RuntimeError("页面内请求失败：" + str(out["__err"])[:300])
    data = out.get("__ok") or {}
    return int(data.get("status") or 0), str(data.get("body") or ""), data.get("headers") or {}


def _eval_with_reload(page_url: str, page, js: str, *, cookies: dict | None = None,
                      timeout_ms: int = 45000):
    """执行页面脚本；页面被导航销毁上下文时重建一次再试。

    真实场景：站点脚本在加载后自行跳转/重渲染（WASM、SPA 都在干这事），
    缓存下来的 page 句柄会失效并抛 "Execution context was destroyed"。
    这不是站点特例，任何"复用页面"的策略都得处理。
    """
    try:
        return page.evaluate(js)
    except Exception as e:
        msg = str(e)
        if "Execution context was destroyed" not in msg and "navigat" not in msg.lower():
            raise
        logger_msg = "页面上下文失效（%s），重建页面后重试" % msg[:80]
        try:
            from loguru import logger
            logger.warning(logger_msg)
        except Exception:
            pass
        _EVAL_PAGES.pop(page_url, None)
        fresh = _ensure_page(page_url, cookies=cookies, timeout_ms=timeout_ms)
        return fresh.evaluate(js)


def _ensure_page(page_url: str, *, cookies: dict | None = None,
                 extra_headers: dict | None = None, timeout_ms: int = 45000):
    """复用/新开一个页面实例（同一 page_url 复用，循环里不会反复启浏览器）。"""
    global _browser
    page = _EVAL_PAGES.get(page_url)
    if page is not None:
        try:
            page.evaluate("1")
            return page
        except Exception:
            page = None
    if _browser is None:
        _browser = _launch_channel()
    ctx = _new_context(_browser, user_agent=(extra_headers or {}).get("User-Agent"),
                       extra_headers={k: v for k, v in (extra_headers or {}).items()
                                      if str(k).lower() not in BANNED_HEADERS})
    specs = _cookie_specs(cookies, page_url)
    if specs:
        try:
            ctx.add_cookies(specs)
        except Exception:
            pass
    page = ctx.new_page()
    # 站点常把广告/推广做成"加载即跳转站外"（实测某挑战页会跳到代理站），
    # 一跳转就把执行上下文毁掉，页面上的算法函数再也取不到。
    # 通用对策：只允许停留在同源页面，站外文档级导航一律中止（静态资源/xhr 放行）。
    _install_same_origin_guard(page, page_url)
    _install_redirect_lock(page, page_url)
    page.goto(page_url, wait_until="domcontentloaded", timeout=timeout_ms)
    _wait_for_content(page)
    _EVAL_PAGES[page_url] = page
    return page


def _install_redirect_lock(page, page_url: str) -> None:
    """锁死页面的自我跳转能力（不改请求，只改 JS 副作用）。

    有些站点把"加载即跳广告站"写在页面脚本里（location.href / location.replace / open），
    用请求级 route 拦截会得到 chrome-error 空白页，算法函数仍然加载不出来。
    通用对策：在页面脚本执行前注入改写，把跨域导航变成 no-op，页面本身照常渲染。
    """
    from urllib.parse import urlsplit as _us
    origin = _us(page_url).netloc.lower()
    script = (
        "(function(){"
        "var origin = %s;"
        "function same(u){ try { var h = new URL(u, location.href).hostname;"
        "  return !h || h === origin || h.endsWith('.' + origin) || origin.endsWith('.' + h); }"
        " catch(e) { return true; } }"
        "function lock(obj){"
        "  ['href','assign','replace','reload'].forEach(function(k){"
        "    try { var v = obj[k]; if (k === 'replace' || k === 'assign') {"
        "      obj[k] = function(u){ if (same(u)) { return v.apply(obj, arguments); } return undefined; };"
        "    } else if (k === 'href') {"
        "      var d = Object.getOwnPropertyDescriptor(obj, 'href');"
        "      if (d && d.set) { Object.defineProperty(obj, 'href', { get: d.get, set: function(u){ if (same(u)) { d.set.call(obj, u); } }, configurable: true }); }"
        "    } } catch(e) {}"
        "  });"
        "}"
        "lock(location); lock(window.location);"
        "try { var _open = window.open; window.open = function(u){ if (u && same(u)) { return _open.apply(window, arguments); } return null; }; } catch(e) {}"
        "})();"
    ) % (_js_literal(origin),)
    try:
        page.add_init_script(script)
    except Exception:
        pass


def _install_same_origin_guard(page, page_url: str) -> None:
    """拦截站外文档级导航，保留同源跳转。"""
    from urllib.parse import urlsplit as _us
    origin = _us(page_url).netloc.lower()

    def _guard(route):
        try:
            target = _us(route.request.url).netloc.lower()
        except Exception:
            route.continue_()
            return
        same = (not target) or target == origin or target.endswith("." + origin)
        try:
            nav = route.request.is_navigation_request()
        except Exception:
            nav = False
        if nav and not same:
            # 关键：用 fulfill(204) 而不是 abort。
            # abort 会让顶层导航失败、整页变成 chrome-error，页面脚本与已加载的算法全部丢失；
            # fulfill 只是"这次导航拿了个空响应"，原页面上下文完整保留（实测算法函数仍可用）。
            try:
                route.fulfill(status=204, body="")
            except Exception:
                try:
                    route.abort()
                except Exception:
                    pass
        else:
            route.continue_()

    try:
        page.route("**/*", _guard)
    except Exception:
        pass



def call_page_fetcher(page_url: str, function: str, args: list | None = None,
                      *, decode_json: bool = True, cookies: dict | None = None,
                      timeout_ms: int = 45000) -> tuple[int, str, dict]:
    """让页面里既有的取数函数发起请求并取回结果。

    为什么需要它：有些站点的参数由它自己的前端逻辑生成（读宿主特征、带会话态、走内部
    请求封装），外部无论怎么拼都复刻不出来。此时最通用、也最诚实的做法是**让页面自己发**，
    我们只调用它的取数函数并把结果序列化回来。
    """
    import json as _json
    page = _ensure_page(page_url, cookies=cookies, timeout_ms=timeout_ms)
    expr = (
        "(async function(name, args){"
        "var fn = null, nums = window;"
        "var parts = String(name).split('.');"
        "for (var k = parts.length; k >= 1 && fn === null; k--) {"
        "  var head = parts.slice(0, k).join('.'), tail = parts.slice(k), obj = null;"
        "  try { obj = (0, eval)(head); } catch (e) { continue; }"
        "  if (obj == null) { continue; }"
        "  var cur = obj;"
        "  for (var j = 0; j < tail.length && cur != null; j++) { cur = cur[tail[j]]; }"
        "  if (typeof cur === 'function') { fn = cur; }"
        "}"
        "if (typeof fn !== 'function') { return {__err: 'no such function: ' + name}; }"
        "try { var out = await fn.apply(null, args); "
        "  return {__ok: out === undefined ? null : out, __json: JSON.stringify(out === undefined ? null : out)}; }"
        "catch (e) { return {__err: String(e && e.message || e)}; }"
        "})(%s, %s)")
    js = expr % (_js_literal(function), _js_literal(list(args or [])))
    out = _eval_with_reload(page_url, page, js, cookies=cookies, timeout_ms=timeout_ms)
    if isinstance(out, dict) and "__err" in out:
        raise RuntimeError("页面取数函数 " + str(function) + " 失败：" + str(out["__err"])[:300])
    data = out.get("__ok") if isinstance(out, dict) else out
    text = _json.dumps(data, ensure_ascii=False) if decode_json else str(data)
    return 200, text, {"Content-Type": "application/json"}


def page_readiness(page_url: str, *, cookies: dict | None = None,
                   rounds: int = 3, gap_ms: int = 2000,
                   timeout_ms: int = 60000) -> dict:
    """量一次"页面到底能不能渲染出正文"：返回每轮正文字符数与最终判定。

    用处：判断失败究竟是"慢"、"壳页"还是"被拦"。只看 HTML 长度会被混淆壳骗过
    （实测某政务门户首包 37KB、全是 base64 数组，20 秒后可见正文仍是 0）。
    """
    page = _ensure_page(page_url, cookies=cookies, timeout_ms=timeout_ms)
    samples: list[int] = []
    for _ in range(max(1, int(rounds))):
        page.wait_for_timeout(int(gap_ms))
        try:
            n = page.evaluate("() => document.body ? document.body.innerText.trim().length : 0")
        except Exception:
            n = -1
        samples.append(int(n or 0))
    best = max(samples) if samples else 0
    if best >= 200:
        verdict = "ok"
    elif best > 0:
        verdict = "thin"          # 有文字但太少：多半是骨架/壳
    else:
        verdict = "empty"         # 完全空白：脚本没跑出 DOM，或被拦
    return {"url": page_url, "samples": samples, "best": best, "verdict": verdict}


def _page_eval_any_sync(page_url: str, expr: str, *, cookies: dict | None = None,
                        timeout_ms: int = 45000):
    """在页面上执行任意表达式（异步也可）。供规则驱动的高级场景/诊断使用。"""
    page = _ensure_page(page_url, cookies=cookies, timeout_ms=timeout_ms)
    return _eval_with_reload(page_url, page, str(expr), cookies=cookies, timeout_ms=timeout_ms)


def page_eval_any(page_url: str, expr: str, *, cookies: dict | None = None,
                  timeout_ms: int = 45000):
    """页面求值（公开入口）：与 browser_html 共用同一个浏览器专用线程。"""
    return _on_browser_thread(_page_eval_any_sync, page_url, expr,
                              cookies=cookies, timeout_ms=timeout_ms)


def page_workers(page_url: str, *, cookies: dict | None = None,
                 timeout_ms: int = 45000) -> list[dict]:
    """列出页面创建的 Worker（含 SharedWorker）及其脚本 URL。

    反爬常把签名/加密搬进 Worker：主线程只转发消息，算法在独立上下文里。
    这类题的关键是"找到那个 Worker 脚本"，本函数把可用线索一次列全。
    """
    expr = (
        "(() => {"
        "var out = [];"
        "try { (window.__workers || []).forEach(function(w){"
        "  out.push({url: (w && w.scriptURL) || '', kind: 'captured'}); }); } catch (e) {}"
        "return out; })()"
    )
    return list(page_eval_any(page_url, expr, cookies=cookies, timeout_ms=timeout_ms) or [])


def _close_browser_sync() -> None:
    global _pw, _browser, _cdp_context, _cdp_proc
    for obj in (_browser,):
        try:
            obj and obj.close()
        except Exception:
            pass
    try:
        _pw and _pw.stop()
    except Exception:
        pass
    if _cdp_proc is not None:
        try:
            _cdp_proc.terminate()  # 接管的 Edge 优雅退出，不强杀用户会话
        except Exception:
            pass
    _pw = _browser = _cdp_context = _cdp_proc = None


def close_browser() -> None:
    """关闭浏览器（公开入口）：投递到浏览器线程执行，避免跨线程 stop Playwright。"""
    try:
        _on_browser_thread(_close_browser_sync)
    except Exception:
        pass
