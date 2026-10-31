"""searchcli 通用性闸门：引擎核心代码零站点字面量。

跑法：python 搜索CLI/tests/no_site_literals.py
判定组件（DOMAIN_RE/NOT_A_SITE/IDENT_LIKE/scan_file）与爬虫那份同口径。
config/ 的 YAML 不扫描（引擎知识的合法居所）。"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "searchcli"

NOT_A_SITE = {
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "com.hk", "com.tw", "com.sg", "com.my", "co.uk", "com.au", "co.jp",
    "example.com", "www.example.com", "example.org", "www.w3.org",
}

DOMAIN_RE = re.compile(
    r"(?<![\w.-])((?:[a-z0-9][a-z0-9_-]*\.)+(?:"
    r"com|cn|net|org|io|gov|edu|cc|tv|xyz|top|me|info|uk|jp|kr|tw|hk|sg|dev|ai|be|gg))(?![\w-])")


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




def scan_imports(py: Path) -> list[str]:
    tree = ast.parse(py.read_text(encoding="utf-8"))
    bad = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name.split(".")[0] == "cncrawler":
                    bad.append(py.name + ": import " + a.name)
        elif isinstance(n, ast.ImportFrom):
            if (n.module or "").split(".")[0] == "cncrawler":
                bad.append(py.name + ": from " + str(n.module) + " import ...")
    return bad


def main() -> int:
    if not PKG.is_dir():
        print("FAIL  找不到包目录：" + str(PKG))
        return 2
    fails = []
    for py in sorted(PKG.rglob("*.py")):
        text = py.read_text(encoding="utf-8")
        rel = str(py.relative_to(ROOT))
        found = scan_file(text)
        if found:
            fails.append(rel + " 出现站点字面量：" + "、".join(sorted(found)))
        else:
            print("PASS  " + rel + "：零站点字面量")
        for b in scan_imports(py):
            fails.append(rel + " 越界依赖抓取包：" + b)
    if fails:
        print("")
        print("失败项：")
        for f in fails:
            print("  FAIL  " + f)
        return 1
    print("")
    print("结论：searchcli 代码零站点字面量、不依赖 cncrawler。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
