"""searchcli 输出契约与回归闸门（离线，不联网、不烧额度）。

跑法：python 搜索CLI/tests/test_contracts.py

覆盖的是"调用方依赖的东西"，而不是内部实现：
  1. stdout 恒为可解析 JSON（含参数错误路径，早先是 0 字节）
  2. 缓存命中把 elapsed_ms 归零并保留 cached_elapsed_ms
  3. JSON 型引擎在 GET 上不带请求体（带 body 上游会回 400）
  4. 平台源（site）不被"引擎自家站点过滤"误杀
  5. find 尊重 enabled: false
  6. 空查询前置拦截（不再白烧引擎额度）
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

FAILS: list[str] = []

YAML_TMPL = """
id: {id}
label: 假引擎
kind: {kind}
group: explicit
order: 10
endpoint: "{base}/json/get"
method: GET
transport: json
params:
  q: "{{{{ query }}}}"
default_limit: 5
timeout: 15
response: json
parser: json_paths
paths:
  items: items
  url: html_url
  title: full_name
  snippet: description
time_filter: {{kind: none}}
"""


def check(name: str, cond, detail="") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        FAILS.append(name)


def run_cli(argv: list[str]) -> tuple[int, str]:
    """在进程内跑 CLI，返回 (退出码, stdout 文本)。"""
    from searchcli.__main__ import main
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(io.StringIO()):
        code = main(argv)
    return code, buf.getvalue()


def make_engine(tmp: Path, site, name: str, kind: str = "web") -> Path:
    d = tmp / name
    d.mkdir(parents=True, exist_ok=True)
    (d / (name + ".yaml")).write_text(
        YAML_TMPL.format(id=name, kind=kind, base=site.base), encoding="utf-8")
    return d


def test_json_contract() -> None:
    print("[1] stdout 恒为 JSON（含错误路径）")
    for argv, want_code, label in (
        (["search", "x", "--engine", "nosuch"], "unknown-engine", "未知引擎"),
        (["search", "x", "--time", "garbage"], "bad-time", "坏时间过滤"),
        (["search", "   "], "empty-query", "空查询"),
    ):
        code, out = run_cli(argv + ["--no-cache"])
        payload: dict = {}
        try:
            payload = json.loads(out)
        except ValueError:
            payload = {}
        check("JSON 可解析：" + label, bool(payload) and bool(out.strip()), out[:60])
        check("error_code 正确：" + label,
              payload.get("error_code") == want_code, payload.get("error_code"))
        check("退出码 2：" + label, code == 2, code)


def test_cache_hit() -> None:
    print("[2] 缓存命中：cache=hit 且 elapsed_ms 归零")
    from searchcli import cache as _cache
    raw = {"kind": "search", "elapsed_ms": 42000, "cache": "miss", "count": 1}
    hit = _cache.mark_hit(raw)
    check("cache 标记为 hit", hit["cache"] == "hit", hit["cache"])
    check("elapsed_ms 归零", hit["elapsed_ms"] == 0, hit["elapsed_ms"])
    check("保留原耗时", hit["cached_elapsed_ms"] == 42000, hit.get("cached_elapsed_ms"))
    check("不改动原对象", raw["cache"] == "miss")


def test_get_without_body(tmp: Path) -> None:
    print("[3] JSON 型引擎 GET 不带请求体")
    from fake_search_site import FakeSearchSite
    from searchcli.registry import load_dir
    from searchcli.runner import fetch_one
    from searchcli.credentials import CredentialStore
    from searchcli.classify import CooldownBook

    with FakeSearchSite() as site:
        d = make_engine(tmp, site, "fake_get")
        specs, bad = load_dir(d)
        check("YAML 装载", not bad, str(bad))
        res = fetch_one(specs["fake_get"], "测试", limit=5, tw=None,
                        store=CredentialStore(tmp / "c1.json"), book=CooldownBook())
        check("GET 无请求体时成功", res.ok, res.detail)
        check("拿到 3 条候选", len(res.candidates) == 3, len(res.candidates))


def test_platform_not_self_filtered(tmp: Path) -> None:
    print("[4] 平台源不被自家站点过滤误杀")
    from fake_search_site import FakeSearchSite
    from searchcli.registry import load_dir
    from searchcli.runner import fetch_one
    from searchcli.credentials import CredentialStore
    from searchcli.classify import CooldownBook
    from searchcli.merge import merge, site_of

    with FakeSearchSite() as site:
        d = make_engine(tmp, site, "fake_platform", kind="platform")
        specs, bad = load_dir(d)
        check("YAML 装载", not bad, str(bad))
        spec = specs["fake_platform"]
        res = fetch_one(spec, "测试", limit=5, tw=None,
                        store=CredentialStore(tmp / "c2.json"), book=CooldownBook())
        check("引擎侧拿到候选", res.ok and len(res.candidates) == 3,
              (res.detail, len(res.candidates)))
        # 平台源的候选本来就全在平台自己的域名下（例如 GitHub 的命中都是 github.com）。
        # 早先 platform.py 把 spec.endpoint 的站点当"引擎自家站点"传下去，于是
        # 这些候选全部命中"导航/聚合页"剔除规则 —— 引擎拿到 10 条，payload 却是 0 条。
        from searchcli.models import Candidate, EngineResult
        own = [Candidate(url=site.base + "/p%d" % i, title="t%d" % i,
                         snippet="s", engine="fake_platform") for i in range(3)]
        same_host = EngineResult("fake_platform", True, candidates=own)
        with_sites = merge([same_host], limit=0,
                           engine_sites={spec.id: site_of(spec.endpoint)})
        without = merge([same_host], limit=0)
        check("传 engine_sites 会全灭（缺陷复现）", len(with_sites) == 0, len(with_sites))
        check("不传 engine_sites 保留全部（修复口径）", len(without) == 3, len(without))


def test_find_disabled() -> None:
    print("[5] find 尊重 enabled: false")
    code, out = run_cli(["find", "dblp", "transformer", "--no-cache"])
    payload = json.loads(out)
    check("disabled 源直接拒绝", "已停用" in (payload.get("error") or ""),
          payload.get("error"))
    check("不返回 data", "data" not in payload, list(payload.keys()))
    check("退出码 0（可读提示不是崩溃）", code == 0, code)


def main() -> int:
    from webcore.reliability import configure_rate
    configure_rate(0)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_json_contract()
        test_cache_hit()
        test_get_without_body(tmp)
        test_platform_not_self_filtered(tmp)
        test_find_disabled()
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
