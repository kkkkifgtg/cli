# cn-news-crawler 通用中文网页爬虫 CLI

直连优先、Edge 原生兜底的通用型爬虫。内置网易新闻、百度新闻、百度百科、腾讯新闻、澎湃新闻、微信公众号六个适配器；任意 URL 开箱即抓；新站点改 YAML 即接入；支持 RSS/OPML 订阅源发现。

## 安装

```bash
pip install requests beautifulsoup4 pyyaml loguru fake-useragent ddddocr playwright
python -m playwright install chromium   # 可选，仅 Edge 不可用时的回退内核
```

## 快速上手

```bash
# A 模式：任意 URL 单篇抓取
python -m cncrawler grab "https://m.thepaper.cn/detail/34200921"

# 百度百科：词条名或 URL 都行
python -m cncrawler baike 量子计算


# C 模式：通用列表页批量抓取（--match 正则过滤文章链接）
python -m cncrawler crawl "http://finance.people.com.cn/index.html" --max 10

# RSS/OPML：feed 地址或订阅文件
python -m cncrawler rss "C:/Users/Administrator/Desktop/subscriptions.opml" --filter 澎湃

# 规则驱动流水线（D 模式）：登录/预热/翻页展开/取值/断言/聚合/提交全由 RULE/ 决定
python -m cncrawler flow "https://example.org/task/demo" --dry-run     # 先看展开计划
python -m cncrawler flow "https://example.org/task/demo" --allow-write # 需要写回时显式开闸

# 规则引擎自检
python -m cncrawler rules --list        # 已注册规则类型
python -m cncrawler rules --check       # 校验 RULE/ 目录与已装载规则
python -m cncrawler rules --for "URL"   # 看某 URL 命中哪些规则

# 还原验证：把抓回的 md 渲染成新闻样式网页，与原站实时截图并排对照
python -m cncrawler verify "H:/date/爬虫数据/微信公众号/2026-10-05/xxx.md"
```

## 常用旗标

| 旗标 | 作用 |
|---|---|
| `--cdp` | 接管本机真实 Edge（复用登录态与指纹，弹窗属正常） |
| `--delay 3` | 同主机请求间隔秒数（默认 3） |
| `--keep-raw` | 原始响应先落盘，解析失败可重放 |
| `--proxy 文件` | 代理列表（每行一条，自动测活剔除） |
| `--cookies 文件` | Cookie 池 JSON（fresh→active→dead 状态机） |
| `--rules 文件` | 临时追加一份规则文件（不污染 RULE/ 常驻规则） |
| `--site 标签` | 只启用这些 site 标签的规则（逗号分隔） |
| `--no-browser` | 禁用浏览器兜底，直连失败即报告 |
| `--no-dedup` | 关闭全局 URL 指纹去重 |
| `--out 目录` | 覆盖落盘根目录（默认 `H:\date\爬虫数据`） |

## 质量验证

- **还原验证**（`verify` 子命令）：抓取内容渲染成网页后与原站实时截图并排对照，自动计算还原度（正文分块命中率 + 长度比），输出「还原验证-*.html」供人工逐屏比对。
- **广告清洗**：提取阶段自动剔除 class/id 命中 ad/banner/sponsor/promo/popup 语义的节点与独立广告占位行（保守规则，防误伤正文）。

## 落盘结构（三轨）

```
H:\date\爬虫数据\<源站中文名>\<抓取日期>\<HHMMSS-标题>.md     ← 结构化 Markdown（标题层级/超链接/图片/图注/侧栏附带块）
                                       \<HHMMSS-标题>.json   ← 元数据（canonical 主键、CMS 指纹等）
                                       \<HHMMSS-标题>.html   ← 原始 HTML（可回放校对，不依赖联网还原）
```

