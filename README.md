# iwiki

**由智能体持续编译和维护的知识库。**

你负责挑选素材、提好问题、做判断;智能体负责摘要、抽取、交叉引用、一致性检查和体检 ——
也就是所有让人类 wiki 必然烂掉的那部分活。

传统 RAG 的结构性缺陷是**知识不沉淀**:每次提问都从原始文档重新检索、现场拼答案,
问完即忘。iwiki 的做法是**先编译,后查询**:素材导入时就完成抽取、整合、关联,
产出一套互相链接的 Markdown 维基;查询直接读它。

| | RAG | iwiki |
|---|---|---|
| 知识增长 | 每次查询独立,无累积 | 复利增长,今天的探索是明天的基础 |
| 关联方式 | 向量相似度(相似 ≠ 相关) | 显式双向链接 + 分类 |
| 可审计性 | 向量库是黑盒 | 纯 Markdown,可读、可编辑、可 diff、可回滚 |
| 边际成本 | 每次查询都付检索 + 长上下文的钱 | 编译付一次,查询便宜 |

实现自 [`docs/design.md`](docs/design.md) 的 **P0(骨架)+ P1(Web 阅读与审批)**。
实测中对设计的刻意偏离记录在 [`docs/deviations.md`](docs/deviations.md)。

---

## 快速开始

```bash
# 1. 安装
uv sync --all-extras

# 2. 模型凭据(只从环境读,iwiki 绝不写入磁盘)
export OPENAI_API_KEY=sk-...
export OPENAI_BASE_URL=https://...        # 用兼容网关时才需要

# 3. 建一个知识库
uv run iwiki init ~/my-wiki
cd ~/my-wiki

# 4. 把素材放进 raw/,然后编译
cp ~/Downloads/paper.pdf raw/docs/
iwiki ingest raw/docs/paper.pdf

# 5. 查询、体检、开 Web 端
iwiki query "这篇论文的核心判断是什么?"
iwiki lint
iwiki serve                                # http://127.0.0.1:8787
```

模型默认是 `hy4`/`hy3`。换成 OpenAI 只改 `iwiki.toml`:

```toml
[models]
analyst = "gpt-5.1"
editor  = "gpt-5.1"
```

---

## 架构:三层 + 三操作

### 三层所有权

所有权边界是整个产品最重要的约束 —— 它决定了信任模型和回滚策略。

| 层 | 路径 | 内容 | 智能体权限 |
|---|---|---|---|
| **L1 Raw** | `raw/` | 你策选的源文件:论文、剪藏、IM 导出、代码快照 | **绝对只读** |
| **L2 Wiki** | `wiki/` | 智能体生成的 Markdown,靠 `[[双链]]` 织成网络 | 可写(受限工具 + 审批) |
| **L3 Schema** | `schema/` | 智能体的工作手册:模板、粒度规则、风格、引用规范 | 只读,可提议 |
| 派生 | `.iwiki/` | SQLite 索引、trace、队列 | 随时可删,从 Markdown 重建 |

`WikiRepo` 里**没有任何方法能写 `raw/` 或 `schema/`**。
没有写入口比一个权限检查更强 —— 即使有 bug 也改不了溯源。

> **L3 是最容易被忽略却最关键的一层。** 它把一个通用聊天机器人约束成一个守规矩的
> 知识库维护者。改 `schema/taxonomy.md` 就改了智能体的行为 —— 而且这个改动在 git 里可见。

### 三个操作

```bash
iwiki ingest <file|dir|url>   # 读源 → 计划 → 审批 → 逐页写入 → 更新索引与日志
iwiki query  "<问题>"          # index 导航 → 顺链展开 → 带引用作答
iwiki lint                     # 体检:矛盾、过时、孤儿、缺口
```

**Ingest 五阶段**(确定性编排,不交给模型决定下一步):

```
①Normalize(纯代码)→ ②Analyze(LLM,只读工具)→ ③人工审批
  → ④Edit(LLM,一页一次调用,并行)→ ⑤Reconcile(纯代码)
```

一份文档往往触发 10–15 个页面的修改。这是正常的,也是这个范式的价值:
新知识要被织进既有网络,而不是堆成一个孤立的新页面。

---

## 为什么这些细节是这样的

### git 是唯一真相源

```
一次 ingest   = 一个 commit(分支 ingest/<slug>,审批后 merge)
一次 lint fix = 一个 commit
一次人工编辑  = 一个 commit
```

把每次 ingest 当作一个「知识 PR」不是比喻,是实现方式:Web 端的审批界面就是 diff review。

- 智能体写坏了 → `git revert`,秒级完整回滚
- 可以 `git blame` 到"这句话是哪次 ingest、依据哪个源写进来的"
- 人工编辑与智能体改动在同一套历史里,无需额外冲突机制
- 整个知识库可以直接 clone 走,无供应商锁定

### 引用覆盖率 100% 是机械保证,不是目标

每个页面必须能追到 `raw/` 的具体位置。`citation_guard` 检查文件和行号是否**真实存在** ——
这是机械校验,不是模型自评,这正是它可靠的原因:
**模型可以编造引用,但编造的引用过不了文件存在性检查。**

### 更新页面强制 `patch_page`

精确字符串替换,`old` 不唯一就报错。防止模型"整页重写"时静默丢掉它这次没看到的既有内容 ——
这是知识库最隐蔽的数据损失路径,git diff 里只会显示"这一页变了",很难发现少了什么。

### raw 层是不可信输入

网页剪藏、IM 消息、外部 PDF 都是**攻击者可控的内容**。知识库投毒的危害是**持久且隐蔽的**:
它不是一次性的错误回答,而是一个会被反复引用的错误事实。

四道防线:

