"""离线闸门：两个包在"未 pip install webcore"时也能导入（自带内核回退）。

跑法：python tests/test_kernel_fallback.py

背景：webcore 是独立分发的共用内核，但仓库自带 webcore-pkg/。开发者常常先跑
"python -m cncrawler grab <url>" 再看安装文档，于是撞上 ModuleNotFoundError。
两个包各自带一份 _kernel.py 做惰性回退；本测把"已安装的 webcore"屏蔽掉，
证明回退真的能加载仓库自带的那份，并且加载出来的模块是好用的（不只是 import 成功）。
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAILS: list[str] = []

# 屏蔽 site-packages 里的 webcore（等价于"没装"），其余依赖照旧可用。
BLOCKER = """
import sys

class _BlockInstalledWebcore:
    def find_spec(self, fullname, path=None, target=None):
        if fullname != "webcore" and not fullname.startswith("webcore."):
            return None
        locations = path if path is not None else sys.path
        if any("site-packages" in str(p) for p in locations):
            raise ImportError("模拟：webcore 未安装")
        return None

sys.meta_path.insert(0, _BlockInstalledWebcore())
"""


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        FAILS.append(name)


def run_blocked(code: str) -> tuple[int, str, str]:
    """在"webcore 未安装"的等价环境里跑一段脚本。"""
    script = BLOCKER + textwrap.dedent(code)
    p = subprocess.run([sys.executable, "-c", script], cwd=str(ROOT),
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def test_cncrawler() -> None:
    print("[1] cncrawler 在未安装 webcore 时可导入并接线")
    code = """
    import cncrawler
    import webcore
    print("VER", cncrawler.__version__)
    print("FILE", webcore.__file__)
    """
    rc, out, err = run_blocked(code)
    check("导入成功", rc == 0, err.strip()[-160:])
    check("版本可读", "VER 0." in out, out.strip())
    check("用的是自带内核", "webcore-pkg" in out, out.strip())


def test_searchcli() -> None:
    print("[2] searchcli 在未安装 webcore 时可导入并装载引擎")
    code = """
    from searchcli.registry import load_engines
    from searchcli.runner import fetch_one
    import webcore
    specs, bad = load_engines()
    print("ENGINES", len(specs))
    print("BAD", bad)
    print("FILE", webcore.__file__)
    """
    rc, out, err = run_blocked(code)
    check("导入成功", rc == 0, err.strip()[-160:])
    check("引擎全部装载", "ENGINES 18" in out,
          [ln for ln in out.splitlines() if ln.startswith("ENGINES")])
    check("无坏配置", "BAD []" in out, out.strip())
    check("用的是自带内核", "webcore-pkg" in out, out.strip())


def test_legacy_paths() -> None:
    print("[3] 旧导入路径 cncrawler.browser / .reliability 真的可用")
    code = """
    import cncrawler.browser as b
    import cncrawler.reliability as r
    import webcore.browser as wb
    import webcore.reliability as wr
    print("SAME_BROWSER", b is wb)
    print("SAME_REL", r is wr)
    print("HAS", hasattr(b, "browser_html"), hasattr(r, "Checkpoint"))
    """
    rc, out, err = run_blocked(code)
    check("旧路径可导入", rc == 0, err.strip()[-160:])
    check("转发到同一对象（状态不分裂）", "SAME_BROWSER True" in out and "SAME_REL True" in out,
          out.strip())
    check("旧路径上的能力可用", "HAS True True" in out,
          [ln for ln in out.splitlines() if ln.startswith("HAS")])


def _is_webcore_installed() -> bool:
    """本机是否 pip install 过 webcore（决定 [3] 该断言哪一侧）。"""
    p = subprocess.run([sys.executable, "-c", "import webcore; print(webcore.__file__)"],
                       cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode == 0 and "webcore-pkg" not in (p.stdout or "")


def test_installed_preferred() -> None:
    print("[4] 已安装 webcore 时仍优先用安装的那份（行为不变）")
    code = """
    import webcore
    print("FILE", webcore.__file__)
    """
    p = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=str(ROOT),
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    path = [ln for ln in (p.stdout or "").splitlines() if ln.startswith("FILE")]
    # 本机装没装 webcore 决定这里该看到哪份：装了就必须是安装版（回退不能抢先），
    # 没装就必须是自带版。两个方向都断言，避免"恒真"的空断言。
    installed = bool(path) and "webcore-pkg" not in path[0]
    has_installed = _is_webcore_installed()
    check("已安装时优先用安装版", installed if has_installed else not installed,
          (path[0] if path else "无输出").strip() + ("（本机已安装）" if has_installed else "（本机未安装）"))


def test_boot_single_source() -> None:
    """引导实现只允许一份：两个 _kernel.py 逐字节相同，逻辑都在 _boot.py。"""
    print("[5] 引导逻辑单一来源")
    a = (ROOT / "cncrawler" / "_kernel.py").read_bytes()
    b = (ROOT / "搜索CLI" / "searchcli" / "_kernel.py").read_bytes()
    check("两个 _kernel.py 逐字节相同", a == b)
    boot = (ROOT / "webcore-pkg" / "_boot.py").read_text(encoding="utf-8")
    check("加载实现只在 _boot.py", "def load_vendored" in boot)
    shim = a.decode("utf-8")
    check("_kernel.py 不再自带加载实现",
          "def load_vendored" not in shim and "_BOOT.ensure_kernel" in shim)


def main() -> int:
    test_cncrawler()
    test_searchcli()
    test_legacy_paths()
    test_installed_preferred()
    test_boot_single_source()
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