- **超链接完整保留**：`[文字](绝对地址)`、图片 `![alt](地址)`、图注紧跟图片（斜体）；页面原始地址在 md 头「链接：」与 json `url`。
- **canonical 主键**：页面声明 canonical 时以其为去重主键（如 UN 页 `node/229472` 与 `/global-issues/artificial-intelligence` 同页不重复入库）。
- **增量抓取**：直连站点自动携带 ETag/If-Modified-Since，304 未变更即跳过。
- **`--mirror-images`**：正文图片镜像到 `图片/` 目录并改写相对路径，离线 1:1 还原。
- 支持飞书文档（wiki/docx 链接）：经飞书官方 **lark-cli** 开放接口获取（需先 `lark-cli auth login` 授权一次），子文档链接完整还原、图片可经官方接口镜像；lark 通道失败时自动回落 Edge 渲染。联合国等 Drupal 站走区域化抽取（正文/侧栏/页脚分离）。

去重：`.state/fingerprints.json` 全局 URL 指纹；断点续爬：批量任务中断后重跑自动跳过已完成条目。

## 搜索引擎（独立程序 searchcli）

代码在 `搜索CLI`（与 `cncrawler` 并列，只依赖共用内核 `webcore`）：

```bash
cd "H:\date\爬虫CLI"
python -m searchcli search "关键词"                 # 通用搜索：并行组 + AI 串行组
python -m searchcli search "关键词" --time 3d        # 时间过滤（day/week/month/year、3d/2mo、2026-01-01）
python -m searchcli search "关键词" --engine bing    # 点名引擎（可逗号组合）
python -m searchcli find pypi requests               # 垂直源直查（31 个）
python -m searchcli site github dsh                  # 平台站内搜索（8 个）
python -m searchcli engines                          # 列出全部引擎与分组
```

**职责边界**：searchcli 只出候选（URL + 标题 + 摘要 + 命中引擎，stdout 纯 JSON），**不抓正文**；正文由 `python -m cncrawler grab "<URL>"` 取。旧的 `python -m cncrawler search` 已删除。

**引擎分组**：
- **并行组**（免 key 无限量，同时发）：bing、搜狗、360
- **AI 串行组**（有额度限制，一次只发一个，第一个成功即止）：anysearch → exa → tavily → keenable → firecrawl → parallel；还支持 searxng（公共实例实测不可达，默认降为显式档）
- **显式指定档**（只在 `--engine` 点名时用）：ddg、serpbase、you、perplexity、kimi、serply、jina、tinyfish

**失败六分类**（额度/鉴权 → 该引擎本进程冷却；反爬 → 60 秒；超时/5xx/429 → 同引擎重试一次；解析失败/0 条 → 换下一个不冷却）。引擎额度耗尽**换引擎**（不是换同一引擎的下一把 key）；同引擎多 key 先在引擎内轮换。搜索永不因单个引擎故障而失败。

**配置化**：引擎知识全在 `搜索CLI/config/engines/<引擎id>.yaml`（端点/参数/时间过滤映射/凭证需求/解析方式），垂直源在 `config/vertical/`、平台源在 `config/platform/`。代码零站点字面量，由 `搜索CLI/tests/no_site_literals.py` 把关。

**凭据**：`.secrets/search-credentials.json`（引擎名 → key 列表，环境变量可覆盖），不进代码/文档/版本库。

## 架构

```
webcore-pkg/webcore/  # 共用内核（搜索CLI 与爬虫共用，站点无关）
├── http.py          # 请求内核：直连/壳页判定/浏览器兜底/钩子注入
├── browser.py       # Edge 原生驱动 / CDP 接管 / stealth / 验证码
└── reliability.py   # 主机级限速 / 断点 / 指纹去重 / 原始响应回放

搜索CLI/              # 独立搜索引擎（只出候选，不抓正文）
├── searchcli/       # 调度：并行组/串行组/六分类冷却/合并去重/缓存
└── config/engines/  # 一引擎一 YAML（引擎知识唯一居所）

cncrawler/
├── extract.py       # sources.yaml 驱动 + 微信/百科适配器 + 通用最大文本块启发式
├── pools.py         # 代理池 / Cookie 池
├── rss.py           # RSS/Atom/OPML 解析
├── fetch.py         # 站点特例层：lark/metaso 通道 + engine 分派 + 微信 UA + webcore 钩子接线
├── output.py        # 双轨落盘（md 全文 + json 元数据），中文名目录
├── rules.py         # 规则引擎内核：类型注册表 / 阶段 / when 条件匹配 / 模板求值 / 请求塑形入口
├── flow.py          # 规则驱动流水线：D 模式编排与产物落盘
└── sources.yaml     # 站点注册表（整站适配器；接口级细规则在仓库根 RULE/<类型>/<站点>.yaml）

RULE/                # 针对性规则目录（一层目录 = 一种规则类型；RULE/README.md 是格式规范）
tests/               # 通用性闸门：no_site_literals.py（零站点字面量）+ fake_site.py 回归
```

