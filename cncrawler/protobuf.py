"""Protobuf 编解码（无依赖，schema 驱动）：把 .proto 当**规则数据**，代码只做通用解析。

现实里越来越多的接口不吃 JSON 而是 protobuf 二进制；这里的实现只做两件事：
  1. 解析 .proto 的 message 定义（字段号 → 字段名/类型/repeated）；
  2. 按 schema 编码/解码二进制。
schema 放哪里由规则决定（RULE/_vendor/<站点>/xxx.proto），代码里不出现任何站点知识。
"""
from __future__ import annotations

import re
import struct
from pathlib import Path

WIRE_VARINT = 0
WIRE_64BIT = 1
WIRE_LEN = 2
WIRE_32BIT = 5


class ProtoError(ValueError):
    pass


def parse_proto(text: str) -> dict[str, dict[str, dict]]:
    """解析 .proto 文本 → {message 名: {字段名: {num, type, repeated}}}。"""
    text = re.sub(r"//[^\n]*", "", text)
    text = re.sub(r"/\*[\s\S]*?\*/", "", text)
    messages: dict[str, dict[str, dict]] = {}
    for m in re.finditer(r"message\s+(\w+)\s*\{([^{}]*)\}", text):
        name, body = m.group(1), m.group(2)
        fields: dict[str, dict] = {}
        for fm in re.finditer(r"(repeated\s+)?([\w.]+)\s+(\w+)\s*=\s*(\d+)\s*;", body):
            repeated, ftype, fname, num = fm.group(1) is not None, fm.group(2), fm.group(3), int(fm.group(4))
            # 保留原样大小写：同时要能匹配标量类型名（int32）与嵌套 message 名（Item），
            # 一律 lower 会让 "Item" 变成 "item"，嵌套解码永远匹配不上。
            fields[fname] = {"num": num, "type": ftype, "repeated": repeated,
                             "scalar": ftype.lower()}
        messages[name] = fields
    if not messages:
        raise ProtoError("没解析出任何 message 定义（请确认为 .proto 文本）")
    return messages


def _load_schema(source: str | Path, message: str) -> dict[str, dict]:
    """source 既可以是 .proto 文件路径，也可以是 .proto 文本本身。"""
    p = Path(source)
    text = p.read_text(encoding="utf-8") if p.exists() else str(source)
    messages = parse_proto(text)
    if message not in messages:
        raise ProtoError("schema 里没有 message " + message + "（已有：" + "、".join(messages) + "）")
    return messages[message]


def _find_message(messages: dict, name: str) -> str | None:
    """按名字找 message（大小写不敏感）：.proto 里是 Item，比较时可能是 item。"""
    if not name:
        return None
    for k in messages:
        if k.lower() == str(name).lower():
            return k
    return None


def _varint(value: int) -> bytes:
    out = b""
    v = int(value)
    while True:
        b = v & 0x7F
        v >>= 7
        out += bytes([b | (0x80 if v else 0)])
        if not v:
            return out


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf):
            raise ProtoError("varint 越界")
        b = buf[i]
        result |= (b & 0x7F) << shift
        i += 1
        if not b & 0x80:
            return result, i
        shift += 7


def encode(source: str | Path, message: str, data: dict) -> bytes:
    """按 schema 把 dict 编成 protobuf 二进制（未知键忽略，空值跳过）。"""
    schema = _load_schema(source, message)
    by_name = {k: v for k, v in schema.items()}
    out = b""
    for key, value in (data or {}).items():
        spec = by_name.get(key)
        if spec is None or value is None or value == "":
            continue
        vals = value if (spec["repeated"] and isinstance(value, list)) else [value]
        for v in vals:
            num, ftype = spec["num"], spec.get("scalar") or spec["type"].lower()
            if ftype in ("int32", "int64", "uint32", "uint64", "bool", "enum"):
                v = int(v) if not isinstance(v, bool) else int(v)
                if v < 0:                      # int32/int64 负数按 64 位补码编码
                    v &= (1 << 64) - 1
                out += _varint(num << 3 | WIRE_VARINT) + _varint(v)
            elif ftype in ("string", "bytes"):
                raw = str(v).encode("utf-8")
                out += _varint(num << 3 | WIRE_LEN) + _varint(len(raw)) + raw
            elif ftype in ("double", "fixed64", "sfixed64"):
                out += _varint(num << 3 | WIRE_64BIT) + struct.pack("<d", float(v))
            elif ftype in ("float", "fixed32", "sfixed32"):
                out += _varint(num << 3 | WIRE_32BIT) + struct.pack("<f", float(v))
            else:  # 嵌套 message：调用方给已编码字节
                raw = v if isinstance(v, (bytes, bytearray)) else str(v).encode()
                out += _varint(num << 3 | WIRE_LEN) + _varint(len(raw)) + raw
    return out


def decode(source: str | Path, message: str, raw: bytes, _messages: dict | None = None) -> dict:
    """按 schema 把 protobuf 二进制解成 dict（repeated 归并为列表）。

    嵌套 message 字段会**按类型递归解码**（schema 里同名字段即视为嵌套 message 类型）；
    否则调用方拿到的是裸字节，repeated 嵌套就只剩 b'\x08\x01\x10*' 这种片段。
    """
    p = Path(source)
    text = p.read_text(encoding="utf-8") if p.exists() else str(source)
    messages = _messages or parse_proto(text)
    schema = messages.get(message)
    if schema is None:
        raise ProtoError("schema 里没有 message " + message + "（已有：" + "、".join(messages) + "）")
    by_num = {v["num"]: (k, v) for k, v in schema.items()}
    out: dict = {}
    i = 0
    while i < len(raw):
        tag, i = _read_varint(raw, i)
        num, wire = tag >> 3, tag & 0x7
        spec_pair = by_num.get(num)
        if wire == WIRE_VARINT:
            value, i = _read_varint(raw, i)
            stype = (spec_pair[1].get("scalar") if spec_pair else "") or ""
            if spec_pair and stype in ("int32", "int64", "uint32", "uint64", "bool"):
                if stype in ("int32", "int64") and value >= (1 << 63):
                    value -= (1 << 64)
        elif wire == WIRE_LEN:
            ln, i = _read_varint(raw, i)
            chunk = raw[i:i + ln]
            i += ln
            ftype = (spec_pair[1].get("type") if spec_pair else "") or ""
            nested = _find_message(messages, ftype)
            if ftype.lower() in ("string", "bytes"):
                value = chunk.decode("utf-8", "replace") if ftype.lower() == "string" else chunk
            elif nested:                 # 嵌套 message：递归解码
                value = decode(text, nested, chunk, messages)
            else:
                value = chunk
        elif wire == WIRE_64BIT:
            value = struct.unpack("<d", raw[i:i + 8])[0]
            i += 8
        elif wire == WIRE_32BIT:
            value = struct.unpack("<f", raw[i:i + 4])[0]
            i += 4
        else:
            raise ProtoError("不支持的 wire type " + str(wire))
        key = spec_pair[0] if spec_pair else ("field_" + str(num))
        repeated = bool(spec_pair and spec_pair[1]["repeated"])
        if repeated:
            out.setdefault(key, []).append(value)
        else:
            out[key] = value
    return out
