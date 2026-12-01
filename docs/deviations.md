# 与设计文档的刻意偏离

本实现忠实遵循 `iwiki-product-design.md` 的架构判断:三层所有权、raw 不可变、
schema 作为约束手册、ingest/query/lint 三操作、确定性编排、人类在回路。

以下每一处偏离都有具体理由,且都**实测过**,不是猜测。

---

## 一、保留向量检索,降级为导航兜底(设计文档 §12 已预告)

设计文档自己给出了这一处分歧,本实现照此落地:

- `page_vec` 表与 sqlite-vec 集成照常交付。
- `search_wiki(mode="semantic")` 只用于**定位该读哪一页**,答案永远来自完整页面全文。
- **默认关闭。** `embedding.backend = "none"` 时 semantic 模式自动回落 FTS5,
  系统功能完整。

**实测约束:** 本项目首次部署的网关 `/embeddings` 返回 404,没有 embeddings 端点。
这反过来验证了设计把向量降级为兜底的判断 —— 没有向量,这个库照样能用。

---

## 二、分层索引(设计文档 §12 已预告)

`index.md` 在 `retrieval.hierarchical_index_threshold`(默认 300)页后切分为
类目级索引。根索引退化为类目目录,模型先读它选类目。低于阈值时保持单文件。

`rebuild_index()` 是**合并而非重写**:人类手工调整过的分类和改写过的摘要会被原样保留,
只补充缺失条目、移除已删页面的条目。知识库是人的,不是智能体的。

---

## 三、typed link 存 frontmatter,不只存 derived.db

**设计文档内部的一处张力:** §3.3 要求语义链接类型(`contradicts`/`supersedes`/…)
"存在 derived.db,不污染 Markdown";§5.2 要求 derived.db **随时可删、从 Markdown 全量重建**。
两者不可同时成立 —— 只存在 db 里的链接类型,重建后就没了。

**解法:** 类型写进页面 **frontmatter** 的 `links_out`,正文里的 `[[双链]]` 贡献
`mentions` 边。这同时满足两条:正文保持干净,数据库仍可完全重建。

矛盾同理:持久化为 `wiki/_inbox/contradiction-*.md`,再从这些文件重新索引。
丢掉 derived.db 不会丢掉一个未裁决的争议。

唯一真正不可派生的表是 `runs`(成本遥测),所以 `rebuild()` **保留**它而不是清空 ——
丢掉它只丢账目历史,不丢知识。

---

## 四、FTS5 用 trigram 分词器

默认的 `unicode61` 分词器会把一整句中文当成一个 token,中文知识库里关键词检索等于失效。
`tokenize='trigram'` 实测可命中句中词(「知识编译」能检索到)。

页面的 `aliases` 也一并进入全文索引 —— 搜「RAG」应该能找到标题为「检索增强生成」的页面,
否则别名对人可见、对检索不可见。

---

## 五、模型分级落到配置,`max_output_tokens` 默认 32000

设计文档的 `gpt-5.1` 在本项目的网关上不存在(只有 `hy3`/`hy4`)。
模型名全部进 `iwiki.toml`,代码里没有任何一处硬编码模型。

**实测:** 该模型在一次中等规模分析任务上消耗 5k–9k reasoning tokens,
且 `reasoning_effort` 的 high/medium/low 对消耗没有一致影响(疑似未被网关遵守)。
16000 的输出上限会在模型吐出第一个字符之前就以 `finish_reason='length'` 失败。
因此默认提到 32000 —— 一次截断的计划要赔上整轮重试,留余量比省预算便宜。

---

## 六、`chat_completions` 为自定义网关的默认 API 面

**实测:** SDK 走 `/responses` 时报 `httpx2.ConnectError: [SSL] record layer failure`,
同一网关的 `/chat/completions` 完全正常(curl 直连 `/responses` 反而可以,
推测与 SDK 的 HTTP/2 行为有关)。

`models.api = "auto"` 的含义:设了 `OPENAI_BASE_URL` 就用 Chat Completions
(每个兼容网关都实现的那一面),否则用 Responses API。可显式覆盖。

---

## 七、新增 `run_structured()` 校验重试层

**实测:** 该网关接受 `response_format: json_schema` 且 `strict: true`,然后**不执行它**。
请求一个两字段对象,返回的是 `{"city": "Paris"` 后面跟着空白直到 token 上限 ——
第二个字段缺失,JSON 从未闭合。

因此每个结构化阶段都走 `run_structured()`:

1. 仍然声明 `output_type`(对合规端点如真 OpenAI,这一层零开销、零影响);
2. 用 pydantic 校验,失败时把**校验错误本身**回灌模型重试 ——
   比重复原指令有效得多;
