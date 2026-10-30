"""站点特例层：lark/metaso 通道 + engine 分派 + 微信 UA + webcore 钩子接线。

通用请求内核在 webcore.http（去站点化）；本文件只放 cncrawler 的站点知识
（与 RULE/ 并列的另一处居所）。导入本模块即完成 webcore 钩子接线。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

from webcore import http as _webhttp
from webcore.http import (  # noqa: F401  再导出：旧 from .fetch import X 路径不破
    NET_ERRORS, NET_PARSE_ERRORS, DESKTOP_UA, FALLBACK_UAS, Fetched,
    build_headers, decode_body, decode_bytes, direct_html, generic_request,
    header_lookup, is_shell, is_text_payload, meta_headers, pick_ua,
    plain_text_len, raw_to_text, body_to_text, text_to_body, session,
    fetch_page,
)
from webcore.reliability import rate_limit  # noqa: F401

_STATE_DIR = Path(__file__).resolve().parent.parent / ".state"

WECHAT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Mobile/15E148 MicroMessenger/8.0.34 NetType/WIFI Language/zh_CN"
)


def _resolve_wechat_ua(url: str) -> str | None:
    return WECHAT_UA if "mp.weixin.qq.com" in url else None


def _install_webcore_hooks() -> None:
    """把爬虫侧能力注入 webcore：规则塑形 / Cookie 池 / 代理池 / 条件缓存 / 壳页标记 / 微信 UA。

    rules/pools 必须函数体内 import（rules → flow → fetch 会成环）；
    cookie_pool/proxy_pool 必须惰性取值——__main__ 运行期才给它们赋值。
    """
    from . import rules as _rules

    def _shape(method: str, url: str, headers: dict, kind: str, ctx: dict | None):
        from . import rules as _R
        extra = dict(ctx or {})
        referer = extra.pop("__referer__", None) or extra.get("referer")
        base = _R.base_context(url, kind=kind, method=method, referer=referer)
        base.update({k: v for k, v in extra.items() if k != "__caller__"})
        s = _R.build_request_spec(url, headers, kind=kind, method=method,
                                  ctx=base, caller=base)
        return _webhttp.RequestSpec(
            url=s.url, method=s.method, headers=dict(s.headers or {}),
            cookies=dict(s.cookies or {}), params=dict(s.params or {}),
            json_body=s.json_body, data_body=s.data_body,
            body_bytes=s.body_bytes, caller=base)

    def _cookies(netloc: str):
        from . import pools
        return pools.cookie_pool.get_for(netloc) if pools.cookie_pool else None

    def _proxies():
        from . import pools
        return pools.proxy_pool.next() if pools.proxy_pool else None

    _webhttp.set_hooks(shape=_shape, cookies=_cookies, proxies=_proxies)
    _webhttp.register_ua_resolver("wechat", _resolve_wechat_ua)
    _webhttp.add_shell_markers("百度安全验证", "百度安全.note")
    _webhttp.configure_cache(_STATE_DIR / "http-cache.json")


def lark_api_html(url: str) -> Fetched:
    """飞书官方 lark-cli 开放接口通道（engine: lark）：返回 Markdown 正文。

    底层是飞书开放接口而非网页爬取，能拿到完整块结构与文档内链接，
    解决渲染路径下 mention-doc 链接丢失、虚拟化懒加载两个限制。
    """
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
        data = json.loads(out)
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
    """引擎策略：lark=官方接口；metaso=html-report 接口；browser=直接 Edge 渲染；
    其余走 webcore.fetch_page（直连 → 壳页 → 浏览器兜底）。

    本函数是 cncrawler 的站点知识边界：engine 分派只在这里发生。
    """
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
        return fetch_page(url, referer=referer, ctx=ctx, force_browser=True,
                          scroll=bool(cfg.get("scroll")))
    return fetch_page(url, allow_browser=allow_browser, referer=referer, ctx=ctx,
                      accept_language=accept_language, scroll=bool(cfg.get("scroll")))


_install_webcore_hooks()
