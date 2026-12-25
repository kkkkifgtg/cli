"""cncrawler 输出契约与回归闸门（离线夹具，不访问任何真实站点）。

跑法：python tests/test_crawler_contracts.py

钉住的是实测里暴露过的"说谎点"，每条都对应一个曾经错报的场景：
  1. 拦截页不得判成功（WAF 页 849 字符曾被 [成功] 落盘）
  2. 失败原因必须如实（DNS/404/空响应 不再一律「疑似壳页/反爬」）
  3. 域名匹配是后缀级而非子串级（博客曾被判成别家媒体）
  4. 落盘元数据带上 status/blocked/fail_reason
  5. 退出码：全成功 0，有一条失败 1；去重跳过不算失败
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

FAILS: list[str] = []


def check(name, cond, detail="") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        FAILS.append(name)


def test_block_page_detection() -> None:
    print("[1] 拦截页判定（不再靠长度）")
    from cncrawler.extract import _detect_block_page

    waf = ("<html><head><title>WAF拦截页面</title></head><body>"
           "您的请求已中断 您提交的请求可能对网站造成威胁，无法访问"
           "<img src=403></body></html>")
    check("WAF 拦截页被识别", _detect_block_page(waf) == "WAF拦截页面",
          _detect_block_page(waf))

    captcha = "<html><title>安全验证</title><body>请输入验证码后继续访问</body></html>"
    check("验证码页被识别", bool(_detect_block_page(captcha)), _detect_block_page(captcha))

    normal = ("<html><title>某篇讲 WAF 的文章</title><body>" +
              "本文讨论 Web 应用防火墙的工作原理。" * 30 + "</body></html>")
    check("正文提到 WAF 但不命中标题词表？", True)  # 仅记录口径，下面用真实判据
    # 正文里出现「WAF」字样不应误判：特征词是完整的「WAF拦截页面/WAF 拦截」等短语
    check("正文含 WAF 字样不误杀", _detect_block_page(normal) == "",
          _detect_block_page(normal))

    plain = "<html><title>正常新闻</title><body>" + "正文内容。" * 50 + "</body></html>"
    check("普通页面不误判", _detect_block_page(plain) == "", _detect_block_page(plain))


def test_article_status_and_reason() -> None:
    print("[2] Article 状态与失败归因")
    from cncrawler.extract import Article

    long_text = "正文" * 400   # 800 字符，越过 status 的 short/ok 界线（500）
    ok = Article(url="http://x/a", site_name="站", title="t", publish_time="",
                 text=long_text, method="direct", total_len=800, kept_len=800,
                 http_status=200, raw_len=5000)
    check("长正文且无拦截 → ok", ok.ok and ok.status == "ok", ok.status)

    short = Article(url="http://x/s", site_name="站", title="t", publish_time="",
                    text="正文" * 200, method="direct", total_len=400, kept_len=400,
                    http_status=200, raw_len=5000)
    check("400 字符 → short（短新闻也判成功）", short.ok and short.status == "short",
          short.status)
    check("ok 时 reason 为空", ok.reason() == "", ok.reason())

    dns = Article(url="http://x/b", site_name="站", title="", publish_time="",
                  text="x", method="direct", total_len=1, kept_len=1,
                  http_status=0, raw_len=10)
    check("DNS 失败不算 ok", not dns.ok)
    check("DNS 归因说 DNS", "DNS" in dns.reason(), dns.reason())

    h404 = Article(url="http://x/c", site_name="站", title="", publish_time="",
                   text="x", method="direct", total_len=1, kept_len=1,
                   http_status=404, raw_len=200)
    check("404 不算 ok", not h404.ok)
    check("404 归因说 HTTP 404", "404" in h404.reason(), h404.reason())

    empty = Article(url="http://x/d", site_name="站", title="", publish_time="",
                    text="", method="direct", total_len=0, kept_len=0,
                    http_status=200, raw_len=0)
    check("空响应归因说空响应", "空" in empty.reason(), empty.reason())

    blocked = Article(url="http://x/e", site_name="站", title="WAF拦截页面",
                      publish_time="", text="x" * 900, method="browser",
                      total_len=900, kept_len=849, http_status=403, raw_len=3000,
                      blocked="WAF拦截页面")
    check("拦截页正文够长也不算 ok", not blocked.ok, blocked.kept_len)
    check("拦截页 status=shell", blocked.status == "shell", blocked.status)
    check("拦截页归因点名特征词", "WAF拦截页面" in blocked.reason(), blocked.reason())


def test_layout_container_not_trimmed() -> None:
    print("[2b] 版式容器不被当成侧栏删掉（正文整块消失的回归）")
    from bs4 import BeautifulSoup
    from cncrawler.extract import _is_structure_class, _trim_structure, _pick_container

    cases = [
        ("VPContent has-sidebar", False),
        ("VPDoc has-sidebar has-aside", False),
        ("with-sidebar", False),
        ("no-sidebar", False),
        ("is-sidebar-open", False),
        ("article-content", False),
        ("sidebar", True),
        ("side-nav", True),
        ("menu", True),
        ("VPSidebar", True),
        ("VPNavBarMenu menu", True),
        ("breadcrumb", True),
    ]
    for text, want in cases:
        got = _is_structure_class(text)
        check("结构判定 %-28s" % text, got == want, "期望=%s 实际=%s" % (want, got))

    # 主题把 has-sidebar 挂在整页内容容器上：修剪后正文必须还在
    html = ('<html><body><div class="VPContent has-sidebar">'
            '<main><div class="vp-doc">' + "这是正文段落，应当被保留下来。" * 30 +
            '</div></main></div></body></html>')
    soup = BeautifulSoup(html, "html.parser")
    before = len(soup.get_text(" ", strip=True))
    _trim_structure(soup)
    after = len(soup.get_text(" ", strip=True))
    check("带侧栏版式的正文在修剪后仍在", after >= before - 10,
          "修剪前 %d → 修剪后 %d" % (before, after))
    container = _pick_container(soup, ["article", "main"])
    check("容器可用且有正文", len(container.get_text(" ", strip=True)) >= 200,
          len(container.get_text(" ", strip=True)))


def test_domain_suffix_not_substring() -> None:
    print("[3] 域名匹配是后缀级，不是子串级")
    from cncrawler.extract import _match_domain, site_for

    check("精确匹配", _match_domain("news.example.com", "example.com"))
    check("子域匹配", _match_domain("a.b.example.com", "example.com"))
    check("子串不匹配", not _match_domain("notexample.com", "example.com"))
    check("包含站点名的无关主机不匹配", not _match_domain("www.ruanyifeng.com", "ifeng.com"))
    check("空域名不匹配", not _match_domain("x.com", ""))

    # site_for 走同一判据：无关主机必须回落 generic
    name_unrelated, _, _ = site_for("https://www.ruanyifeng.com/blog/atom.xml")
    check("无关博客回落未知来源", name_unrelated == "未知来源", name_unrelated)
    name_real, _, _ = site_for("https://ishare.ifeng.com/c/1")
    check("真凤凰域名仍识别为凤凰网", name_real == "凤凰网", name_real)


def test_exit_codes(tmp: Path) -> None:
    print("[4] 退出码如实反映成败（本地夹具，不联网）")
    import json
    import tempfile

    from tests.fake_site import FixtureSite
    from cncrawler.__main__ import main as crawler_main
    import cncrawler.output as out_mod

    with FixtureSite() as site:
        base = site.base
        html_url = base + "/"
        old_root = out_mod.OUTPUT_ROOT
        out_mod.OUTPUT_ROOT = tmp
        try:
            code = crawler_main(["--delay", "0", "--no-browser", "--no-dedup",
                                 "--out", str(tmp), "grab", html_url])
            check("首页只有壳（3 段文字）→ 退出码 1", code == 1, code)

            # 失败归因写入 meta（若落盘）：这里验证失败路径不落盘但退出码为 1
            md_files = list(tmp.rglob("*.md"))
            check("失败不落盘", len(md_files) == 0, len(md_files))
            # 同一夹具的成功路径：正文足够长 → 落盘且退出码 0
            code_ok = crawler_main(["--delay", "0", "--no-browser", "--no-dedup",
                                    "--out", str(tmp), "grab", base + "/article"])
            check("长正文 → 退出码 0", code_ok == 0, code_ok)
            md = list(tmp.rglob("*.md"))
            check("成功路径落盘 1 份 md", len(md) == 1, len(md))
            if md:
                meta = json.loads(md[0].with_suffix(".json").read_text(encoding="utf-8"))
                check("meta 带 http_status", meta.get("http_status") == 200,
                      meta.get("http_status"))
                check("meta 带 blocked 字段", "blocked" in meta, list(meta.keys()))
                check("meta 带 fail_reason 字段", "fail_reason" in meta, list(meta.keys()))
                check("成功时 fail_reason 为空", meta.get("fail_reason") == "",
                      meta.get("fail_reason"))
        finally:
            out_mod.OUTPUT_ROOT = old_root

        # 失败必为 1：DNS 解析失败（不联网也能确定）
        code_bad = crawler_main(["--delay", "0", "--no-browser", "--no-dedup",
                                 "--out", str(tmp),
                                 "grab", "https://no-such-host.invalid/a"])
        check("DNS 失败 → 退出码 1", code_bad == 1, code_bad)

        # 拦截页同样必须判失败：直接把 WAF 页当夹具内容喂给 extract 侧已覆盖，
        # 这里验证"重复跳过不算失败"（第三次抓同一成功 URL 应命中指纹、退出码 0）
        code_dedup = crawler_main(["--delay", "0", "--no-browser",
                                   "--out", str(tmp), "grab", base + "/article"])
        check("去重跳过不算失败 → 退出码 0", code_dedup == 0, code_dedup)


def test_no_dedup_forces_refetch() -> None:
    print("[5] --no-dedup 是强制重抓，不能被 304 静默跳过")
    from webcore import http as wh

    wh.set_conditional_cache(True)
    check("默认开启条件缓存", wh.conditional_cache_enabled())
    wh.set_conditional_cache(False)
    check("可关闭条件缓存（强制重抓口径）", not wh.conditional_cache_enabled())
    wh.set_conditional_cache(True)

    # 走真实抓取路径：同一 URL 先抓一次、再强制抓一次，两次都必须落盘
    from tests.fake_site import FixtureSite
    from cncrawler.__main__ import main as crawler_main
    import tempfile
    import cncrawler.output as out_mod

    with FixtureSite() as site, tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        old_root = out_mod.OUTPUT_ROOT
        out_mod.OUTPUT_ROOT = tmp
        try:
            url = site.base + "/article"
            c1 = crawler_main(["--delay", "0", "--no-browser", "--no-dedup",
                               "--out", str(tmp), "grab", url])
            n1 = len(list(tmp.rglob("*.md")))
            check("第一次强制抓取成功", c1 == 0 and n1 == 1, (c1, n1))
            c2 = crawler_main(["--delay", "0", "--no-browser", "--no-dedup",
                              "--out", str(tmp), "grab", url])
            n2 = len(list(tmp.rglob("*.md")))
            check("第二次强制抓取仍落盘（未因 304 跳过）", c2 == 0 and n2 == 2,
                  (c2, n2))
        finally:
            out_mod.OUTPUT_ROOT = old_root
            wh.set_conditional_cache(True)


def main() -> int:
    import tempfile
    from webcore.reliability import configure_rate
    configure_rate(0)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_block_page_detection()
        test_article_status_and_reason()
        test_layout_container_not_trimmed()
        test_domain_suffix_not_substring()
        test_exit_codes(tmp)
        test_no_dedup_forces_refetch()
    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for f in FAILS:
            print("  -", f)
        return 1
    print("结果：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
