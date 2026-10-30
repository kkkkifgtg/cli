"""零宽字符隐写编解码：把不可见字符当比特位承载数据。

很多站点用"看起来是空白的文本"夹带 payload（零宽空格/连接符/不可见运算符）。
本模块只提供通用的"字符集 → bits → 字节"映射，**用哪套字符表、走哪种字节序由规则给出**，
代码里不写死任何站点的映射。

默认按 Unicode 码点升序 + 2 位/字符 的常见做法；具体站点若另有约定，用 rules 的
charset/bits 参数覆盖即可。
"""
from __future__ import annotations

import base64
import binascii
import re

# 常见不可见字符（按码点升序即为默认字符表）
DEFAULT_CHARS = "\u200b\u200c\u200d\u2060\u2061\u2062\u2063\u2064\ufeff"

_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff\u180e]")


def extract(text: str, charset: str | None = None) -> str:
    """从任意文本里把不可见字符按出现顺序抽出来。"""
    cs = set(charset or DEFAULT_CHARS)
    return "".join(ch for ch in (text or "") if ch in cs)


def strip(text: str) -> str:
    """把不可见字符全部去掉，得到"肉眼看到的"文本。"""
    return _INVISIBLE_RE.sub("", text or "")


def _bits_from_chars(chars: str, charset: str, bits_per_char: int) -> list[int]:
    if not charset:
        raise ValueError("零宽字符表为空")
    width = max(1, int(bits_per_char))
    if len(charset) < (1 << width):
        raise ValueError("字符表大小 %d 不足以承载每字符 %d 位" % (len(charset), width))
    idx = {c: i for i, c in enumerate(charset)}
    bits: list[int] = []
    for ch in chars:
        v = idx.get(ch)
        if v is None:
            continue
        for k in range(width - 1, -1, -1):
            bits.append((v >> k) & 1)
    return bits


def decode(text: str, charset: str | None = None, bits_per_char: int = 2,
           byte_order: str = "big", encoding: str = "utf-8",
           limit: int | None = None) -> bytes:
    """把文本里的不可见字符还原成字节。"""
    cs = charset or DEFAULT_CHARS
    bits = _bits_from_chars(extract(text, cs), cs, bits_per_char)
    n = len(bits) // 8 * 8
    out = bytearray()
    for i in range(0, n, 8):
        byte = 0
        chunk = bits[i:i + 8]
        if byte_order == "little":
            chunk = list(reversed(chunk))
        for b in chunk:
            byte = (byte << 1) | b
        out.append(byte)
        if limit and len(out) >= int(limit):
            break
    return bytes(out)


def encode(data: bytes | str, charset: str | None = None, bits_per_char: int = 2,
           byte_order: str = "big", encoding: str = "utf-8") -> str:
    """把字节/字符串编成不可见字符串（与 decode 对称，用于构造请求体）。"""
    cs = charset or DEFAULT_CHARS
    raw = data.encode(encoding) if isinstance(data, str) else bytes(data)
    width = max(1, int(bits_per_char))
    # 必须按**连续位流**切分：8 位/字节不能整除 3，按字节分组会丢掉尾部 2 位
    # （实测 bits_per_char=3 时往返不一致，正是这个原因）。
    bits: list[int] = []
    for byte in raw:
        chunk = [(byte >> (7 - i)) & 1 for i in range(8)]
        if byte_order == "little":
            chunk = list(reversed(chunk))
        bits.extend(chunk)
    out: list[str] = []
    for k in range(0, len(bits), width):
        group = bits[k:k + width]
        while len(group) < width:      # 末组补 0，decode 侧按位截断即可还原
            group.append(0)
        v = 0
        for b in group:
            v = (v << 1) | b
        out.append(cs[v % len(cs)])
    return "".join(out)


def try_decodings(text: str, charset: str | None = None,
                  bits_per_char_options=(2, 1, 3, 4),
                  byte_order_options=("big", "little")) -> list[dict]:
    """候选解码：把常见参数组合都试一遍，返回可打印的结果（供规则挑/人工判断）。

    零宽编码没有统一标准，参数组合有限，全试一遍比猜快。
    """
    results: list[dict] = []
    for bpc in bits_per_char_options:
        for order in byte_order_options:
            try:
                raw = decode(text, charset=charset, bits_per_char=bpc, byte_order=order)
            except (ValueError, IndexError):
                continue
            if not raw:
                continue
            printable = sum(1 for b in raw[:400] if 32 <= b < 127 or b >= 0xC0) / max(1, min(len(raw), 400))
            results.append({
                "bits_per_char": bpc, "byte_order": order,
                "printable_ratio": round(printable, 3),
                "bytes_len": len(raw),
                "preview": raw[:80].decode("utf-8", "replace"),
                "base64_preview": base64.b64encode(raw[:40]).decode(),
            })
    results.sort(key=lambda r: (-r["printable_ratio"], r["bytes_len"]))
    return results
