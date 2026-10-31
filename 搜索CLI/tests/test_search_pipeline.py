"""搜索引擎全链路回归：假搜索站 → 并行 → 合并去重 → 串行回退 → 冷却 → key 轮换。

跑法：python 搜索CLI/tests/test_search_pipeline.py
全程不联网、不烧真实额度、不开真 Edge（浏览器兜底用 monkeypatch）。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from fake_search_site import FakeSearchSite  # noqa: E402

from searchcli import cache as _cache  # noqa: E402
from searchcli.classify import BOOK, classify  # noqa: E402
from searchcli.credentials import CredentialStore  # noqa: E402
from searchcli.merge import merge, normalize_url, site_of  # noqa: E402
from searchcli.models import Candidate, EngineResult  # noqa: E402
from searchcli.registry import load_dir  # noqa: E402
from searchcli.runner import fetch_one  # noqa: E402
from searchcli.pipeline import run_parallel, run_serial  # noqa: E402
from searchcli.timefilter import parse_time  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + detail if detail else ""))
    if not cond:
        FAILS.append(name)


YAML_TPL = {
"fake_bing": """
id: fake_bing
label: 假必应
kind: web
group: parallel
order: 10
endpoint: "{base}/bing/search"
method: GET
transport: html
params:
  q: "{{ query }}"
default_limit: 20
timeout: 15
response: html
parser: html_css
paths:
  item: "li.b_algo"
  fields:
    url: {css: "h2 a", attr: href}
    title: {css: "h2 a"}
    snippet: {css: ".b_caption p"}
time_filter: {kind: none}
""",
"fake_sogou": """
id: fake_sogou
label: 假搜狗
kind: web
group: parallel
order: 20
endpoint: "{base}/sogou/web"
method: GET
transport: html
params:
  query: "{{ query }}"
default_limit: 20
timeout: 15
resolve_links: true
resolve_max: 5
response: html
parser: sogou
time_filter: {kind: none}
""",
"fake_360": """
id: fake_360
label: 假360
kind: web
group: parallel
order: 30
endpoint: "{base}/so360/s"
method: GET
transport: html
params:
  q: "{{ query }}"
browser_render: true
render_timeout_ms: 20000
shell_markers: ["访问异常"]
default_limit: 20
timeout: 15
response: html
parser: so360
time_filter: {kind: none}
""",
"fake_anysearch": """
id: fake_anysearch
label: 假AI
kind: web
group: serial
order: 10
endpoint: "{base}/ai/anysearch"
method: POST
transport: json
json:
  query: "{{ query }}"
  max_results: 5
requires_key: true
anonymous_ok: true
key_in: header
key_name: Authorization
key_scheme: "Bearer {key}"
default_limit: 5
timeout: 15
response: json
parser: json_paths
paths:
  items: data.results
  url: url
  title: title
  snippet: snippet
time_filter: {kind: none}
""",
"fake_exa": """
id: fake_exa
label: 假Exa
kind: web
group: serial
order: 20
endpoint: "{base}/ai/exa"
method: POST
transport: mcp
mcp_tool: web_search_exa
json:
  query: "{{ query }}"
  numResults: 5
default_limit: 5
timeout: 15
response: mcp-text
parser: mcp_text
time_filter: {kind: none}
""",
"fake_quota": """
id: fake_quota
label: 假额度耗尽
kind: web
group: serial
order: 5
endpoint: "{base}/ai/quota"
method: POST
transport: json
json:
  query: "{{ query }}"
quota_markers: ["quota exceeded"]
default_limit: 5
timeout: 15
response: json
parser: json_paths
paths:
  items: data.results
  url: url
  title: title
time_filter: {kind: none}
""",
"fake_flaky": """
id: fake_flaky
label: 假抖动
kind: web
group: serial
order: 40
endpoint: "{base}/ai/flaky"
method: POST
transport: json
json:
  query: "{{ query }}"
