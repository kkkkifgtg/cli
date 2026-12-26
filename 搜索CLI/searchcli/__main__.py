"""searchcli CLI 入口。

  python -m searchcli search <关键词> [--engine ID[,ID]] [--time T] [--limit N]
                          [--no-cache] [--save] [--delay S] [--no-browser] [--verbose]
  python -m searchcli find <源> <查询>       垂直源直查（结构化 JSON）
  python -m searchcli site <平台> <查询>     平台源检索（候选 JSON）
  python -m searchcli engines                列出全部引擎与分组
"""
from __future__ import annotations

import argparse
import json
import sys
import time

try:  # Windows GBK 控制台兜底
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from loguru import logger

from . import cache as _cache
from . import paths
from .classify import BOOK
from .credentials import CredentialStore
from .merge import merge
from .output import build_payload, emit
from .pipeline import DEFAULT_SEARCH_TIMEOUT, run_explicit, run_groups
from .registry import default_chain, load_engines
from .timefilter import parse_time


def _setup_logging(verbose: bool) -> None:
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if verbose else "INFO",
               format="<green>{time:HH:mm:ss}</green> <level>{message}</level>")


def _fail(kind: str, query: str, message: str, *, code: str) -> int:
    """参数/配置类错误也走 stdout JSON（契约：stdout 只有 JSON，任何时候都可解析）。

    退出码保持非 0（2），调用方既能按码分流，也能解析 error 字段拿原因。
    """
    logger.error("{}", message)
    payload = build_payload(kind, query, "", [], [],
                            extra={"error": message, "error_code": code})
    emit(payload)
    return 2


def cmd_search(args) -> int:
    t0 = time.monotonic()
    guard = _require_query(args.query, "search")
    if guard is not None:
        return guard
    specs, bad = load_engines()
    for b in bad:
        logger.warning("[配置] {}", b)
    store = CredentialStore()
    try:
        tw = parse_time(args.time)
    except ValueError as e:
        return _fail("search", args.query, str(e), code="bad-time")
    paths.ensure_dirs()

    # 缓存：键含全部影响结果的参数（防 --time 串味）
    ckey = _cache.cache_key("search", {
        "q": args.query, "engine": args.engine or "", "time": args.time or "",
        "limit": args.limit, "timeout": getattr(args, "timeout", DEFAULT_SEARCH_TIMEOUT)})
    if not args.no_cache:
        hit = _cache.get(ckey)
        if hit is not None:
            hit = _cache.mark_hit(hit)
            return emit(hit, save=args.save)

    allow_browser = not args.no_browser
    timeout = getattr(args, "timeout", DEFAULT_SEARCH_TIMEOUT)
    if args.engine:
        ids = [x.strip() for x in args.engine.split(",") if x.strip()]
        unknown = [i for i in ids if i not in specs]
        if unknown:
            return _fail("search", args.query,
                         "未知引擎：" + ",".join(unknown)
                         + "（可用：" + ", ".join(sorted(specs)) + "）",
                         code="unknown-engine")
        picked = [specs[i] for i in ids]
        results = run_explicit(picked, args.query, tw=tw, store=store, book=BOOK,
                               allow_browser=allow_browser, timeout=timeout)
    else:
        parallel, serial = default_chain(specs, store)
        if not parallel and not serial:
            return _fail("search", args.query,
                         "默认链为空（config/engines/ 没有可用引擎）",
                         code="empty-chain")
        results = run_groups(parallel, serial, args.query, tw=tw, store=store,
                             book=BOOK, allow_browser=allow_browser, timeout=timeout)

    for r in results:
        if r.ok:
            logger.info("[{}] {} 条（{} ms）", r.engine, len(r.candidates), r.elapsed_ms)
        elif r.status == "skipped":
            logger.info("[{}] 跳过：{}", r.engine, r.detail)
        else:
            logger.warning("[{}] 失败（{}）：{}", r.engine, r.failure, r.detail[:80])

    from .merge import site_of
    engine_sites = {i: site_of(s.endpoint) for i, s in specs.items() if s.endpoint}
    merged = merge(results, limit=args.limit, tw=tw, engine_sites=engine_sites)
    elapsed = int((time.monotonic() - t0) * 1000)
    # 时间过滤是否真的生效必须显式告知：所有引擎都 time_applied=False 时
    # payload 仍写 time=3d 会让调用方以为"筛过时间"，其实一条都没筛。
    time_applied = any(r.time_applied for r in results if r.ok)
    extra = {}
    if tw is not None and not tw.is_empty() and not time_applied:
        extra["time_warning"] = ("没有引擎支持该时间过滤（time_applied 全为 false），"
                                 "结果未按时间筛选")
    payload = build_payload("search", args.query, args.time or "", results, merged,
                            cache_state="bypassed" if args.no_cache else "miss",
                            elapsed_ms=elapsed, extra=extra or None)
    if not args.no_cache:
        _cache.put(ckey, payload)
    return emit(payload, save=args.save)


