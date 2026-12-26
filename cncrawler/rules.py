"""规则引擎内核：多类型声明式规则（typed rules）的装载、条件匹配、模板求值与请求塑形。

设计要点见 docs/adr/0008。三条不变式：

1. **代码通用、规则针对性**：cncrawler/ 下不出现任何站点名、域名或站点分支；
   站点知识一律写在仓库根 RULE/ 的 YAML 里（tests/no_site_literals.py 会扫这条线）。
2. **类型注册表 + 阶段流水线**：规则类型以 `@rule_type(名称, 阶段)` 注册，
   阶段顺序 session→sequence→request→field→assert→aggregate→action（STAGES）。
   流水线按阶段编排，新增类型只注册处理器，不改主流程。
3. **RULE/ 目录即类型**：`RULE/<类型>/<站点slug>.yaml`，目录名必须等于已注册类型名，
   `rules --check` 以此校验（目录名拼错 = 规则永不生效，属于必须当场报出的配置事故）。

规则文件顶层可写 `site`/`enabled`（对该文件全部规则生效），单条规则可覆写。
同 id 规则：后加载的文件覆盖前面的（按类型目录名、文件名排序，结果确定）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlsplit

import yaml
from webcore.http import merge_params  # 与 searchcli 共用同一实现

_HERE = Path(__file__).parent
RULE_ROOT = _HERE.parent / "RULE"

# 阶段顺序：流水线按此编排（阶段处理器见 flow.py）
STAGES: tuple[str, ...] = ("session", "sequence", "request", "field", "assert",
                           "aggregate", "action")

# 规则类型之间的目录归属由 RULE_ROOT 保证；SESSION_COOKIES 是 login 阶段
# 与 request 阶段之间的唯一通道（按主机名分域存放）。
SESSION_COOKIES: dict[str, dict[str, str]] = {}


# ---------------------------------------------------------------- 模板引擎 --

_FILTERS: dict[str, Callable[..., Any]] = {
    "md5": lambda v: hashlib.md5(str(v).encode()).hexdigest(),
    "sha1": lambda v: hashlib.sha1(str(v).encode()).hexdigest(),
    "sha256": lambda v: hashlib.sha256(str(v).encode()).hexdigest(),
    "base64": lambda v: base64.b64encode(str(v).encode()).decode(),
    "unbase64": lambda v: base64.b64decode(str(v)).decode("utf-8", "replace"),
    "hex": lambda v: str(v).encode().hex(),
    "urlencode": lambda v: quote(str(v), safe=""),
    "json": lambda v: json.dumps(v, ensure_ascii=False, separators=(",", ":")),
    "len": lambda v: len(v if v is not None else ""),
    "sum": lambda v: _as_numbers(v).__sum__() if isinstance(v, list) else float(v or 0),
    "int": lambda v: int(float(v)),
    "float": lambda v: float(v),
    "round": lambda v, n=0: round(float(v), int(n)),
    "abs": lambda v: abs(float(v)),
    "upper": lambda v: str(v).upper(),
    "lower": lambda v: str(v).lower(),
    "trim": lambda v: str(v).strip(),
    "str": lambda v: str(v),
    "join": lambda v, sep=",": str(sep).join(str(x) for x in _as_list(v)),
    "flat": lambda v: [x for row in _as_list(v) for x in _as_list(row)],
    "first": lambda v: (_as_list(v) or [None])[0],
    "last": lambda v: (_as_list(v) or [None])[-1],
    "slice": lambda v, a, b: _as_list(v)[int(a):int(b)],
    "sort": lambda v: sorted(_as_list(v)),
    "count": lambda v: len(_as_list(v)),
    "keys": lambda v: list((v or {}).keys()) if isinstance(v, dict) else [],
    "now": lambda fmt="%Y-%m-%dT%H:%M:%S": time.strftime(fmt),
    "ts": lambda v=None: int(time.time()),
    "tsms": lambda v=None: int(time.time() * 1000),
    "uuid": lambda v=None: uuid.uuid4().hex,
    "replace": lambda v, a, b: str(v).replace(str(a), str(b)),
    "pad": lambda v, n=2, ch="0": str(v).rjust(int(n), str(ch)),
    "caesar": lambda v, shift=3: "".join(
        # 字母按 26 位循环；其它可见字符（含 _ 与数字）按 ASCII 顺延——
        # 站点实测把 '_' 也移了（_ -> b），只移字母会得到错误的串
        chr((ord(c) - 97 + int(shift)) % 26 + 97) if "a" <= c <= "z"
        else chr((ord(c) - 65 + int(shift)) % 26 + 65) if "A" <= c <= "Z"
        else chr(ord(c) + int(shift)) if 32 <= ord(c) < 127 else c
        for c in str(v)),
    "sec": lambda v: int(float(v) / 1000) if str(v).strip().isdigit() and int(v) > 10**11
        else int(float(v)),
    "ms": lambda v: int(float(v) * 1000) if str(v).strip().isdigit() and int(v) < 10**11
        else int(float(v)),
}

_TPL_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_FULL_TPL_RE = re.compile(r"^\s*\{\{\s*([^{}]+?)\s*\}\}\s*$")


def _as_list(v: Any) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _as_numbers(v: Any) -> list[float]:
    out: list[float] = []
    for x in _as_list(v):
        try:
            out.append(float(x))
        except (TypeError, ValueError):
            continue
    return out


def flatten_numbers(v: Any) -> list[float]:
    """把任意嵌套的列表/标量摊平成数字序列（聚合与断言共用）。"""
    out: list[float] = []
    # 必须拷贝后再 pop：摊平是消耗式的，直接拿规则里已采的列表来摊平会把它原地掏空，
    # 表现为「字段明明取到了、聚合结果却是 0」。
    stack: list[Any] = list(_as_list(v))
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, (list, tuple)):
            stack = list(cur) + stack
        elif isinstance(cur, dict):
            stack = list(cur.values()) + stack
        else:
            try:
                out.append(float(cur))
            except (TypeError, ValueError):
                continue
    return out


def _lookup(path: str, ctx: dict) -> Any:
    """按点号/下标路径取值；`env:NAME`、`header:Name` 为命名空间前缀。"""
    if path.startswith("env:"):
        return os.environ.get(path[4:], "")
    if path.startswith("header:"):
        return (ctx.get("resp_headers") or {}).get(path[7:], "")
    cur: Any = ctx
    for part in path.split("."):
        if part == "":
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif cur is None:
            return None
        else:
            cur = getattr(cur, part, None)
    return cur


def render(value: Any, ctx: dict) -> Any:
    """求值模板。整串恰为单个 `{{ }}` 时保留原类型（数字/列表/字典），否则做字符串插值。"""
    if isinstance(value, dict):
        return {k: render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, ctx) for v in value]
    if not isinstance(value, str):
        return value

    full = _FULL_TPL_RE.match(value)
    if full:
        return _eval_expr(full.group(1), ctx)

    def _sub(m: re.Match) -> str:
        out = _eval_expr(m.group(1), ctx)
        if out is None:
            return ""
        return json.dumps(out, ensure_ascii=False) if isinstance(out, (dict, list)) else str(out)

    return _TPL_RE.sub(_sub, value)


def _literal(seg: str) -> Any:
    """模板首段可以是**字面量**：'文本' / "文本" / 123 / true / false / null。

    没有它就只能取路径，规则里想写一个常量字符串（如混淆后的固定类型名）无处可写。
    """
    s = seg.strip()
    if not s:
        return None
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d*\.\d+", s):
        return float(s)
    return _MISSING


_MISSING = object()


def _eval_expr(expr: str, ctx: dict) -> Any:
    """`路径 | 过滤器:参数 | 过滤器` 链式求值；零参过滤器可作首段（如 `{{ ts }}`）。"""
    segs = [s.strip() for s in expr.split("|")]
    head = segs[0]
    if head in _FILTERS and len(segs) == 1:
        return _FILTERS[head]()
    lit = _literal(head)
    cur = _lookup(head, ctx) if lit is _MISSING else lit
    for f in segs[1:]:
        name, _, argstr = f.partition(":")
        name = name.strip()
        fn = _FILTERS.get(name)
        if fn is None:
            raise ValueError(f"未知模板过滤器：{name}（模板：{expr}）")
        args = _split_args(argstr)
        try:
            cur = fn(cur, *args) if args else fn(cur)
        except TypeError:
            cur = fn(*args)
    return cur


def _split_args(raw: str) -> list[Any]:
    out: list[Any] = []
    for tok in re.findall(r"'([^']*)'|" + r'"([^"]*)"|' + r"([^,]+)", raw or ""):
        v = next((t for t in tok if t != ""), None)
        if v is None:
            continue
        v = v.strip()
        if re.fullmatch(r"-?\d+", v):
            out.append(int(v))
        elif re.fullmatch(r"-?\d*\.\d+", v):
            out.append(float(v))
        else:
            out.append(v)
    return out


# ------------------------------------------------------------------ 规则类型 --

@dataclass
class RuleType:
    """一种规则类型：所属阶段 + 处理器 + 文档 + 参数一览。"""
    name: str
    stage: str
    handler: Callable[..., Any]
    doc: str = ""
    params: tuple[str, ...] = ()


RULE_TYPES: dict[str, RuleType] = {}


def rule_type(name: str, stage: str, doc: str = "", params: tuple[str, ...] = ()):
    """注册一种规则类型（装饰器）。阶段必须在 STAGES 内。"""
    if stage not in STAGES:
        raise ValueError(f"规则类型 {name} 的阶段 {stage!r} 不在 {STAGES} 中")

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        RULE_TYPES[name] = RuleType(name, stage, fn, doc, params)
        return fn

    return deco


@dataclass
class Rule:
    rid: str
    type: str
    when: dict
    params: dict
    site: str = ""
    enabled: bool = True
    order: int = 0
    source: str = ""

    def matches(self, url: str, kind: str = "", method: str = "GET") -> bool:
        return match_when(self.when, url, kind=kind, method=method)


def match_when(when: dict, url: str, kind: str = "", method: str = "GET") -> bool:
    """条件匹配：写出的条件全部成立（AND）；未写的条件不参与判断。"""
    when = when or {}
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if when.get("domains"):
        pats = [str(d).lower() for d in when["domains"]]
        if not any(host == p or host.endswith("." + p) or p in host for p in pats):
            return False
    if when.get("url") and not re.search(str(when["url"]), url):
        return False
    if when.get("path") and not re.search(str(when["path"]), parts.path):
        return False
    if when.get("scheme") and parts.scheme.lower() != str(when["scheme"]).lower():
        return False
    if when.get("kind") and str(when["kind"]) != (kind or ""):
        return False
    if when.get("method") and str(when["method"]).upper() != method.upper():
        return False
    if when.get("query"):  # query: {参数名: 正则}
        q = parse_qs(parts.query)
        for k, v in when["query"].items():
            vals = q.get(str(k)) or []
            if not any(re.search(str(v), x) for x in vals):
                return False
    return True


# --------------------------------------------------------------- 规则装载 --

_LOADED: list[Rule] | None = None
_BROKEN: list[tuple[str, str]] = []
_EXTRA_FILES: list[Path] = []
_SITE_FILTER: set[str] = set()


def use_rule_file(path: str | Path | None) -> None:
    """`--rules 文件`：临时追加一份规则文件（重置缓存）。"""
    global _LOADED
    _LOADED = None
    if path:
        _EXTRA_FILES.append(Path(path))


def filter_sites(names: str | None) -> None:
    """`--site a,b`：只保留这些 site 标签的规则（无标签的全局规则始终保留）。"""
    global _SITE_FILTER, _LOADED
    _SITE_FILTER = {s.strip().lower() for s in (names or "").split(",") if s.strip()}
    _LOADED = None


def reset_rules() -> None:
    global _LOADED
    _LOADED = None


class _StrictLoader(yaml.SafeLoader):
    """与站点注册表同源的保护：YAML 重复键默认"后者静默覆盖前者"，
    规则文件一旦手滑写重 `rules:`/`site:`，整段规则会无声消失。"""


def _check_duplicate_keys(loader, node, deep=False):
    seen: dict = {}
    for key_node, _ in node.value:
        k = loader.construct_object(key_node, deep=True)
        seen[k] = seen.get(k, 0) + 1
    bad = [k for k, c in seen.items() if c > 1]
    if bad:
        raise ValueError("规则文件存在重复键 " + str(bad) +
                         "：YAML 会静默覆盖前者导致整段规则丢失，请合并成一份")
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _check_duplicate_keys)


def _read_yaml(p: Path) -> dict:
    if not p.exists():
        return {}
    from .yaml_cache import load_yaml
    return load_yaml(p, _StrictLoader) or {}


def resolve_data(spec: str | Path) -> Path:
    """解析规则数据资产（.proto/.js 等）：绝对路径直用，相对路径按 RULE/ 找。"""
    p = Path(spec)
    if p.is_absolute():
        return p
    for cand in (Path.cwd() / p, RULE_ROOT / p):
        if cand.exists():
            return cand.resolve()
    raise FileNotFoundError("找不到规则数据文件：" + str(spec) + "（应放在 RULE/ 下）")


def rule_dirs() -> list[Path]:
    if not RULE_ROOT.exists():
        return []
    return sorted(d for d in RULE_ROOT.iterdir()
                  if d.is_dir() and not d.name.startswith((".", "_")))


def _iter_rule_files() -> list[tuple[str, Path]]:
    """RULE/<类型>/<站点slug>.yaml；返回 (目录声明的类型, 文件)。"""
    out: list[tuple[str, Path]] = []
    for d in rule_dirs():
        for f in sorted(list(d.glob("*.yaml")) + list(d.glob("*.yml"))):
            out.append((d.name, f))
    return out


def _ensure_types(pipeline: bool = False) -> None:
    """按需加载流水线规则类型（flow.py 注册）。

    grab/crawl 只需要 request 阶段的 headers/query/cookies（本模块注册），
    早先每次启动都无条件 import flow（~200ms：session/sequence/field/... 全部
    规则类型 + bs4 相关辅助）完全用不上。现在只在真正需要时加载：
    rules --list/--check、flow 模式、或命中规则的类型尚未注册。
    flow 依赖 rules、rules 只在函数内 import flow，不构成循环。
    """
    if not pipeline or _TYPES_READY[0]:
        return
    _TYPES_READY[0] = True
    try:
        from . import flow  # noqa: F401  导入即注册全部规则类型
    except Exception:  # pragma: no cover - 缺依赖时仍可用请求/站点侧能力
        pass


_TYPES_READY = [False]


def load_rules(force: bool = False) -> list[Rule]:
    """装载全部规则：按 (阶段, order, rid) 排序，同 id 后者覆盖前者。"""
    global _LOADED
    if _LOADED is not None and not force:
        return _LOADED
    merged: dict[str, Rule] = {}
    global _BROKEN
    _BROKEN = []
    for declared_type, path in _iter_rule_files():
        try:
            for rule in _parse_file(path, declared_type):
                merged[rule.rid] = rule
        except ValueError as e:
            # 单个规则文件写坏（典型：type 与目录名不符、YAML 重复键）不应拖垮整棵规则树：
            # 记录后跳过，让其它题/其它站点照常跑；rules --check 会把这些错误全列出来。
            _BROKEN.append((str(path), str(e)))
    for path in _EXTRA_FILES:
        try:
            for rule in _parse_file(path, ""):
                merged[rule.rid] = rule
        except ValueError as e:
            _BROKEN.append((str(path), str(e)))
    rules = [r for r in merged.values() if r.enabled]
    if _SITE_FILTER:
        rules = [r for r in rules if not r.site or r.site.lower() in _SITE_FILTER]
    rules.sort(key=lambda r: (STAGES.index(RULE_TYPES[r.type].stage)
                              if r.type in RULE_TYPES else len(STAGES), r.order, r.rid))
    _LOADED = rules
    return _LOADED


def _parse_file(path: Path, declared_type: str) -> list[Rule]:
    data = _read_yaml(path)
    if not data:
        return []
    file_site = str(data.get("site", "") or "").strip()
    file_enabled = bool(data.get("enabled", True))
    slug = path.stem.lower()
    out: list[Rule] = []
    for idx, raw in enumerate(data.get("rules") or []):
        if not isinstance(raw, dict) or "type" not in raw:
            raise ValueError(f"{path}: 规则 #{idx} 必须是含 type 的映射：{raw!r}")
        rtype = str(raw["type"])
        if declared_type and rtype != declared_type:
            raise ValueError(f"{path}: 规则 type={rtype!r} 与所在目录 {declared_type!r} 不符"
                             "（RULE/<类型>/ 目录名即类型，不一致时规则永不生效）")
        params = {k: v for k, v in raw.items()
                  if k not in ("id", "type", "when", "site", "enabled", "order", "doc")}
        rid = str(raw.get("id") or f"{declared_type or rtype}/{slug}-{idx}")
        out.append(Rule(rid=rid, type=rtype, when=raw.get("when") or {}, params=params,
                        site=str(raw.get("site", file_site) or "").strip(),
                        enabled=bool(raw.get("enabled", file_enabled)),
                        order=int(raw.get("order", idx)), source=str(path)))
    return out


def rules_for(url: str, kind: str = "", method: str = "GET",
              stage: str | None = None) -> list[Rule]:
    """命中某 URL 的规则（可按阶段过滤），保持流水线顺序。"""
    rules = load_rules()

    def _hit(rule: Rule) -> bool:
        return rule.matches(url, kind=kind, method=method)

    matched = [r for r in rules if _hit(r)]
    if any(r.type not in RULE_TYPES for r in matched):
        # 命中的规则里有流水线类型（sign/login/...）：这时才付 flow 的导入成本
        _ensure_types(pipeline=True)
        matched = [r for r in load_rules(force=True) if _hit(r)]
    out: list[Rule] = []
    for rule in matched:
        rt = RULE_TYPES.get(rule.type)
        if rt is None:
            continue
        if stage is None or rt.stage == stage:
            out.append(rule)
    return out


def describe_types() -> str:
    _ensure_types(pipeline=True)
    lines: list[str] = []
    for stage in STAGES:
        kinds = [t for t in RULE_TYPES.values() if t.stage == stage]
        if not kinds:
            continue
        lines.append(f"[{stage}]")
        for t in sorted(kinds, key=lambda x: x.name):
            p = f"（参数：{', '.join(t.params)}）" if t.params else ""
            lines.append(f"  {t.name}: {t.doc}{p}")
    return "\n".join(lines)


def check_rules() -> tuple[list[str], list[str], list[Rule]]:
    """`rules --check` 自检：目录名必须是已注册类型；返回 (错误, 警告, 规则)。"""
    _ensure_types(pipeline=True)
    errs: list[str] = []
    warns: list[str] = []
    if not RULE_ROOT.exists():
        warns.append(f"规则目录不存在：{RULE_ROOT}（当前没有任何针对性规则）")
    for d in rule_dirs():
        if d.name not in RULE_TYPES:
            errs.append(f"未知规则类型目录：{d}（RULE/<类型>/ 目录名必须是已注册类型；"
                        f"已注册：{'、'.join(sorted(RULE_TYPES))}）")
            continue
        if not list(d.glob("*.y*ml")):
            warns.append(f"空类型目录：{d}")
    try:
        rules = load_rules(force=True)
    except ValueError as e:
        errs.append(str(e))
        return errs, warns, []
    for path, msg in list(_BROKEN):
        errs.append(f"{path}: {msg}（该文件已被跳过，其余规则照常生效）")
    for r in rules:
        if r.type not in RULE_TYPES:
            errs.append(f"{r.rid}: 未注册类型 {r.type}")
        elif not r.when:
            warns.append(f"{r.rid}: 没有 when 条件 → 对全部 URL 生效，请确认是有意为之")
    return errs, warns, rules


# ------------------------------------------------------------ 请求塑形入口 --

@rule_type("headers", "request",
           "为命中的请求设置/删除 HTTP 请求头（值支持模板）",
           ("set: {头名: 模板}", "unset: [头名]"))
def _h_headers(rule: Rule, url: str, headers: dict, cookies: dict, params: dict,
               ctx: dict) -> tuple[str, dict, dict, dict]:
    for k, v in (rule.params.get("set") or {}).items():
        headers[str(k)] = render(v, {**ctx, "url": url})
    for k in (rule.params.get("unset") or []):
        headers.pop(str(k), None)
    return url, headers, cookies, params


@rule_type("query", "request",
           "为命中的请求追加/覆盖查询参数（值支持模板）",
           ("set: {参数名: 模板}",))
def _h_query(rule: Rule, url: str, headers: dict, cookies: dict, params: dict,
             ctx: dict) -> tuple[str, dict, dict, dict]:
    for k, v in (rule.params.get("set") or {}).items():
        params[str(k)] = render(v, {**ctx, "url": url})
    return url, headers, cookies, params


@rule_type("cookies", "request",
           "为命中的请求附加 Cookie 键值（值支持模板；与 login 阶段的会话 Cookie 合并）",
           ("set: {cookie名: 模板}",))
def _h_cookies(rule: Rule, url: str, headers: dict, cookies: dict, params: dict,
               ctx: dict) -> tuple[str, dict, dict, dict]:
    for k, v in (rule.params.get("set") or {}).items():
        cookies[str(k)] = str(render(v, {**ctx, "url": url}))
    return url, headers, cookies, params


def host_key(url: str) -> str:
    return urlsplit(url).netloc.lower()


def session_cookies_for(url: str) -> dict[str, str]:
    """login 阶段拿到的会话 Cookie：按主机名取，父域也回退查找。"""
    host = host_key(url)
    out: dict[str, str] = {}
    for d, jar in SESSION_COOKIES.items():
        if host == d or host.endswith("." + d) or d.endswith("." + host):
            out.update(jar)
    return out


def apply_request_rules(url: str, headers: dict, kind: str = "detail",
                        ctx: dict | None = None) -> tuple[str, dict, dict, dict]:
    """request 阶段统一入口：返回 (新 URL, 新 headers, 附加 cookies, 附加 params)。

    fetch 层只认这一个函数——新增任何请求侧规则类型都不必再改 fetch。
    会话 Cookie（login 阶段产物）在这里无条件并入，规则里的同名键优先。
    """
    extra_cookies: dict[str, str] = dict(session_cookies_for(url))
    extra_params: dict[str, Any] = {}
    ctx = dict(ctx or {})
    ctx.setdefault("url", url)
    ctx.setdefault("headers", headers)
    ctx.setdefault("bind", {})
    url = merge_params(url, extra_params)
    for rule in rules_for(url, kind=kind, stage="request"):
        # bind：**跨规则共享**的局部变量，一次求值多处引用。
        # 时间戳/随机数必须"算签名的时候"和"写请求体的时候"是同一个值，
        # 分别求值两次就永远对不上；因此 bind 一经求值就留在 ctx 供后续规则复用。
        # 每条规则先把它声明的 bind 求值进共享上下文（已存在的同名值复用，
        # 保证时间戳这类"算的时候和发的时候必须是同一个值"的变量不被二次求值）
        for bk, bv in (rule.params.get("bind") or {}).items():
            if str(bk) in ctx["bind"] and ctx["bind"][str(bk)] not in (None, ""):
                continue
            ctx["bind"][str(bk)] = render(bv, {**ctx, "bind": ctx["bind"], "url": url})
        url, headers, extra_cookies, extra_params = RULE_TYPES[rule.type].handler(
            rule, url, headers, extra_cookies, extra_params, ctx)
        ctx["url"] = url
    url = merge_params(url, extra_params)
    return url, headers, extra_cookies, extra_params



@dataclass
class RequestSpec:
    """一次请求的完整塑形结果：URL / 方法 / 头 / Cookie / 查询参数 / 请求体。

    为什么要有这个结构：请求阶段规则里可能有贵操作（外部算法签名要启浏览器、
    签名要算时间戳），**只能执行一次**。先算出规格、再按规格发请求，
    就不会出现"判断用 GET、实际又补一次规则"这种两次求值不同步的缺陷。
    """
    url: str
    method: str = "GET"
    headers: dict = field(default_factory=dict)
    cookies: dict = field(default_factory=dict)
    params: dict = field(default_factory=dict)
    json_body: Any = None
    data_body: Any = None
    body_bytes: bytes | None = None


def build_request_spec(url: str, headers: dict, kind: str = "detail",
                       ctx: dict | None = None, method: str = "GET",
                       caller: dict | None = None) -> RequestSpec:
    """把请求阶段规则一次性施加到请求上，返回完整规格（含方法/请求体）。

    caller：调用方上下文。规则可能声明"这条请求该由页面/浏览器发出、要先预热"，
    这些决定在副本里写不进调用方，必须显式回写。
    """
    ctx = dict(ctx or {})
    ctx.setdefault("bind", {})
    ctx.setdefault("sign", {})
    ctx.setdefault("url", url)
    ctx.setdefault("headers", headers)
    ctx["req_method"] = method
    spec = RequestSpec(url=url, method=method, headers=dict(headers))
    for rule in rules_for(url, kind=kind, stage="request"):
        for bk, bv in (rule.params.get("bind") or {}).items():
            if str(bk) in ctx["bind"] and ctx["bind"][str(bk)] not in (None, ""):
                continue
            ctx["bind"][str(bk)] = render(bv, {**ctx, "url": url})
        spec.url, spec.headers, spec.cookies, spec.params = RULE_TYPES[rule.type].handler(
            rule, spec.url, spec.headers, spec.cookies, spec.params, ctx)
        ctx["url"] = spec.url
        # 处理函数可能把方法/请求体写进 ctx（body 类型），也可能直接改 spec
        if ctx.get("req_method"):
            spec.method = str(ctx["req_method"]).upper()
        if ctx.get("req_body") is not None:
            spec.body_bytes = ctx["req_body"]
        if ctx.get("req_json") is not None:
            spec.json_body = ctx["req_json"]
        if ctx.get("req_data") is not None:
            spec.data_body = ctx["req_data"]
    spec.url = merge_params(spec.url, spec.params)
    spec.cookies = {**session_cookies_for(url), **(spec.cookies or {})}
    # 回写请求形态到调用方上下文：调用方要据此决定怎么发（page/browser 引擎、预热等）。
    # build_request_spec 内部用的是 ctx 副本，不回写就会丢。
    if caller is not None:
        # 规则在副本里写下的决定（方法/请求体/引擎/预热）与 bind、sign 结果都要回写，
        # 否则调用方既不知道该换方法发、也拿不到规则算出来的签名值。
        for k in ("req_method", "req_body", "req_json", "req_data", "req_engine",
                  "req_page", "req_page_function", "req_page_args", "req_warmup"):
            if k in ctx:
                caller[k] = ctx[k]
        caller["bind"] = dict(ctx.get("bind") or {})
        caller["sign"] = dict(ctx.get("sign") or {})
    return spec


def base_context(url: str, kind: str = "detail", method: str = "GET",
                 **extra: Any) -> dict:
    """模板求值的公共上下文：URL 成分 + 请求语义 + 会话 Cookie。"""
    parts = urlsplit(url)
    q = {k: (v[0] if len(v) == 1 else v) for k, v in parse_qs(parts.query).items()}
    ctx: dict[str, Any] = {
        "url": url, "scheme": parts.scheme, "host": parts.netloc,
        "hostname": parts.hostname or "", "port": parts.port or "",
        "path": parts.path, "query": q, "method": method.upper(), "kind": kind,
        "cookies": dict(session_cookies_for(url)), "vars": {}, "fields": {},
        "agg": {}, "items": [], "resp": {}, "resp_headers": {}, "session": {},
        "text": "",
    }
    ctx.update(extra)
    return ctx
