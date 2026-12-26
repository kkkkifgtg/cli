"""本地假站点：给规则引擎做回归用的夹具（不是任何真实站点的复刻）。

它故意做成"通用难点的形状"：正文靠接口、接口要会话 Cookie、还要一个自定义请求头，
提交接口会校验答案。测试用它证明同一套代码能对付任意站点，而规则只是数据。
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

# 每页 3 个数字，共 4 页（总和见 total_expected）
PAGES = {
    1: [11, 22, 33],
    2: [4, 5, 600],
    3: [77, 8, 9],
    4: [1000, 20, 3],
}
TOTAL_PAGES = len(PAGES)
TOTAL_EXPECTED = sum(sum(v) for v in PAGES.values())
SIGN_WINDOW = 300  # 秒：签名时间戳有效窗（过旧即拒绝，逼签名规则保证同一请求内 ts 一致）


def fnv1a_hex(text: str) -> str:
    """与 tests/fixtures/sign_fnv.js 同算法的服务端校验侧实现。"""
    h = 0x811C9DC5
    for ch in text.encode():
        h ^= ch
        h = (h * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"
LOGIN_USER, LOGIN_PASS = "fixture-user", "fixture-pass"
SESSION = "fixture-session-token"

# /article 成功路径夹具：正文必须明显超过"短正文"阈值（200 字符），
# 否则会被壳页判据拦下，成功路径就测不出来了。
ARTICLE_BODY = ("这是一篇正常的文章正文，用于验证成功路径不会被误判为壳页。"
                "它应当被完整提取并落盘成 md。") * 20


class Handler(BaseHTTPRequestHandler):
    server_version = "FixtureSite/1.0"
    # HTTP/1.0 会在每个响应后关连接：curl_cffi 复用连接池时会偶发 curl(56)
    # （真实站点普遍 HTTP/1.1 keep-alive，夹具也按 1.1 讲，避免假失败）
    protocol_version = "HTTP/1.1"
    stats: dict = {"pages": 0, "submits": 0, "unauthorized": 0, "last_headers": {},
                 "signed": 0, "bad_sign": 0}

    def log_message(self, *a):  # 静音
        pass

    def _send(self, status: int, payload, content_type: str = "application/json",
              extra_headers: dict | None = None):
        body = json.dumps(payload, ensure_ascii=False).encode() if not isinstance(payload, bytes) else payload
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/":
            html = ("<html><head><title>Fixture 数字挑战</title></head><body>"
                    "<h1>数字采集挑战</h1><div id=\"numbersGrid\"><!-- 由接口填充 --></div>"
                    "</body></html>").encode()
            return self._send(200, html, content_type="text/html")
        if path == "/article":
            # 成功路径夹具：正文足够长，不应被判壳页。用来对照"失败必为 1"那侧。
            body = ("<html><head><title>夹具文章</title></head><body><article>"
                    + ARTICLE_BODY
                    + "</article></body></html>")
            return self._send(200, body.encode(), content_type="text/html")
        if path == "/api/init":
            return self._send(200, {"ok": True, "total_pages": TOTAL_PAGES, "per_page": 3})
        if path.startswith("/api/signed/"):
            import time as _t
            from urllib.parse import parse_qs as _pq
            q = _pq(urlsplit(self.path).query)
            n = int(path.rsplit("/", 1)[-1])
            ts = (q.get("ts") or [""])[0]
            got = (q.get("sig") or [""])[0]
            want = fnv1a_hex(str(ts) + str(n))
            try:
                stamp = float(ts)
                if stamp > 1e11:      # 毫秒时间戳同样接受（真实站点两种单位都有）
                    stamp /= 1000.0
                fresh = abs(_t.time() - stamp) <= SIGN_WINDOW
            except ValueError:
                fresh = False
            if not fresh or got != want:
                Handler.stats["bad_sign"] += 1
                return self._send(403, {"error": "签名无效或已过期"})
            nums = PAGES.get(n)
            if nums is None:
                return self._send(404, {"error": "no such page"})
            Handler.stats["signed"] += 1
            return self._send(200, {"page": n, "total": TOTAL_PAGES, "numbers": nums})
        if path.startswith("/api/page/"):
            if dict(self.headers).get("X-Requested-With") != "XMLHttpRequest":
                Handler.stats["unauthorized"] += 1
                return self._send(401, {"error": "缺少要求的请求头"})
            n = int(path.rsplit("/", 1)[-1])
            Handler.stats["pages"] += 1
            nums = PAGES.get(n)
            if nums is None:
                return self._send(404, {"error": "no such page"})
            return self._send(200, {"page": n, "total": TOTAL_PAGES, "numbers": nums})
        return self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {}
        Handler.stats["last_headers"] = {k: v for k, v in self.headers.items()}
        if path == "/api/login":
            if payload.get("username") == LOGIN_USER and payload.get("password") == LOGIN_PASS:
                return self._send(200, {"ok": True, "whoami": payload.get("username")},
                                  extra_headers={"Set-Cookie": "session=%s; Path=/" % SESSION})
            return self._send(403, {"ok": False, "error": "凭据不对"})
        if path == "/api/submit":
            Handler.stats["submits"] += 1
            want = TOTAL_EXPECTED
            got = payload.get("answer")
            ok = str(got) == str(want)
            return self._send(200, {"success": ok, "expected": None if ok else want})
        return self._send(404, {"error": "not found"})


class FixtureSite:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    @property
    def stats(self) -> dict:
        """服务端侧观测：收到了多少次翻页、提交、无授权请求。"""
        return Handler.stats

    def __enter__(self):
        Handler.stats = {"pages": 0, "submits": 0, "unauthorized": 0, "last_headers": {},
                             "signed": 0, "bad_sign": 0}
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        return False
