"""离线红/绿测试：curl_cffi 陈旧连接恢复、强制幂等重试边界与 TLS 回退。

跑法：python tests/test_http_retry.py

全部离线（本地假站点 + 伪 curl_cffi Session），不联网、不依赖浏览器。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "webcore-pkg"))

import webcore.http as http_mod  # noqa: E402
from tests.fake_site import FixtureSite, Handler  # noqa: E402

FAILS: list[str] = []

STALE_EXC = RuntimeError("curl: (56) Recv failure: Connection was reset by peer")
TLS_EXC = RuntimeError("curl: (60) SSL certificate problem: unable to get local issuer certificate")
IDEMPOTENT = ("GET", "HEAD", "OPTIONS")
MUTATING = ("POST", "PUT", "PATCH", "DELETE")


def check(name: str, cond, detail="") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        FAILS.append(name)


class FakeResponse:
    def __init__(self, status=200, body=b"ok", headers=None, url="http://127.0.0.1/"):
        self.status_code = status
        self.content = body
        self.headers = headers or {"Content-Type": "text/plain"}
        self.url = url
        self.cookies = {}


class FakeCffiSession:
    """记录 reset/closed 与请求次数的假 curl_cffi Session。"""

    def __init__(self, failures=(), response=None, label="s"):
        self.failures = list(failures)
        self.response = response or FakeResponse()
        self.label = label
        self.calls: list[tuple[str, str]] = []
        self.closed = 0

    def get(self, url, **kw):
        return self._call("GET", url)

    def request(self, method, url, **kw):
        return self._call(method.upper(), url)

    def close(self):
        self.closed += 1

    def _call(self, verb: str, url: str) -> FakeResponse:
        self.calls.append((verb, url))
        if self.failures:
            raise self.failures.pop(0)
        return self.response


def _install_pool(factory):
    """接管 cffi_session 与 _cffi_tls，返回恢复函数。"""
    orig_cffi = http_mod._cffi_requests
    orig_session = http_mod.cffi_session
    orig_tls = http_mod._cffi_tls
    http_mod._cffi_requests = object()
    http_mod._cffi_tls = type("_TLS", (), {})()
    http_mod._cffi_tls.session = None
    http_mod.cffi_session = factory
    # 测试桩返回假 Session 时，真实 cffi_session(reset=True) 的 old.close() 不会执行；
    # 由桩在换池时执行同样的关闭语义，保证断言覆盖「旧池关闭 + 换新连接」。
    _orig_factory = factory

    def _factory_with_reset(reset=False):
        if reset:
            old = getattr(http_mod._cffi_tls, "session", None)
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
        return _orig_factory(reset=reset)

    http_mod.cffi_session = _factory_with_reset
    return lambda: (
        setattr(http_mod, "_cffi_requests", orig_cffi),
        setattr(http_mod, "cffi_session", orig_session),
        setattr(http_mod, "_cffi_tls", orig_tls),
    )


def _install_requests(response: FakeResponse):
    """把 requests 回退路径换成受控假对象。"""
    orig_session = http_mod.session
    calls = []

    class _ReqSession:
        def get(self, url, **kw):
            calls.append(("GET", url))
            return response

        def request(self, method, url, **kw):
            calls.append((method.upper(), url))
            return response

    http_mod.session = lambda: _ReqSession()
    return calls, lambda: setattr(http_mod, "session", orig_session)


def test_predicates() -> None:
    print("[1] 陈旧连接判定与 TLS 判定互不串味")
    check("curl 56 判为陈旧连接", http_mod._is_stale_conn_error(STALE_EXC))
    check("curl 60 不判为陈旧连接", not http_mod._is_stale_conn_error(TLS_EXC))
    check("curl 60 判为 TLS 失败", http_mod._is_tls_cert_failure(TLS_EXC))
    check("curl 56 不判为 TLS 失败", not http_mod._is_tls_cert_failure(STALE_EXC))


def test_direct_html_stale_and_tls() -> None:
    print("[2] direct_html：陈旧连接换连接重试一次；TLS 失败回退 requests")
    # 陈旧连接：旧池失败，reset 后拿到新 Session 并成功
    old = FakeCffiSession(failures=[STALE_EXC], label="old")
    fresh = FakeCffiSession(response=FakeResponse(body=b"recovered"), label="fresh")
    def pool1(reset=False):
        if reset:
            http_mod._cffi_tls.session = fresh
            return fresh
        http_mod._cffi_tls.session = old
        return old


    restore = _install_pool(pool1)
    try:
        status, body, _meta = http_mod.direct_html("http://127.0.0.1/article")
        check("陈旧连接重试后成功", (status, body) == (200, "recovered"), (status, body))
        check("旧池被关闭、换新 Session", old.closed == 1 and len(fresh.calls) == 1,
              (old.closed, old.calls, fresh.calls))
        check("只重试一次（共 2 次调用）", len(old.calls) + len(fresh.calls) == 2,
              (old.calls, fresh.calls))
    finally:
        restore()

    # 连续陈旧连接：不允许二次 reset，异常必须原样抛出
    old2 = FakeCffiSession(failures=[STALE_EXC], label="old2")
    fresh2 = FakeCffiSession(failures=[STALE_EXC], label="fresh2")
    state = {"reset": 0}

    def pool2(reset=False):
        if reset:
            state["reset"] += 1
            http_mod._cffi_tls.session = fresh2
            return fresh2
        http_mod._cffi_tls.session = old2
        return old2

    restore = _install_pool(pool2)
    try:
        raised = None
        try:
            http_mod.direct_html("http://127.0.0.1/article")
        except Exception as e:
            raised = e
        check("重复陈旧连接不无限重试",
              raised is STALE_EXC and state["reset"] == 1 and len(old2.calls) + len(fresh2.calls) == 2,
              (raised, state, old2.calls, fresh2.calls))
    finally:
        restore()

    # TLS 失败：走 requests，且不触发 cffi reset
    old3 = FakeCffiSession(failures=[TLS_EXC], label="old3")
    state3 = {"reset": 0}

    def pool3(reset=False):
        if reset:
            state3["reset"] += 1
        return old3

    restore = _install_pool(pool3)
    req_calls, restore_req = _install_requests(FakeResponse(body=b"fallback"))
    try:
        status, body, _meta = http_mod.direct_html("http://127.0.0.1/article")
        check("TLS 失败回退 requests 成功", (status, body) == (200, "fallback"), (status, body))
        check("TLS 回退不触发 reset", state3["reset"] == 0 and len(req_calls) == 1,
              (state3, old3.calls, req_calls))
    finally:
        restore_req()
        restore()


def test_generic_request_idempotency() -> None:
    print("[3] generic_request：强制幂等白名单 + 单次重试预算")
    for method in IDEMPOTENT:
        old = FakeCffiSession(failures=[STALE_EXC], label="old")
        fresh = FakeCffiSession(response=FakeResponse(body=b"ok-" + method.encode()), label="fresh")
        def pool_idem(reset=False, o=old, f=fresh):
            if reset:
                http_mod._cffi_tls.session = f
                return f
            http_mod._cffi_tls.session = o
            return o

        restore = _install_pool(pool_idem)
        try:
            status, body, _hdrs, _cookies = http_mod.generic_request(
                method, "http://127.0.0.1/api/init")
            check(f"{method} 陈旧连接重试成功", (status, body) == (200, "ok-" + method),
                  (status, body, old.calls, fresh.calls))
            check(f"{method} 关闭旧池并换新 Session 一次",
                  old.closed == 1 and len(fresh.calls) == 1 and len(old.calls) == 1,
                  (old.closed, old.calls, fresh.calls))
        finally:
            restore()

    for method in MUTATING:
        old = FakeCffiSession(failures=[STALE_EXC], label="old")
        state = {"reset": 0}

        def pool_mut(reset=False, o=old):
            if reset:
                state["reset"] += 1
            return o

        req_calls, restore_req = _install_requests(FakeResponse(body=b"noop"))
        restore = _install_pool(pool_mut)
        try:
            raised = None
            try:
                http_mod.generic_request(method, "http://127.0.0.1/api/submit")
            except Exception as e:
                raised = e
            check(f"{method} 禁止重发且原样抛错", raised is STALE_EXC, raised)
            check(f"{method} 无 reset、无 requests 回退",
                  state["reset"] == 0 and old.closed == 0
                  and len(old.calls) == 1 and not req_calls,
                  (state, old.closed, old.calls, req_calls))
        finally:
            restore()
            restore_req()

    # 幂等方法连续陈旧连接：预算 1 次，不循环
    old4 = FakeCffiSession(failures=[STALE_EXC], label="old4")
    fresh4 = FakeCffiSession(failures=[STALE_EXC], label="fresh4")
    state4 = {"reset": 0}

    def pool4(reset=False):
        if reset:
            state4["reset"] += 1
            http_mod._cffi_tls.session = fresh4
            return fresh4
        http_mod._cffi_tls.session = old4
        return old4

    restore = _install_pool(pool4)
    try:
        raised = None
        try:
            http_mod.generic_request("GET", "http://127.0.0.1/api/init")
        except Exception as e:
            raised = e
        check("GET 重复陈旧连接止于一次重试",
              raised is STALE_EXC and state4["reset"] == 1
              and len(old4.calls) + len(fresh4.calls) == 2,
              (raised, state4, old4.calls, fresh4.calls))
    finally:
        restore()

    # GET 的 TLS 失败：回退 requests，不触发 reset
    old5 = FakeCffiSession(failures=[TLS_EXC], label="old5")
    state5 = {"reset": 0}

    def pool5(reset=False):
        if reset:
            state5["reset"] += 1
        return old5

    req_calls, restore_req = _install_requests(FakeResponse(body=b"tls-fallback"))
    restore = _install_pool(pool5)
    try:
        status, body, _hdrs, _cookies = http_mod.generic_request(
            "GET", "http://127.0.0.1/api/init")
        check("GET TLS 失败回退 requests", (status, body) == (200, "tls-fallback"),
              (status, body, req_calls))
        check("GET TLS 回退无 reset", state5["reset"] == 0 and len(old5.calls) == 1,
              (state5, old5.calls))
    finally:
        restore()
        restore_req()

    # POST 的 TLS 失败：仍允许回退 requests（未写成功前的握手失败）
    old6 = FakeCffiSession(failures=[TLS_EXC], label="old6")
    state6 = {"reset": 0}

    def pool6(reset=False):
        if reset:
            state6["reset"] += 1
        return old6

    req_calls, restore_req = _install_requests(FakeResponse(body=b"tls-post"))
    restore = _install_pool(pool6)
    try:
        status, body, _hdrs, _cookies = http_mod.generic_request(
            "POST", "http://127.0.0.1/api/submit", json_body={"answer": 1})
        check("POST TLS 失败回退 requests", (status, body) == (200, "tls-post"),
              (status, body, req_calls))
        check("POST TLS 回退无 reset", state6["reset"] == 0 and len(old6.calls) == 1,
              (state6, old6.calls))
    finally:
        restore()
        restore_req()


def test_fake_site_keepalive() -> None:
    print("[4] 本地夹具 HTTP/1.1 keep-alive 与真实重试恢复")
    check("夹具 Handler 使用 HTTP/1.1", Handler.protocol_version == "HTTP/1.1",
          Handler.protocol_version)
    with FixtureSite() as site:
        if http_mod._cffi_requests is not None:
            s = http_mod.cffi_session(reset=True)
            statuses = []
            for _ in range(3):
                r = s.get(site.base + "/api/init", impersonate=http_mod.LOCKED_IMPERSONATE,
                          timeout=5)
                statuses.append(r.status_code)
            check("夹具连续 keep-alive 请求全 200", statuses == [200, 200, 200], statuses)
            # 真实断连：服务端主动关闭当前连接，下一次复用会得到陈旧连接错误；
            # direct_html 应通过 reset 重开连接恢复，而不是直接失败。
            import http.client
            from urllib.parse import urlsplit
            parts = urlsplit(site.base)
            conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
            conn.request("GET", "/api/init")
            conn.getresponse().read()
            conn.close()
            status, _body, _meta = http_mod.direct_html(site.base + "/api/init")
            check("真实断连后 direct_html 仍成功", status == 200, status)


def main() -> int:
    test_predicates()
    test_direct_html_stale_and_tls()
    test_generic_request_idempotency()
    test_fake_site_keepalive()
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
