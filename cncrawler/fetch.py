"""抓取引擎：直连优先（Session 复用 + 自动重试 + 请求伪装），壳页时浏览器兜底。

融合来源：Python-200-days day-126（Session+Retry）、CrawlerTutorial 进阶02
（HeadersBuilder/UA 轮换/Referer）、进阶09（编码修复链）、spider-flow（重试循环）。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .reliability import rate_limit

try:
    from curl_cffi import requests as _cffi_requests
    from curl_cffi.requests.exceptions import RequestException as _CurlRequestException
    LOCKED_IMPERSONATE = "chrome131"  # 画像锁定：TLS/HTTP2/UA 三层同源，禁止随机化
except ImportError:
    _cffi_requests = None
    _CurlRequestException = None
    LOCKED_IMPERSONATE = None

# curl_cffi 的异常继承自 OSError，与 requests 的异常体系互不隶属。
# 国内大量站点证书链缺中间证书（curl 60）或 443 端口不握 TLS（curl 35），
# 若只捕获 requests.RequestException，这些失败会穿透到外层记为「异常」，
# 从而跳过 Edge 浏览器兜底——实测 semrush.com、xinhuanet.com 的 https 均如此。
NET_ERRORS: tuple = (
    (requests.RequestException, _CurlRequestException)
    if _CurlRequestException is not None
    else (requests.RequestException, OSError)
)
# except 子句不接受 (*tuple, X) 解包语法，需要解析接口时用它
NET_PARSE_ERRORS: tuple = (*NET_ERRORS, ValueError)

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
WECHAT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Mobile/15E148 MicroMessenger/8.0.34 NetType/WIFI Language/zh_CN"
)
FALLBACK_UAS = [DESKTOP_UA]
try:
    from fake_useragent import UserAgent
    _ua = UserAgent()
    FALLBACK_UAS = [_ua.chrome, DESKTOP_UA]
except Exception:
    pass

SHELL_MARKERS = ("acw_sc__v2", "百度安全验证", "百度安全.note", "waf_sc__v2",
                 "cf-challenge", "checking your browser", "datadome", "captcha-delivery")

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

_session: requests.Session | None = None


def session() -> requests.Session:
    """全局 Session：连接复用 + 传输层自动重试（429/5xx，指数退避）。"""
    global _session
    if _session is None:
        s = requests.Session()
        retry = Retry(total=3, backoff_factor=1.5, status_forcelist=[429, 500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retry)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _session = s
    return _session


def pick_ua(url: str) -> str:
    return WECHAT_UA if "mp.weixin.qq.com" in url else FALLBACK_UAS[0]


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
    return {h: header_lookup(hdrs, h) for h in META_HEADERS if header_lookup(hdrs, h)}


def decode_body(resp: requests.Response) -> str:
    return decode_bytes(resp.content, dict(resp.headers))


def decode_bytes(body: bytes, headers: dict) -> str:
    """编码修复链：声明编码 → 内容嗅探 → GBK/Big5 重编码兜底，避免乱码误判成壳页。"""
    ct = (headers.get("Content-Type") or headers.get("content-type") or "")
    m = re.search(r"charset=([\w-]+)", ct, re.I)
    declared = (m.group(1) if m else "").lower()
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


def plain_text_len(html: str) -> int:
    t = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", html, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = t.replace("&nbsp;", " ")
    return len(re.sub(r"\s+", "", t))


def is_shell(status: int, html: str) -> bool:
    if status in (401, 403, 412, 418):
        return True
    if any(m in html for m in SHELL_MARKERS):
        return True
    return plain_text_len(html) < 200


@dataclass
class Fetched:
    url: str
    html: str
    status: int
    method: str  # direct | browser | cache
    resp_meta: dict | None = None  # ETag/Last-Modified/X-Generator/canonical 等响应头元数据

    @property
    def text_len(self) -> int:
        return plain_text_len(self.html)


class _ConditionalCache:
    """ETag/Last-Modified 增量：304 时不重复抓取与落盘（礼貌抓取）。"""

    def __init__(self, path):
        self.path = path
        self.data: dict = {}
        try:
            import json
            if path.exists():
                self.data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def get(self, url: str) -> dict:
        import hashlib
        return self.data.get(hashlib.md5(url.encode()).hexdigest(), {})

    def put(self, url: str, headers) -> None:
        import hashlib, json
        entry = {}
        if headers is not None:
            for h in ("ETag", "Last-Modified"):
                got = header_lookup(headers, h)
                if got:
                    entry[h] = got
        self.data[hashlib.md5(url.encode()).hexdigest()] = entry
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data), encoding="utf-8")
        import os
        os.replace(tmp, self.path)


_cond_cache = _ConditionalCache(Path(__file__).parent.parent / ".state" / "http-cache.json")


def direct_html(url: str, referer: str | None = None,
                accept_language: str | None = None,
                kind: str = "detail",
                ctx: dict | None = None) -> tuple[int, str, dict | None]:
    rate_limit(url)
    from .pools import cookie_pool
    jar = cookie_pool.get_for(urlsplit(url).netloc) if cookie_pool else None
    headers = build_headers(url, referer=referer, kind=kind)
    if accept_language:
        headers["Accept-Language"] = accept_language
    # 针对性需求一律来自规则（RULE/）：此处是请求阶段的唯一施加口
    from . import rules as _rules
    url, headers, rule_cookies, _params = _rules.apply_request_rules(
        url, headers, kind=kind,
        ctx={**_rules.base_context(url, kind=kind, referer=referer), **(ctx or {})})
    if rule_cookies:
        jar = {**(jar or {}), **rule_cookies}
    cond = _cond_cache.get(url)
    if cond.get("ETag"):
        headers["If-None-Match"] = cond["ETag"]
    if cond.get("Last-Modified"):
        headers["If-Modified-Since"] = cond["Last-Modified"]
    proxies = _current_proxies()
    if _cffi_requests is not None:
        resp = _cffi_requests.get(url, headers=headers, timeout=15,
                                  impersonate=LOCKED_IMPERSONATE, proxies=proxies,
                                  cookies=jar, allow_redirects=True)
        body, hdrs = resp.content, dict(resp.headers)
        status = resp.status_code
        # curl_cffi 走 libcurl，304 判定保留给 requests 路径的条件缓存协议
        _cond_cache.put(url, hdrs)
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
    if resp.status_code == 304:
        return 304, "", None
    _cond_cache.put(url, resp.headers)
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
    """通用请求原语（会话引导与写回动作共用）：伪装头 + 规则塑形 + 会话 Cookie。

    与 direct_html 的区别只有方法与方法语义；限速、代理、TLS 画像、编码修复链一律复用，
    因此规则里声明的 POST 与直连 GET 走的是同一条指纹路径，不会因方法不同而露出破绽。
    """
    from . import rules as _rules
    rate_limit(url)
    h = build_headers(url, kind=kind, referer=referer)
    h.update({str(k): str(v) for k, v in (headers or {}).items()})
    spec = _rules.build_request_spec(
        url, h, kind=kind, method=method,
        ctx=_rules.base_context(url, kind=kind, method=method, referer=referer))
    url, h = spec.url, spec.headers
    if spec.method and spec.method.upper() != "GET" and str(method).upper() == "GET":
        method = spec.method          # 规则声明了方法：以规则为准
    if spec.body_bytes is not None:
        body_bytes = spec.body_bytes
    elif spec.json_body is not None:
        json_body = spec.json_body
    elif spec.data_body is not None:
        data = spec.data_body
    jar = {**spec.cookies, **(cookies or {})}
    proxies = _current_proxies()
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
    if _cffi_requests is not None:
        resp = _cffi_requests.request(method.upper(), url, impersonate=LOCKED_IMPERSONATE, **kwargs)
        hdrs = dict(resp.headers)
        return (resp.status_code, decode_bytes(resp.content, hdrs), hdrs,
                {k: v for k, v in (getattr(resp, "cookies", {}) or {}).items()})
    resp = session().request(method.upper(), url, **kwargs)
    hdrs = dict(resp.headers)
    return resp.status_code, decode_body(resp), hdrs, dict(resp.cookies)


def _current_proxies() -> dict | None:
    from .pools import proxy_pool
    return proxy_pool.next() if proxy_pool else None


def lark_api_html(url: str) -> Fetched:
    """飞书官方 lark-cli 开放接口通道（engine: lark）：返回 Markdown 正文。

    底层是飞书开放接口而非网页爬取，能拿到完整块结构与文档内链接，
    解决渲染路径下 mention-doc 链接丢失、虚拟化懒加载两个限制。
    """
    import json as _json
    import shutil
    import subprocess
    exe = shutil.which("lark-cli")
    if not exe:
        return Fetched(url, "<error>lark-cli 未安装（npx @larksuite/cli@latest install）</error>", 0, "lark-api")
    try:
        proc = subprocess.run(
            [exe, "docs", "+fetch", "--doc", url],
            capture_output=True, text=True, timeout=120, encoding="utf-8", errors="replace",
        )
    except OSError as e:
        return Fetched(url, f"<error>lark-cli 调用失败：{e}</error>", 1, "lark-api")
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        return Fetched(url, f"<error>{proc.stderr[:500] or out[:500] or 'lark-cli 无输出'}</error>", proc.returncode or 1, "lark-api")
    # 官方 JSON 信封：{"ok":true,"data":{"document":{"content","document_id","revision_id"}}}
    try:
        data = _json.loads(out)
    except ValueError:
        return Fetched(url, out, 200, "lark-api")
    if isinstance(data, dict) and data.get("ok") is False:
        return Fetched(url, f"<error>{data}</error>", 1, "lark-api")
    doc = ((data or {}).get("data") or {}).get("document") or {}
    content = doc.get("content") or ""
    if not content:
        return Fetched(url, f"<error>lark-cli 返回无 content：{str(data)[:300]}</error>", 1, "lark-api")
    from .extract import lark_content_to_markdown
    tm = re.search(r"<title>([\s\S]*?)</title>", content)
    meta = {
        "lark_title": tm.group(1).strip() if tm else "(未取得标题)",
        "lark_document_id": doc.get("document_id", ""),
        "lark_revision": doc.get("revision_id", ""),
    }
    return Fetched(url, lark_content_to_markdown(content), 200, "lark-api", resp_meta=meta)


METASO_SHARE_API = "https://metaso.cn/api/html-report/{rid}?shareType={st}"
METASO_PROXY = "https://metaso.cn/proxy-oss?url={quoted}"


def metaso_report_html(url: str) -> Fetched | None:
    """秘塔AI搜索（engine: metaso）：分享页只是壳，正文在 html-report 静态报告里。

    链路（逐跳都是秘塔自家同源接口，无需登录）：
      1. /api/s/<key> 302 → /interactive?reportId=<id>&shareType=<st>
      2. GET /api/html-report/<id>?shareType=<st> → JSON.data.url（report.metaso.cn/<uuid>.html）
      3. GET /proxy-oss?url=<url> 取报告正文（report.metaso.cn 证书链缺中间证书，
         同样受 curl(60) 困扰，走同源代理可绕开 TLS 校验）
    任一跳失败返回 None，由 fetch_url 回落原来的直连 + Edge 渲染路径。
    """
    host = urlsplit(url).netloc.lower()
    meta: dict = {}
    report_url = url if host.endswith("report.metaso.cn") else ""
    if not report_url:
        try:
            _, html, hmeta = direct_html(url)
        except NET_ERRORS:
            return None
        final = (hmeta or {}).get("_final_url") or url
        m = (re.search(r"reportId=(\d+)", final)
             or re.search(r'"reportId"\s*:\s*"?\s*(\d+)', html or ""))
        if not m:
            return None
        rid = m.group(1)
        st = re.search(r"shareType=(\d+)", final) or re.search(r'"shareType"\s*:\s*(\d+)', html or "")
        share_type = st.group(1) if st else "8"
        try:
            _, body, _ = direct_html(METASO_SHARE_API.format(rid=rid, st=share_type),
                                     referer=url, kind="api")
            data = (json.loads(body) or {}).get("data") or {}
        except NET_PARSE_ERRORS:
            return None
        report_url = (data.get("url") or "").strip()
        if not report_url:
            return None
        meta = {"metaso_report_id": str(data.get("id") or rid),
                "metaso_share_type": share_type,
                "metaso_update_time": data.get("updateTime") or ""}

    status, html = 0, ""
    for candidate in (METASO_PROXY.format(quoted=quote(report_url, safe="")), report_url):
        try:
            status, html, _ = direct_html(candidate, referer=url)
        except NET_ERRORS:
            status, html = 0, ""
        if status == 200 and not is_shell(status, html):
            break
    if status != 200 or is_shell(status, html):
        return None
    meta["metaso_report_url"] = report_url
    return Fetched(url, html, 200, "metaso-report", resp_meta=meta)


def fetch_url(url: str, allow_browser: bool = True, referer: str | None = None,
             ctx: dict | None = None) -> Fetched:
    """引擎策略：lark=官方接口；metaso=html-report 接口；browser=直接 Edge 渲染；否则直连 → 壳页兜底。"""
    from .extract import site_cfg_for

    cfg = site_cfg_for(url)
    accept_language = cfg.get("accept_language")
    if cfg.get("engine") == "lark":
        return lark_api_html(url)
    if cfg.get("engine") == "metaso":
        resolved = metaso_report_html(url)
        if resolved is not None:
            return resolved  # 非 html 报告类分享（如对话分享）解析失败时回落通用路径
    if cfg.get("engine") == "browser" and allow_browser:
        from . import rules as _rules
        from .browser import browser_html
        b_url, b_headers, b_cookies, _ = _rules.apply_request_rules(
            url, build_headers(url, referer=referer), kind="detail",
            ctx=_rules.base_context(url, referer=referer))
        status, html, _ = browser_html(b_url, scroll=bool(cfg.get("scroll")),
                                       extra_headers=b_headers, cookies=b_cookies)
        return Fetched(url, html, status, "browser")

    first_meta: dict | None = None
    try:
        status, html, meta = direct_html(url, referer=referer, accept_language=accept_language,
                                  ctx=ctx)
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
        # 失败也带上响应元数据：_final_url 是规则塑形后真正发出的地址，排障必须看得见
        return Fetched(url, first_html, first_status, "direct", resp_meta=first_meta)

    from . import browser as _b, rules as _rules
    b_url, b_headers, b_cookies, _ = _rules.apply_request_rules(
        url, build_headers(url, referer=referer), kind="detail",
        ctx=_rules.base_context(url, referer=referer))
    status, html, browser_cookies = _b.browser_html(b_url, scroll=bool(cfg.get("scroll")),
                                                    extra_headers=b_headers, cookies=b_cookies)
    if not is_shell(status, html):
        # Tier2 → Tier1 凭证回收：挑战通过后把浏览器 Cookie 喂回轻量会话
        s = session()
        for c in browser_cookies or []:
            try:
                s.cookies.set(c["name"], c["value"], domain=c.get("domain", "").lstrip("."), path=c.get("path", "/"))
            except Exception:
                pass
        return Fetched(url, html, status, "browser")
    if plain_text_len(html) >= plain_text_len(first_html):
        return Fetched(url, html, status, "browser")
    return Fetched(url, first_html, first_status, "direct")