def cmd_find(args) -> int:
    from .vertical import run_find
    guard = _require_query(args.query, "find")
    if guard is not None:
        return guard
    return run_find(args.source, args.query, limit=args.limit,
                    no_cache=args.no_cache, save=args.save)


def _require_query(query: str, kind: str) -> int | None:
    """空查询前置拦截：早先空串会照发 9 个引擎，白烧额度后返回 0 条。

    返回非 None 即代表"已处理并应直接返回该退出码"。
    """
    if (query or "").strip():
        return None
    return _fail(kind, query, "查询不能为空", code="empty-query")


def cmd_site(args) -> int:
    from .platform import run_site
    guard = _require_query(args.query, "site")
    if guard is not None:
        return guard
    try:
        tw = parse_time(args.time)
    except ValueError as e:
        return _fail("site", args.query, str(e), code="bad-time")
    return run_site(args.platform, args.query, limit=args.limit, tw=tw,
                    no_cache=args.no_cache, save=args.save)


def cmd_engines(args) -> int:
    specs, bad = load_engines()
    from .registry import load_platforms, load_vertical
    vert, _ = load_vertical()
    plat, _ = load_platforms()
    store = CredentialStore()
    parallel, serial = default_chain(specs, store)
    out = {
        "parallel": [s.id for s in parallel],
        "serial": [s.id for s in serial],
        "explicit": sorted(i for i, s in specs.items() if s.group == "explicit"),
        "vertical": sorted(vert),
        "platform": sorted(plat),
        "bad_configs": bad,
        "credentials": store.snapshot(),
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=1) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="searchcli",
        description="通用搜索引擎 CLI：关键词 → 候选 JSON（不抓正文；正文用 cncrawler grab）")
    p.add_argument("--version", action="version", version="searchcli 0.1.0")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="通用搜索（传统并行组 + AI 串行组）")
    s.add_argument("query")
    s.add_argument("--engine", default=None, help="点名引擎（逗号分隔），跳过默认链")
    s.add_argument("--time", default=None,
                   help="时间过滤：day/week/month/year、3d/2mo/1y、2026-07-01")
    s.add_argument("--limit", type=int, default=0, help="输出条数上限（0=全部，默认）")
    s.add_argument("--no-cache", action="store_true", help="绕过结果缓存（仍写缓存）")
    s.add_argument("--save", action="store_true", help="结果落盘 .state/search-results/")
    s.add_argument("--delay", type=float, default=3.0, help="同主机请求间隔秒数（默认 3）")
    s.add_argument("--no-browser", action="store_true", help="禁用 Edge 兜底（360 会失败）")
    s.add_argument("--timeout", type=float, default=DEFAULT_SEARCH_TIMEOUT,
                   help="统一搜索截止秒数（默认 %s；0 关闭）" % int(DEFAULT_SEARCH_TIMEOUT))
    s.add_argument("--verbose", action="store_true", help="stderr 输出调试日志")
    s.set_defaults(func=cmd_search)

    f = sub.add_parser("find", help="垂直源直查（结构化 JSON）")
    f.add_argument("source", help="垂直源 id（find 无参运行可列出全部）")
    f.add_argument("query")
    f.add_argument("--limit", type=int, default=10)
    f.add_argument("--no-cache", action="store_true")
    f.add_argument("--save", action="store_true")
    f.add_argument("--delay", type=float, default=3.0)
    f.add_argument("--verbose", action="store_true")
    f.set_defaults(func=cmd_find)

    t = sub.add_parser("site", help="平台源检索（候选 JSON）")
    t.add_argument("platform")
    t.add_argument("query")
    t.add_argument("--time", default=None)
    t.add_argument("--limit", type=int, default=0)
    t.add_argument("--no-cache", action="store_true")
    t.add_argument("--save", action="store_true")
    t.add_argument("--delay", type=float, default=3.0)
    t.add_argument("--no-browser", action="store_true")
    t.add_argument("--verbose", action="store_true")
    t.set_defaults(func=cmd_site)

    e = sub.add_parser("engines", help="列出全部引擎、分组与凭据状态")
    e.add_argument("--verbose", action="store_true")
    e.add_argument("--delay", type=float, default=3.0)
    e.add_argument("--no-browser", action="store_true")
    e.set_defaults(func=cmd_engines)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(getattr(args, "verbose", False))
    from webcore.reliability import configure_rate
    configure_rate(getattr(args, "delay", 3.0))
    from webcore import http as _http
    _http.configure_cache(paths.STATE_DIR / "http-cache.json")
    paths.ensure_dirs()
    try:
        return args.func(args)
    finally:
        try:
            from webcore import browser as _b
            _b.close_browser()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
