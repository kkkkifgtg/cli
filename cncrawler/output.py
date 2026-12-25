"""三轨落盘：结构化 Markdown + 元数据 JSON + 原始 HTML，落到 F:\\date\\爬虫数据。

md 全文（超链接/图片/图注完整保留）；json 元数据（canonical 主键、CMS 指纹等）；
raw HTML 为服务器原始响应（可回放校对，不依赖联网还原）。可选图片镜像到本地。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime
from pathlib import Path

from loguru import logger

from .extract import Article

OUTPUT_ROOT = Path(r"F:\date\爬虫数据")

# Windows 文件名禁用字符 + 全部控制字符（\t 漏网会导致 Errno 22：
# mrdx.cn 的 <title> 带制表符促销尾巴「新华每日电讯 \t\t\t-微报纸-…」实测触发）
INVALID_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f\u200b-\u200f\ufeff]')
IMG_MD_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)]+)\)")
LARK_MEDIA_RE = re.compile(r"!\[([^\]]*)\]\(feishu-media://([^)]+)\)")


def _download_lark_media(token: str, img_dir: Path) -> str | None:
    """经飞书官方接口下载文档内图片（docs:document.media:download 权限）。

    lark-cli 限制 --output 只能落在工作目录内，故以 img_dir 为子进程 CWD。
    """
    import subprocess
    import shutil
    exe = shutil.which("lark-cli")
    if not exe:
        return None
    img_dir.mkdir(parents=True, exist_ok=True)
    name = f"feishu-{hashlib.md5(token.encode()).hexdigest()[:12]}"
    try:
        proc = subprocess.run(
            [exe, "docs", "+media-download", "--token", token,
             "--output", name, "--overwrite"],
            capture_output=True, text=True, timeout=120, encoding="utf-8",
            errors="replace", cwd=str(img_dir),
        )
        if proc.returncode == 0:
            made = sorted(img_dir.glob(name + "*"))
            if made:
                return made[0].name
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def sanitize_filename(title: str, limit: int = 80) -> str:
    name = INVALID_FILENAME.sub(" ", title)
    name = re.sub(r"\s+", " ", name).strip().rstrip(".")
    return name[:limit].strip().rstrip(".") or "无标题"


def ensure_root() -> Path:
    """根目录必须用中文名创建成功，否则按用户要求放弃操作。"""
    try:
        OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
        probe = OUTPUT_ROOT / "探针_中文验证"
        probe.mkdir(exist_ok=True)
        probe.rmdir()
    except (OSError, UnicodeError) as e:
        raise SystemExit(
            f"[放弃操作] 无法在 F:\\date 下创建中文文件夹「爬虫数据」：{e}\n"
            "用户要求：无法使用中文文件夹名时放弃该操作。"
        )
    return OUTPUT_ROOT


# 落盘去重索引：每个「站点/日期」目录在本进程内只扫一次 json，之后增删走内存。
# 早先每篇 save 都 glob 全目录并逐个 parse，同目录第 n 篇要读 n 个 json
# （1000 篇≈50 万次读放大），是批量抓取随规模变慢的主因。
_INDEX_LOCK = threading.RLock()   # _already_fetched 持锁再调 _site_index
_INDEX: dict[Path, set[str]] = {}


def _site_index(site_dir: Path) -> set[str]:
    idx = _INDEX.get(site_dir)
    if idx is not None:
        return idx
    # 扫描不持锁：首篇扫描可能要读几百个 json，持锁会把其它 worker 一起堵住。
    scanned: set[str] = set()
    for jf in site_dir.glob("*.json"):
        try:
            meta = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for key in (meta.get("url"), meta.get("canonical")):
            if key:
                scanned.add(key)
    with _INDEX_LOCK:
        idx = _INDEX.get(site_dir)
        if idx is None:
            idx = set()
            _INDEX[site_dir] = idx
        idx |= scanned  # 合并而不是覆盖：扫描期间别的线程可能已 _remember 新条目
        return idx


def _remember(site_dir: Path, *keys: str) -> None:
    with _INDEX_LOCK:
        idx = _INDEX.setdefault(site_dir, set())
        for key in keys:
            if key:
                idx.add(key)


def _already_fetched(site_dir: Path, url: str, canonical: str = "") -> bool:
    keys = {u for u in (url, canonical) if u}
    if not keys:
        return False
    return bool(keys & _site_index(site_dir))


def _mirror_images(md_text: str, site_dir: Path) -> str:
    """把 md 内的远程图片下载到本地「图片/」目录并改写为相对路径。"""
    img_dir = site_dir / "图片"
    seen: dict[str, str] = {}

    def _fetch(url: str) -> str | None:
        if url in seen:
            return seen[url]
        prefix = hashlib.md5(url.encode()).hexdigest()[:12]
        if img_dir.exists():  # 跨文章复用：同 URL 已镜像过就不再下载（早先每篇重下）
            for exist in img_dir.glob(prefix + ".*"):
                rel = f"图片/{exist.name}"
                seen[url] = rel
                return rel
        try:
            from webcore.http import session
            from webcore.reliability import rate_limit
            rate_limit(url)
            resp = session().get(url, timeout=(3, 30))
            resp.raise_for_status()
            ext = (resp.headers.get("Content-Type", "image/jpeg").split("/")[-1]
                   .split(";")[0].replace("jpeg", "jpg")) or "jpg"
            name = prefix + "." + ext[:4]
            img_dir.mkdir(parents=True, exist_ok=True)
            (img_dir / name).write_bytes(resp.content)
            rel = f"图片/{name}"
        except Exception as e:
            logger.warning("[镜像失败] {}：{}", url, e)
            rel = url  # 下载失败保留远程地址
        seen[url] = rel
        return rel

    def _sub(m: re.Match) -> str:
        return f"![{m.group(1)}]({_fetch(m.group(2))})"

    md_text = IMG_MD_RE.sub(_sub, md_text)

    def _lark_sub(m: re.Match) -> str:
        name = _download_lark_media(m.group(2), img_dir)
        rel = f"图片/{name}" if name else m.group(2)  # 失败保留 token 占位
        return f"![{m.group(1)}]({rel})"

    md_text = LARK_MEDIA_RE.sub(_lark_sub, md_text)
    return md_text


def save(article: Article, root: Path, dedup: bool = True,
         raw_html: str | None = None, mirror_images: bool = False) -> tuple[Path, Path] | None:
    now = datetime.now()
    site_dir = root / article.site_name / now.strftime("%Y-%m-%d")
    site_dir.mkdir(parents=True, exist_ok=True)

    if dedup and _already_fetched(site_dir, article.url, article.canonical):
        print(f"  [跳过] 已抓取过：{article.url}")
        return None

    stem = f"{now.strftime('%H%M%S')}-{sanitize_filename(article.title)}"
    # 同秒抓到的同题页面（排行榜 p1/p2… 标题都是「网站排行榜」）会撞名互相覆盖，
    # 实测确实丢过一整页；撞名时追加序号，保证三轨文件不丢。
    seq = 1
    while (site_dir / f"{stem}.md").exists():
        stem = f"{now.strftime('%H%M%S')}-{sanitize_filename(article.title)}-{seq}"
        seq += 1
    md_path = site_dir / f"{stem}.md"
    json_path = site_dir / f"{stem}.json"
    html_path = site_dir / f"{stem}.html"

    if mirror_images:
        article.text = _mirror_images(article.text, site_dir)

    sections = [article.text]
    if article.sidebar_md:  # 侧栏独立附带块
        sections.append("---\n\n## 附：侧栏\n\n" + article.sidebar_md)
    header = (
        f"# {article.title}\n\n"
        f"- 来源：{article.site_name}\n"
        f"- 链接：{article.url}\n"
        + (f"- Canonical：{article.canonical}\n" if article.canonical else "")
        + (f"- Shortlink：{article.shortlink}\n" if article.shortlink else "")
        + f"- 发布时间：{article.publish_time or '未识别'}\n"
        f"- 抓取时间：{now.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"- 抓取方式：{article.method}\n"
        f"- 正文长度：{article.kept_len} 字符（页面总文本 {article.total_len}）\n"
        + (f"- CMS 指纹：{article.generator}\n" if article.generator else "")
        + "\n---\n\n" + "\n".join(sections) + "\n"
    )
    md_path.write_text(header, encoding="utf-8")

    if raw_html:  # 三轨：原始 HTML 可回放，后续还原/校对不依赖联网
        html_path.write_text(raw_html, encoding="utf-8", errors="replace")

    meta = {
        "url": article.url,
        "canonical": article.canonical,
        "shortlink": article.shortlink,
        "title": article.title,
        "site": article.site_name,
        "publish_time": article.publish_time,
        "fetched_at": now.isoformat(timespec="seconds"),
        "method": article.method,
        "status": article.status,
        "total_text_len": article.total_len,
        "kept_text_len": article.kept_len,
        "generator": article.generator,
        "http_status": article.http_status,
        "raw_len": article.raw_len,
        "blocked": article.blocked,
        "fail_reason": article.reason(),
        "markdown_file": md_path.name,
        "raw_html_file": html_path.name if raw_html else None,
    }
    json_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _remember(site_dir, article.url, article.canonical)   # 本进程后续去重不必再扫盘
    return md_path, json_path
