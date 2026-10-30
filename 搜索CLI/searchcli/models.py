"""核心数据结构：候选 / 引擎规格 / 引擎结果。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Candidate:
    """一条搜索候选（GLOSSARY：URL + 标题 + 摘要 + 来源引擎）。"""
    url: str
    title: str = ""
    snippet: str = ""
    engine: str = ""
    seen_in: list[str] = field(default_factory=list)
    rank: int = 0                 # 引擎内原始名次（1 起，越小越靠前）
    published: str = ""
    normalized: str = ""          # 归一后 URL（去重键）
    site: str = ""                # eTLD+1 站点键（轮转用）
    degraded: bool = False        # 跳转链解析失败等降级标记
    extras: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = {"url": self.url, "title": self.title, "snippet": self.snippet,
             "engine": self.engine, "seenIn": list(self.seen_in)}
        if self.published:
            d["published"] = self.published
        if self.degraded:
            d["degraded"] = True
        if self.extras:
            d["extras"] = self.extras
        return d


@dataclass
class EngineSpec:
    """一个引擎的完整描述，由 config/engines/<id>.yaml 装载。"""
    id: str
    label: str = ""
    kind: str = "web"                      # web | vertical | platform
    group: str = "parallel"                # parallel | serial | explicit
    order: int = 100
    enabled: bool = True
    endpoint: str = ""
    method: str = "GET"
    transport: str = "html"                # html | json | mcp
    mcp_tool: str = ""
    params: dict = field(default_factory=dict)
    json_body: Any = None
    form_body: dict = field(default_factory=dict)   # POST 表单编码体（cninfo 等）
    headers: dict = field(default_factory=dict)
    browser_ua: bool = False               # 注入桌面浏览器 UA（exa 的 Cloudflare 需要）
    browser_render: bool = False           # 取页直接走 Edge（360）
    render_timeout_ms: int = 45000
    resolve_links: bool = False            # 跳转链二次解析（搜狗）
    resolve_max: int = 10
    timeout: int = 20
    default_limit: int = 20
    requires_key: bool = False
    anonymous_ok: bool = True              # 免 key 也能跑（keyless 头/匿名 MCP）
    key_in: str = "header"                 # header | query | body
    key_name: str = ""
    key_scheme: str = "{key}"
    key_env: list = field(default_factory=list)
    quota_markers: list = field(default_factory=list)
    shell_markers: list = field(default_factory=list)  # 站点壳页标记（如 360 的「访问异常」），加载时注册进 webcore
    time_filter: dict = field(default_factory=dict)
    response: str = "html"                 # html | json | mcp-text
    parser: str = ""                       # PARSERS 注册名
    paths: dict = field(default_factory=dict)
    quota_tier: str = "free"               # free|anonymous|resetting|limited|paid（GLOSSARY 额度档位）
    notes: str = ""

    @property
    def in_default_chain(self) -> bool:
        return self.enabled and self.group in ("parallel", "serial")


@dataclass
class EngineResult:
    """一个引擎的检索产出与诊断。"""
    engine: str
    ok: bool
    candidates: list = field(default_factory=list)
    failure: str | None = None      # 六分类之一；skipped 时为 None
    status: str = ""                # ok | failed | skipped
    detail: str = ""                # no-key | cooling | 错误摘要
    elapsed_ms: int = 0
    keys_used: int = 0
    retried: bool = False
    time_applied: bool | None = None   # None=引擎不支持时间过滤

    def to_dict(self) -> dict:
        d = {"engine": self.engine, "ok": self.ok, "status": self.status,
             "count": len(self.candidates), "elapsed_ms": self.elapsed_ms}
        if self.failure:
            d["failure"] = self.failure
        if self.detail:
            d["detail"] = self.detail
        if self.retried:
            d["retried"] = True
        if self.keys_used:
            d["keys_used"] = self.keys_used
        if self.time_applied is not None:
            d["time_applied"] = self.time_applied
        return d