default_limit: 5
timeout: 15
response: json
parser: json_paths
paths:
  items: data.results
  url: url
  title: title
time_filter: {kind: none}
""",
"fake_empty": """
id: fake_empty
label: 假空结果
kind: web
group: serial
order: 50
endpoint: "{base}/ai/empty"
method: POST
transport: json
json:
  query: "{{ query }}"
default_limit: 5
timeout: 15
response: json
parser: json_paths
paths:
  items: data.results
  url: url
  title: title
time_filter: {kind: none}
""",
"fake_auth": """
id: fake_auth
label: 假鉴权失败
kind: web
group: serial
order: 60
endpoint: "{base}/ai/auth"
method: POST
transport: json
json:
  query: "{{ query }}"
requires_key: true
anonymous_ok: true
key_in: header
key_name: Authorization
key_scheme: "Bearer {key}"
default_limit: 5
timeout: 15
response: json
parser: json_paths
paths:
  items: data.results
  url: url
  title: title
time_filter: {kind: none}
""",
"fake_nokey": """
id: fake_nokey
label: 假缺key
kind: web
group: serial
order: 70
endpoint: "{base}/ai/anysearch"
method: POST
transport: json
json:
  query: "{{ query }}"
requires_key: true
anonymous_ok: false
default_limit: 5
timeout: 15
response: json
parser: json_paths
paths:
  items: data.results
  url: url
  title: title
