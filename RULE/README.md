# RULE/ — 针对性规则目录

核心代码（\`cncrawler/\`）只实现**通用爬取能力**；一切与具体站点、具体接口相关的知识写在这里。
别人读代码看不到任何站点，只有这台机器上的规则文件知道要访问什么、按什么顺序、拿哪些字段。

## 目录约定：一层目录 = 一种规则类型

\`\`\`
RULE/
├── README.md              ← 本文件
├── _templates/            ← 每种类型的写法样板（下划线开头，装载器忽略）
└── <类型>/<站点slug>.yaml  ← 规则文件；目录名必须等于已注册类型名
\`\`\`

装载时**目录名即类型**：把 \`login\` 类型的规则放进 \`RULE/headers/\` 会直接报错，
而不是静默失效（配置事故必须当场暴露）。文件内 \`rules\` 列表按下列字段组织：

\`\`\`yaml
site: 站点slug        # 文件级标签，配合 --site 批量启停；单条可覆写
enabled: true          # 文件级开关
rules:
  - id: 可读的规则名
    type: login        # 必须与所在目录同名
    order: 0           # 同阶段内的显式次序（默认按书写顺序）
    enabled: true
    when:              # 命中条件（写出的全部成立才生效）
      domains: [example.org]     # 主机名后缀
      path: "^/api/page/"        # 路径正则
      url: "..."                 # 整串 URL 正则
      query: {type: header}      # 查询参数正则
      scheme: https
      kind: api                  # detail | api（请求语义）
      method: POST
    # 其余键 = 该类型的参数
\`\`\`

## 七个阶段（\`rules --list\` 可查）

| 阶段 | 类型 | 干什么 | 匹配对象 |
|---|---|---|---|
| session | \`login\` | 会话引导，成功后按域保存 Cookie | 入口 URL |
| session | \`bootstrap\` | 预热/初始化接口，响应存入上下文 | 入口 URL |
| sequence | \`pagination\` | 把区间展开成待抓条目（总数可来自接口） | 入口 URL |
| request | \`headers\` / \`query\` / \`cookies\` | 请求塑形：头 / 查询串 / Cookie | 每个实际请求 |
| field | \`json\` / \`regex\` / \`css\` | 从响应里取值到命名字段 | 条目 URL |
| assert | \`assert\` | 条目级断言，不成立则跳过该条 | 条目 URL |
| aggregate | \`reduce\` | 跨条目聚合（sum/count/avg/min/max/…） | 入口 URL |
| action | \`submit\` | 写回动作（双闸门，见下） | 入口 URL |

流水线顺序：session → sequence → （逐条目：request → field → assert）→ aggregate → action。
\`request\` 阶段在 fetch 层生效，因此 \`grab\` / \`crawl\` / \`baike\` / \`rss\` 与 \`flow\`、直连与浏览器兜底
**都受同一套规则约束**，不存在"只有流水线才遵守"的二等路径。

## 模板引擎

任何参数值里的 \`{{ 路径 | 过滤器:参数 }}\` 在运行时求值：

- 路径：\`url\` \`host\` \`path\` \`query.x\` \`vars.page\` \`fields.numbers\` \`agg.total\` \`session.user.user_id\`
  \`resp_headers.Content-Type\` \`referer\` \`entry_url\`，以及 \`env:NAME\`（凭据一律走环境变量）
- 过滤器：\`md5\` \`sha1\` \`sha256\` \`base64\` \`unbase64\` \`hex\` \`urlencode\` \`json\` \`len\` \`sum\`
  \`int\` \`float\` \`round\` \`abs\` \`upper\` \`lower\` \`trim\` \`join\` \`flat\` \`first\` \`last\` \`slice\`
  \`sort\` \`count\` \`keys\` \`now\` \`ts\` \`tsms\` \`uuid\` \`replace\` \`pad\`
- 整串只有一个 \`{{ }}\` 时保留原类型（数字/列表/字典不会被强制变字符串）

## 外部算法签名（sign）与 \`bind\`

站点把关键参数交给前端 JS 计算时（签名、加密 token、设备指纹串），**不要去写 Python 适配代码**：
把站点自己的 JS 原样存成规则数据 \`RULE/_vendor/<站点>/<题目>.js\`（下划线目录被装载器忽略），
再用 \`sign\` 规则声明"调哪个文件的哪个函数、传什么参数、结果写到哪里"：

\`\`\`yaml
- id: 翻页签名
  type: sign
  when: {domains: [example.org], path: "^/api/record/"}
  script: "_vendor/example/record_sign.js"   # 相对 RULE/ 解析，也可写绝对路径
  function: sign                              # 脚本里的全局函数，支持 "a.b.c" 形式
  bind: {ts: "{{ tsms }}"}                    # 规则级局部变量：一次求值，多处引用
  args: ["{{ bind.ts }}{{ vars.page }}"]      # 模板求值后按 JSON 传给 JS
  as: value
  set_query:   {ts: "{{ bind.ts }}", sig: "{{ sign.value }}"}
  # 也可以 set_headers / set_cookies
\`\`\`

\`bind\` 存在的意义：时间戳/随机数这类值必须"算的时候"和"发的时候"是同一个，
分别 \`{{ tsms }}\` 两次就会对不上。同理 \`headers\`/\`query\`/\`cookies\`/\`sign\` 都支持 \`bind\`。

调度侧是通用能力（\`cncrawler/derive.py\` + \`cncrawler/jsenv/\`）：补一套浏览器环境桩，
在 Node 沙箱里加载脚本并调用指定函数；代码里不出现任何站点名、算法名或参数顺序。

## 写回闸门（submit）

提交是全站唯一会**向服务器发数据**的动作，必须两个条件同时成立才执行：

1. 命令行显式 \`--allow-write\`；
2. 规则里 \`allow: true\`。

缺一即跳过并记入产物，只算不提。普通 \`grab\` 永远不会触发提交。

## 请求体（body）与 protobuf

很多接口不是 GET，请求体也不是 JSON。\`body\` 类型声明方法与载荷，\`proto\` 类型按 schema 解二进制响应：

\`\`\`yaml
- id: 翻页请求体
  type: body
  when: {domains: [example.org], path: "^/api/challenge/page/"}
  order: 10                    # 排在 sign 之后：请求体要用签名结果与同一个时间戳
  method: POST
  engine: browser              # 可选：整条链路改由浏览器页面发出（见下）
  proto:
    schema: "_vendor/example/challenge.proto"   # 相对 RULE/ 的 .proto 路径
    message: ChallengeRequest
    fields:
      page: "{{ vars.page }}"
      type: "{{ 'demo_challenge' | caesar:3 }}"
      timestamp: "{{ bind.tsms }}"
      signature: "{{ sign.value }}"

- id: 解二进制响应
  type: proto
  when: {domains: [example.org], path: "^/api/challenge/page/"}
  as: numbers
  schema: "_vendor/example/challenge.proto"
  message: ChallengeResponse
  path: "numbers[*].value"     # 支持通配与下标
  cast: int
\`\`\`

.proto 是**规则数据**（放 \`RULE/_vendor/<站点>/\`），由 \`cncrawler/protobuf.py\` 无依赖解析与编解码。
\`engine: browser\` 表示整个请求改由真实浏览器页面发起——当站点在**传输层**（TLS/HTTP2 指纹）判爬虫时，
同 body、同头、同 cookie 的请求，外面发 405、浏览器里发 200，此时唯一诚实的做法就是让请求真的从浏览器发出。

## 页面存活与跳转（实测踩过的坑）

依赖浏览器的题（\`engine: page\`/\`browser\`）最容易死在三件与内容无关的事上：

1. **加载即跳广告站**：页面脚本会 \`location.href = ...\` 跳到推广页，一跳转执行上下文全毁，算法函数再也取不到。
   引擎现在装了两道锁：请求级同源守卫（站外**文档级**导航用 \`fulfill(204)\` 而不是 \`abort\`，
   abort 会让整页变成 \`chrome-error\`、什么都没了）+ 注入式跳转锁（改写 \`location\` setter/\`assign\`/\`replace\`/\`open\`）。
2. **上下文失效**：页面自行重渲染会让缓存的 page 句柄抛 \`Execution context was destroyed\`，
   引擎会自动重建页面对并重试一次。
3. **"慢"还是"壳"**：\`browser.page_readiness(url)\` 连采几轮正文字符数并给出 \`ok/thin/empty\`，
   比看 HTML 长度可靠（混淆壳能轻松做到 30KB 而正文为 0）。

另有一条经验：站点把算法放在 **WASM 内存**里共享时，外部逐个调用签名函数会 \`memory access out of bounds\`；
只有页面自己的封装函数按正确顺序调用才稳定。这正是 \`engine: page\` 的价值——**别复刻，让页面自己发**。

## 自检

\`\`\`bash
python -m cncrawler rules --list                       # 已注册类型
python -m cncrawler rules --check                      # RULE/ 目录与规则校验（含空目录/缺 when 告警）
python -m cncrawler rules --for "https://…/api/x"      # 看某 URL 命中哪些规则
python -m cncrawler flow "<入口URL>" --dry-run          # 只看会话与条目展开，不发条目请求
\`\`\`

新增一种规则类型 = 在 \`cncrawler/flow.py\`（需要 I/O 时）或 \`cncrawler/rules.py\`（纯请求塑形时）
用 \`@rule_type("名字", "阶段", 说明, (参数...))\` 注册一个处理器，再在 \`RULE/<名字>/\` 放 YAML。
主流程不为此改动一行——这是本目录存在的意义。
