"""浏览器等待条件与 flow 重试预算回归（离线，无网络/无真实浏览器）。

跑法：python tests/test_browser_wait_budget.py

钉住三件事：
  1. browser_html 不再无条件固定等 3s + networkidle；
     内容一就绪就立即返回，慢内容按短轮询推进且有预算上限；
  2. 同源守卫/跳转锁/验证码识别/滚动等反爬能力保留；
  3. flow._with_retries 有全局总预算上限，不因"重试次数 × 指数退避"叠加成卡顿。
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "webcore-pkg"))

FAILS: list[str] = []


def check(name: str, cond, detail="") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class FakePage:
    """按轮询次数吐出正文的离线页面桩；所有等待都记成日志，不真睡。"""

    def __init__(self, texts: list[str], captcha: bool = False):
        self.texts = texts
        self.captcha = captcha
        self.waits: list[int] = []
        self.load_states: list[tuple[str, int]] = []
        self.content_calls = 0
        self.init_scripts: list[str] = []
        self.routes: list = []
        self.closed = False
        self.context = self
        self.scrolled = False
        self.goto_calls: list = []

    def goto(self, url: str, wait_until: str = "", timeout: int = 0) -> None:
        self.goto_calls.append((url, wait_until, timeout))

    def wait_for_timeout(self, ms: int) -> None:
        self.waits.append(int(ms))

    def wait_for_load_state(self, state: str, timeout: int = 0) -> None:
        self.load_states.append((state, int(timeout)))
        raise RuntimeError("never idle")

    def evaluate(self, expr: str):
        if "innerText" in expr:
            idx = max(0, min(len(self.waits) - 1, len(self.texts) - 1))
            return len(self.texts[idx].strip())
        if "scrollHeight" in expr:
            return 1000
        return None

    def content(self) -> str:
        self.content_calls += 1
        return self.texts[min(len(self.waits), len(self.texts) - 1)]

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def route(self, pattern: str, handler) -> None:
        self.routes.append((pattern, handler))

    def query_selector_all(self, sel: str):
        return []

    def close(self) -> None:
        self.closed = True

    def cookies(self) -> list:
        return []


def _load_fresh_browser():
    """按源码加载一份隔离的 browser 模块，避免依赖尚在改动中的 webcore 包。"""
    import importlib.util
    pkg = types.ModuleType("_wc_browser_probe_pkg")
    pkg.__path__ = [str(ROOT / "webcore-pkg" / "webcore")]
    sys.modules[pkg.__name__] = pkg
    http_stub = types.ModuleType("_wc_browser_probe_pkg.http")
    http_stub.pick_ua = lambda url: "probe-ua"
    sys.modules[http_stub.__name__] = http_stub
    spec = importlib.util.spec_from_file_location(
        pkg.__name__ + ".browser", ROOT / "webcore-pkg" / "webcore" / "browser.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod.__name__] = mod
    spec.loader.exec_module(mod)
    return mod


def _stub_browser(B, page):
    B._start_pw = lambda: object()
    B._browser = object()
    B._install_same_origin_guard = lambda p, u: p.route("**/*", lambda r: None)
    B._install_redirect_lock = lambda p, u: p.add_init_script("lock()")
    B._new_context = lambda *a, **kw: types.SimpleNamespace(new_page=lambda: page)
    B._try_captcha = lambda p: None
    B._scroll_to_render = lambda p: None


def test_content_ready_fast_exit():
    print("[1] 内容就绪即返回，不再固定等 3s + networkidle")
    B = _load_fresh_browser()
    page = FakePage(["<html><body>" + "正文内容。" * 60 + "</body></html>"])
    _stub_browser(B, page)
    status, html, _ = B._browser_html_sync("https://example.com/a", cdp=False)
    check("返回 200 与页面正文", status == 200 and "正文内容" in html)
    check("没有 3000ms 固定等待", 3000 not in page.waits, page.waits)
    check("没有 networkidle 等待", not page.load_states, page.load_states)
    check("总等待不超过 1 秒", sum(page.waits) <= 1000, page.waits)
    check("只取一次正文", page.content_calls == 1, page.content_calls)
    check("同源守卫仍在", len(page.routes) >= 1, page.routes)
    check("跳转锁仍在", any("lock" in s for s in page.init_scripts), page.init_scripts)
    check("非 CDP 页面已关闭", page.closed)


def test_polling_budget_and_captcha():
    print("[2] 壳页按短轮询推进，有预算上限；反爬能力保留")
    B = _load_fresh_browser()
    page = FakePage(["<html><body>加载中</body></html>"] * 5 +
                    ["<html><body>" + "正文内容。" * 60 + "</body></html>"])
    _stub_browser(B, page)
    captcha_called = []
    B._try_captcha = lambda p: captcha_called.append(True)
    status, html, _ = B._browser_html_sync("https://example.com/a", cdp=False,
                                           allow_captcha=True, scroll=True)
    check("轮询后拿到正文", status == 200 and "正文内容" in html)
    check("每轮间隔是短轮询（<= 500ms）", page.waits and max(page.waits) <= 500, page.waits)
    check("轮询上界受控（<= 8 轮）", len(page.waits) <= 8, page.waits)
    check("验证码识别被调用", len(captcha_called) == 1, captcha_called)
    check("未出现 networkidle", not page.load_states, page.load_states)

    page2 = FakePage(["<html><body>壳</body></html>"] * 50)
    B._new_context = lambda *a, **kw: types.SimpleNamespace(new_page=lambda: page2)
    B._browser_html_sync("https://example.com/b", cdp=False)
    check("永不就绪时轮询有硬上限", len(page2.waits) <= 8, page2.waits)
    check("单次兜底总等待 <= 4 秒", sum(page2.waits) <= 4000, sum(page2.waits))


def test_flow_retry_budget():
    print("[3] flow 重试有总预算，不叠加指数退避与重复请求")
    from cncrawler import flow as F
    sleeps: list = []
    old_sleep = F.backoff_sleep
    F.backoff_sleep = lambda attempt: sleeps.append(attempt)
    calls = []
    def fail():
        calls.append(1)
        raise RuntimeError("boom")
    try:
        passed = False
        try:
            F._with_retries(fail, 20, "budget probe")
        except RuntimeError:
            passed = True
        check("高 retries 下仍会如实抛错", passed)
        check("尝试次数受总预算限制", len(calls) <= 4, len(calls))
        check("退避次数同步受限", len(sleeps) <= 3, sleeps)
        check("退避指数受限（<= 3）", all(x <= 3 for x in sleeps), sleeps)
    finally:
        F.backoff_sleep = old_sleep


def main() -> int:
    test_content_ready_fast_exit()
    test_polling_budget_and_captcha()
    test_flow_retry_budget()
    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for f in FAILS:
            print("  -", f)
        return 1
    print("结果：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