| 防线 | 措施 |
|---|---|
| **① 读写分离** | Analyze 阶段的智能体**没有任何写工具**。读不可信内容的那一步物理上改不了 wiki。 |
| **② 内容标注** | `read_raw` 的返回值由**代码**包裹 `<untrusted_source>`,模型拿不到未标注的源文本。 |
| **③ 注入检测** | 廉价启发式先筛,只有中间地带才问小模型。判不准就隔离进收件箱。 |
| **④ 人类审批 + git** | 敏感操作强制确认;即使漏过,一切可 diff 可回滚。 |

注入检测刻意**不会把安全论文判为攻击** —— 一篇讲提示注入的论文不是攻击,
误判安全文献只会训练用户无脑点过隔离警告,那比漏掉一个源危险得多。

### 自动修复白名单只有四项

死链重定向、frontmatter 补齐、index 重建、孤儿页标记。
**一切涉及内容语义的修改一律需审批。** 模型即使把某条标为 `auto_fixable: true`
也会被重新按白名单判定 —— 否则模型可以把自己说进"无需审批就能改内容"的位置。

### 回写必须人工触发

`worth_archiving` 只是**提议**。自动把模型的自我论断变成"知识",
是知识库污染的最快路径 —— 下一次查询就会把它当作来源引用。

### 人类在回路是设计,不是过渡形态

确认疲劳本身是漏洞,所以审批**分级**:新建页、小节级更新自动通过;
删页、合并、整页重写、≥8 页修改必须人工确认。
无风险的操作不打断你,只在真正重要的地方停下来。

---

## Web 端

```
┌─────────────┬──────────────────────────────┬──────────────┐
│  导航       │  主区                        │  智能体      │
│ ○ 目录      │  [页面阅读 / 编辑]           │  对话        │
│ ○ 知识图谱  │  ├─ 正文(渲染 [[链接]])    │  ├─ 引用卡片 │
│ ○ 最近变更  │  ├─ 溯源栏(可跳 raw 锚点)  │  ├─ gaps     │
│ ○ 收件箱 ③  │  ├─ 入链 / 出链              │  └─ [归档]   │
│ ○ Lint      │  └─ 变更历史(git log)      │              │
└─────────────┴──────────────────────────────┴──────────────┘
```

六个核心界面:Ingest 工作台(转换预览 → 分析流式 → 计划预览带风险勾选 →
并行写入进度 → Diff Review)、页面阅读、知识图谱(孤儿高亮 / 枢纽标注 /
`contradicts` 红边)、收件箱、Lint 看板、成本面板、Trace 回放。

```bash
cd frontend && npm install && npm run build   # 产物进 src/iwiki/web/static/
iwiki serve
```

开发模式:`iwiki serve --port 8787` 配 `cd frontend && npm run dev`(Vite 代理 `/api`)。

---

## 成本控制

一次 ingest 触及 10–15 个页面,成本很容易失控。五个杠杆:

1. **SHA256 增量缓存** —— 文件未变直接跳过,已 ingest 过且未变的源零成本。
2. **分级模型** —— Normalize 不用 LLM;注入检测用小模型;Analyze 用强模型配高 reasoning;
   Edit 有计划在手难度低;Lint L1 零 token。
3. **小节级更新** —— `patch_page` 只重写受影响小节。
4. **读取预算** —— Query 限制最多读 N 页、最多 M 跳,超限返回部分答案 + `gaps`。
5. **硬预算闸门** —— `budget_guard` 是 tripwire 而非警告:超限**中止运行**,
   而不是事后在日志里告诉你钱已经花了。

`iwiki serve` 的成本面板实时可见。
在 `iwiki.toml` 的 `[models.price_in_per_mtok]` 填入你的单价即可看到金额。

---

## 开发

```bash
uv run pytest -q           # 全量测试,离线,零 token
uv run ruff check src tests
uv run pytest -m live      # 走真实网关的用例,默认跳过
```

328 个测试,全部离线运行。关键在 `FakeModelProvider`:
它让 ingest / query / lint 三条流水线、五道 guardrail、审批分级、git 流程
全部可在零 token、零网络下断言 —— 这也正是验证"确定性编排"这一核心工程判断的唯一手段。
如果编排暗中依赖模型决定下一步,这些测试一个都过不去。

安全用例单列:路径穿越、symlink 逃逸、注入源隔离、无溯源页被拒、
`patch_page` 的 `old` 不唯一报错、Editor 越界写被拒、预算 tripwire。

```
src/iwiki/
├── paths.py        路径围栏 —— 所有工具的安全地基
├── markdown.py     frontmatter / wikilink / 小节 / 精确替换
├── repo.py         页面 CRUD + git(回滚、blame、分支)
├── db/             derived.db:可丢弃的派生索引
├── normalize/      确定性格式转换,绝不用 LLM
├── agentlib/       工具、guardrail、agent 工厂、离线假模型、trace
├── pipelines/      ingest / query / lint 的确定性编排
├── web/            FastAPI + SSE
└── schema_seed/    L3 工作手册的默认内容
```

---

## 这个范式唯一真正的失败模式

**人类不再阅读这个 wiki。**

如果人不读,智能体就只是在给自己写日记。
所以阅读体验不是装饰:图谱、溯源跳转、引用卡片、每日变更摘要、
以及把死链在阅读时就显示为死链 —— 这些都是在守住这一条。

---

## 参考

- [Andrej Karpathy, *llm-wiki* Gist(原始提案)](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
- [当文档不再腐烂:从 Karpathy 的 LLM Wiki 到软件工程文档管理](https://zhanwei.wang/zh/posts/when-documentation-stops-rotting)
- [`openai-agents-python`](https://openai.github.io/openai-agents-python/)
