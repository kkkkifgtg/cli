"""webcore.http：站点无关的 HTTP 请求内核（直连优先，壳页判定，浏览器兜底入口）。

由 cncrawler/fetch.py 去站点化而来：站点知识（微信 UA、lark/metaso 通道、
百度安全验证壳页标记、RULE 规则塑形、代理/Cookie 池）全部经钩子由宿主注入；
searchcli 不接任何钩子 = 纯直连内核。webcore 不 import 任何宿主包。
"""
from __future__ import annotations

import atexit
import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

from .reliability import note_response, rate_limit

try:
    from curl_cffi import requests as _cffi_requests
    from curl_cffi.requests.exceptions import RequestException as _CurlRequestException
    try:
        from curl_cffi.requests.exceptions import CertificateVerifyError as _CurlCertError
    except ImportError:  # 旧版 curl_cffi 没有这个专门异常
        _CurlCertError = None
    LOCKED_IMPERSONATE = "chrome131"  # 画像锁定：TLS/HTTP2/UA 三层同源，禁止随机化
except ImportError:
    _cffi_requests = None
    _CurlRequestException = None
    _CurlCertError = None
    LOCKED_IMPERSONATE = None

# curl_cffi 的异常继承自 OSError，与 requests 的异常体系互不隶属。
# 国内大量站点证书链缺中间证书（curl 60）或 443 端口不握 TLS（curl 35），
# 若只捕获 requests.RequestException，这些失败会穿透到外层记为「异常」，
# 从而跳过 Edge 浏览器兜底——实测多家国内站点（搜索分析站/新闻门户）的 https 均如此。
def _is_tls_cert_failure(exc: BaseException) -> bool:
    """libcurl 的证书/TLS 握手类失败（curl 60 证书链 / curl 35 握手 / SSL 字样）。

    国内大量站点证书链缺中间证书或 TLS 协商异常；libcurl 的 CA 库较旧，
    这类失败回退 requests（certifi 全量证书包）即可恢复，其它网络错误照常抛出。
    """
    if _CurlCertError is not None and isinstance(exc, _CurlCertError):
        return True
    msg = str(exc).lower()
    return ("certificate" in msg or "curl: (60)" in msg or "curl: (35)" in msg
            or "curl: (92)" in msg   # HTTP/2 流重置：requests 走 HTTP/1.1 可绕过
            or ("ssl" in msg and "error" in msg))


def _is_stale_conn_error(exc: BaseException) -> bool:
    """连接池里的旧 keep-alive 连接已被服务端关闭（curl 56/55）——换连接重试即可。"""
    msg = str(exc).lower()
    return any(k in msg for k in (
        "recv failure", "connection was reset", "connection reset",
        "empty reply", "connection died", "send failure", "broken pipe",
        "curl: (56)", "curl: (55)"))


# requests 的异常体系整体继承 IOError(OSError)（requests.exceptions.RequestException
# 源码即 class RequestException(IOError)），所以这里用 OSError 覆盖它即可，
# 顶层不再 import requests —— 每个进程省 ~0.4s（requests 连带 urllib3 的导入开销）。
NET_ERRORS: tuple = (
    (OSError, _CurlRequestException)
    if _CurlRequestException is not None
    else (OSError,)
)
# except 子句不接受 (*tuple, X) 解包语法，需要解析接口时用它
NET_PARSE_ERRORS: tuple = (*NET_ERRORS, ValueError)

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_UA = DESKTOP_UA  # 别名：引擎配置 browser_ua 时注入的就是它
# 画像锁定：UA 必须与 curl_cffi 的 impersonate=chrome131 同一套。
# 早先用 fake_useragent 取随机 UA（可能是 Android/旧版 Chrome），既与 TLS 指纹
# 不一致，又在 import 时多花 ~0.5s（含它自己的数据文件）。
FALLBACK_UAS = [DESKTOP_UA]

# 通用壳页标记。站点特异的标记（如某搜索引擎的安全验证页）由宿主
# add_shell_markers 追加——webcore 自身保持零站点字面量。
SHELL_MARKERS: list[str] = ["acw_sc__v2", "waf_sc__v2",
                            "cf-challenge", "checking your browser",
                            "datadome", "captcha-delivery"]


