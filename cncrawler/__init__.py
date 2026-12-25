"""cn-news-crawler：中文新闻/百科 CLI 爬虫（通用内核在 webcore）"""
from ._kernel import ensure_kernel as _ensure_kernel

_ensure_kernel()   # 未 pip install webcore 时回退到仓库自带的 webcore-pkg/

from webcore import browser, reliability  # noqa: E402,F401  旧路径 cncrawler.browser/.reliability 继续可用
from webcore.http import (  # noqa: E402,F401
    Fetched, NET_ERRORS, NET_PARSE_ERRORS, build_headers, decode_bytes, header_lookup,
    is_shell, is_text_payload, meta_headers, plain_text_len, pick_ua, session,
    direct_html, generic_request, raw_to_text, body_to_text, text_to_body,
)

__version__ = "0.2.0"

from . import fetch as _fetch  # noqa: E402,F401  导入即接线 webcore 钩子（规则/Cookie池/代理池/条件缓存）