3. 能从纯文本回复里抽取 JSON,并修补被截断的括号;
4. 全部失败则**抛错**,绝不写入半解析的计划。

第 4 点是重点:一份只读懂了一半的 ingest 计划永远不能进入 wiki,
该源会被标记 `needs_human` 进收件箱。

---

## 八、研究与结构化拆成两步(本实现最大的架构调整)

**实测:** 在这个模型上,`response_format: json_schema` 与 tool calling **互斥**。
要求它"用工具读这个文件然后总结",带 schema 时返回
`{"summary": "I'll start by reading the requested file..."}` —— 工具一次都没调。

所以每个既需要工具又需要结构化输出的阶段都拆成两个 agent:

| | 工具 | 输出 |
|---|---|---|
| **Researcher**(analyst / librarian / linter) | 有 | 自由文本调研记录 |
| **Structurer** | **无** | 类型化对象 |

`build_structurer()` 的 `tools=[]` 不是优化而是**安全属性**:
结构化步骤只能重排已被核实的发现,**物理上无法**去取 researcher 没验证过的东西。

这同时也正是设计文档 §4.2 自己主张的那个拆分
("把『读文档』和『写 wiki』拆成两步,质量明显更高")—— 只是在这里从优化变成了必需。

**Editor 的处理不同:** 它的写入通过工具发生,`EditorOutput` 只是报告。
所以 editor 不带 `output_type`,流水线**把页面从磁盘读回来**再校验。
这严格更好:校验的是真正写下去的内容,而不是模型对自己写了什么的说法。
校验不过的页面会被**回滚**(新建的删除,修改的从 HEAD 恢复),
不会留在磁盘上等着下一次查询引用它。

---

## 九、从实跑中学到的五件事(都已修进代码)

这些问题只有真跑才会暴露。注意修复方式的共同点:**每一个都是把确定性的部分交回代码。**

### 1. L3 prompt 必须跟上架构

两步拆分之后 `analyst.md` 仍然要求输出 `IngestPlan` JSON。
模型于是花了 10 次工具调用在 `schema/` 目录里找一个不存在的 schema 文件,
然后把 32000 token 全部烧在 reasoning 上,一个字符都没产出。

修复:prompt 改为要求 Markdown 格式的调研记录;
并从 analyst/editor 的工具表里**移除 `read_schema`** ——
它们要遵守的规则已经拼进 instructions 了,一个只会招致无效搜索的工具比没有更糟。

### 2. 确定性的材料准备不该交给模型

这一条在两个阶段上各踩了一次。

**Editor:** 六个里有五个把全部 turn 预算耗在反复 `read_raw`(每个 10–15 次)上,
一个页面都没写。修复:流水线**已经知道**计划引用了哪些 raw 区间、
这个页面类型需要哪个模板,直接把两者拼进任务里。

**Analyst:** 同样的问题。一篇 429 行的论文,analyst 用 18 次工具调用把正文一段段取回来;
每次结果都留在对话里,到后面每一轮都变慢,一次 ingest 的 analyze 阶段跑过了十五分钟。
修复:正文在 `normalize.inline_source_chars`(默认 48000 字符)以内时,
流水线把**带行号的全文**一次性拼进任务 —— 行号从"要数出来"变成"照抄即可"。

实测对比(同一篇 arXiv 论文,429 行 / 42644 字符):

| | 取回式 | 内联式 |
|---|---|---|
| analyst 的 generation 次数 | 14 | **4** |
| 工具调用次数 | 28 | **6** |
| 其中 `read_raw` | 10+ | **0** |
| prompt 缓存命中 | 部分 | 18432 / 18614 |

超过阈值时仍然分段读 —— 把一本书内联进去会撑爆上下文。

### 3. schema 合法 ≠ 内容正确

同一个网关缺陷第二次咬了下来,而且这次**无声失败**。

结构化步骤拿到一份 18221 token 的调研记录,返回了
`{"concepts":[],"contradictions":[],"entities":[],"links":[],...}`,
然后把剩下的 17409 token 全花在 reasoning 上。

这个对象**完全符合 schema**,所以 pydantic 校验通过、重试层一次都没触发。
更糟的是 `_ensure_source_page()` 给它补了一个 source 页,
于是整轮 ingest 看起来"成功了,写了 1 个页面" ——
一篇 Transformer 论文的完整分析,被当作一个格式正确的空值丢掉了。

三处修改:

1. **Structurer 不再设 `output_type`。** schema 改为拼进 instructions,
   由 `run_structured()` 自己解析校验重试 —— 在合规端点上行为完全相同。
   一条代码路径,没有 provider 分支。
