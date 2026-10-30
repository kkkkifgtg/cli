"""通用性硬闸门：核心代码里不许出现站点知识。

跑法：python tests/no_site_literals.py
判定口径：
1. 规则引擎模块（rules.py / flow.py）**零容忍**——站点知识只能活在 RULE/ 的 YAML 里；
2. 其余模块沿用一份**冻结基线**：那是历史上把六个内置站点写进代码留下的债，
   只许减少、不许新增（新增域名 = 有人开始写针对性代码，当场失败）。

这条检查存在的意义：别人拿到这个仓库，读代码只能读到通用爬取能力；
要接一个新站点，唯一去处是 RULE/<类型>/<站点>.yaml。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

try:  # Windows GBK 控制台兜底
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PKG = Path(__file__).resolve().parents[1] / "cncrawler"
WEBCORE_PKG = Path(__file__).resolve().parents[1] / "webcore-pkg" / "webcore"

# 规则引擎核心：出现任何站点字面量即失败
CLEAN_MODULES = {"rules.py", "flow.py", "derive.py", "protobuf.py", "zerowidth.py"}

# 历史内置适配器遗留（只减不增）。逐项都能在该文件里找到对应站点逻辑，
# 迁移到 RULE/ 之后应从本基线删除，而不是往这里加新条目。
LEGACY_BASELINE: dict[str, set[str]] = {
    "adguard.py": {"easylist-downloads.adblockplus.org"},
    "edge_cookies.py": {"163.com", "baidu.com", "feishu.cn", "people.com.cn",
                        "thepaper.cn", "weixin.qq.com"},
    "extract.py": {"jjwxc.com", "jjwxc.net", "my.feishu.cn", "report.metaso.cn"},
    "fetch.py": {"metaso.cn", "mp.weixin.qq.com", "report.metaso.cn"},
    "output.py": {"mrdx.cn"},
    "pools.py": {"www.baidu.com"},
    "__main__.py": {"app.thepaper.cn", "baike.baidu.com", "finance.sina.com.cn",
                    "news.sina.com.cn", "sina.com", "sina.com.cn", "thepaper.cn",
                    "www.thepaper.cn"},
}

# 公共后缀 / 占位域名 / 文档示例：它们不是"某个站点"
NOT_A_SITE = {
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "com.hk", "com.tw", "com.sg", "com.my", "co.uk", "com.au", "co.jp",
    "example.com", "www.example.com", "example.org", "www.w3.org",
}

DOMAIN_RE = re.compile(
    r"(?<![\w.-])((?:[a-z0-9][a-z0-9_-]*\.)+(?:"
    r"com|cn|net|org|io|gov|edu|cc|tv|xyz|top|me|info|uk|jp|kr|tw|hk|sg))(?![\w-])")


# 代码标识符会撞车：logger.info、record.net 之类不是域名
IDENT_LIKE = re.compile(r"^(?:logger|log|self|cls|record|item|node|resp|req|obj|data|"
                       r"result|value|file|name)\.(?:info|org|net|me|cc|tv)$", re.I)


def _looks_like_code(h: str) -> bool:
    """代码属性访问会被误认成域名（g.top、d.me、w.info）：两段式且主机标签只有 1-2 个字母。
    真正的域名如 e.baidu.com 里仍有正常长度的第二段，不会被这里放过。"""
    labels = h.split(".")[:-1]
    return len(labels) == 1 and len(labels[0]) <= 2


def scan_file(text: str) -> set[str]:
    hits = {m.group(1) for m in DOMAIN_RE.finditer(text)}
    return {h for h in hits
            if h.lower() not in NOT_A_SITE and not IDENT_LIKE.match(h)
            and not _looks_like_code(h)}


def scan_js_assets() -> tuple[list[str], int]:
    """jsenv/ 下的浏览器环境桩与驱动器也是代码资产：同样不许出现站点知识。"""
    fails: list[str] = []
    n = 0
    for js in sorted((PKG / "jsenv").glob("*.js")) if (PKG / "jsenv").is_dir() else []:
        n += 1
        text = js.read_text(encoding="utf-8")
        found = {h for h in scan_file(text) if not h.endswith((".invalid",))}
        if found:
            fails.append(str(js.relative_to(PKG.parent)) + "（通用 JS 资产）出现站点字面量："
                         + "、".join(sorted(found)))
        else:
            print("PASS  " + str(js.relative_to(PKG.parent)) + "：零站点字面量")
    return fails, n


def main() -> int:
    if not PKG.is_dir():
        print("FAIL  找不到包目录：" + str(PKG))
        return 2
    fails: list[str] = []
    for py in sorted(PKG.glob("*.py")):
        found = scan_file(py.read_text(encoding="utf-8"))
        if py.name in CLEAN_MODULES:
            if found:
                fails.append(py.name + "（规则引擎核心）出现站点字面量：" + "、".join(sorted(found)))
            else:
                print("PASS  " + py.name + "：零站点字面量")
            continue
        legacy = LEGACY_BASELINE.get(py.name, set())
        new = found - legacy
        gone = legacy - found
        if new:
            fails.append(py.name + " 新增了站点字面量：" + "、".join(sorted(new))
                         + "（针对性需求请写进 RULE/<类型>/<站点>.yaml）")
        elif gone:
            print("GOOD  " + py.name + "：已移除遗留站点字面量 " + "、".join(sorted(gone))
                  + "，请同步从 LEGACY_BASELINE 删掉")
        else:
            print("PASS  " + py.name + "：与冻结基线一致（" + str(len(found)) + " 项遗留）")
    # webcore（共用内核）：零容忍——站点知识一律经钩子注入，内核自己必须干净
    if WEBCORE_PKG.is_dir():
        for py in sorted(WEBCORE_PKG.glob("*.py")):
            found = scan_file(py.read_text(encoding="utf-8"))
            if found:
                fails.append("webcore/" + py.name + "（共用内核）出现站点字面量：" + "、".join(sorted(found)))
            else:
                print("PASS  webcore/" + py.name + "：零站点字面量")
    else:
        print("WARN  未发现 webcore 包目录")
    js_fails, js_n = scan_js_assets()
    fails += js_fails
    if not js_n:
        print("WARN  未发现 jsenv JS 资产（若已移除外部算法能力可忽略）")
    if fails:
        print("\n".join(["", "失败项："]))
        for f in fails:
            print("  FAIL  " + f)
        return 1
    print("\n结论：核心代码保持通用，站点知识只存在于 RULE/ 配置里。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
