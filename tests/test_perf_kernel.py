"""内核提速回归：把 2026-12-25 提速改造的关键不变量钉住（离线，无网络）。

跑法：python tests/test_perf_kernel.py

钉的是四件事：
  1. 解码快路径与旧链等价（声明编码/无声明 GBK/UTF-8/BOM/ASCII）；
  2. 壳页判定：短页仍判壳，长页不误判，宿主追加的站点标记仍生效；
  3. 自适应限速：429 后该主机间隔翻倍，成功不立刻回落（恢复期后才降级）；
  4. 批量状态按批落盘：Checkpoint/FingerprintStore 的 flush 语义与去重索引。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "webcore-pkg"))

FAILS: list[str] = []


def check(name: str, cond, detail="") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def test_decode_fast_path() -> None:
    print("[1] 解码快路径与旧链等价")
    from webcore.http import decode_bytes

    gbk = "中文编码测试：你好，世界".encode("gbk")
    check("声明 GBK 按声明解", decode_bytes(gbk, {"Content-Type": "text/html; charset=gbk"})
          == "中文编码测试：你好，世界")
    check("无声明 GBK 仍靠嗅探解出", decode_bytes(gbk, {"Content-Type": "text/html"})
          == "中文编码测试：你好，世界")
    check("UTF-8 快路径", decode_bytes("你好".encode(), {}) == "你好")
    check("纯 ASCII 快路径", decode_bytes(b"hello", {}) == "hello")
    check("UTF-8 BOM 剥除", decode_bytes(b"\xef\xbb\xbf" + "你好".encode(), {}) == "你好")
    check("空响应", decode_bytes(b"", {}) == "")


def test_shell_detection() -> None:
    print("[2] 壳页判定")
    import cncrawler.fetch  # noqa: F401  注册站点特异标记（百度安全验证等）
    from webcore.http import is_shell

    check("短页判壳", is_shell(200, "<html><body>短</body></html>") is True)
    check("长正文不误判", is_shell(200, "<html><body>" + "正" * 300 + "</body></html>") is False)
    check("站点标记仍生效",
          is_shell(200, "<html>" + "正" * 300 + "百度安全验证</html>") is True)
    check("403 判壳", is_shell(403, "<html>" + "正" * 300 + "</html>") is True)


def test_adaptive_rate() -> None:
    print("[3] 自适应限速")
    from webcore.reliability import configure_rate, current_interval, note_response

    url = "http://example.invalid/a"
    configure_rate(1.0)
    check("基础间隔", current_interval(url) == 1.0)
    note_response(url, 429)
    check("429 后翻倍", current_interval(url) == 2.0)
    note_response(url, 200)
    check("成功不立即回落", current_interval(url) == 2.0)
    configure_rate(0.0)
    check("关掉限速后为 0", current_interval(url) == 0.0)
    configure_rate(1.0)   # 还原，避免影响同进程后续用例


def test_batched_state() -> None:
    print("[4] 批量状态按批落盘")
    from webcore.reliability import Checkpoint, FingerprintStore

    with tempfile.TemporaryDirectory() as td:
        cp_path = Path(td) / "checkpoint.json"
        cp = Checkpoint(cp_path)
        for i in range(3):
            cp.mark(f"u{i}")
        check("内存内立即可见", cp.is_done("u0"))
        cp.flush()
        check("flush 后落盘", cp_path.exists()
              and set(json.loads(cp_path.read_text(encoding="utf-8"))) == {"u0", "u1", "u2"})

        fp_path = Path(td) / "fp.json"
        fp = FingerprintStore(fp_path)
        fp.add("https://example.com/a")
        fp.flush()
        again = FingerprintStore(fp_path)
        check("指纹落盘可重载", again.seen_url("https://example.com/a"))


def test_output_index() -> None:
    print("[5] 落盘去重索引")
    from cncrawler import output

    with tempfile.TemporaryDirectory() as td:
        site_dir = Path(td)
        (site_dir / "a.json").write_text(json.dumps(
            {"url": "https://example.com/a", "canonical": ""}), encoding="utf-8")
        check("首次扫描命中", output._already_fetched(site_dir, "https://example.com/a"))
        check("未收录不命中", not output._already_fetched(site_dir, "https://example.com/b"))
        output._remember(site_dir, "https://example.com/b")
        check("新增后免扫描命中", output._already_fetched(site_dir, "https://example.com/b"))


def test_yaml_cache() -> None:
    print("[6] YAML 解析缓存")
    import yaml
    from cncrawler.yaml_cache import load_yaml
    from cncrawler.extract import _HERE, _StrictLoader

    p = _HERE / "sources.yaml"
    direct = yaml.load(p.read_text(encoding="utf-8"), Loader=_StrictLoader)
    check("首次解析与 YAML 一致", load_yaml(p, _StrictLoader) == direct)
    check("二次命中仍与 YAML 一致", load_yaml(p, _StrictLoader) == direct)
    with tempfile.TemporaryDirectory() as td:
        tp = Path(td) / "rules.yaml"
        tp.write_text("a: 1\n", encoding="utf-8")
        first = load_yaml(tp)
        tp.write_text("a: 2\n", encoding="utf-8")
        second = load_yaml(tp)
        check("临时文件不走缓存（改内容立即可见）",
              first.get("a") == 1 and second.get("a") == 2)


def main() -> int:
    t0 = time.perf_counter()
    test_decode_fast_path()
    test_shell_detection()
    test_adaptive_rate()
    test_batched_state()
    test_output_index()
    test_yaml_cache()
    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for f in FAILS:
            print("  -", f)
        return 1
    print("结果：全部通过（%.2fs）" % (time.perf_counter() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
