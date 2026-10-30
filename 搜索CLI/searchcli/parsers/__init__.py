"""解析器注册表：YAML 的 parser 字段 → Python 函数。

站点特异的 HTML 解析写在这里（YAML 表达不了的选择器逻辑），
通用形态（json_paths / mcp_text / html_css）也在这里。
统一签名：parse(payload, *, spec, query, limit, ctx) -> list[Candidate]
"""
from __future__ import annotations

from typing import Callable

from ..models import Candidate

PARSERS: dict[str, Callable] = {}


def register(name: str):
    def deco(fn):
        PARSERS[name] = fn
        return fn
    return deco


def parse(name: str, payload, *, spec, query: str = "", limit: int = 20,
          ctx: dict | None = None) -> list[Candidate]:
    if name not in PARSERS:
        raise ValueError(f"未注册的解析器：{name}（可用：{sorted(PARSERS)}）")
    return PARSERS[name](payload, spec=spec, query=query, limit=limit, ctx=ctx or {})


# 导入即注册
from . import html_css  # noqa: E402,F401
from . import json_paths  # noqa: E402,F401
from . import mcp_text  # noqa: E402,F401
from . import sogou  # noqa: E402,F401
from . import so360  # noqa: E402,F401
