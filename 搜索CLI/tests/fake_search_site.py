"""本地假搜索站：给搜索引擎做回归用的夹具（与任何真实站点无关）。

故意做成「通用难点的形状」：三种 HTML 结果形态 + JSON API + MCP(SSE) +
额度耗尽 429 + 畸形 JSON + 首次 500 + 反爬壳页 + 跳转链二次解析。
stats 侧暴露每端点命中数、见过的 key 尾号与并发峰值，用来断言
并行/串行/轮换/冷却/重试。
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

NL = chr(10)
Q = chr(34)


class Handler(BaseHTTPRequestHandler):
    server_version = "FakeSearch/1.0"
    # HTTP/1.1 + 显式关闭 keep-alive：curl_cffi 默认 impersonate 走 HTTP/2，
    # 而标准库 ThreadingHTTPServer 只讲 HTTP/1.1；不发 Connection: close
    # 时 curl 会等一个永远不来的 h2 响应而挂住。
    protocol_version = "HTTP/1.1"
    close_connection = True
    stats: dict = {}
    lock = threading.Lock()
    active = 0

    # 摘要必须够长：结果页纯文本 < 200 字符会被 is_shell 判为壳页（与真实站点同一把尺）
    FILLER = "这是一段用于凑够壳页判定阈值的填充文字内容摘要正文示例数据。" * 3

    def log_message(self, *a):
        pass

    def _hit(self, name):
        with Handler.lock:
            req = Handler.stats.setdefault("requests", {})
            req[name] = req.get(name, 0) + 1
            Handler.active += 1
            Handler.stats["concurrent_max"] = max(
                Handler.stats.get("concurrent_max", 0), Handler.active)

    def _unhit(self):
        with Handler.lock:
            Handler.active = max(0, Handler.active - 1)

    def _send(self, status, payload, ctype="application/json"):
        # JSON 载荷走 dumps；HTML/文本载荷直接编码——json.dumps 会把双引号转义成 "，
        # 那样 class 属性就变成 class=\"b_algo\"，选择器一律选不中。
        if isinstance(payload, bytes):
            body = payload
        elif ctype.startswith("application/json"):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        else:
            body = str(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _bing_rows(self):
        out = []
        for i in range(4):
            out.append(
                '<li class=' + Q + 'b_algo' + Q + '>'
                '<h2><a href=' + Q + 'http://site' + str(i) + '.example.com/a' + str(i)
                + '?utm_source=bing' + Q + '>标题' + str(i) + '</a></h2>'
                '<div class=' + Q + 'b_caption' + Q + '><p>必应摘要' + str(i)
                + self.FILLER + '</p></div></li>')
        return "".join(out)

    def _sogou_rows(self):
        # 第 0 条带 linkurl（白送真实址）；第 1 条只有 /link 跳转（需二次解析）；
        # 第 2 条与 bing 的 site2 重合（验证 seenIn 合并）
        return (
            '<div class=' + Q + 'vrwrap' + Q + '><h3><a href=' + Q + '/link?url=FAKE0' + Q
            + ' linkurl=' + Q + 'http://site0.example.com/a0' + Q + '>搜狗标题0</a></h3>'
            '<div class=' + Q + 'space-txt' + Q + '>搜狗摘要0' + self.FILLER + '</div></div>'
            '<div class=' + Q + 'vrwrap' + Q + '><h3><a href=' + Q + '/link?url=FAKE1' + Q
            + '>搜狗标题1</a></h3>'
            '<div class=' + Q + 'space-txt' + Q + '>搜狗摘要1' + self.FILLER + '</div></div>'
            '<div class=' + Q + 'vrwrap' + Q + '><h3><a href=' + Q + '/link?url=FAKE2' + Q
            + ' linkurl=' + Q + 'http://site2.example.com/a2' + Q + '>搜狗标题2</a></h3>'
            '<div class=' + Q + 'space-txt' + Q + '>搜狗摘要2' + self.FILLER + '</div></div>')

    def _so360_rows(self):
        out = []
        for i in range(3):
            out.append(
                '<div class=' + Q + 'res-list' + Q + ' data-pcurl=' + Q + 'http://site'
                + str(i) + '.example.com/a' + str(i) + Q + '>'
                '<h3 class=' + Q + 'res-title' + Q + '><a href=' + Q + '/jump?u=x' + Q
                + '>360标题' + str(i) + '</a></h3>'
                '<div class=' + Q + 'summary' + Q + '>360摘要' + str(i)
                + self.FILLER + '</div></div>')
        # 一条搜索引擎自家聚合页（应被 merge 的自家站点过滤剔除）
        out.append(
            '<div class=' + Q + 'res-list' + Q + ' data-pcurl=' + Q + 'http://127.0.0.1:'
            + str(self.server.server_address[1]) + '/own' + Q + '>'
            '<h3 class=' + Q + 'res-title' + Q + '><a>自家页</a></h3></div>')
        return "".join(out)

    def do_GET(self):
        parts = urlsplit(self.path)
        path, q = parts.path, parse_qs(parts.query)
        self._hit(path)
        try:
            if path == "/stats":
                return self._send(200, Handler.stats)
            if path == "/bing/search":
                return self._send(200, "<html><body><ol>" + self._bing_rows()
                                  + "</ol></body></html>", "text/html")
            if path == "/sogou/web":
                return self._send(200, "<html><body>" + self._sogou_rows()
                                  + "</body></html>", "text/html")
            if path in ("/link", "/sogou/link"):
                code = (q.get("url") or [""])[0]
                real = "http://site9.example.com/resolved-" + code
                body = ("<html><script>window.location.replace(" + Q + real + Q
                        + ")</script></html>")
                return self._send(200, body, "text/html")
            if path == "/json/get":
                # 回归点：GET + JSON 型引擎曾被强制塞 "{}" 请求体，上游据此回 400。
                # 夹具按同一判据回 400，保证"不带 body 才成功"这条语义被钉住。
                n = int(self.headers.get("Content-Length") or 0)
                if n > 0:
                    return self._send(400, {"error": "GET with body rejected"})
                items = [{"html_url": "http://site%d.example.com/js%d" % (i, i),
                          "full_name": "repo-%d" % i,
                          "description": "JSON 搜索结果 %d" % i} for i in range(3)]
                return self._send(200, {"items": items})
            if path == "/so360/s":
                if (q.get("rendered") or [""])[0] != "1":
                    shell = ("<html><body>访问异常页面，请输入验证码。"
                             "captcha challenge</body></html>")
                    return self._send(200, shell, "text/html")
                return self._send(200, "<html><body>" + self._so360_rows()
                                  + "</body></html>", "text/html")
            return self._send(404, {"error": "not found"})
        finally:
            self._unhit()

    def _read_body(self):
        # 把请求体读干净：curl_cffi 的 POST 用 chunked 传输（无 Content-Length），
        # 若不消费掉，服务端与客户端会互相等待（死锁）。
        te = (self.headers.get('Transfer-Encoding') or '').lower()
        if 'chunked' in te:
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                try:
                    size = int(line.split(b';')[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                self.rfile.read(size)
                self.rfile.readline()
            return
        n = int(self.headers.get('Content-Length') or 0)
        if n:
            self.rfile.read(n)

    def do_POST(self):
        path = urlsplit(self.path).path
        self._read_body()
        self._hit(path)
        try:
            auth = self.headers.get("Authorization", "")
            if auth:
                Handler.stats.setdefault("keys_seen", {}).setdefault(path, []).append(auth[-6:])
            if path == "/ai/anysearch":
                # 模拟共识场景：匿名额度已用尽（无 key）→ 429；带 key 时按 key 尾号判成败
                if not auth:
                    return self._send(429, {"error": "rate limit exceeded, daily limit reached"})
                if auth.endswith("BADKEY"):
                    return self._send(429, {"error": "rate limit exceeded, daily limit reached"})
                results = [{"title": "AI结果" + str(i),
                            "url": "http://site" + str(i) + ".example.com/a" + str(i),
                            "snippet": "摘要", "content": "正文" + str(i)}
                           for i in range(3)]
                return self._send(200, {"code": 0, "data": {"results": results}})
            if path == "/ai/exa":
                text = NL.join([
                    "Title: Exa标题0",
                    "URL: http://site0.example.com/a0",
                    "Published: N/A",
                    "Highlights:",
                    "exa摘要0",
                    "",
                    "Title: Exa标题1",
                    "URL: http://site5.example.com/a5",
                    "Published: 2026-10-01",
                    "Highlights:",
                    "exa摘要1",
                ])
                payload = {"jsonrpc": "2.0", "id": 1,
                           "result": {"content": [{"type": "text", "text": text}]}}
                body = ("event: message" + NL + "data: "
                        + json.dumps(payload, ensure_ascii=False)).encode("utf-8")
                return self._send(200, body, "text/event-stream")
            if path == "/ai/quota":
                return self._send(429, {"error": "quota exceeded NO_MORE_CREDITS"})
            if path == "/ai/auth":
                return self._send(401, {"error": "invalid api key"})
            if path == "/ai/flaky":
                cnt = Handler.stats.get("flaky_n", 0)
                Handler.stats["flaky_n"] = cnt + 1
                if cnt == 0:
                    return self._send(500, {"error": "server boom"})
                return self._send(200, {"data": {"results": [
                    {"title": "重试成功", "url": "http://site7.example.com/a7",
                     "snippet": "s"}]}})
            if path == "/ai/empty":
                return self._send(200, {"data": {"results": []}})
            if path == "/ai/broken":
                return self._send(200, b"{not json", "application/json")
            return self._send(404, {"error": "not found"})
        finally:
            self._unhit()


class FakeSearchSite:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return "http://127.0.0.1:" + str(self.port)

    @property
    def stats(self) -> dict:
        return Handler.stats

    def __enter__(self):
        Handler.stats = {}
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        return False