文档：[GLOSSARY.md](GLOSSARY.md) · [ADR 索引](docs/adr/)

## 已知限制

- 微信公众号仅支持单篇文章 URL（历史文章列表需要登录态，不在范围内）
- 百度百科：直连必被安全验证拦截（TLS 指纹反爬），自动走浏览器兜底
- 视频类新闻正文本就短小（数百字符），JSON 里标为 `short`，非抓取失败
- 代理池/验证码识别为自动兜底能力，当前六站点主流程通常不触发

## 通用规则引擎（2026-10-24 起）

抓取能力保持通用，站点知识全部外置：`RULE/<类型>/<站点slug>.yaml`。
13 种规则类型覆盖会话引导、外部算法签名、请求塑形（头/查询串/Cookie）、三种精度的取值匹配器（JSON 路径 / 正则命名组 / CSS 选择器）、
条目展开、断言、跨条目聚合与受闸门控制的写回。代码里没有任何站点分支，
`python tests/no_site_literals.py` 会当场拦住"有人开始写针对性代码"。详见 [ADR-0008](docs/adr/0008-多类型规则引擎与规则驱动流水线.md)。

## 变更记录

- 2026-10-24：规则引擎补上 `sign`（外部算法签名）与 `bind`（规则级绑定）两类能力：站点把签名交给前端 JS 时，把该 JS 原样存成 `RULE/_vendor/<站点>/<题目>.js` 数据、由 `cncrawler/jsenv` 在 Node 沙箱里通用调度，代码不重写任何站点算法。通用性闸门扩展到 `jsenv/*.js`，回归新增签名正反两用例（共 26 项）。
- 2026-10-24：新增多类型规则引擎与 `flow`/`rules` 子命令（RULE/ 目录、写回双闸门、凭据只走环境变量）。同时修掉两个通用缺陷：① `fetch` 按精确键名取响应头，curl_cffi 路径下 `Content-Type` 取空导致 JSON/纯文本载荷被误判壳页、`ETag`/`Last-Modified` 增量静默失效（现统一大小写不敏感取值）；② `rules.flatten_numbers` 就地消耗输入列表，把规则已采字段掏空，表现为聚合恒为 0（现先拷贝再摊平）。
- 2026-10-16：修复 `output.py` 文件名消毒漏洞——只滤 `\r\n` 不滤 `\t` 等控制字符。mrdx.cn 的 `<title>` 随机带制表符促销尾巴（「新华每日电讯 \t\t\t-微报纸-…」），Windows 拒绝制表符入文件名，触发 Errno 22 落盘失败（现象为「成功」却无 md 文件）。现滤全部控制字符/零宽字符、空白归一、去尾点。
- 2026-10-11：修复 `fetch.py` `engine: browser` 直连路径解包 bug（`browser_html()` 返回三元组 status/html/cookies，原按两元解包抛 ValueError，影响所有 `engine: browser` 站点如 un.org）。
- 2026-10-11：`config/sources.user.yaml` 新增「新华每日电讯」（mrdx.cn）站点规则：`engine: browser` + 正文容器 `div.neirongbox`。版面页/期次页站方返回"服务器错误"属站点真实行为；首页整页含当日全部文章全文，一次抓取即可。
