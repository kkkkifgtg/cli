"""正文提取：sources.yaml 配置驱动 + 站点预处理钩子 + 通用最大文本块启发式。

路线 2（2026-10-05 用户决策）：输出结构化 Markdown——
  1. 通用通道先拆 nav/header/footer/aside 与菜单簇，再挑容器（修 UN 页导航混入正文缺陷）
  2. DOM→Markdown 转换器保留标题层级/图片/引用块/列表，超链接全部还原为 [文字](绝对地址)
适配器细节来源：WechatSogou（微信）、micro-scraper（百科）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse

import yaml
from bs4 import BeautifulSoup, Comment, Declaration, Doctype, NavigableString, ProcessingInstruction, Tag

from webcore.http import Fetched, is_text_payload

_HERE = Path(__file__).parent


class _StrictLoader(yaml.SafeLoader):
    """检测 YAML 重复键：yaml 默认静默「后者覆盖前者」，实测手写 jjwxc(jjwxc.net) 被
    批量生成的 jjwxc(jjwxc.com) 顶掉，规则无声消失、抓取又回落未知来源。"""


def _check_duplicate_keys(loader, node, deep=False):
    dup = {}
    for key_node, _ in node.value:
        k = loader.construct_object(key_node, deep=True)
        if k in dup:
            dup[k] += 1
        else:
            dup[k] = 1
    bad = [k for k, c in dup.items() if c > 1]
    if bad:
        raise ValueError(
            f"站点规则存在重复键 {bad}：YAML 会静默覆盖前者导致规则丢失，"
            "请改成不同键名（如按域名后缀区分）")
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _check_duplicate_keys)


def load_registry() -> dict:
    """内置 sources.yaml + 用户覆盖 config/sources.user.yaml，并做配置自检。"""
    with open(_HERE / "sources.yaml", encoding="utf-8") as f:
        reg = yaml.load(f, Loader=_StrictLoader)
    user = _HERE.parent / "config" / "sources.user.yaml"
    if user.exists():
        with open(user, encoding="utf-8") as f:
            override = yaml.load(f, Loader=_StrictLoader) or {}
        reg.setdefault("sources", {}).update(override.get("sources", {}))

    # 同名站点会共用 F:\date\爬虫数据\<站点名> 落盘目录，抓多了无法区分来源
    seen: dict[str, str] = {}
    for key, cfg in reg.get("sources", {}).items():
        containers = cfg.get("containers")
        if isinstance(containers, str):
            raise ValueError(f"站点 {key} 的 containers 必须是列表，当前是裸字符串 "
                             f"{containers!r}（会被逐字符当成 CSS 选择器）")
        name = str(cfg.get("name", "")).strip()
        if name in seen:
            raise ValueError(f"站点名重复：{key} 与 {seen[name]} 都叫「{name}」，"
                             "同名会共用落盘目录，请区分命名")
        seen[name] = key
    return reg


REG = load_registry()


@dataclass
class Article:
    url: str
    site_name: str
    title: str
    publish_time: str
    text: str  # 结构化 Markdown（含超链接/图片占位）
    method: str
    total_len: int
    kept_len: int
    canonical: str = ""       # 页面声明的主 URL（去重主键），原 URL 作 shortlink 别名
    shortlink: str = ""
    generator: str = ""       # X-Generator / X-Drupal-Cache 等 CMS 指纹
    sidebar_md: str = ""      # 侧栏区域独立附带块（如 UN 页「日常议题」）
    http_status: int = 0      # 响应码（0 = 连请求都没发成，如 DNS/超时）
    raw_len: int = 0          # 响应原文长度，用于区分"空响应"与"短正文"
    blocked: str = ""         # 命中的拦截页特征词（空 = 未命中）

    @property
    def ok(self) -> bool:
        # http_status=0 表示"请求都没发成"（DNS/连接失败/证书错误）：此时正文是
        # 错误说明文本，长度可能超过 200 字符，绝不能因此判成功（退出码会骗人）。
        return self.http_status != 0 and self.kept_len >= 200 and not self.blocked

    @property
    def status(self) -> str:
        if self.blocked:
            return "shell"
        if self.kept_len < 200:
            return "shell"
        if self.kept_len < 500:
            return "short"  # 视频新闻等正文本就短小的条目
        return "ok"

    def reason(self) -> str:
        """失败归因：把"到底哪儿坏了"如实说清，而不是一律甩给"疑似壳页/反爬"。"""
        if not self.blocked and self.kept_len >= 200:
            return ""
        # 拦截页优先于状态码：403 往往正是 WAF 给的，先说"命中了哪个拦截特征"
        # 比只说"HTTP 403"更能指向真因。
        if self.blocked:
            return f"命中拦截页特征「{self.blocked}」（WAF / 验证码 / 风控）"
        if self.http_status == 0:
            return "请求未发出（DNS 解析失败 / 连接超时 / 证书错误）"
        if self.http_status >= 400:
            return f"HTTP {self.http_status}（服务端拒绝或地址不存在）"
        if not self.raw_len:
            return "响应为空（服务端未返回内容）"
        return "正文过短（可能是壳页，也可能是列表/导航页）"


# ---------- 站点预处理钩子（sources.yaml 的 preprocess 字段按名调用） ----------

def _pre_wechat(soup: BeautifulSoup) -> None:
    """微信：删内嵌音视频组件、修图片懒加载（WechatSogou 移植）。"""
    for tag in soup.select("qqmusic, mpvoice, svg, mp-common-videosnap"):
        tag.decompose()
    for img in soup.select("img[data-src]"):
        img["src"] = img["data-src"]


def _pre_baike(soup: BeautifulSoup) -> None:
    """百科：先删噪声节点，再重组（micro-scraper 思路）。"""
    for tag in soup.select("sup, [class*='tashuo'], [class*='recommend'], [class*='card'], "
                           "[class*='edit'], [class*='share'], .before-content, [class*='tag']"):
        tag.decompose()


PREPROCESS = {"wechat": _pre_wechat, "baike": _pre_baike}


def _pre_feishu(soup: BeautifulSoup) -> None:
    """飞书：提及文档块转普通 <a>（保留站内跳转），其余交给容器/噪声层处理。"""
    for m in soup.select(".mention-doc"):
        a = soup.new_tag("a")
        token = m.get("data-doc-token") or ""
        if token:
            a["href"] = f"https://my.feishu.cn/wiki/{token}"
        a.string = m.get_text(" ", strip=True)
        m.replace_with(a)


PREPROCESS["feishu"] = _pre_feishu


# 拦截页（WAF / 风控 / 人机校验 / 错误页）的通用特征词。命中即判失败，
# 不再靠"正文够不够长"这种间接判据：实测 WAF 拦截页有 849 字符，长度判据放它过去。
# 通用规则，不含站点字面量；站点特异的可经 sources.yaml 的 block_markers 追加。
BLOCK_MARKERS_DEFAULT: tuple[str, ...] = (
    "WAF拦截页面", "WAF 拦截", "您的请求已中断",
    "访问异常", "请输入验证码", "安全验证", "人机验证", "环境异常",
    "Access Denied", "Forbidden", "请求过于频繁",
    "Just a moment", "Attention Required", "cloudflare",
    "页面不存在", "404 Not Found", "Domain Not Found",
)


def _block_markers(cfg: dict | None = None) -> tuple[str, ...]:
    extra = tuple(str(m) for m in ((cfg or {}).get("block_markers") or []))
    return extra + BLOCK_MARKERS_DEFAULT


def _detect_block_page(html: str, cfg: dict | None = None,
                       text: str | None = None) -> str:
    """返回命中的拦截特征词（空串 = 不是拦截页）。

    只看可见文本与 title/head，避免误伤正文里恰好出现这些词的正常文章：
    先剥掉 script/style，再在纯文本上匹配。

    `text` 可由调用方传入（已在主 soup 上算好的 title+可见文本）：
    早先这里为同一份 HTML 再建一个 BeautifulSoup，一页解析两遍。
    """
    raw = html or ""
    if not raw:
        return ""
    if text is None:
        try:
            soup = BeautifulSoup(raw, "html.parser")
            text = " ".join(filter(None, [
                (soup.title.get_text(" ", strip=True) if soup.title else ""),
                soup.get_text(" ", strip=True)[:4000],
            ]))
        except Exception:
            text = raw[:4000]
    for m in _block_markers(cfg):
        if m and m in text:
            return m
    return ""


def _match_domain(host: str, domain: str) -> bool:
    """域名匹配：只做精确后缀匹配（host == domain 或 host 以 ".domain" 结尾）。

    早先还带一条 "domain 是 host 子串" 的兜底：任何子串巧合都会把无关主机判成该站，
    站点名、正文容器、引擎策略全部套错（实测某博客因域名含别家站点名被落成别家媒体
    并整篇走浏览器）。域名匹配必须是后缀级的，不是子串级的。
    """
    host = (host or "").lower()
    domain = (domain or "").lower()
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


_SOURCES_SORTED: list | None = None


def _sorted_sources() -> list:
    """按域名长度排序（更长=更具体），确保细粒度规则优先于粗粒度规则。

    排序结果进程内只算一次：早先每次 `site_cfg_for` 都重排 30+ 站点、
    对每条 URL 跑 3 万次 lambda（30 页实测 0.08s）。REG 在导入时冻结，重排无意义。
    """
    global _SOURCES_SORTED
    if _SOURCES_SORTED is None:
        items = list(REG["sources"].items())
        items.sort(key=lambda x: max((len(d) for d in x[1].get("domains", [])), default=0), reverse=True)
        _SOURCES_SORTED = items
    return _SOURCES_SORTED


def site_cfg_for(url: str) -> dict:
    """供 fetch 层查询引擎策略（engine/scroll/accept_language）。"""
    host = urlparse(url).netloc.lower()
    for _, cfg in _sorted_sources():
        if any(_match_domain(host, d) for d in cfg.get("domains", [])):
            return cfg
    return {}

# ---------- 广告清洗（行级/节点级） ----------

AD_CLASS_RE = re.compile(r"(?:^|[-_])(ad|ads|advert|advertisement|banner|sponsor|promotion|promo|popup|float-ad|a2a)(?:[-_]|$)", re.I)
AD_LINE_RE = re.compile(r"^(广告|推广|相关推荐|为您推荐|热门推荐|广告位|赞助商内容|责任声明)\s*[:：]?\s*$")

# 结构修剪：CMS 菜单/面包屑/侧栏 class 簇（UN 页缺陷的修复）
STRUCT_CLASS_RE = re.compile(r"(?:^|[-_])(menu|breadcrumb|sidebar|side-nav|subnav|language-switch|share)(?:[-_]|$)", re.I)

# 布局修饰词：「侧栏」这一族与结构词恰好重叠，但它们是版面状态标记，不是侧栏容器。
# 主题会把 `has-sidebar` / `with-sidebar` 挂在**整页内容容器**上（VitePress 的
# div.VPContent、各类 layout-with-sidebar），一并修剪会把正文整块删掉——
# 实测一篇 2437 字符的文档修剪后只剩 29 字符标题。
LAYOUT_FLAG_RE = re.compile(r"^(has|with|no|is|without|show|hide|enable|disable)[-_]", re.I)
STRUCT_WORDS = ("sidebar", "side-nav", "subnav", "breadcrumb", "language-switch",
                "menu", "nav")


def _clean_ads(soup: BeautifulSoup) -> None:
    ad_match = lambda v: bool(v) and bool(AD_CLASS_RE.search(v))  # bs4 会传入 None
    struct_match = lambda v: bool(v) and bool(STRUCT_CLASS_RE.search(v))
    for node in soup.find_all(attrs={"class": ad_match}):
        node.decompose()
    for node in soup.find_all(attrs={"id": ad_match}):
        node.decompose()


def _is_structure_class(value) -> bool:
    """class/id 是"导航骨架节点"，还是"带侧栏的整页版式容器"？

    判据（逐 token，因为 class 属性本身就是空格分隔的列表）：
      1. token 需含结构词（sidebar/menu/nav/breadcrumb/subnav/share…）；
      2. 但以布局修饰词开头的 token 不算容器本身，只算版式状态
         （has-sidebar / with-sidebar / no-sidebar / is-sidebar-open）；
      3. 允许驼峰组件名（VPSidebar、VPNavBarMenu）——渲染框架常这么命名。
    """
    if not value:
        return False
    if isinstance(value, (list, tuple)):
        text = " ".join(str(v) for v in value)
    else:
        text = str(value)
    for token in text.split():
        low = token.lower()
        if not any(w in low for w in STRUCT_WORDS):
            continue
        if LAYOUT_FLAG_RE.match(low):
            continue          # 版式状态标记，容器本身不是侧栏
        return True
    return False


def _trim_structure(soup: BeautifulSoup) -> None:
    """拆掉页面级导航骨架：nav/header/footer/aside 与菜单/面包屑/侧栏簇。

    删的是"导航与侧栏节点"，不是"带侧栏的版式容器"：后者一旦被删，正文会整块
    消失（见 _is_structure_class 的实测记录）。
    """
    for node in soup.find_all(["nav", "header", "footer", "aside", "script", "style", "noscript"]):
        node.decompose()
    for attr in ("class", "id"):
        for node in soup.find_all(attrs={attr: _is_structure_class}):
            node.decompose()


# ---------- 匹配 ----------

def site_for(url: str) -> tuple[str, list[str], str | None]:
    host = urlparse(url).netloc.lower()
    for _, cfg in _sorted_sources():
        if any(_match_domain(host, d) for d in cfg.get("domains", [])):
            return cfg["name"], cfg.get("containers", []), cfg.get("preprocess")
    g = REG["generic"]
    return g["name"], g["containers"], None


def _pick_container(soup: BeautifulSoup, selectors: list[str]) -> BeautifulSoup:
    if isinstance(selectors, str):   # 配置误写裸字符串时，避免被逐字符当成选择器
        selectors = [selectors]
    best, best_len = None, 0
    for sel in selectors:
        try:
            nodes = soup.select(sel)[:3]
        except Exception:  # 用户自定义选择器可能非法
            continue
        for node in nodes:
            t = node.get_text(" ", strip=True)
            if len(t) > best_len:
                best, best_len = node, len(t)
    if best is not None and best_len >= 200:
        return best
    return soup


# ---------- DOM → 结构化 Markdown ----------

CJK = r"\u4e00-\u9fff\u3000-\u303f\uff00-\uffef"
_CJK_END = re.compile(rf"[{CJK}]$")
_CJK_START = re.compile(rf"^[{CJK}]")
TIME_RE = re.compile(r"(20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}[日]?\s*\d{1,2}:\d{2})")


class _MdWriter:
    """把正文容器转成 Markdown：链接/图片绝对化，标题层级/引用/列表保留。"""

    def __init__(self, base_url: str):
        self.base = base_url
        self.out: list[str] = []

    def _abs(self, href: str) -> str:
        try:
            return urljoin(self.base, href.strip())
        except ValueError:
            return href

    def _add_inline(self, text: str) -> None:
        # 中文相邻片段不加空格，避免把句子拆散
        if self.out and self.out[-1] and _CJK_END.search(self.out[-1]) and text and _CJK_START.match(text):
            self.out.append(text)
        else:
            self.out.append(" " + text if self.out and not self.out[-1].endswith("\n") else text)

    def _block(self, s: str) -> str:
        return "\n\n" + s.strip() + "\n\n"

    def convert(self, node) -> None:
        if isinstance(node, (Comment, Doctype, ProcessingInstruction, Declaration)):
            return  # HTML 注释/声明不进正文（UN 页泄漏的根因）
        if isinstance(node, NavigableString):
            t = re.sub(r"\s+", " ", str(node))
            if t.strip():
                self._add_inline(t.strip())
            return
        if not isinstance(node, Tag):
            return
        name = node.name.lower()
        if name in ("script", "style", "noscript", "nav", "header", "footer", "aside", "form", "button"):
            return
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = min(6, int(name[1]) + 1)  # 文档主标题已在 md 头，正文标题从 ## 起
            inner = self._grab(node)
            if inner.strip():
                self.out.append(self._block("#" * level + " " + inner.strip()))
        elif name == "p":
            inner = self._grab(node)
            if inner.strip():
                self.out.append(self._block(inner))
        elif name == "br":
            self.out.append("\n")
        elif name == "a":
            href = (node.get("href") or "").strip()
            inner = self._grab(node).strip()
            if not href or href.startswith(("javascript:", "#")) or not inner:
                self._add_inline(inner)
            else:
                self._add_inline(f"[{inner}]({self._abs(href)})")
        elif name == "img":
            src = (node.get("src") or node.get("data-src") or "").strip()
            if src and not src.startswith("data:"):
                self.out.append(self._block(f"![{node.get('alt', '').strip()}]({self._abs(src)})"))
        elif name in ("ul", "ol"):
            ordered = name == "ol"
            for i, li in enumerate(node.find_all("li", recursive=False), 1):
                marker = f"{i}. " if ordered else "- "
                self.out.append(self._block(marker + self._grab(li).strip()))
        elif name in ("figcaption",):
            inner = self._grab(node).strip()
            if inner:
                self.out.append(self._block(f"*{inner}*"))  # 图注紧跟图片，斜体
        elif name == "blockquote":
            inner = self._grab(node).strip()
            if inner:
                self.out.append(self._block("\n".join("> " + ln for ln in inner.splitlines())))
        elif name == "table":
            rows = []
            for tr in node.find_all("tr"):
                cells = [self._grab(c).strip().replace("\n", " ") for c in tr.find_all(["td", "th"])]
                if cells:
                    rows.append("| " + " | ".join(cells) + " |")
            if rows:
                self.out.append(self._block("\n".join(rows)))
        else:
            for child in node.children:
                self.convert(child)

    def _grab(self, node) -> str:
        w = type(self)(self.base)  # 子类写作者沿用同一实现，避免降级回基类
        for child in node.children:
            w.convert(child)
        return "".join(w.out)


# ---------- 秘塔AI搜索：html-report 静态报告专用写作者 ----------

_PLACEHOLDER_SRC = {"", "...", "..", "#", "javascript:;"}


class _MetasoWriter(_MdWriter):
    r"""秘塔报告版式：引文上标链接化、数据卡片列表化、表格补分隔行、占位图跳过。

    报告模板有两套主体（div.container / main），版式元素一致：
      span.citation > a.citation[title]      内联引文，编号即参考来源序号
      div.data-box / .data-grid > .data-item(.data-value/.data-label)
      div.highlight-box / .data-grid > .data-card(.label/.value/p)
      div.quote                              引文块
    引文还原为 [\[3\]](url "来源标题")，编号与标题同时进末尾「参考来源」。
    """

    def __init__(self, base_url: str, refs: dict[int, tuple[str, str]] | None = None):
        super().__init__(base_url)
        self.refs: dict[int, tuple[str, str]] = refs if refs is not None else {}

    def _grab(self, node) -> str:
        w = type(self)(self.base, self.refs)  # 父子写作者共享 refs，引文才能跨层汇总
        for child in node.children:
            w.convert(child)
        return "".join(w.out)

    def _inline_tight(self, text: str) -> None:
        """紧排行内片段：中文相邻不留空格（基类的补空格规则会把「97%」「[3]」拆开）。"""
        if not text:
            return
        prev = str(self.out[-1]) if self.out else ""
        if (not prev or prev.endswith("\n") or _CJK_END.search(prev)
                or _CJK_START.match(text) or text[0] in "，。；：、）》”’"):
            self.out.append(text)
        else:
            self.out.append(" " + text)

    def _citation(self, node) -> None:
        href = (node.get("href") or "").strip()
        label = node.get_text(" ", strip=True) or ""   # 报告里写成「[3]」，带方括号
        num = re.sub(r"\D", "", label)
        title = (node.get("title") or "").strip().replace('"', "'")
        if href and num:
            self.refs[int(num)] = (title or f"[{num}]", self._abs(href))
        if not (num or label):
            return
        if not href:  # 报告里确有 href 为空的引文，只保留编号
            self._inline_tight(label or f"[{num}]")
            return
        text = f"[{num}]" if num else label   # 编号去括号后只剩数字，外层加一对方括号即可
        text = f"{text}({self._abs(href)}" + (f' "{title}"' if title else "") + ")"
        self._inline_tight(text)

    def _card(self, node) -> None:
        def _txt(*selectors: str) -> str:
            for sel in selectors:
                el = node.select_one(sel)
                if el is not None:
                    t = el.get_text(" ", strip=True)
                    if t:
                        return t
            return ""
        # 模板 A：data-value 是短术语（调派 / 93.8%），data-label 是解释；术语在前。
        # 模板 B：label 是短术语，value 是数值。两者归一成「- **术语**：数值 —— 说明」。
        a_value, a_label = _txt(".data-value"), _txt(".data-label")
        term, value = (a_value, a_label) if (a_value or a_label) else (_txt(".label"), _txt(".value"))
        desc = " ".join(self._grab(p).strip() for p in node.find_all("p", recursive=False)).strip()
        if not (term or value):
            return
        line = "- " + (f"**{term}**" if term else "")
        if value:
            line += f"：{value}" if term else value
        if desc:
            line += " —— " + re.sub(r"\s+", " ", desc)
        prev = str(self.out[-1]) if self.out else ""
        if prev.strip().startswith("- "):
            self.out.append("\n" + line)   # 同一组卡片紧凑成一张列表
        else:
            self.out.append(self._block(line))

    def _blockquote(self, node) -> None:
        inner = self._grab(node).strip()
        if not inner:
            return
        inner = re.sub(r"\n{2,}", "\n\n", inner).strip()
        lines = [f"> {ln}" if ln.strip() else ">" for ln in inner.splitlines()]
        self.out.append(self._block("\n".join(lines)))

    def _table(self, node) -> None:
        rows = []
        for tr in node.find_all("tr"):
            cells = [self._grab(c).strip().replace("\n", " ") for c in tr.find_all(["td", "th"])]
            if cells:
                rows.append(cells)
        if not rows:
            return
        width = len(rows[0])
        out = ["| " + " | ".join(rows[0]) + " |",
               "| " + " | ".join(["---"] * width) + " |"]
        for row in rows[1:]:
            out.append("| " + " | ".join((row + [""] * width)[:width]) + " |")
        self.out.append(self._block("\n".join(out)))

    def _image(self, node) -> None:
        src = (node.get("src") or node.get("data-src") or "").strip()
        if src in _PLACEHOLDER_SRC or src.startswith("data:"):
            return  # 生图失败时报告写的是 <img src="...">
        alt = (node.get("alt") or "").strip()
        self.out.append(self._block(f"![{alt}]({self._abs(src)})"))

    def convert(self, node) -> None:
        if isinstance(node, Tag):
            name = node.name.lower()
            classes = {c for c in (node.get("class") or []) if isinstance(c, str)}
            if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                inner = self._grab(node).strip()   # 报告里 h2 就是章节标题，不再下沉一级
                if inner:
                    self.out.append(self._block("#" * min(6, int(name[1])) + " " + inner))
                return
            if name in ("b", "strong"):
                inner = self._grab(node).strip()
                if inner:
                    self._inline_tight(f"**{inner}**")
                return
            if name in ("i", "em"):
                inner = self._grab(node).strip()
                if inner:
                    self._inline_tight(f"*{inner}*")
                return
            if name == "a" and "citation" in classes:
                self._citation(node)
                return
            if name == "table":
                self._table(node)
                return
            if name == "img":
                self._image(node)
                return
            if classes & {"data-item", "data-card"}:
                self._card(node)
                return
            if classes & {"quote", "highlight-box"}:
                self._blockquote(node)
                return
            if classes & {"data-box", "data-grid"}:
                for child in node.children:
                    self.convert(child)
                return
        super().convert(node)


def _iso_to_local(value: str) -> str:
    if not value:
        return ""
    try:
        from datetime import datetime
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def _extract_metaso(fetched: Fetched, cfg: dict) -> Article:
    """html-report 静态报告 → Markdown（导语 + 分节正文 + 参考来源附录）。"""
    soup = BeautifulSoup(fetched.html, "html.parser")
    for tag in soup.select("script, style, noscript, nav, footer, iframe"):
        tag.decompose()  # nav 是目录锚点、footer 是站方落款，均不进正文
    header = soup.select_one("header")
    title = ""
    if header is not None:
        h1 = header.find("h1")
        title = h1.get_text(" ", strip=True) if h1 else ""
    title = title or _extract_title(soup)
    lede = ""
    if header is not None:
        p = header.find("p")
        lede = p.get_text(" ", strip=True) if p else ""
    root = soup.select_one("main") or soup.select_one("div.container") or soup.body or soup
    writer = _MetasoWriter(fetched.url)
    writer.convert(root)
    text = _finalize("".join(writer.out))
    if lede:
        text = f"*{lede}*\n\n{text}"
    if writer.refs:
        lines = ["## 参考来源", ""]
        for num in sorted(writer.refs):
            ref_title, ref_url = writer.refs[num]
            lines.append(f"- **[{num}]** {ref_title}：[链接]({ref_url})" if ref_title
                         else f"- **[{num}]** {ref_url}")
        text += "\n\n" + "\n".join(lines)
    meta = fetched.resp_meta or {}
    return Article(
        url=fetched.url, site_name=cfg.get("name", "秘塔AI搜索"), title=title,
        publish_time=_iso_to_local(meta.get("metaso_update_time", "")),
        text=text, method=fetched.method,
        total_len=len(soup.get_text(" ", strip=True)), kept_len=len(text),
        canonical=meta.get("metaso_report_url", ""),
    )


def _finalize(text: str) -> str:
    text = re.sub(r"[ \t\u3000]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------- 噪声裁剪（Markdown 安全：不做 CJK 碎行合并） ----------

def trim_noise_md(text: str, extra_head: list[str] | None = None,
                  extra_tail: list[str] | None = None) -> str:
    text = re.sub(r"(?m)^.*Skip to main content.*$\n?", "", text)  # 无障碍跳转链
    lines = text.split("\n")
    # 独立广告占位行；纯数字统计行仅当不是列表序号时剔除
    lines = [ln for ln in lines if not AD_LINE_RE.fullmatch(ln.strip())]
    head_set = set((extra_head or []) + REG.get("noise_head_default", []))
    while lines and (lines[0].strip() in head_set
                     or (re.fullmatch(r"\s*\d{3,}[\d,+\.%]*\s*", lines[0]))):
        lines.pop(0)
    text = "\n".join(lines)
    for marker in (extra_tail or []) + REG.get("noise_tail_default", []):
        idx = text.rfind(marker)
        # 只在文本后 40% 出现时才视为页脚噪声，避免误伤正文引用
        if idx > len(text) * 0.6:
            text = text[:idx]
    return _finalize(text)


def _extract_title(soup: BeautifulSoup) -> str:
    for sel in ("h1", "#activity-name", "[property='og:title']", "title"):
        node = soup.select_one(sel)
        if node:
            t = node.get_text(strip=True) or node.get("content", "")
            if t:
                return t.strip()
    return "(未取得标题)"


def _extract_time(soup: BeautifulSoup, html: str, raw_text: str | None = None) -> str:
    for attrs in ({"property": "article:published_time"}, {"name": "publishdate"},
                  {"name": "created"}, {"itemprop": "datePublished"}):
        node = soup.find("meta", attrs=attrs)
        if node and node.get("content"):
            return node["content"].strip()
    t = soup.select_one("time[datetime]")
    if t:
        return t["datetime"].strip()
    for script in soup.select("script[type='application/ld+json']"):
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', script.string or "")
        if m:
            return m.group(1)
    if raw_text is None:  # 兼容旧调用：没传就自己算（会多解析一遍）
        raw_text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    m = TIME_RE.search(raw_text)
    return m.group(1) if m else ""


def _extract_canonical(soup: BeautifulSoup) -> tuple[str, str]:
    """canonical 为主键；shortlink/node 地址作为别名一并记录。"""
    canon = soup.select_one("link[rel='canonical']")
    short = soup.select_one("link[rel='shortlink']")
    return (canon.get("href", "") if canon else "",
            short.get("href", "") if short else "")


def _with_headings(container, text: str) -> str:
    """百科版式标题（div 非 h 标签）→ Markdown 标题：正文行等于标题文本的加 '## '。"""
    heads = {h.get_text(strip=True) for h in container.select("h2, h3, [class*='wap-title'], [class*='title']")}
    heads = {h for h in heads if 2 <= len(h) <= 30}
    out = []
    for line in text.split("\n"):
        out.append(f"## {line}" if line.strip() in heads else line)
    return "\n".join(out)


# ---------- 飞书 lark-cli 伪 HTML 标记 → Markdown ----------

LARK_FILE_TYPE_PATH = {"wiki": "wiki", "docx": "docx", "doc": "docx",
                       "sheet": "wiki", "mindnote": "wiki", "file": "drive"}


def lark_content_to_markdown(content: str) -> str:
    """lark-cli docs +fetch 返回的伪 HTML 标记转 Markdown。

    重点：<cite doc-id> 是浏览器渲染路径拿不到的子文档链接（mention-doc），
    按其 file-type 还原为站内绝对链接；<img src> 是媒体 token，转成
    feishu-media:// 协议占位，由 --mirror-images 通道经官方接口下载。
    """
    import html as _html
    t = content
    t = re.sub(r"<title>[\s\S]*?</title>", "", t)  # 标题单独进元数据

    def _cite(m: "re.Match") -> str:
        tag = m.group(0)
        did = re.search(r'doc-id="([^"]+)"', tag)
        ft = re.search(r'file-type="([^"]*)"', tag)
        ti = re.search(r'title="([^"]*)"', tag)
        if not did:
            return ""
        text = _html.unescape(ti.group(1)) if ti else did.group(1)
        path = LARK_FILE_TYPE_PATH.get(ft.group(1) if ft else "wiki", "wiki")
        return f"[{text}](https://my.feishu.cn/{path}/{did.group(1)})"

    t = re.sub(r"<cite[^>]*/?>", _cite, t)
    t = re.sub(
        r'<img[^>]*?name="([^"]*)"[^>]*?src="([^"]+)"[^>]*/?>',
        lambda m: f"![{_html.unescape(m.group(1))}](feishu-media://{m.group(2)})",
        t,
    )
    t = re.sub(r"<h([1-6])[^>]*>", lambda m: "\n\n" + "#" * int(m.group(1)) + " ", t)
    t = re.sub(r"</h[1-6]>", "\n\n", t)
    t = re.sub(r"<(p|li|blockquote)[^>]*>", "\n\n", t)
    t = re.sub(r"</(p|li|blockquote)>", "\n\n", t)
    t = re.sub(r"<br\s*/?>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)  # 其余未知标签剥壳保文字
    t = _html.unescape(t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def extract(fetched: Fetched, cfg: dict | None = None) -> Article:
    if fetched.method == "lark-api":
        # 官方接口：fetch 层已把伪 HTML 转成 Markdown，这里直通
        text = fetched.html
        meta = fetched.resp_meta or {}
        return Article(
            url=fetched.url, site_name=site_cfg_for(fetched.url).get("name", "飞书文档"),
            title=meta.get("lark_title", "(未取得标题)"),
            publish_time="", text=text,
            method=fetched.method, total_len=len(text), kept_len=len(text),
            http_status=fetched.status, raw_len=len(fetched.html or ""),
        )
    if fetched.method == "metaso-report":  # 静态报告：fetch 层已解析到 report.metaso.cn 正文
        return _extract_metaso(fetched, site_cfg_for(fetched.url))
    meta0 = fetched.resp_meta or {}
    if is_text_payload(meta0.get("Content-Type")):
        # 源码 / JSON / 纯文本载荷：原样保留为正文，不做 HTML 解析与结构修剪
        from urllib.parse import urlparse
        raw = fetched.html
        title = urlparse(fetched.url).path.rsplit("/", 1)[-1] or fetched.url
        return Article(
            url=fetched.url, site_name=site_cfg_for(fetched.url).get("name", "未知来源"),
            title=title, publish_time="", text=raw,
            method=fetched.method, total_len=len(raw), kept_len=len(raw),
            http_status=fetched.status, raw_len=len(raw),
        )
    soup = BeautifulSoup(fetched.html, "html.parser")
    site, selectors, preprocess = site_for(fetched.url)
    cfg = {**site_cfg_for(fetched.url), **(cfg or {})}  # 按域名反查完整配置（键≠中文名）
    # 全篇可见文本只算一次：拦截页判定与最后的时间兜底都复用它（早先各解析一遍 HTML）
    raw_text = soup.get_text(" ", strip=True)
    head_text = soup.title.get_text(" ", strip=True) if soup.title else ""
    blocked = _detect_block_page(
        fetched.html, cfg, text=(head_text + " " + raw_text[:4000]).strip())
    _clean_ads(soup)  # 广告清洗先于结构修剪与容器挑选

    # 侧栏作为独立附带块（如 UN 页「日常议题」）——必须在结构修剪前抽取，
    # 因为侧栏 class（.node-sidebar/.region-sidebar-first）会被 sidebar 语义修剪命中
    sidebar_md = ""
    for sel in cfg.get("sidebar", []):
        try:
            nodes = soup.select(sel)
        except Exception:
            continue
        if nodes:
            w = _MdWriter(fetched.url)
            for n in nodes[:2]:
                w.convert(n)
            sidebar_md = _finalize("".join(w.out))
            break

    _trim_structure(soup)  # 拆导航骨架，防止 UN 页式菜单/页脚混入正文
    if preprocess and preprocess in PREPROCESS:
        PREPROCESS[preprocess](soup)
    total = len(soup.get_text(" ", strip=True))

    container = _pick_container(soup, selectors)
    writer = _MdWriter(fetched.url)
    writer.convert(container)
    text = _finalize("".join(writer.out))
    if preprocess == "baike":
        text = _with_headings(container, text)
    text = trim_noise_md(text, cfg.get("noise_head"), cfg.get("noise_tail"))

    meta = fetched.resp_meta or {}
    canonical, shortlink = _extract_canonical(soup)
    from urllib.parse import urljoin as _uj
    canonical = _uj(fetched.url, canonical) if canonical else ""   # 相对 canonical 绝对化
    shortlink = _uj(fetched.url, shortlink) if shortlink else ""
    return Article(
        url=fetched.url, site_name=site, title=_extract_title(soup),
        publish_time=_extract_time(soup, fetched.html, raw_text=raw_text), text=text,
        method=fetched.method, total_len=total, kept_len=len(text),
        canonical=canonical, shortlink=shortlink,
        generator=meta.get("X-Generator", "") + ("｜" if meta.get("X-Generator") and meta.get("X-Drupal-Cache") else "") + meta.get("X-Drupal-Cache", ""),
        sidebar_md=sidebar_md,
        http_status=fetched.status, raw_len=len(fetched.html or ""), blocked=blocked,
    )