def add_shell_markers(*markers: str) -> None:
    """宿主追加站点特异壳页标记（去重）。"""
    for m in markers:
        if m and m not in SHELL_MARKERS:
            SHELL_MARKERS.append(m)


# 非 HTML 载荷类型：源码 / JSON / 纯文本。这类响应不适用 HTML 正文提取与壳页判定，
# 走独立文本通道（否则短源码会被误判成"壳页"而丢弃）。
TEXT_CONTENT_TYPES = (
    "text/plain", "text/javascript", "application/javascript", "application/json",
    "text/x-python", "application/x-ndjson", "application/xml", "text/xml",
    "text/csv", "application/toml", "text/markdown",
)


def is_text_payload(content_type: str | None) -> bool:
    """响应是否为非 HTML 的文本载荷（源码/JSON/纯文本）。"""
    ct = (content_type or "").split(";")[0].strip().lower()
    return bool(ct) and ct in TEXT_CONTENT_TYPES


# ---------------------------------------------------------------- UA 覆盖注册 --

UA_RESOLVERS: list[tuple[str, Callable[[str], str | None]]] = []


def register_ua_resolver(name: str, resolver: Callable[[str], str | None]) -> None:
    """注册按 URL 选 UA 的解析器；同名重复注册 = 覆盖旧的（接线幂等）。"""
    for i, (n, _r) in enumerate(UA_RESOLVERS):
        if n == name:
            UA_RESOLVERS[i] = (name, resolver)
            return
    UA_RESOLVERS.append((name, resolver))


def unregister_ua_resolver(name: str) -> None:
    global UA_RESOLVERS
    UA_RESOLVERS = [(n, r) for n, r in UA_RESOLVERS if n != name]


def pick_ua(url: str) -> str:
    for _name, resolver in UA_RESOLVERS:
        try:
            got = resolver(url)
        except Exception:
            got = None
        if got:
            return got
    return FALLBACK_UAS[0]


# ---------------------------------------------------------------- 会话与请求头 --

# 每线程一个 Session：searchcli 并行组多线程共享单例 Session 的 cookie jar 有竞态。
_tls = threading.local()
_cffi_tls = threading.local()


