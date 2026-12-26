"""通用中文网页爬虫 CLI（直连优先，Edge 兜底，RSS/OPML 发现）：

  python -m cncrawler grab <url>...            A 模式：任意 URL 单篇抓取
  python -m cncrawler baike <词条名|URL>...     百度百科（词条名自动拼链接）
  python -m cncrawler crawl <列表页url>         C 模式：通用列表页批量抓取
  python -m cncrawler rss <feedurl|opml路径>    RSS/OPML 订阅源批量抓取
  python -m cncrawler flow <url>                D 模式：规则驱动流水线（RULE/ 定义怎么做）
  python -m cncrawler rules --list|--check      规则引擎自检（类型清单 / RULE/ 目录校验）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from urllib.parse import quote, urlsplit

from loguru import logger

from .extract import extract
from .fetch import fetch_url
from .output import ensure_root, save
from webcore.reliability import Checkpoint, FingerprintStore, backoff_sleep, configure_rate

_FP: FingerprintStore | None = None
_FP_LOCK = threading.Lock()


def fingerprints() -> FingerprintStore:
    """进程内唯一指纹库：每篇 URL 都 new 一次会反复读/写整份 JSON（O(n²)）。"""
    global _FP
    if _FP is None:
        with _FP_LOCK:
            if _FP is None:
                _FP = FingerprintStore(WORKDIR / "fingerprints.json")
    return _FP

try:  # Windows GBK 控制台兜底
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

WORKDIR = Path(__file__).parent.parent / ".state"

# 中国/亚洲常见多级公共后缀。判定「同一站点」时要先识别它们，
# 否则 finance.sina.com.cn 会被当成 sina.com 的子域、与 news.sina.com.cn 判成不同站。
MULTI_SUFFIX = ("com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
                "com.hk", "com.tw", "com.sg", "com.my", "co.uk", "com.au", "co.jp")


def site_root(host: str) -> str:
    """主机名归并为可注册站点：www.thepaper.cn / newsDetail → thepaper.cn；
    finance.sina.com.cn → sina.com.cn（子域算同一站点，跨站点外链排除）。"""
    h = (host or "").lower().split(":")[0]
    parts = [p for p in h.split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_SUFFIX:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def batch_checkpoint_key(source: str, urls: list[str], delay: float = 0.0) -> str:
    """批次身份：源 + 输入 URL 集合 + delay 的哈希。

    早先 checkpoint 文件名只区分 delay（如 checkpoint-grab-1.0.json），
    不同抓取批次共用同一份「已完成」集合，后一批会把没抓过的 URL 当成断点跳过。
    输入顺序不影响身份（同一批 URL 视为同一任务）。
    """
    digest = hashlib.sha256("\n".join(sorted(set(urls))).encode("utf-8")).hexdigest()[:12]
    return f"{source}-{delay}-{digest}"


# 单条 URL 在 worker 里排队/等待的总上界（秒）：防止极端限速或慢请求长期占住全部 worker
DEFAULT_QUEUE_TIMEOUT = 15.0


def process_url(url: str, args, root, *, referer: str | None = None,
                title_hint: str = "") -> str:
    """抓取单篇并落盘；返回 "ok" | "fail" | "skip"（三态，退出码据此判定）。

    早先是布尔值，而 dedup / 304 跳过与"抓取失败"都返回 False，批量层无法区分
    "这条本来就不该重抓"与"这条真的没抓到"，结果任何失败都 exit 0。
    """
    fp = fingerprints()
    if not args.no_dedup and fp.seen_url(url):
        logger.info("跳过（指纹已存在）：{}", url)
        return "skip"
    logger.info("[抓取] {} {}", url, f"《{title_hint}》" if title_hint else "")
    # --no-dedup 的语义是"强制重抓"：连带把条件缓存（ETag/If-None-Match）也关掉，
    # 否则服务端回 304，我们既拿不到正文也不会落盘，"强制"变成了"静默跳过"。
    # 这一条实测踩过：同一 URL 改动后重抓，永远停在"[未变更] 跳过"。
    from webcore import http as _wh
    _wh.set_conditional_cache(not getattr(args, "no_dedup", False))
    fetched = fetch_url(url, allow_browser=not args.no_browser, referer=referer)
    if fetched.status == 304:  # ETag/Last-Modified 命中：内容未变，不重复落盘
        logger.info("[未变更] 服务器返回 304，跳过：{}", url)
        fp.add(url)
        return "skip"
    if args.keep_raw:
        from webcore.reliability import save_raw
        save_raw(root, url, fetched.html)
    article = extract(fetched)
    if not article.ok:
        # 归因必须说人话：DNS 失败/404/拦截页/空响应 都和"疑似壳页"不是一回事，
        # 早先一律甩"疑似壳页/反爬"，排查时只能靠猜。
        logger.warning("[失败] {}（方式 {}，正文 {} 字符）。标题：{}",
                       article.reason(), article.method, article.kept_len,
                       article.title)
        from .pools import cookie_pool
        if cookie_pool and article.http_status in (0, 401, 403, 412, 418):
            cookie_pool.report_fail(urlsplit(url).netloc)
        return "fail"
    paths = save(article, root, dedup=not args.no_dedup,
                 raw_html=None if args.no_raw else fetched.html,
                 mirror_images=getattr(args, "mirror_images", False))
    if paths:
        fp.add(article.canonical or url)  # canonical 作去重主键，node/shortlink 为别名
        logger.info("[成功] {} | {} | {} 字符（{}）→ {}",
                    article.site_name, article.method, article.kept_len,
                    article.status, paths[0])
        return "ok"
    return "skip"  # 去重命中（同 URL 已有落盘）


def _run_batch(urls: list[str], args, root, checkpoint_key: str,
               referers: dict[str, str] | None = None,
               title_hints: dict[str, str] | None = None,
               queue_timeout: float | None = None) -> dict:
    """批量抓取；返回计数 {"ok","fail","skip"}，供退出码如实反映成败。

    早先只 log 不进返回值，任何失败都 exit 0，调用方（脚本/agent）无法分流。
    worker 队列等待有上界：超时条目计为 fail，不让慢请求把整批拖死。
    """
    stats = {"ok": 0, "fail": 0, "skip": 0}
    lock = threading.Lock()
    cp = Checkpoint(WORKDIR / f"checkpoint-{checkpoint_key}.json")
    fp = fingerprints()
    fail_streak = 0   # 连续失败次数：退避按"连续失败"算，而不是按条目序号
    if queue_timeout is None:
        queue_timeout = float(getattr(args, "queue_timeout", DEFAULT_QUEUE_TIMEOUT))
    deadline = time.monotonic() + max(0.0, queue_timeout) if queue_timeout > 0 else None

    def _skip(url: str) -> None:
        logger.info("断点跳过（已完成）：{}", url)
        with lock:
            stats["skip"] += 1

    def _fail(url: str, reason: str) -> None:
        nonlocal fail_streak
        logger.error("[{}] {}", reason, url)
        with lock:
            stats["fail"] += 1
            fail_streak += 1

    def work(item: tuple[int, str]) -> None:
        nonlocal fail_streak
        i, url = item
        try:  # 同主机间隔由 reliability.rate_limit 统一保证（主机级槽位，多线程安全）
            if not args.no_dedup and cp.is_done(url):
                _skip(url)
                return
            outcome = process_url(url, args, root, referer=(referers or {}).get(url),
                                  title_hint=(title_hints or {}).get(url, ""))
            with lock:
                stats[outcome] += 1
                if outcome == "ok":
                    fail_streak = 0
            if outcome == "ok":
                cp.mark(url)
        except Exception as e:
            logger.error("[异常] {}：{}", url, e)
            with lock:
                stats["fail"] += 1
                fail_streak += 1
                streak = fail_streak
            backoff_sleep(min(streak, 4))  # 连续失败时指数退避（封顶，避免长睡）

    workers = max(1, int(getattr(args, "workers", 1) or 1))
    try:
        if workers == 1 or len(urls) <= 1:
            for item in enumerate(urls):
                work(item)
        else:
            with ThreadPoolExecutor(max_workers=workers,
                                    thread_name_prefix="crawl") as pool:
                futs = [(pool.submit(work, item), item[1]) for item in enumerate(urls)]
                for fut, url in futs:
                    wait = (max(0.0, deadline - time.monotonic())
                            if deadline is not None else None)
                    try:
                        fut.result(timeout=wait)
                    except FutureTimeout:
                        fut.cancel()
                        _fail(url, "排队超时")
    finally:
        cp.flush()
        fp.flush()
    return stats


def _exit_code(stats: dict | None) -> int:
    """0=全部成功（或全部被礼让跳过）；1=至少一条没拿到正文。"""
    if not stats:
        return 0
    return 1 if stats.get("fail") else 0


def cmd_grab(args) -> int:
    root = ensure_root()
    return _exit_code(_run_batch(args.urls, args, root,
                                 batch_checkpoint_key("grab", args.urls, args.delay)))


def cmd_baike(args) -> int:
    root = ensure_root()
    urls = [u if u.startswith("http") else f"https://baike.baidu.com/item/{quote(u)}"
            for u in args.lemmas]
    return _exit_code(_run_batch(urls, args, root,
                                 batch_checkpoint_key("baike", urls, args.delay)))


def cmd_crawl(args) -> int:
    """C 模式：通用列表页 → 抽取链接 → 批量抓正文。"""
    root = ensure_root()
    fetched = fetch_url(args.url, allow_browser=not args.no_browser)
    pattern = re.compile(args.match) if args.match else None
    # 蜜罐规则：display:none / visibility:hidden / opacity:0 / 负 tabindex 的链接一律不访问
    HONEYPOT = ("display:none", "display: none", "visibility:hidden",
                "visibility: hidden", "opacity:0", "opacity: 0")
    NON_HTTP = ("#", "mailto:", "tel:", "javascript:", "data:", "blob:")
    ASSET_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".svg", ".ico",
                 ".css", ".js", ".mp4", ".mp3", ".m3u8", ".zip", ".rar", ".apk", ".exe")
    links: list[str] = []
    seen_links: set[str] = set()   # 列表页锚点可能上千，list 判重是 O(n²)
    from bs4 import BeautifulSoup
    from urllib.parse import urljoin
    seed_root = site_root(urlsplit(args.url).netloc)
    for a in BeautifulSoup(fetched.html, "html.parser").find_all("a", href=True):
        raw = a["href"].strip()
        if not raw or raw.lower().startswith(NON_HTTP):
            continue
        # 相对路径必须绝对化：国内站点首页导航几乎都是 /newsDetail_forward_123 这种
        # 相对链接，早先只认 http 开头的绝对链接，导致澎湃首页候选 0 条。
        url = urljoin(args.url, raw)
        scheme = urlsplit(url).scheme.lower()
        if scheme not in ("http", "https"):
            continue  # app.thepaper.cn:// 之类的客户端唤起协议
        path = urlsplit(url).path.lower()
        if path.endswith(ASSET_EXT):
            continue
        if pattern:
            if not pattern.search(url):
                continue
        elif site_root(urlsplit(url).netloc) != seed_root:
            continue  # 跨站点外链；要放宽用 --match
        style = (a.get("style") or "").lower().replace(" ", "")
        if any(h in style for h in HONEYPOT):
            continue
        try:
            if int(a.get("tabindex", 0)) < 0:
                continue
        except ValueError:
            pass
        if url not in seen_links and url != args.url:
            seen_links.add(url)
            links.append(url)
    links = links[: args.max]
    logger.info("[列表] {} 候选 {} 条", args.url, len(links))
    if not links:
        logger.error("[失败] 列表页未抽出任何候选链接：{}", args.url)
        return 1
    stats = _run_batch(links, args, root,
                       batch_checkpoint_key("crawl", links, args.delay),
                       referers={u: args.url for u in links})  # 详情页 Referer=列表页
    return _exit_code(stats)


def cmd_rss(args) -> int:
    """RSS/OPML：feed 地址或 .opml 订阅文件 → 解析条目 → 批量抓正文。"""
    root = ensure_root()
    from .rss import fetch_feed, parse_feed, parse_opml

    failed = 0
    targets: list[str] = []  # feed 地址列表
    if args.source.endswith(".opml") or Path(args.source).suffix.lower() == ".opml":
        feeds = parse_opml(args.source)
        logger.info("[OPML] 展开出 {} 个订阅源", len(feeds))
        for f in feeds:
            if args.filter and args.filter not in f["title"] and args.filter not in f["category"]:
                continue
            targets.append(f["xml_url"])
    else:
        targets = [args.source]

    for feed in targets:
        try:
            items = (parse_feed(Path(feed).read_text(encoding="utf-8"), args.limit)
                     if Path(feed).exists() else fetch_feed(feed, args.limit))
        except Exception as e:
            logger.error("[feed 失败] {}：{}", feed, e)
            failed += 1
            continue
        logger.info("[feed] {} 条目 {} 条", feed, len(items))
        links = [it["link"] for it in items]
        stats = _run_batch(links, args, root,
                           batch_checkpoint_key("rss", links, args.delay),
                           title_hints={it["link"]: it["title"] for it in items})
        failed += stats.get("fail", 0)
    return 1 if failed else 0


def cmd_flow(args) -> int:
    """D 模式：入口 URL + RULE/ 规则 → 会话引导 → 条目展开 → 取值 → 聚合 → 写回。"""
    from .flow import run_flow
    ensure_root()
    summary = run_flow(args.url, allow_write=args.allow_write, dry_run=args.dry_run,
                       no_browser=args.no_browser, keep_raw=args.keep_raw,
                       task_name=args.name, resume=args.resume, retries=args.retries)
    if args.dry_run:
        logger.info("[演练] 计划 {} 个条目，例如：{}", summary.get("planned"),
                    " | ".join((summary.get("preview") or [])[:3]))
        return 0
    logger.info("[结果] 采集 {}/{} 条目，跳过 {} 个，聚合 {} 项",
                summary.get("collected"), summary.get("planned"),
                len(summary.get("skipped") or []), len(summary.get("aggregates") or {}))
    for k, v in (summary.get("aggregates") or {}).items():
        logger.info("       {} = {}", k, v)
    for rid, a in (summary.get("actions") or {}).items():
        logger.info("       写回 {}：HTTP {} {}", rid, a.get("status"),
                    "通过" if a.get("ok") else ("跳过：" + str(a.get("skipped"))
                                                if a.get("skipped") else "未通过"))
    return 0


def cmd_rules(args) -> int:
    from .rules import check_rules, describe_types, load_rules, rules_for
    if args.probe_url:
        hit = rules_for(args.probe_url)
        logger.info("[命中] {} → {} 条规则", args.probe_url, len(hit) or "无")
        for r in hit:
            logger.info("  {} [{}] site={} ← {}", r.rid, r.type, r.site or "-", r.source)
        return 0 if hit else 1
    if args.check:
        errs, warns, loaded = check_rules()
        logger.info("[规则] 已装载 {} 条（RULE/ 目录 {}）",
                    len(loaded), "存在" if loaded or not errs else "为空")
        for w in warns:
            logger.warning("[警告] {}", w)
        for e in errs:
            logger.error("[错误] {}", e)
        return 2 if errs else 0
    print(describe_types())
    return 0


def cmd_site(args) -> int:
    """按 config/site-profiles/<slug>.yaml 档案执行 login / search / doc。

    站点名只是一个档案名，代码里没有站点知识；换站 = 换档案。
    """
    from . import site as site_mod

    prof = site_mod.load_profile(args.slug)
    action = args.action

    if action == "login":
        res = site_mod.login(prof, manual=args.manual, timeout_s=args.timeout,
                             force=args.force)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if res.get("ok"):
            logger.info("[登录成功] 耗时 {} 秒{}，登录态：{}",
                        res.get("elapsed_s"),
                        "（复用已有登录态）" if res.get("reused") else "",
                        res.get("path"))
            return 0
        logger.error("[登录失败] {}", res.get("error"))
        if res.get("needs_human") or res.get("captcha"):
            logger.error("[需要人工] {}", res.get("hint") or "请加 --manual 手动过一次验证码")
        return 1

    if action == "search":
        try:
            res = site_mod.search(prof, args.arg, limit_n=args.limit_n)
        except Exception as e:  # 如实上报，不伪装成功
            logger.error("[检索失败] {}", e)
            return 1
        rows = res.get("items") or []
        logger.info("[检索] {} 命中 {} 条（接口返回 {} 条，总数 {}）",
                    args.arg, len(rows), res.get("fetched"), res.get("total"))
        for row in rows:
            logger.info("  {} | {} | {} | {}", row.get("caseNo") or "-",
                        row.get("title") or "-", row.get("court") or "-",
                        row.get("docId") or "-")
        out_dir = (Path(args.out) if getattr(args, "out", None)
                   else Path(__file__).parent.parent / ".state" / "site")
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = args.slug + "-search-" + FingerprintStore.key(args.arg)[:8]
        target = out_dir / (stem + ".json")
        target.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("[落盘] {}", target)
        return 0

    if action == "doc":
        try:
            res = site_mod.doc(prof, args.arg)
        except Exception as e:  # 如实上报
            logger.error("[抓取失败] {}", e)
            return 1
        if res.get("api_error"):
            logger.warning("[详情] 接口未取到正文：{}", res["api_error"])
        try:
            paths = site_mod.save_doc(prof, res)
        except Exception as e:  # 落盘失败同样如实上报
            logger.error("[落盘失败] {}", e)
            return 1
        if paths:
            logger.info("[文档] {} → md {}（{} 字符）｜json {}",
                        res.get("id"), paths[0], len(res.get("markdown") or ""), paths[1])
        else:
            logger.warning("[文档] {} 未落盘（去重命中或内容过短）", res.get("id"))
        return 0

    logger.error("未知动作：{}", action)
    return 2


def cmd_verify(args) -> int:
    """还原验证：md 渲染成新闻样式网页，与原站实时截图并排对照 + 还原度评分。"""
    from .render import verify
    bad = 0
    for md in args.files:
        md_path = Path(md)
        if not md_path.exists():
            logger.error("[失败] 文件不存在：{}", md)
            bad += 1
            continue
        logger.info("[验证] {}", md_path.name)
        result = verify(md_path)
        fid = result["fidelity"]
        ratio = fid["ratio"]
        logger.info("[对照页] {}｜还原度 {}/{} 块命中，长度比 {:.0%}（1.0 附近为佳）",
                    result["file"], fid["hits"], fid["chunks"], ratio)
        # 还原度是有门槛的：0 命中或长度比偏离 1 太远说明抓到的不是这篇文章的正文
        # （壳页/列表页/容器选错），此时必须如实判失败，而不是 exit 0 让调用方以为通过。
        if fid["hits"] == 0 or not (0.5 <= ratio <= 2.0):
            logger.error("[还原失败] 还原度不达标（命中 {}/{}，长度比 {:.0%}）——正文可能抓错页面",
                         fid["hits"], fid["chunks"], ratio)
            bad += 1
    return 1 if bad else 0


def _setup_logging(args) -> None:
    logger.remove()
    logger.add(sys.stderr, level="INFO", format="<green>{time:HH:mm:ss}</green> <level>{message}</level>")
    WORKDIR.mkdir(parents=True, exist_ok=True)
    logger.add(WORKDIR / "logs" / "cncrawler_{time:YYYY-MM-DD}.log",
               level="DEBUG", rotation="1 day", retention="7 days",
               encoding="utf-8", enqueue=True)  # 文件写入移到后台线程，不阻塞抓取线程


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cncrawler", description="通用中文网页爬虫 CLI（直连优先，Edge 原生兜底）")
    parser.add_argument("--out", default=None, help="覆盖落盘根目录（默认 F:\\date\\爬虫数据）")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="同主机请求间隔秒数（默认 1；被限流时该主机自动加倍）")
    parser.add_argument("--workers", type=int, default=1,
                        help="批量抓取并发线程数（默认 1=串行；多站点批量可调大，同主机仍受 --delay 限速）")
    parser.add_argument("--no-browser", action="store_true", help="禁用浏览器兜底")
    parser.add_argument("--no-dedup", action="store_true", help="关闭全局指纹去重")
    parser.add_argument("--no-raw", action="store_true", help="不保存原始 HTML（默认三轨落盘）")
    parser.add_argument("--mirror-images", action="store_true", help="正文图片镜像到本地并改写相对路径")
    parser.add_argument("--cdp", action="store_true", help="CDP 接管本机真实 Edge（复用登录态）")
    parser.add_argument("--no-captcha", dest="captcha", action="store_false", help="关闭验证码自动识别")
    parser.add_argument("--keep-raw", action="store_true", help="原始响应先落盘，可重放")
    parser.add_argument("--proxy", default=None, help="代理列表文件（每行一条）")
    parser.add_argument("--cookies", default=None, help="Cookie 池 JSON 文件")
    parser.add_argument("--rules", default=None, help="追加一份规则文件（临时任务不污染 RULE/ 常驻规则）")
    parser.add_argument("--site", default=None, help="只启用这些 site 标签的规则（逗号分隔）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    grab = sub.add_parser("grab", help="A 模式：抓取任意 URL")
    grab.add_argument("urls", nargs="+")
    grab.set_defaults(func=cmd_grab)

    site_cmd = sub.add_parser("site", help="按站点档案执行（登录 / 检索 / 抓取详情）")
    site_cmd.add_argument("slug", help="站点档案名，对应 config/site-profiles/<slug>.yaml")
    site_cmd.add_argument("action", choices=["login", "search", "doc"], help="动作")
    site_cmd.add_argument("arg", nargs="?", default="", help="search 时为关键词；doc 时为文书 ID 或 URL")
    site_cmd.add_argument("--limit-n", type=int, default=20, help="检索条数（默认 20）")
    site_cmd.add_argument("--manual", action="store_true", help="登录时留窗口给人过验证码")
    site_cmd.add_argument("--no-cdp", action="store_true", help="不使用 CDP 接管真实 Edge")
    site_cmd.add_argument("--timeout", type=int, default=300, help="登录等待秒数（默认 300）")
    site_cmd.add_argument("--force", action="store_true", help="忽略已有登录态，强制重新登录")
    site_cmd.set_defaults(func=cmd_site)

    baike = sub.add_parser("baike", help="百度百科词条（词条名或完整 URL）")
    baike.add_argument("lemmas", nargs="+")
    baike.set_defaults(func=cmd_baike)

    crawl = sub.add_parser("crawl", help="C 模式：通用列表页批量抓取")
    crawl.add_argument("url", help="列表页 URL")
    crawl.add_argument("--match", default=None, help="文章链接的正则过滤（默认限同域）")
    crawl.add_argument("--max", type=int, default=10, help="最多抓取条数（默认 10）")
    crawl.set_defaults(func=cmd_crawl)

    rss = sub.add_parser("rss", help="RSS feed 或 OPML 订阅文件批量抓取")
    rss.add_argument("source", help="feed URL 或 .opml 文件路径")
    rss.add_argument("--limit", type=int, default=20, help="每个 feed 最多条目数（默认 20）")
    rss.add_argument("--filter", default=None, help="OPML 场景按标题/分类关键字过滤订阅源")
    rss.set_defaults(func=cmd_rss)

    verify = sub.add_parser("verify", help="还原验证：md 与原站并排对照 + 还原度评分")
    verify.add_argument("files", nargs="+", help="已抓取的 .md 文件路径")
    verify.set_defaults(func=cmd_verify)

    flow = sub.add_parser("flow", help="D 模式：按 RULE/ 规则跑多阶段流水线")
    flow.add_argument("url", help="入口 URL（具体做什么全由规则决定）")
    flow.add_argument("--name", default="", help="落盘任务名（默认取主机名）")
    flow.add_argument("--dry-run", action="store_true", help="只做会话与条目展开，不发条目请求")
    flow.add_argument("--allow-write", action="store_true",
                      help="允许执行写回动作（还需规则里 allow: true）")
    flow.add_argument("--no-resume", dest="resume", action="store_false",
                      help="忽略断点，全部重采")
    flow.add_argument("--retries", type=int, default=2,
                      help="单条目请求异常时的重试次数（默认 2，指数退避）")
    flow.set_defaults(func=cmd_flow)

    rules = sub.add_parser("rules", help="规则引擎自检：类型清单与 RULE/ 目录校验")
    rules.add_argument("--list", action="store_true", help="列出已注册规则类型")
    rules.add_argument("--check", action="store_true", help="校验 RULE/ 并列出已装载规则")
    rules.add_argument("--for", dest="probe_url", default=None, help="打印命中某 URL 的规则")
    rules.set_defaults(func=cmd_rules)

    args = parser.parse_args(argv)
    _setup_logging(args)
    configure_rate(args.delay)

    from webcore import browser
    from . import pools, flow, rules as rule_engine  # flow 导入即注册流水线规则类型
    rule_engine.use_rule_file(getattr(args, "rules", None))
    rule_engine.filter_sites(getattr(args, "site", None))
    if args.proxy:
        pools.proxy_pool = pools.load_proxy_pool(args.proxy)
    if args.cookies:
        if str(args.cookies).endswith(".bin"):  # Edge Cookie 同步的 DPAPI 加密存档
            pools.cookie_pool = pools.CookiePool.from_edge_blob(args.cookies)
        else:
            pools.cookie_pool = pools.CookiePool(args.cookies)
    browser.ALLOW_CAPTCHA = args.captcha

    if args.out:
        from . import output
        output.OUTPUT_ROOT = Path(args.out)  # type: ignore[assignment]
    try:
        return args.func(args)
    finally:
        browser.close_browser()
        from webcore.http import flush_cache
        flush_cache()      # 条件缓存按批落盘，收尾必须显式刷
        logger.complete()  # 等 enqueue 的文件日志写完，避免进程退出丢尾巴


if __name__ == "__main__":
    sys.exit(main())
