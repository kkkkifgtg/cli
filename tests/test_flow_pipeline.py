"""规则引擎端到端回归：同一套代码 + 不同规则文件 → 不同站点行为。

跑法：python tests/test_flow_pipeline.py
覆盖：会话引导 / 序号展开（总数取自接口）/ 请求头规则 / JSON 字段取值 /
条目断言 / 跨条目求和 / 写回双闸门 / 无请求头规则时确实拿不到数据。
夹具是本地假站点（tests/fake_site.py），与任何真实站点无关。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cncrawler import flow as flow_mod          # noqa: E402
from cncrawler import rules as rule_engine       # noqa: E402
from cncrawler.__main__ import main              # noqa: E402
from tests.fake_site import TOTAL_EXPECTED, FixtureSite  # noqa: E402

FIXTURE_SIGN_JS = Path(__file__).resolve().parent / "fixtures" / "sign_fnv.js"
import shutil as _shutil                      # noqa: E402
HAVE_NODE = bool(_shutil.which("node"))       # sign 规则依赖外部 JS 运行时，缺 node 就跳过而不是假装通过


def rules_yaml(base: str, with_headers: bool = True) -> str:
    lines = [
        "site: local-fixture",
        "rules:",
        "  - id: 会话引导",
        "    type: login",
        "    when: {domains: [127.0.0.1]}",
        "    url: \"" + base + "/api/login\"",
        "    method: POST",
        "    json: {username: \"{{ env:FLOW_USER }}\", password: \"{{ env:FLOW_PASS }}\"}",
        "    success: {json: ok, truthy: true}",
        "    cookie_required: session",
        "  - id: 展开页码",
        "    type: pagination",
        "    when: {domains: [127.0.0.1]}",
        "    template: \"" + base + "/api/page/{{ vars.page }}\"",
        "    var: page",
        "    start: 1",
        "    total_from: {url: \"" + base + "/api/init\", json: total_pages}",
        "    max: 50",
    ]
    if with_headers:
        lines += [
            "  - id: 接口要求的请求头",
            "    type: headers",
            "    when: {domains: [127.0.0.1], path: \"^/api/page/\"}",
            "    set: {X-Requested-With: \"XMLHttpRequest\", Referer: \"" + base + "/\"}",
        ]
    lines += [
        "  - id: 取每页数字",
        "    type: json",
        "    when: {domains: [127.0.0.1], path: \"^/api/page/\"}",
        "    as: numbers",
        "    path: numbers",
        "    cast: int",
        "  - id: 每页必须 3 个数字",
        "    type: assert",
        "    when: {domains: [127.0.0.1], path: \"^/api/page/\"}",
        "    fields: [numbers]",
        "    count_of: numbers",
        "    eq: 3",
        "  - id: 求和",
        "    type: reduce",
        "    when: {domains: [127.0.0.1]}",
        "    as: total",
        "    of: numbers",
        "    op: sum",
        "  - id: 提交答案",
        "    type: submit",
        "    when: {domains: [127.0.0.1]}",
        "    url: \"" + base + "/api/submit\"",
        "    method: POST",
        "    allow: true",
        "    json: {answer: \"{{ agg.total }}\"}",
        "    expect: {json: success, equals: true}",
    ]
    return "\n".join(lines) + "\n"


def signed_rules_yaml(base: str, reversed_args: bool = False) -> str:
    """签名链路：bind 固定时间戳 -> sign 规则调外部 JS 算法 -> 结果写进查询串。

    reversed_args=True 把拼参顺序调乱，用来证明服务端真在校验签名、
    而规则也确实把同一个 ts 同时喂给了算法与请求。
    """
    arg = ("{{ vars.page }}{{ bind.ts }}" if reversed_args
           else "{{ bind.ts }}{{ vars.page }}")
    script = str(FIXTURE_SIGN_JS).replace("\\", "/")
    return "\n".join([
        "site: local-fixture",
        "rules:",
        "  - id: 登录",
        "    type: login",
        "    when: {domains: [127.0.0.1]}",
        '    url: "' + base + '/api/login"',
        "    method: POST",
        '    json: {username: "{{ env:FLOW_USER }}", password: "{{ env:FLOW_PASS }}"}',
        "    success: {json: ok, truthy: true}",
        "    cookie_required: session",
        "  - id: 展开签名页",
        "    type: pagination",
        "    when: {domains: [127.0.0.1]}",
        '    template: "' + base + '/api/signed/{{ vars.page }}"',
        "    var: page",
        "    start: 1",
        "    end: 4",
        "  - id: 外部算法签名",
        "    type: sign",
        '    when: {domains: [127.0.0.1], path: "^/api/signed/"}',
        '    script: "' + script + '"',
        "    function: sign",
        '    bind: {ts: "{{ tsms }}"}',
        '    args: ["' + arg + '"]',
        "    as: value",
        "    set_query:",
        '      ts: "{{ bind.ts }}"',
        '      sig: "{{ sign.value }}"',
        "  - id: 取每页数字",
        "    type: json",
        '    when: {domains: [127.0.0.1], path: "^/api/signed/"}',
        "    as: numbers",
        "    path: numbers",
        "    cast: int",
        "  - id: 每页必须 3 个数字",
        "    type: assert",
        '    when: {domains: [127.0.0.1], path: "^/api/signed/"}',
        "    fields: [numbers]",
        "    count_of: numbers",
        "    eq: 3",
        "  - id: 求和",
        "    type: reduce",
        "    when: {domains: [127.0.0.1]}",
        "    as: total",
        "    of: numbers",
        "    op: sum",
        "  - id: 提交答案",
        "    type: submit",
        "    when: {domains: [127.0.0.1]}",
        '    url: "' + base + '/api/submit"',
        "    method: POST",
        "    allow: true",
        '    json: {answer: "{{ agg.total }}"}',
        "    expect: {json: success, equals: true}",
    ]) + "\n"

def run_flow(site: FixtureSite, tmp: Path, with_headers: bool = True,
             allow_write: bool = True, tag: str = "run",
             yaml_text: str | None = None) -> dict:
    rule_engine.SESSION_COOKIES.clear()
    rule_engine.reset_rules()
    rule_engine._EXTRA_FILES.clear()
    flow_mod.WORKDIR = tmp / ("state-" + tag)
    flow_mod.WORKDIR.mkdir(parents=True, exist_ok=True)
    rf = tmp / ("rules-" + tag + ".yaml")
    rf.write_text(yaml_text or rules_yaml(site.base, with_headers), encoding="utf-8")
    argv = ["--delay", "0", "--no-browser", "--rules", str(rf),
            "--out", str(tmp / ("out-" + tag)), "flow", site.base + "/"]
    if allow_write:
        argv.append("--allow-write")
    code = main(argv)
    assert code == 0, "flow 返回码 " + str(code)
    out = tmp / ("out-" + tag)
    files = sorted(out.rglob("*.json"))
    assert files, "流水线没有落盘 json"
    return json.loads(files[-1].read_text(encoding="utf-8"))


def check(name: str, cond: bool, detail: str = "") -> int:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + detail if detail else ""))
    return 0 if cond else 1



def _protobuf_roundtrip() -> int:
    """protobuf 编解码自检：schema 驱动、支持 repeated 与嵌套、字节级往返一致。"""
    from cncrawler.protobuf import decode, encode, parse_proto

    schema = (
        'syntax = "proto3";'
        'message Req { int32 page = 1; string kind = 2; int64 ts = 3; string sig = 4; }'
        'message Item { int32 id = 1; int32 value = 2; }'
        'message Resp { repeated Item items = 1; int32 total = 2; }'
    )
    msgs = parse_proto(schema)
    fails = 0
    print("[8] protobuf 编解码：schema 解析 + repeated + 字节往返")
    fails += check("三个 message 都解析出来", set(msgs) == {"Req", "Item", "Resp"}, str(set(msgs)))
    fails += check("字段号映射正确", msgs["Req"]["page"]["num"] == 1
                   and msgs["Req"]["sig"]["num"] == 4)
    raw = encode(schema, "Req", {"page": 2, "kind": "demo", "ts": 1792820000000, "sig": "abc"})
    back = decode(schema, "Req", raw)
    fails += check("请求往返一致",
                   back.get("page") == 2 and back.get("kind") == "demo"
                   and back.get("ts") == 1792820000000 and back.get("sig") == "abc", str(back))
    # repeated 嵌套：手工拼两条 Item
    two = encode(schema, "Item", {"id": 1, "value": 42}) + encode(schema, "Item", {"id": 2, "value": 58})
    items = b""
    for chunk in (encode(schema, "Item", {"id": 1, "value": 42}),
                  encode(schema, "Item", {"id": 2, "value": 58})):
        items += bytes([0x0A, len(chunk)]) + chunk
    resp = encode(schema, "Resp", {"total": 100})
    resp = items + bytes([0x10, 0x64])  # field2 varint 100
    got = decode(schema, "Resp", resp)
    fails += check("repeated 解出两条", len(got.get("items") or []) == 2, str(got))
    fails += check("repeated 值正确",
                   [i["value"] for i in got.get("items") or []] == [42, 58], str(got.get("items")))
    fails += check("同名字段并列", got.get("total") == 100, str(got.get("total")))
    return fails



def _spec_single_pass() -> int:
    """请求规格单次求值：bind 只算一次、方法/请求体/引擎声明能回写给调用方。

    这条守的是一个真实踩过的坑：先按 GET 判一次、规则再补一次，导致请求体根本没发出去。
    """
    from cncrawler import rules as RE

    fails = 0
    print("[9] 请求规格：bind 单次求值 + 声明回写调用方")
    yaml = (
        "site: local-fixture\n"
        "rules:\n"
        "  - id: 方法体\n"
        "    type: body\n"
        "    when: {domains: [127.0.0.1]}\n"
        "    order: 10\n"
        "    method: POST\n"
        "    engine: page\n"
        "    page: 'http://127.0.0.1:1/task/demo'\n"
        "    function: apiGetPageData\n"
        "    args: ['{{ vars.page }}']\n"
        "    warmup: 'http://127.0.0.1:1/api/init'\n"
        "  - id: 取时间\n"
        "    type: headers\n"
        "    when: {domains: [127.0.0.1]}\n"
        "    order: 0\n"
        "    bind: {ts: '{{ ts }}'}\n"
        "    set: {X-Ts: '{{ bind.ts }}'}\n"
    )
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as td:
        f = _P(td) / "r.yaml"
        f.write_text(yaml, encoding="utf-8")
        RE._EXTRA_FILES.append(f)
        RE.reset_rules()
        url = "http://127.0.0.1:1/api/challenge/page/2/"
        ctx = RE.base_context(url, kind="detail")
        ctx["vars"] = {"page": 2}
        spec = RE.build_request_spec(url, {}, kind="detail", ctx=ctx, caller=ctx)
        fails += check("方法被规则改成 POST", spec.method == "POST", spec.method)
        fails += check("引擎声明回写到调用方", ctx.get("req_engine") == "page", str(ctx.get("req_engine")))
        fails += check("页面函数回写", ctx.get("req_page_function") == "apiGetPageData",
                       str(ctx.get("req_page_function")))
        fails += check("预热地址回写", str(ctx.get("req_warmup") or "").endswith("/api/init"),
                       str(ctx.get("req_warmup")))
        fails += check("bind 只有一个值（单次求值）", len(set(str(v) for v in ctx["bind"].values())) == 1,
                       str(ctx["bind"]))
        RE.reset_rules()
        RE._EXTRA_FILES.clear()
    return fails



def _zerowidth_roundtrip() -> int:
    """零宽字符隐写编解码：与 protobuf 同理，是通用能力，往返必须无损。"""
    from cncrawler.zerowidth import decode, encode, extract, strip, try_decodings

    fails = 0
    print("[10] 零宽字符编解码：抽字符 / 2 位与 3 位往返 / 不可见剥离")
    payload = "page=3&n=17".encode()
    for width in (1, 2, 3):
        enc = encode(payload, bits_per_char=width)
        fails += check("宽度 %d 全是不可见字符" % width,
                       all(ord(c) > 0x2000 for c in enc), enc[:20].encode("unicode_escape").decode())
        back = decode(enc, bits_per_char=width)
        fails += check("宽度 %d 往返一致" % width, back == payload, back[:30].decode("utf-8", "replace"))
    mixed = "可见文字" + encode(b"x") + "结尾"
    fails += check("混合文本里抽得出隐藏串", len(extract(mixed)) == len(encode(b"x")))
    fails += check("strip 后只剩可见文字", strip(mixed) == "可见文字结尾", strip(mixed))
    cands = try_decodings(encode(payload, bits_per_char=2))
    fails += check("候选解码里能找到正确组合",
                   any(decode(encode(payload, bits_per_char=2), bits_per_char=x["bits_per_char"],
                              byte_order=x["byte_order"]) == payload for x in cands),
                   str([(x["bits_per_char"], x["byte_order"]) for x in cands][:6]))
    return fails


def main_test() -> int:
    os.environ["FLOW_USER"] = "fixture-user"
    os.environ["FLOW_PASS"] = "fixture-pass"
    fails = 0
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        with FixtureSite() as site:
            print("[1] 全链路：会话引导 + 展开 + 请求头规则 + 求和 + 提交")
            s = run_flow(site, tmp, tag="full")
            fails += check("计划条目 4", s.get("planned") == 4, str(s.get("planned")))
            fails += check("成功条目 4", s.get("collected") == 4, str(s.get("collected")))
            fails += check("求和结果正确", s["aggregates"].get("total") == TOTAL_EXPECTED,
                           str(s["aggregates"]))
            act = list(s["actions"].values())
            fails += check("提交判定通过", bool(act) and act[-1].get("ok") is True,
                           json.dumps(act[-1].get("response") if act else {}, ensure_ascii=False))
            fails += check("服务端只收到 1 次提交", site.stats["submits"] == 1)
            fails += check("服务端未出现 401", site.stats["unauthorized"] == 0)

            print("[2] 写回闸门：不加 --allow-write 时不得提交，但采集照常")
            s2 = run_flow(site, tmp, allow_write=False, tag="readonly")
            fails += check("采集仍完成", s2.get("collected") == 4)
            fails += check("提交被闸门拦住", site.stats["submits"] == 1,
                           "submits=" + str(site.stats["submits"]))
            fails += check("动作记录跳过原因",
                           bool(s2["actions"]) and "allow-write" in
                           str(list(s2["actions"].values())[0].get("skipped")))

            print("[3] 去掉请求头规则：证明数据确实靠规则解锁")
            s3 = run_flow(site, tmp, with_headers=False, allow_write=False, tag="nohdr")
            fails += check("条目全部拿不到", s3.get("collected") == 0)
            fails += check("跳过条目 4", len(s3.get("skipped") or []) == 4)
            fails += check("服务端出现 401", site.stats["unauthorized"] > 0)

            print("[5] 断点续跑：已采条目必须带回聚合（否则求和静默缺页）")
            s5 = run_flow(site, tmp, allow_write=False, tag="full")
            fails += check("续跑仍算出 4 条", s5.get("collected") == 4, str(s5.get("collected")))
            fails += check("续跑求和不丢页", s5["aggregates"].get("total") == TOTAL_EXPECTED,
                           str(s5["aggregates"]))
            fails += check("结果来自条目缓存",
                           all(i.get("method") == "cache" for i in s5["items"]))
            # [1][2] 各翻过 4 页，[3] 被 401 挡住、[5] 全部命中条目缓存 ⇒ 服务端总翻页数仍是 8
            fails += check("续跑没有重复请求接口", site.stats["pages"] == 8,
                           "pages=" + str(site.stats["pages"]))

            if HAVE_NODE:
                print("[6] 外部算法签名：bind 的 ts 同时进算法与请求，服务端校验通过")
                s6 = run_flow(site, tmp, tag="signed", allow_write=False,
                              yaml_text=signed_rules_yaml(site.base))
                fails += check("签名页全部采到", s6.get("collected") == 4, str(s6.get("collected")))
                fails += check("签名页求和正确", s6["aggregates"].get("total") == TOTAL_EXPECTED,
                               str(s6["aggregates"]))
                fails += check("服务端签名校验全过",
                               site.stats["signed"] == 4 and site.stats["bad_sign"] == 0,
                               "signed=" + str(site.stats["signed"]) +
                               " bad=" + str(site.stats["bad_sign"]))
                print("[7] 反证：算法入参顺序调乱 -> 服务端必须拒绝")
                s7 = run_flow(site, tmp, tag="signedbad", allow_write=False,
                              yaml_text=signed_rules_yaml(site.base, reversed_args=True))
                fails += check("错签名采不到任何条目", s7.get("collected") == 0,
                               str(s7.get("collected")))
                fails += check("服务端记下称坏签名", site.stats["bad_sign"] >= 4,
                               "bad=" + str(site.stats["bad_sign"]))
            else:
                print("[6/7] 跳过：本机未检测到 node，外部算法签名能力未验证")

            print("[4] 断言生效：每页数字不足 3 个的条目被剔除")
            rule_engine.reset_rules()
            rule_engine._EXTRA_FILES.clear()
            rf = tmp / "rules-count.yaml"
            rf.write_text(rules_yaml(site.base).replace("eq: 3", "eq: 99"), encoding="utf-8")
            flow_mod.WORKDIR = tmp / "state-count"
            flow_mod.WORKDIR.mkdir(parents=True, exist_ok=True)
            main(["--delay", "0", "--no-browser", "--rules", str(rf),
                  "--out", str(tmp / "out-count"), "flow", site.base + "/"])
            s4 = json.loads(sorted((tmp / "out-count").rglob("*.json"))[-1].read_text(encoding="utf-8"))
            fails += check("断言剔除了全部条目", s4.get("collected") == 0)
            fails += check("跳过原因含数量断言",
                           "数量" in json.dumps(s4.get("skipped"), ensure_ascii=False))
            fails += _protobuf_roundtrip()
            fails += _spec_single_pass()
            fails += _zerowidth_roundtrip()
    print("\n结果：", "全部通过" if fails == 0 else (str(fails) + " 项失败"))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main_test())