def session() -> requests.Session:
    """线程本地 Session：连接复用 + 传输层自动重试（429/5xx，指数退避）。

    requests/urllib3 在函数内导入（延迟）：直连走 curl_cffi，常规抓取根本不进这里，
    把它们的导入开销从每次进程启动里去掉。
    """
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        retry = Retry(total=3, backoff_factor=1.5, status_forcelist=[429, 500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retry)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _tls.session = s
    return s


def cffi_session(reset: bool = False):
    """线程本地 curl_cffi Session：**复用连接与 TLS 会话**。

    早先每次 `curl_cffi.requests.get` 都新建连接，HTTPS 下每页都要重做
    握手与 TLS 指纹协商（实测占单页耗时的大头）；复用后同一线程的连续请求
    走 keep-alive，与 requests 路径的连接复用口径一致。

    reset=True：丢弃本线程连接池（服务端悄悄关了 keep-alive 时，
    复用旧连接会得到 curl(56) Recv failure，需换新连接重试一次）。
    """
    if reset:
        # 必须丢弃旧 Session 对象本身：curl_cffi 的连接池绑在 Session 上，
        # 只 close 不置空会继续复用旧池里的陈旧连接（curl 56 反复出现）。
        old = getattr(_cffi_tls, "session", None)
        _cffi_tls.session = None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        return cffi_session()
    s = getattr(_cffi_tls, "session", None)
    if s is None:
        s = _cffi_requests.Session()
        _cffi_tls.session = s
    return s


# 强制幂等方法白名单：只有这些方法与「陈旧连接」叠加时才允许换连接重试；
# POST/PUT/PATCH/DELETE 可能已被服务端处理，重发会造成重复写回。
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MAX_STALE_RETRIES = 1


def _cffi_request_with_stale_retry(verb: str, url: str, **kwargs):
    """curl_cffi 单次请求 + 陈旧连接换连接重试（预算 1 次，仅幂等方法）。

    返回 (response, error)：成功 response 非 None；失败 error 不为 None，
    由调用方决定是回退 requests（TLS 类）还是原样抛出。
    """
    s = cffi_session()
    try:
        if verb == "GET":
            return s.get(url, **kwargs), None
        return s.request(verb, url, **kwargs), None
    except Exception as exc:
        if verb not in _IDEMPOTENT_METHODS or _MAX_STALE_RETRIES < 1 or not _is_stale_conn_error(exc):
            return None, exc
    fresh = cffi_session(reset=True)
    if fresh is s:
        return None, exc
    try:
        if verb == "GET":
            return fresh.get(url, **kwargs), None
        return fresh.request(verb, url, **kwargs), None
    except Exception as exc:
        return None, exc


def build_headers(url: str, kind: str = "detail", referer: str | None = None) -> dict:
    """请求头模板：页面/API 两类；Sec-Fetch-* 全套；详情页默认 Referer=列表页来源。"""
    headers = {
        "User-Agent": pick_ua(url),
        "Accept": ("application/json, text/plain, */*" if kind == "api"
                   else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Sec-Fetch-Dest": "empty" if kind == "api" else "document",
        "Sec-Fetch-Mode": "cors" if kind == "api" else "navigate",
        "Sec-Fetch-Site": "same-origin" if kind == "api" else "none",
        "Sec-Fetch-User": "?1",
    }
    if referer:
        headers["Referer"] = referer
        headers["Sec-Fetch-Site"] = "same-origin" if referer.split("/")[2] == url.split("/")[2] else "cross-site"
    return headers


META_HEADERS = ("ETag", "Last-Modified", "X-Generator", "X-Drupal-Cache", "Link", "Content-Type")


def header_lookup(hdrs: dict | None, name: str) -> str | None:
    """响应头大小写不敏感取值。

    curl_cffi 走 libcurl，dict(resp.headers) 保留服务端原样大小写；requests 才是
    CaseInsensitiveDict。按精确键名取 Content-Type 会静默取空，导致 JSON/纯文本载荷
    被 is_shell 误判成壳页、白跑一趟浏览器兜底，ETag/Last-Modified 增量同样失效。
    """
    if not hdrs:
        return None
    if hdrs.get(name) is not None:
        return str(hdrs[name])
    fold = {str(k).lower(): v for k, v in hdrs.items()}
    got = fold.get(name.lower())
    return None if got is None else str(got)


def meta_headers(hdrs: dict | None) -> dict:
    """按白名单收集响应头元信息（键名归一为标准写法，供下游与 md 头部使用）。"""
    if not hdrs:
        return {}
    fold = {str(k).lower(): v for k, v in hdrs.items()}   # 一次折叠，避免 12 次重建
    out = {}
    for h in META_HEADERS:
        v = fold.get(h.lower())
        if v is not None:
            out[h] = str(v)
    return out


def decode_body(resp: requests.Response) -> str:
    return decode_bytes(resp.content, dict(resp.headers))


def decode_bytes(body: bytes, headers: dict) -> str:
    """编码修复链：声明编码 → 严格 UTF-8 → 内容嗅探 → GBK/Big5 兜底。

    快路径（实测占绝大多数响应）：BOM/纯 ASCII/声明 charset 严格可解/UTF-8 严格可解时
    直接返回，不再调用 charset_normalizer（它对大响应是毫秒级到十几毫秒的开销）。
    只有上述都不成立才进嗅探，行为与原链一致（乱码率最低者胜）。
    """
    if not body:
        return ""
    if body[:3] == b"\xef\xbb\xbf":
        return body.decode("utf-8-sig", errors="replace")
    if body[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return body.decode("utf-16", errors="replace")
    if body.isascii():
        return body.decode("ascii")
    ct = (headers.get("Content-Type") or headers.get("content-type") or "")
    m = re.search(r"charset=([\w-]+)", ct, re.I)
    declared = (m.group(1) if m else "").lower()
    if declared and declared not in ("iso-8859-1", "ascii"):
        try:
            return body.decode(declared)      # 声明可信时优先，省掉嗅探
        except (UnicodeDecodeError, LookupError):
            pass
    try:
        return body.decode("utf-8")           # 现代站点绝大多数是干净 UTF-8
    except UnicodeDecodeError:
        pass
    candidates = []
    if declared and declared not in ("iso-8859-1", "ascii"):
        candidates.append(declared)
    try:
        from charset_normalizer import from_bytes
        best = from_bytes(body).best()
        if best and best.encoding.lower() not in candidates:
            candidates.append(best.encoding.lower())
    except Exception:
        pass
    candidates += ["utf-8", "gb18030", "big5"]
    best = None
    for enc in candidates:
        try:
            text = body.decode(enc)
        except (UnicodeDecodeError, LookupError):
            text = body.decode(enc, errors="replace")
        # 乱码率低的第一候选直接用；否则继续尝试
        garbage = sum(1 for c in text if c == "\ufffd")
        if best is None:
            best = text
        if garbage == 0:
            return text
        if garbage < sum(1 for c in best if c == "\ufffd"):
            best = text
    return best


_STRIP_BLOCK_RE = re.compile(r"<(script|style)\b[\s\S]*?</\1>", re.I)
_STRIP_TAG_RE = re.compile(r"<[^>]+>")
_TAG_RE = re.compile(r"<[^>]*>")
_SPACE_RE = re.compile(r"\s+")


def plain_text_len(html: str) -> int:
    """HTML 的可见文本长度（去脚本/样式/标签/空白）。预编译正则，热路径每次省一次查找。"""
    if not html:
        return 0
    if "<" not in html:
        return len(_SPACE_RE.sub("", html))
    t = _STRIP_BLOCK_RE.sub(" ", html)
    t = _STRIP_TAG_RE.sub(" ", t)
    t = t.replace("&nbsp;", " ")
    return len(_SPACE_RE.sub("", t))


def _visible_len_at_least(html: str, limit: int) -> bool:
    """可见文本是否达到 limit（壳页判定用）：够阈值立刻返回，不再扫完整篇。

    与 plain_text_len(html) >= limit 等价，只是把「拼出完整纯文本再数长度」
    改成逐段累加 + 提前返回；正常文章开头几段就够 200 字，省掉整篇替换与计数。
    """
    if limit <= 0:
        return True
    if not html:
        return False
    if len(html) < limit:      # 可见字符不可能多于原文长度
        return False
    if "<" not in html:
        return len(_SPACE_RE.sub("", html)) >= limit
    t = _STRIP_BLOCK_RE.sub(" ", html)
    count = 0
    last = 0
    for m in _TAG_RE.finditer(t):
        seg = t[last:m.start()]
        if seg:
            count += len(_SPACE_RE.sub("", seg.replace("&nbsp;", " ")))
            if count >= limit:
                return True
        last = m.end()
    tail = t[last:]
    if tail:
        count += len(_SPACE_RE.sub("", tail.replace("&nbsp;", " ")))
    return count >= limit


def merge_params(url: str, params: dict) -> str:
    """把附加查询参数并入 URL（同名键覆盖）。cncrawler 与 searchcli 共用此实现。

    值语义：list/tuple 视为多值（doseq 展开），其余按 str 单值；
    原有查询串里的重复键合并为"单值取首、多值保留列表"。
    """
    if not params:
        return url
    parts = urlsplit(url)
    q = parse_qs(parts.query)
    for k, v in params.items():
        q[k] = [str(x) for x in v] if isinstance(v, list) else [str(v)]
    merged = {k: (vv[0] if len(vv) == 1 else vv) for k, vv in q.items()}
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(merged, doseq=True), parts.fragment))


def is_shell(status: int, html: str) -> bool:
    if status in (401, 403, 412, 418):
        return True
    if len(html) < 200:
        return True          # 标签也算长度：原文 <200 时可见文本必然 <200
    if any(m in html for m in SHELL_MARKERS):
        return True
    return not _visible_len_at_least(html, 200)


@dataclass
class Fetched:
    url: str
    html: str
    status: int
    method: str  # direct | browser | cache | lark-api | metaso-report（后两者由宿主写）
    resp_meta: dict | None = None  # ETag/Last-Modified/X-Generator/canonical 等响应头元数据

    @property
    def text_len(self) -> int:
        return plain_text_len(self.html)


# ---------------------------------------------------------------- 钩子契约 --

@dataclass
class RequestSpec:
    """请求塑形结果。字段与 cncrawler.rules.RequestSpec 同名同义：
    webcore 用它作钩子返回契约，宿主的 spec 逐字段映射过来即可。
    caller：规则回写的 req_engine/req_page/req_warmup 等原样带回。"""
    url: str
    method: str = "GET"
    headers: dict = field(default_factory=dict)
    cookies: dict = field(default_factory=dict)
    params: dict = field(default_factory=dict)
    json_body: Any = None
    data_body: Any = None
    body_bytes: bytes | None = None
    caller: dict = field(default_factory=dict)


@dataclass
class Hooks:
    """站点无关内核的全部外延能力，默认全 None = 纯直连。
    searchcli 永不 set_hooks；cncrawler 导入时 wire_hooks 一次。"""
    # shape(method, url, headers, kind, ctx) -> RequestSpec（cncrawler 接 rules）
    shape: Callable[..., RequestSpec] | None = None
    # cookies(netloc) -> dict | None（cncrawler 接 pools.cookie_pool.get_for）
    cookies: Callable[[str], dict | None] | None = None
    # proxies() -> dict | None（cncrawler 接 pools.proxy_pool.next）
    proxies: Callable[[], dict | None] | None = None
    # page(url, **kw) -> (status, html, cookies)：自定义页面引擎（预留）
    page: Callable[..., tuple[int, str, list]] | None = None


HOOKS = Hooks()


def set_hooks(*, shape=None, cookies=None, proxies=None, page=None) -> Hooks:
    """幂等覆盖：只覆盖显式传入的字段；返回当前生效 Hooks。"""
    if shape is not None:
        HOOKS.shape = shape
    if cookies is not None:
        HOOKS.cookies = cookies
    if proxies is not None:
        HOOKS.proxies = proxies
    if page is not None:
        HOOKS.page = page
    return HOOKS


def get_hooks() -> Hooks:
    return HOOKS


def reset_hooks() -> None:
    """仅测试用：清空全部钩子。"""
    HOOKS.shape = HOOKS.cookies = HOOKS.proxies = HOOKS.page = None


# ---------------------------------------------------------------- 条件缓存 --

DEFAULT_CACHE_FILENAME = "http-cache.json"


class _ConditionalCache:
    """ETag/Last-Modified 增量：304 时不重复抓取与落盘（礼貌抓取）。"""

    _FLUSH_EVERY = 20

    def __init__(self, path):
        self.path = Path(path)
        self.data: dict = {}
        self._lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._dirty = 0
        try:
            if self.path.exists():
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        atexit.register(self.flush)  # 进程正常退出时把最后一批 304 元数据落盘

    def get(self, url: str) -> dict:
        import hashlib
        with self._lock:
            return self.data.get(hashlib.md5(url.encode()).hexdigest(), {})

    def put(self, url: str, headers) -> None:
        import hashlib
        entry = {}
        if headers is not None:
            for h in ("ETag", "Last-Modified"):
                got = header_lookup(headers, h)
                if got:
                    entry[h] = got
        key = hashlib.md5(url.encode()).hexdigest()
        with self._lock:
            if key in self.data and self.data.get(key) == entry:
                return  # 没有新信息（比如 304 回来仍是同一对 ETag）不写盘
            self.data[key] = entry
            self._dirty += 1
            due = self._dirty >= self._FLUSH_EVERY
        if due:
            self.flush()

    def flush(self) -> None:
        """批量落盘：攒够 _FLUSH_EVERY 条或进程退出时写一次，替代每条全量重写。

        写盘串行化（_flush_lock）+ 临时文件名带进程/线程后缀，
        避免 --workers 下多个线程同时写同一个 .tmp。
        """
        with self._lock:
            if not self._dirty:
                return
            snapshot = dict(self.data)
            self._dirty = 0
        with self._flush_lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(
                    f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(snapshot), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                pass  # 状态目录不可写时静默降级：丢的只是 304 优化


_cond_cache: _ConditionalCache | None = None


def configure_cache(path: str | Path | None) -> _ConditionalCache | None:
    """设置增量缓存状态文件；传 None = 关闭条件缓存。宿主导入时显式配置。"""
    global _cond_cache
    _cond_cache = _ConditionalCache(path) if path is not None else None
    return _cond_cache


def flush_cache() -> None:
    """把条件缓存里攒着的 ETag/Last-Modified 立即落盘（进程收尾时调用）。"""
    if _cond_cache is not None:
        _cond_cache.flush()


# 条件缓存开关：关掉后既不发 If-None-Match/If-Modified-Since，也不认 304。
# "--no-dedup / 强制重抓" 必须走这条路径，否则服务端回 304 就永远拿不到正文。
_cond_enabled = True


def set_conditional_cache(enabled: bool) -> bool:
    """临时开关条件缓存（不改配置，只影响本次进程内后续请求）。"""
    global _cond_enabled
    _cond_enabled = bool(enabled)
    return _cond_enabled


def conditional_cache_enabled() -> bool:
    return _cond_enabled


def get_cache() -> _ConditionalCache | None:
    return _cond_cache


# ---------------------------------------------------------------- 请求原语 --

def direct_html(url: str, referer: str | None = None,
                accept_language: str | None = None,
                kind: str = "detail",
                ctx: dict | None = None) -> tuple[int, str, dict | None]:
    rate_limit(url)
    jar = HOOKS.cookies(urlsplit(url).netloc) if HOOKS.cookies else None
    headers = build_headers(url, referer=referer, kind=kind)
    if accept_language:
        headers["Accept-Language"] = accept_language
    # 针对性需求一律来自钩子（宿主接 RULE/）：此处是请求阶段的唯一施加口。
    # GET 直连只取 url/headers/cookies/params——规则声明的 method/body 对
    # 直连 GET 路径不生效（与原 apply_request_rules 行为一致，防规则改写方法）。
    if HOOKS.shape is not None:
        spec = HOOKS.shape("GET", url, headers, kind,
                           {**(ctx or {}), "__referer__": referer})
        url, headers = spec.url, dict(spec.headers or headers)
        if spec.cookies:
            jar = {**(jar or {}), **spec.cookies}
    cache = get_cache() if _cond_enabled else None
    if cache is not None:
        cond = cache.get(url)
        if cond.get("ETag"):
            headers["If-None-Match"] = cond["ETag"]
        if cond.get("Last-Modified"):
            headers["If-Modified-Since"] = cond["Last-Modified"]
    proxies = HOOKS.proxies() if HOOKS.proxies else None
    if _cffi_requests is not None:
        resp, _ce = _cffi_request_with_stale_retry(
            "GET", url, headers=headers, timeout=15,
            impersonate=LOCKED_IMPERSONATE, proxies=proxies,
            cookies=jar, allow_redirects=True)
        if resp is None:
            # libcurl 证书/TLS 握手类失败（curl 60/35）：回退 requests（certifi 全量证书包）。
            if not _is_tls_cert_failure(_ce):
                raise _ce
            resp = session().get(url, headers=headers, timeout=(3, 15),
                                 proxies=proxies, cookies=jar)
            note_response(url, resp.status_code)
            if resp.status_code == 304:
                return 304, "", None
            if cache is not None:
                cache.put(url, resp.headers)
            meta = meta_headers(resp.headers)
            meta["_final_url"] = resp.url
            return resp.status_code, decode_body(resp), meta
        body, hdrs = resp.content, dict(resp.headers)
        status = resp.status_code
        note_response(url, status)
        # curl_cffi 走 libcurl，304 判定保留给 requests 路径的条件缓存协议
        if cache is not None:
            cache.put(url, hdrs)
        meta = meta_headers(hdrs)
        meta["_final_url"] = resp.url  # 解析链（分享页 302 → 语义化 URL）需要终点地址
        return status, decode_bytes(body, hdrs), meta
    resp = session().get(
        url,
        headers=headers,
        timeout=(3, 15),
        proxies=proxies,
        cookies=jar,
    )
    note_response(url, resp.status_code)
    if resp.status_code == 304:
        # 只有确实带过条件头时才可能收到 304；开关关掉后这里仍会命中"服务端
        # 无条件回 304"的异常情况，此时把空正文交回调用方比假装未变更更诚实。
        return 304, "", None
    if cache is not None:
        cache.put(url, resp.headers)
    meta = meta_headers(resp.headers)
    meta["_final_url"] = resp.url
    return resp.status_code, decode_body(resp), meta


def raw_to_text(raw: bytes, headers: dict | None) -> str:
    """按响应类型选通道：JSON/文本走编码修复链，其余（protobuf 等）走 latin-1 无损。"""
    ct = (header_lookup(headers, "Content-Type") or "").lower()
    if any(k in ct for k in ("json", "text/", "xml", "javascript")):
        return decode_bytes(raw, headers or {})
    return body_to_text(raw)


def body_to_text(raw: bytes) -> str:
    """二进制安全地转成可放进字符串管道的文本（latin-1 无损往返），
    供 protobuf 等二进制载荷借用同一条请求/字段流水线。"""
    return raw.decode("latin-1")


def text_to_body(text: str) -> bytes:
    return str(text).encode("latin-1")


def generic_request(method: str, url: str, *, headers: dict | None = None,
                    cookies: dict | None = None, json_body=None, data=None,
                    body_bytes: bytes | None = None,
                    kind: str = "api", referer: str | None = None,
                    timeout: int = 20) -> tuple[int, str, dict, dict]:
    """通用请求原语（会话引导与写回动作共用）：伪装头 + 钩子塑形 + 会话 Cookie。

    与 direct_html 的区别只有方法与方法语义；限速、代理、TLS 画像、编码修复链一律复用，
    因此钩子声明的 POST 与直连 GET 走的是同一条指纹路径，不会因方法不同而露出破绽。
    """
    rate_limit(url)
    h = build_headers(url, kind=kind, referer=referer)
    h.update({str(k): str(v) for k, v in (headers or {}).items()})
    if HOOKS.shape is not None:
        spec = HOOKS.shape(str(method).upper(), url, h, kind,
                           {"__caller__": True, "__referer__": referer})
        url, h = spec.url, spec.headers
        if spec.method and spec.method.upper() != "GET" and str(method).upper() == "GET":
            method = spec.method          # 钩子声明了方法：以钩子为准
        if spec.body_bytes is not None:
            body_bytes = spec.body_bytes
        elif spec.json_body is not None:
            json_body = spec.json_body
        elif spec.data_body is not None:
            data = spec.data_body
        jar = {**spec.cookies, **(cookies or {})}
    else:
        jar = dict(cookies or {})
    proxies = HOOKS.proxies() if HOOKS.proxies else None
    kwargs: dict = {"headers": h, "timeout": timeout, "proxies": proxies,
                    "allow_redirects": True}
    if json_body is not None:
        kwargs["json"] = json_body
    elif body_bytes is not None:
        kwargs["data"] = body_bytes     # protobuf 等二进制载荷：原样发出去
    elif data is not None:
        kwargs["data"] = data
    if jar:
        kwargs["cookies"] = jar
    verb = str(method).upper()
    if _cffi_requests is not None:
        resp, _ce = _cffi_request_with_stale_retry(
            verb, url, impersonate=LOCKED_IMPERSONATE, **kwargs)
        if resp is None:
            # 证书/TLS 握手类失败（curl 60/35）→ 回退 requests（certifi 全量证书包）
            if not _is_tls_cert_failure(_ce):
                raise _ce
        else:
            hdrs = dict(resp.headers)
            note_response(url, resp.status_code)
            return (resp.status_code, decode_bytes(resp.content, hdrs), hdrs,
                    {k: v for k, v in (getattr(resp, "cookies", {}) or {}).items()})
    resp = session().request(verb, url, **kwargs)
    hdrs = dict(resp.headers)
    note_response(url, resp.status_code)
    return resp.status_code, decode_body(resp), hdrs, dict(resp.cookies)


# ---------------------------------------------------------------- 通用页面抓取 --

def fetch_page(url: str, *, allow_browser: bool = True,
               referer: str | None = None,
               kind: str = "detail",
               ctx: dict | None = None,
               accept_language: str | None = None,
               force_browser: bool = False,
               scroll: bool = False,
               browser_timeout_ms: int = 30000) -> Fetched:
    """通用「直连 → 壳页判定 → 浏览器兜底」页面抓取（搜索程序与宿主 fetch_url 的共同底座）。

    不含任何 engine 分派与站点通道——那是宿主（cncrawler/fetch.py）的事。
    force_browser=True：跳过直连直接渲染（强反爬站点用）。
    浏览器成功后把 clearance Cookie 回收进线程会话（第二次直连同站可能不再被拦）。
    """
    first_meta: dict | None = None
    first_status, first_html = 0, ""
    if not force_browser:
        try:
            status, html, meta = direct_html(url, referer=referer,
                                             accept_language=accept_language,
                                             kind=kind, ctx=ctx)
            first_meta = meta
            if status == 304:  # ETag/Last-Modified 命中：内容未变
                return Fetched(url, "", 304, "cache", resp_meta=meta)
            if status == 200 and is_text_payload((meta or {}).get("Content-Type")):
                # 源码/JSON/纯文本：直接返回，不走 HTML 壳页判定与正文提取
                return Fetched(url, html, status, "direct", resp_meta=meta)
            if status == 200 and not is_shell(status, html):
                return Fetched(url, html, status, "direct", resp_meta=meta)
            first_status, first_html = status, html
        except NET_ERRORS as e:
            # 保留异常种类：curl(60)/(35) 这类 TLS 失败要能落到下面的浏览器兜底
            first_status, first_html = 0, f"<error>{type(e).__name__}: {e}</error>"

    if not allow_browser:
        # 失败也带上响应元数据：_final_url 是塑形后真正发出的地址，排障必须看得见
        return Fetched(url, first_html, first_status, "direct", resp_meta=first_meta)

    # 浏览器兜底：playwright/ddddocr 是可选依赖，缺包时如实降级、绝不 ImportError 冒泡
    try:
        from .browser import browser_html
    except ImportError as e:
        return Fetched(url, first_html or f"<error>浏览器兜底不可用: {e}</error>",
                       first_status, "direct", resp_meta=first_meta)
    b_url, b_headers, b_cookies = url, build_headers(url, referer=referer), None
    if HOOKS.shape is not None:
        spec = HOOKS.shape("GET", url, b_headers, "detail",
                           {**(ctx or {}), "__referer__": referer})
        b_url, b_headers = spec.url, dict(spec.headers or b_headers)
        b_cookies = dict(spec.cookies) if spec.cookies else None
    try:
        status, html, browser_cookies = browser_html(
            b_url, timeout_ms=browser_timeout_ms, scroll=scroll,
            extra_headers=b_headers, cookies=b_cookies)
    except Exception as e:
        return Fetched(url, first_html or f"<error>浏览器兜底失败: {type(e).__name__}: {e}</error>",
                       first_status, "direct", resp_meta=first_meta)
    if not is_shell(status, html):
        # Tier2 → Tier1 凭证回收：挑战通过后把浏览器 Cookie 喂回轻量会话
        s = session()
        for c in browser_cookies or []:
            try:
                s.cookies.set(c["name"], c["value"],
                              domain=c.get("domain", "").lstrip("."), path=c.get("path", "/"))
            except Exception:
                pass
        return Fetched(url, html, status, "browser")
    if plain_text_len(html) >= plain_text_len(first_html):
        return Fetched(url, html, status, "browser")
    return Fetched(url, first_html, first_status, "direct")
