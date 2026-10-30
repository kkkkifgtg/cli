"""PDF 正文提取：把"正文在附件里"的页面接回可读文本。

不少站点把页面上只放简介、正文以 PDF 附件挂出（教育类资源站尤其常见）。
本模块只做通用 PDF 取字，不涉及任何站点的访问控制。
依赖 PyMuPDF(fitz)，缺失时退回 pypdf。
"""
from __future__ import annotations

import re
from pathlib import Path


class PdfError(RuntimeError):
    pass


def _clean(text: str) -> str:
    # 去掉孤立控制字符与多余空行；中文 PDF 常见水印式重复行也在这里归一
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    lines = [ln.rstrip() for ln in text.split("\n")]
    out: list[str] = []
    for ln in lines:
        if ln.strip() == "" and out and out[-1].strip() == "":
            continue          # 连续空行压成一行
        out.append(ln)
    return "\n".join(out).strip()


def extract(source: str | Path, *, pages: tuple[int, int] | None = None,
            password: str | None = None) -> dict:
    """提取 PDF 文本。source 可为本地路径或 http(s) URL。

    返回 {text, page_count, engine, info}
    """
    src = str(source)
    if src.startswith(("http://", "https://")):
        from webcore.http import NET_ERRORS, generic_request
        try:
            status, body, headers, _ = generic_request("GET", src, kind="detail")
        except NET_ERRORS as e:
            raise PdfError("PDF 下载失败：" + repr(e)) from e
        if status >= 400:
            raise PdfError("PDF 下载失败：HTTP " + str(status))
        from webcore.http import text_to_body
        raw = text_to_body(body)
    else:
        p = Path(src)
        if not p.exists():
            raise PdfError("PDF 文件不存在：" + src)
        raw = p.read_bytes()

    engine = "pymupdf"
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(stream=raw, filetype="pdf")
        if doc.needs_pass and password:
            doc.authenticate(password)
        start, end = (pages if pages else (0, doc.page_count))
        start = max(0, int(start))
        end = min(doc.page_count, int(end))
        chunks: list[str] = []
        for i in range(start, end):
            chunks.append(doc[i].get_text("text"))
        info = doc.metadata or {}
        count = doc.page_count
        doc.close()
        return {"text": _clean("\n".join(chunks)), "page_count": count,
                "engine": engine, "info": info}
    except ImportError:
        engine = "pypdf"
    except Exception as e:
        raise PdfError("PDF 解析失败（PyMuPDF）：" + str(e)[:200]) from e

    try:
        from pypdf import PdfReader
    except ImportError:
        from PyPDF2 import PdfReader  # 兼容旧名
        engine = "PyPDF2"
    try:
        reader = PdfReader(raw if isinstance(raw, (bytes, bytearray)) else str(raw))
        if getattr(reader, "is_encrypted", False) and password:
            reader.decrypt(password)
        chunks = []
        for pg in reader.pages:
            chunks.append(pg.extract_text() or "")
        return {"text": _clean("\n".join(chunks)),
                "page_count": len(reader.pages), "engine": engine,
                "info": (reader.metadata or {})}
    except Exception as e:
        raise PdfError("PDF 解析失败（pypdf）：" + str(e)[:200]) from e


def extract_links(html: str, base_url: str = "") -> list[str]:
    """从页面里找 PDF 直链（绝对化）。正文在附件的站点靠这个发现入口。"""
    from urllib.parse import urljoin
    out: list[str] = []
    for m in re.finditer(r"""href=["']([^"']+\.pdf(?:[?#][^"']*)?)["']""", html or "", re.I):
        u = urljoin(base_url, m.group(1))
        if u not in out:
            out.append(u)
    return out
