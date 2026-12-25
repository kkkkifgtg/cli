"""webcore：站点无关的网页通用内核（HTTP 请求 / 浏览器驱动 / 可靠性底座）。

搜索CLI 与 cncrawler 共用；本包不 import 任何宿主包，站点知识一律经钩子注入。
"""
__version__ = "0.1.0"

from . import http, reliability  # noqa: F401
from .http import (  # noqa: F401
    Fetched, RequestSpec, Hooks, HOOKS, NET_ERRORS, NET_PARSE_ERRORS,
    DESKTOP_UA, DEFAULT_UA, SHELL_MARKERS,
    add_shell_markers, register_ua_resolver, unregister_ua_resolver, pick_ua,
    set_hooks, get_hooks, reset_hooks, configure_cache, get_cache, flush_cache,
    session, build_headers, header_lookup, meta_headers,
    decode_body, decode_bytes, plain_text_len, is_shell, is_text_payload,
    direct_html, generic_request, fetch_page,
    raw_to_text, body_to_text, text_to_body,
    merge_params,
)