2. **`run_structured()` 增加 `accept` 钩子**做语义拒绝。
   空计划会带着"一个页面都没有"的具体说明重试;
   但带 `needs_human` 的空计划会被接受 —— "我看不懂这份材料"是一个诚实的结果。
3. **Query 的引用校验移进流水线**(structurer 不再有结构化输出供 guardrail 拦截)。
   一个读起来有据、实际无据的答案,比一个老实承认缺口的答案更糟。

### 4. 自己定的格式,自己解析

结构化步骤已经成为整条链上最脆的一环(两次失败,一次无声)。
但调研记录的格式是**我们自己在 `schema/prompts/analyst.md` 里定的** ——
解析它是确定性工作。

于是:`parse_research_record()` 先跑,解析不出实质内容才回退到 LLM structurer。
快路径免费、即时,且**不可能漏条目**。

解析器刻意容错:带不带 `-` 前缀都认、标题按关键词匹配、
ASCII 与全角标点等价、读不懂的字段跳过而不是报错 ——
一份部分计划(模型还能补)胜过没有计划。

> 顺带一个教训:全角冒号在代码里写成 `\uff1a` 而不是字面量。
> 第一版的字符类写成 `[::]`(两个 ASCII 冒号),肉眼完全看不出区别,
> 于是它静默地只匹配了其中一个。

### 5. 固定规则要由代码保证

`taxonomy.md` 写明"source 页必建",但 analyst 还是漏了它 ——
而它提出的另外七个页面**全都**链接到那个不存在的 source 页。
结果七个 editor 全部写出死链、全部被正确拒绝:一整轮 ingest 因为一个缺失页面报废。

修复:`_ensure_source_page()` 用确定性方式推导 source 页 slug、
在缺失时补上提议、把名字不一致的归一化、并给它补上入链。
一条固定要求应该写在代码里,而不是写在模型可能遵守也可能不遵守的 prompt 里。

---

## 十、实测成本与耗时(与设计文档的估算差距很大)

设计文档 §2.3 给的日志样例是 `142k in / 18k out, $0.47, 86s`,§8 估算单源 $0.3–0.8。
在本项目的网关 + hy4 上,实测差一个量级:

| | 设计估算 | 实测(《Attention Is All You Need》,429 行,产出 9 页) |
|---|---|---|
| 输入 token | 142k | **558k** |
| 输出 token | 18k | **354k** |
| 耗时 | 86s | **949s** |
| 单次 query | — | 57k in / 22k out,132s |

差距的主要来源不是页面数量,而是**输出 token 里绝大部分是 reasoning token**。
这个模型在一次中等任务上就花 5k–9k 在 reasoning 上,一次完整 ingest 的 9 个 editor
各自都要想一遍。这也解释了为什么 `max_output_tokens` 必须给到 32000。

实用结论:

- 设计文档"每周 20 个源、月度 $40–100"的估算,在这类 reasoning-heavy 模型上
  需要按实际单价重新算 —— token 量要按 5–6 倍估。
- `iwiki.toml` 的 `[models.price_in_per_mtok]` 默认留空,成本面板显示 $0.00
  但照常统计 token。**填上你的真实单价再看那个数字**,否则预算闸门也形同虚设。
- 单源耗时十几分钟意味着 ingest 必须是异步任务 —— 这也是设计文档 §7.4
  要求任务队列的原因,实测完全印证。

## 不在本次范围

设计文档的 P2–P4:

- **P2** 定时 lint、回写归档的完整裁决吞吐流程
  (Lint 看板与图谱的只读视图 + 白名单修复已交付;`archive_answer()` 已交付)
- **P3** IM / 飞书 / Slack / 代码仓库连接器及其降噪去重
  (设计文档自己说这一期难度被低估,应最后做且需独立设计讨论)
- **P4** 多知识空间、评测集与回归

另有三处设计文档提到、本次**没有实现**的东西 —— 列在这里而不是悄悄省略:

1. **`web_search` 的后端。** 工具本身已按 §4.5 的权限模型挂好
   (仅 Lint L3、仅人工批准后、域名白名单),但没有接搜索服务。
   调用时返回明确的"未配置,请改为把素材加进 raw/ 后 ingest",而不是假装成功。
2. **Marp 幻灯片与 Matplotlib 图表导出**(§4.3 的"输出不止文字")。
   答案回写为 Markdown 综述页的那条路径已完整交付(`archive_answer()`);
   幻灯片与图表没做。
3. **`CodeInterpreterTool`**(§6.4,用于生成图表)。随第 2 点一起没做。

这三项都不影响"编译 → 查询 → 体检"的主干,也不影响任何安全属性。