time_filter: {kind: none}
""",
}


def write_engines(tmp: Path, base: str, names: list[str]) -> Path:
    d = tmp / "engines"
    d.mkdir(parents=True, exist_ok=True)
    for n in names:
        (d / (n + ".yaml")).write_text(
            YAML_TPL[n].replace("{base}", base), encoding="utf-8")
    return d


def install_fake_browser(site: FakeSearchSite):
    """monkeypatch webcore.browser.browser_html：走 rendered=1 分支，不开真 Edge。"""
    import webcore.browser as wb

    def fake_browser_html(url, timeout_ms=30000, **kw):
        sep = "&" if "?" in url else "?"
        with urllib.request.urlopen(url + sep + "rendered=1", timeout=15) as r:
            return 200, r.read().decode("utf-8", "replace"), []
    wb.browser_html = fake_browser_html


def main() -> int:
    from webcore.reliability import configure_rate
    configure_rate(0)
    BOOK.clear()

    with FakeSearchSite() as site:
        install_fake_browser(site)
        base = site.base
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store_path = tmp / "creds.json"
            store_path.write_text(json.dumps({
                "fake_auth": ["K-AUTH"],
                "fake_anysearch": ["BADKEY", "GOODK1"],
            }), encoding="utf-8")
            store = CredentialStore(store_path)

            print("[1] 并行组：三引擎同时发、各自出候选")
            d = write_engines(tmp, base, ["fake_bing", "fake_sogou", "fake_360"])
            specs, bad = load_dir(d)
            check("YAML 全部装载", not bad, str(bad))
            par_specs = sorted(specs.values(), key=lambda s: s.order)
            res = run_parallel(par_specs, "测试", tw=None, store=store, book=BOOK)
            oks = {r.engine for r in res if r.ok}
            check("三引擎全成功", oks == {"fake_bing", "fake_sogou", "fake_360"}, str(oks))
            check("三引擎各被请求一次",
                  all(site.stats["requests"].get(p) == 1 for p in
                      ("/bing/search", "/sogou/web", "/so360/s")),
                  str(site.stats["requests"]))

            print("[2] 合并：URL 归一 + seenIn 多源命中 + 自家站点过滤")
            merged = merge(res, engine_sites={s.id: site_of(s.endpoint) for s in par_specs})
            norm0 = normalize_url("http://site0.example.com/a0?utm_source=bing")
            hit = [c for c in merged if c.normalized == norm0]
            check("site0 合并成一条", len(hit) == 1)
            check("seenIn 含多引擎", hit and set(hit[0].seen_in) >= {"fake_bing", "fake_sogou"},
                  str(hit[0].seen_in) if hit else "")
            check("跟踪参数已剔除", all("utm_source" not in c.normalized for c in merged))
            own = [c for c in merged if c.url.endswith("/own")]
            check("360 自家聚合页被过滤", not own)

            print("[3] 搜狗跳转链二次解析")
            sg = [r for r in res if r.engine == "fake_sogou"][0]
            urls = {c.url for c in sg.candidates}
            check("linkurl 白送直取", "http://site0.example.com/a0" in urls)
            check("/link 二次解析成功", any("resolved-FAKE1" in u for u in urls), str(urls))
            link_hits = site.stats["requests"].get("/link", 0)
            check("二次解析只发生在缺 linkurl 的条目", link_hits == 1, str(link_hits))

            print("[4] 串行组：额度失败 → 首成即止")
            d2 = write_engines(tmp, base, ["fake_quota", "fake_anysearch", "fake_exa"])
            specs2, bad2 = load_dir(d2)
            check("串行组 YAML 装载", not bad2, str(bad2))
            ser = [specs2["fake_quota"], specs2["fake_anysearch"], specs2["fake_exa"]]
            BOOK.clear()
            before_exa = site.stats["requests"].get("/ai/exa", 0)
            res2 = run_serial(ser, "测试", tw=None, store=store, book=BOOK)
            used = [r.engine for r in res2 if r.ok]
            check("quota 失败后 anysearch 接住", used == ["fake_anysearch"], str(used))
            check("exa 未被请求（首成即止）",
                  site.stats["requests"].get("/ai/exa", 0) == before_exa)
            check("quota 引擎已进冷却", BOOK.blocked("fake_quota"))

            print("[5] key 轮换：第一把 BADKEY 429 → 换第二把成功")
            d3 = write_engines(tmp, base, ["fake_anysearch"])
            specs3, _ = load_dir(d3)
            BOOK.clear()
            store2 = CredentialStore(store_path)
            r3 = fetch_one(specs3["fake_anysearch"], "测试", limit=5, tw=None,
                           store=store2, book=BOOK)
            check("轮换后成功", r3.ok, r3.detail)
            seen = site.stats.get("keys_seen", {}).get("/ai/anysearch", [])
            # 共识：免 key 匿名档优先 → 匿名 429 → 切 key#1(BADKEY) → 429 → key#2(GOODK1) → 成功
            check("两把 key 都试过", len(seen) >= 2, str(seen))
            check("键按序轮换（先 BADKEY 后 GOODK1）",
                  len(seen) >= 2 and seen[0].endswith("ADKEY") and seen[1].endswith("OODK1"),
                  str(seen))
            # 本次 fetch_one 自身应发 3 次请求（匿名 + 两把 key）
            check("单次调用共 3 次请求（匿名 + 两把 key）",
                  r3.keys_used == 2 and site.stats["requests"].get("/ai/anysearch") >= 3,
                  "keys_used=%s total=%s" % (r3.keys_used,
                                            site.stats["requests"].get("/ai/anysearch")))

            print("[6] transient 同引擎重试一次")
            d4 = write_engines(tmp, base, ["fake_flaky"])
            specs4, _ = load_dir(d4)
            BOOK.clear()
            site.stats["flaky_n"] = 0
            r4 = fetch_one(specs4["fake_flaky"], "测试", limit=5, tw=None,
                           store=store, book=BOOK)
            check("重试后成功", r4.ok and r4.retried, r4.detail)
            check("恰好请求两次", site.stats["requests"].get("/ai/flaky") == 2,
                  str(site.stats["requests"].get("/ai/flaky")))

            print("[7] invalid-response（0 条）不冷却")
            d5 = write_engines(tmp, base, ["fake_empty"])
            specs5, _ = load_dir(d5)
            BOOK.clear()
            r5 = fetch_one(specs5["fake_empty"], "测试", limit=5, tw=None,
                           store=store, book=BOOK)
            check("判为 invalid-response", r5.failure == "invalid-response", str(r5.failure))
            check("未进冷却", not BOOK.blocked("fake_empty"))

            print("[8] auth → 会话冷却，二次搜索直接跳过")
            d6 = write_engines(tmp, base, ["fake_auth"])
            specs6, _ = load_dir(d6)
            BOOK.clear()
            r6 = fetch_one(specs6["fake_auth"], "测试", limit=5, tw=None,
                           store=store, book=BOOK)
            check("判为 auth", r6.failure == "auth", str(r6.failure))
            check("已会话冷却", BOOK.blocked("fake_auth"))
            before = site.stats["requests"].get("/ai/auth", 0)
            r6b = fetch_one(specs6["fake_auth"], "测试", limit=5, tw=None,
                            store=store, book=BOOK)
            check("冷却期不再请求", r6b.status == "skipped"
                  and site.stats["requests"].get("/ai/auth") == before)

            print("[9] no-key 跳过不算失败")
            d7 = write_engines(tmp, base, ["fake_nokey"])
            specs7, _ = load_dir(d7)
            BOOK.clear()
            r7 = fetch_one(specs7["fake_nokey"], "测试", limit=5, tw=None,
                           store=store, book=BOOK)
            check("skipped/no-key", r7.status == "skipped" and r7.detail == "no-key",
                  r7.status + "/" + r7.detail)
            check("failure 为 None（不算失败）", r7.failure is None)

            print("[10] 缓存：同键命中 / TTL 过期失效")
            _cache.put("k-test", {"v": 1}, cache_dir=tmp / "c")
            check("写入后命中", _cache.get("k-test", cache_dir=tmp / "c") == {"v": 1})
            p = tmp / "c" / "k-test.json"
            data = json.loads(p.read_text(encoding="utf-8"))
            data["ts"] = time.time() - 400
            p.write_text(json.dumps(data), encoding="utf-8")
            check("TTL 过期未命中", _cache.get("k-test", ttl=300, cache_dir=tmp / "c") is None)

            print("[11] 分类器单元口径")
            check("402→quota", classify(status=402) == "quota")
            check("429+quota文案→quota", classify(status=429, body="rate limit") == "quota")
            check("429 无文案→transient", classify(status=429, body="slow down") == "transient")
            check("401→auth", classify(status=401) == "auth")
            check("403+验证码→bot-wall", classify(status=403, body="captcha") == "bot-wall")
            check("500→transient", classify(status=500) == "transient")
            check("超时异常→transient", classify(exc=TimeoutError("timed out")) == "transient")

            print("[12] 时间过滤解析")
            tw = parse_time("3d")
            check("3d → 3 天", tw.days == 3)
            check("2mo → 60 天", parse_time("2mo").days == 60)
            check("绝对日期", parse_time("2026-07-01").after.year == 2026)
            check("week 档", parse_time("week").tier() == "week")

            print("[13] 站点轮转防刷屏 + 全部输出不截断")
            groups = []
            for i in range(6):
                cands = []
                for j in range(5):
                    # 不同顶级域才是不同站点（example.com 的子域属同站，eTLD+1 判定正确）
                    cands.append(Candidate(
                        url="http://site%d.test/p%d" % (i, j),
                        title="t", snippet="s", engine="e%d" % i))
                groups.append(EngineResult("e%d" % i, True, candidates=cands))
            m13 = merge(groups)
            check("全部输出不截断（30 条）", len(m13) == 30, str(len(m13)))
            sites13 = [c.site for c in m13[:6]]
            check("前 6 条不同站轮转", len(set(sites13)) >= 3, str(sites13))
            check("同站不相邻",
                  all(sites13[k] != sites13[k + 1] for k in range(len(sites13) - 1)),
                  str(sites13))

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
