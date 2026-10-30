# ADR 0006：飞书文档改走 lark-cli 官方开放接口

日期：2026-10-05
状态：已接受

## 背景

ADR 0005 记录了浏览器渲染路径抓飞书的两个限制：mention-doc 子文档链接目标不在渲染 DOM、块编辑器虚拟化懒加载需要滚动。用户提出改用飞书官方面向 AI Agent 的命令行工具 **lark-cli**（npm 包 `@larksuite/cli`），其 `docs +fetch` 底层是飞书开放接口而非网页爬取。

## 决策

1. 安装官方 CLI（npm 占位包 `lark-cli@0.1.0` 与官方包无关，勿装错），用户已完成 `config init`（自建应用 cli_aa499773baf8c0c1）与 `auth login` 授权，关键权限 `docs:document.content:read`、`wiki:node:read`、`docs:document.media:download` 均已授予。
2. `sources.yaml` 飞书条目 `engine: lark`：`fetch.lark_api_html()` 以子进程调用 `lark-cli docs +fetch --doc <url>`（Windows 下必须 `shutil.which` 解析 `.cmd` 垫片完整路径），兼容其 JSON 信封。
3. 返回的伪 HTML 标记由 `extract.lark_content_to_markdown()` 转结构化 Markdown：`<cite doc-id>` → 站内绝对链接（title 为文字）、`<img src=媒体token>` → `feishu-media://` 占位、`<title>` 进元数据、`<h1>-<h6>/<p>` 对应转换。
4. `--mirror-images` 下 `feishu-media://` 经 `lark-cli docs +media-download` 下载到 `图片/`（CLI 限制 --output 只能落在工作目录内，故以图片目录为子进程 CWD）。

## 实测（2026-10-05）

「库库AI知识库合集」目录页：lark-api 通道 436 字符；**5 条子文档链接全部带标题还原**（此前渲染路径 0 条）；封面图经官方接口下载 29KB 落 `图片/` 并改写相对路径。

## 后果与注意

- ADR 0005 的「飞书站内跳转链接丢失」限制**就此解除**；懒加载滚动仅保留为 lark 通道失败时的浏览器回落路径。
- 授权是用户级 OAuth（device flow），token 过期或换账号需重新 `lark-cli auth login`；抓取范围以账号权限为准——无权限文档接口会拒绝，这是正规权限行为。
- npm 全局安装位置在 C 盘 AppData（工具级安装，不属于用户「代码放 H:\date」规则约束的项目代码）。
- CLI 输出格式若未来变化（content 字段/伪 HTML 语法），转换器需同步更新——已在函数 docstring 标注。
