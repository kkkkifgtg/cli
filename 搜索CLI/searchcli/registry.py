"""引擎注册表：一引擎一 YAML，装载时校验，坏配置当场报错不静默。"""
from __future__ import annotations

from pathlib import Path

import yaml

from .models import EngineSpec
from .paths import ENGINES_DIR, PLATFORM_DIR, VERTICAL_DIR

_VALID_GROUPS = ("parallel", "serial", "explicit")
_VALID_TRANSPORTS = ("html", "json", "mcp")
_VALID_TIERS = ("free", "anonymous", "resetting", "limited", "paid")


class _StrictLoader(yaml.SafeLoader):
    """YAML 重复键直接报错（仓库在 sources.yaml 上踩过静默覆盖的坑）。"""


def _no_dup_keys(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"YAML 重复键：{key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_dup_keys)


def load_yaml(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader) or {}


def _spec_from(doc: dict, path: Path) -> EngineSpec:
    eid = str(doc.get("id") or path.stem)
    spec = EngineSpec(
        id=eid,
        label=str(doc.get("label") or eid),
        kind=str(doc.get("kind") or "web"),
        group=str(doc.get("group") or "explicit"),
        order=int(doc.get("order") or 100),
        enabled=bool(doc.get("enabled", True)),
        endpoint=str(doc.get("endpoint") or ""),
        method=str(doc.get("method") or "GET").upper(),
        transport=str(doc.get("transport") or "html"),
        mcp_tool=str(doc.get("mcp_tool") or ""),
        params=dict(doc.get("params") or {}),
        json_body=doc.get("json"),
        form_body=dict(doc.get("form_body") or {}),
        headers={str(k): str(v) for k, v in (doc.get("headers") or {}).items()},
        browser_ua=bool(doc.get("browser_ua", False)),
        browser_render=bool(doc.get("browser_render", False)),
        render_timeout_ms=int(doc.get("render_timeout_ms") or 45000),
        resolve_links=bool(doc.get("resolve_links", False)),
        resolve_max=int(doc.get("resolve_max") or 10),
        timeout=int(doc.get("timeout") or 20),
        default_limit=int(doc.get("default_limit") or 20),
        requires_key=bool(doc.get("requires_key", False)),
        anonymous_ok=bool(doc.get("anonymous_ok", True)),
        key_in=str(doc.get("key_in") or "header"),
        key_name=str(doc.get("key_name") or ""),
        key_scheme=str(doc.get("key_scheme") or "{key}"),
        key_env=list(doc.get("key_env") or []),
        quota_markers=[str(x) for x in (doc.get("quota_markers") or [])],
        shell_markers=[str(x) for x in (doc.get("shell_markers") or [])],
        time_filter=dict(doc.get("time_filter") or {}),
        response=str(doc.get("response") or "html"),
        parser=str(doc.get("parser") or ""),
        paths=dict(doc.get("paths") or {}),
        quota_tier=str(doc.get("quota_tier") or "free"),
        notes=str(doc.get("notes") or ""),
    )
    return spec


def validate(spec: EngineSpec) -> list[str]:
    errs = []
    if spec.group not in _VALID_GROUPS:
        errs.append(f"{spec.id}: 未知 group {spec.group!r}")
    if spec.transport not in _VALID_TRANSPORTS:
        errs.append(f"{spec.id}: 未知 transport {spec.transport!r}")
    if spec.quota_tier not in _VALID_TIERS:
        errs.append(f"{spec.id}: 未知 quota_tier {spec.quota_tier!r}")
    if not spec.endpoint:
        errs.append(f"{spec.id}: 缺 endpoint")
    if spec.transport == "mcp" and not spec.mcp_tool:
        errs.append(f"{spec.id}: transport=mcp 必须给 mcp_tool")
    if not spec.parser:
        errs.append(f"{spec.id}: 缺 parser")
    return errs


def load_dir(directory: Path) -> tuple[dict[str, EngineSpec], list[str]]:
    """装载一个目录下全部 YAML；返回 (引擎表, 坏文件说明)。"""
    specs: dict[str, EngineSpec] = {}
    bad: list[str] = []
    if not directory.is_dir():
        return specs, bad
    for p in sorted(directory.glob("*.yaml")):
        try:
            spec = _spec_from(load_yaml(p), p)
            errs = validate(spec)
            if errs:
                bad.append(f"{p.name}: " + "; ".join(errs))
                continue
            if spec.shell_markers:
                # 站点壳页标记是数据（YAML），运行时注册进 webcore——代码零站点字面量
                from webcore.http import add_shell_markers
                add_shell_markers(*spec.shell_markers)
            specs[spec.id] = spec
        except Exception as e:
            bad.append(f"{p.name}: {type(e).__name__}: {e}")
    return specs, bad


def load_engines(directory: Path | None = None) -> tuple[dict[str, EngineSpec], list[str]]:
    return load_dir(Path(directory) if directory else ENGINES_DIR)


def load_vertical(directory: Path | None = None) -> tuple[dict[str, EngineSpec], list[str]]:
    return load_dir(Path(directory) if directory else VERTICAL_DIR)


def load_platforms(directory: Path | None = None) -> tuple[dict[str, EngineSpec], list[str]]:
    return load_dir(Path(directory) if directory else PLATFORM_DIR)


def default_chain(specs: dict[str, EngineSpec], store) -> tuple[list[EngineSpec], list[EngineSpec]]:
    """默认链 = (并行组, 串行组)。

    串行组排序键：(0 if 需 key 且 quota_tier=resetting 且已配 key else 1, order)
    —— baidu千帆/doubao/zhihu 配 key 后自动插到匿名档之前，零代码改动。
    """
    parallel = sorted((s for s in specs.values()
                       if s.enabled and s.group == "parallel"),
                      key=lambda s: s.order)
    serial = sorted((s for s in specs.values()
                     if s.enabled and s.group == "serial"),
                    key=lambda s: (0 if (s.requires_key and s.quota_tier == "resetting"
                                         and store.has(s.id)) else 1, s.order))
    return parallel, serial
