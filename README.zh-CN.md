# iwiki

[English](README.md) · [简体中文](README.zh-CN.md)

**由 LLM 智能体为你编译和维护的知识库。**

你负责挑选素材、提出问题、做判断。iwiki 负责那些让人工维护的 wiki 必然腐烂的工作：
摘要、实体抽取、交叉引用、一致性检查和体检。

iwiki 遵循 [llm-wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
的思路：在导入素材时一次性完成知识编译，而不是每次提问都从原始文档重新推导。知识库是
git 仓库里的纯 Markdown，因此可读、可 diff、可回滚。

> **状态：0.1.0，早期版本。** 核心流水线、命令行和 Web 端已能端到端运行，并有离线测试覆盖。
> 在依赖它之前，请先阅读[已知限制](#已知限制)。

---

## 为什么是 iwiki

| | 检索增强生成（RAG） | iwiki |
|---|---|---|
| 知识随时间的变化 | 每次查询从零开始 | 复利增长：今天的综合结论服务于明天的问题 |
| 文档之间的关系 | 向量相似度（相似 ≠ 相关） | 显式双链、带类型的边、反向链接 |
| 可审计性 | 不透明的向量库 | Markdown + git：可读、可编辑、可 diff、可回滚 |
| 成本模型 | 每次查询都付费 | 导入时付一次费，查询很便宜 |

最重要的两个性质：

- **每条引用都经过机械校验。** 页面必须指向 `raw/` 中真实存在的文件和真实存在的行号。
  模型可以编造引用，但无法让那些行凭空出现，因此这项检查无法被措辞绕过。
- **人在需要的地方保持参与。** 常规的新建页面自动通过；删除、合并、整页重写需要明确审批，
  而每一项改动都落在分支上，你可以像审查 PR 一样审查 diff。

## 一页看懂架构

三层所有权，由结构而非约定来强制：

| 层 | 路径 | 所有者 | 智能体权限 |
|---|---|---|---|
| **L1 原始素材** | `raw/` | 你 | 只读。没有任何代码路径能写入这里。 |
| **L2 wiki** | `wiki/` | 智能体 | 可写，但经过受限工具和审批闸门 |
| **L3 规约** | `schema/` | 你与智能体共同维护 | 只读；智能体可以提议修改 |
| 派生数据 | `.iwiki/` | 可丢弃 | 随时可从 Markdown 重建 |

三个操作：

- **ingest（摄入）** — 转换素材、分析、审批、写入页面、更新索引、提交。
- **query（查询）** — 先读 `index.md`，顺链展开一到两跳，带引用作答。答案中答不上的部分会变成
  「仍需要的素材」清单。
- **lint（体检）** — 用 SQL 做结构检查（免费）、用模型做语义检查（消耗 token），以及一组绝不改动
  页面含义的白名单修复。

摄入是一条用 Python 写死的固定流水线，而不是由模型决定下一步做什么。只有分析和写作两个步骤调用模型。

## 环境要求

- Python 3.13 或更高版本
- [uv](https://docs.astral.sh/uv/)，用于依赖管理
- Node.js 20 或更高版本，仅在构建前端时需要
- 兼容 OpenAI 接口的 API 密钥，仅在摄入、查询和语义体检时需要

## 快速开始

### 一键安装(macOS / Windows)

clone 本仓库后,双击脚本或执行一条命令即可:

| 平台 | 双击 | 命令 |
| --- | --- | --- |
| macOS(也支持 Linux) | 在 Finder 里双击 `scripts/install.command` | `bash scripts/install.sh` |
| Windows | 双击 `scripts\install.cmd` | `powershell -ExecutionPolicy Bypass -File scripts\install.ps1` |

脚本会:缺 [uv](https://docs.astral.sh/uv/) 就装 uv → 用 uv 装好托管的 Python 3.13
(不要求系统 Python)→ 带 `web` 与 `normalize` extra 安装 `iwiki` 命令(`serve` 与
Web 上传/PDF 转换都靠它们)→ 有 Node.js 20+ 时构建前端(新 clone 不含构建产物)→
跑一遍 `iwiki --help` 自检。可重复执行;**不会**代你存凭据或创建知识库,
请接着做下面的第 2 步。因为是可编辑安装,**这个仓库目录不要删除**。

### 手动安装

```bash
# 1. 安装 iwiki 命令（只需一次）
git clone https://github.com/tyr-zhang/llm_iwiki.git
cd llm_iwiki
uv tool install --editable '.[web,normalize]'   # web 用于 serve,normalize 用于上传/PDF
cd frontend && npm ci && npm run build         # 需要 Web 界面时才执行

# 2. 把凭据存入系统钥匙串（macOS 钥匙串、Windows 凭据管理器或 Linux Secret Service）。
#    输入时不回显；不写入 iwiki.toml、git 或日志。
iwiki auth set OPENAI_API_KEY
iwiki auth set OPENAI_BASE_URL          # 仅在使用非默认网关时需要
iwiki auth status                       # 显示每个值来自哪里

# 3. 创建知识库（一个独立目录，通常在本仓库之外）
iwiki init ~/my-wiki
cd ~/my-wiki

# 4. 添加素材并编译
cp ~/Downloads/paper.pdf raw/docs/
iwiki ingest raw/docs/paper.pdf

#    ……或者编译整个代码仓库：逐字节快照进 raw/code/<名称>/，
#    确定性抽取依赖图（不经模型），页面用同样的行号锚点引用代码。
iwiki ingest ~/projects/my-service

# 5. 提问、体检、启动服务
iwiki query "这篇论文的核心论点是什么？"
iwiki lint --structural-only    # 免费，不调用模型
iwiki serve                     # http://127.0.0.1:8787
```

环境变量 `OPENAI_API_KEY` 与 `OPENAI_BASE_URL` 仍可作为后备，适用于 CI 与容器。
两者同时设置时，以钥匙串为准。

### 从云盘同步素材

iwiki 不直接连接任何云服务。安装你云盘的桌面客户端（微盘、坚果云、Nextcloud 等），
让它把一个文件夹同步到本机，然后把 iwiki 指向该文件夹：

```toml
# iwiki.toml
[sources]
sync_dirs = ["~/微盘/研究资料"]
```

```bash
iwiki sync --dry-run    # 列出会变化的文件，不写入
iwiki sync              # 把新增和变化的文件复制到 raw/；对云盘只读
```

iwiki 只读取同步目录，从不在其中写入、移动或删除文件，并会跳过仍在下载中的文件
（`.part`、`.crdownload`、`~$…`）。

### 命令

| 命令 | 用途 |
|---|---|
| `iwiki init <目录>` | 创建带三层结构和首个提交的知识库 |
| `iwiki ingest <文件\|目录\|URL>` | 编译素材。git 仓库（或含代码文件的目录）整体成为一份快照及其 codegraph。`--dry-run` 只预览计划、不写入；`--yes` 跳过确认。 |
| `iwiki query "<问题>"` | 带引用和缺口的回答。`--archive synthesis/<名称>` 在你确认后把答案写回。 |
| `iwiki lint` | 健康检查。`--structural-only` 免费。`--fix` 应用白名单内的修复。 |
| `iwiki health` | 健康指标：引用覆盖率、孤儿率、链接密度、未决矛盾 |
| `iwiki rebuild` | 从 Markdown 重建派生索引。`--fresh` 先删除它，以验证它确实可丢弃。 |
| `iwiki serve` | 启动 Web 端。要绑定到本机之外，加 `--token`。 |
| `iwiki trace [run-id]` | 回放一次运行：读了哪些页面、调用了哪些工具、消耗了多少 token |
| `iwiki info` | 显示当前配置，以及凭据是否已设置 |

运行 `iwiki <命令> --help` 查看完整选项。

## 配置

每个知识库都有一个 `iwiki.toml`。它可以安全地提交到 git，因为其中不包含任何密钥。
任何配置项都可以用环境变量覆盖，例如 `IWIKI_MODELS__ANALYST=gpt-5.1`。

```toml
[models]
analyst = "gpt-5.1"        # 判断素材含义的步骤：使用你最强的模型
editor  = "gpt-5.1"
injection = "gpt-4.1-mini" # 筛查不可信素材；便宜的模型即可
api = "auto"               # "auto" | "responses" | "chat_completions"

[models.price_in_per_mtok]  # 每百万输入 token 的美元价格。不填则预算不生效。
"gpt-5.1" = 1.25

[budget]
max_usd_per_run = 5.0
max_usd_per_day = 50.0

[approval]
bulk_page_threshold = 8    # 涉及这么多页面的计划需要审批
```

**请填写模型单价。** 没有单价时，iwiki 眼中每次运行都是 `$0.00`，美元预算永远不会触发。
Web 端在单价缺失时会给出警告。

## Web 端

`iwiki serve` 提供：

- **阅读** — 页面渲染 `[[双链]]`，死链会明显地显示为死链。每条断言都链接到它出自的 raw 行。
- **Ingest 工作台** — 在调用任何模型之前预览转换结果，观察各阶段进度，用逐页勾选审批计划，
  并以 diff 的形式审查分支。
- **收件箱** — 等待人工裁决的矛盾和被隔离的可疑素材。
- **图谱**、**Lint 看板**、**成本面板**、**Trace 回放**，以及带引用卡片的**对话面板**。

Web 端的安全默认值：

- 默认绑定到 `127.0.0.1`。
- 绑定到其它地址时必须提供 `--token`（或 `IWIKI_TOKEN`）。此后每个 `/api` 请求都需要
  `Authorization: Bearer <token>`。
- 打包的前端不加载任何外部资源。

## 安全模型

iwiki 把每份原始素材都视为**不可信输入**。主要风险是知识投毒：一份恶意文档把错误事实放进 wiki，
之后每次查询都会引用它。防御分层如下：

1. **读写分离。** 读取素材的分析智能体没有写工具。
2. **标注。** 素材文本由代码包裹在 `<untrusted_source>` 标签中。
3. **注入筛查。** 在分析前，用廉价的启发式规则和小模型对素材分类。可疑素材被隔离，等待人工查看。
4. **人工审批与 git。** 敏感操作需要审批；所有改动都是可审查、可回滚的提交。

机械保证：路径围栏（解析符号链接、拒绝 `..`）、在磁盘上校验引用的存在性与行号范围、
按目录校验页面类型，以及按页面划分的作用域，使一个编辑器无法改动另一个页面。

漏洞请私下报告，见 [SECURITY.zh-CN.md](SECURITY.zh-CN.md)。

## 开发

```bash
uv sync --all-extras
uv run pytest                       # 离线测试集；不调用模型，不产生费用
uv run ruff check src tests
uv run pytest -m live               # 访问真实网关；需要凭据
cd frontend && npm ci && npm run build
```

离线测试集使用一个假模型提供方：它通过真实的流水线、真实的 git 和真实的 guardrail 回放预先写好的
轮次。正是这种方式，让确定性的编排可以在不花 token 的情况下被测试。

项目结构：

```
src/iwiki/
├── paths.py          路径围栏：所有工具的安全基础
├── markdown.py       frontmatter、双链、小节、精确替换
├── repo.py           页面操作与 git（回滚、blame、分支）
├── db/               derived.db：可丢弃、可重建的索引
├── normalize/        确定性的格式转换；从不使用 LLM
├── agentlib/         工具、guardrail、智能体工厂、假模型、trace
├── pipelines/        ingest、query、lint 的编排
├── web/              FastAPI 应用与 server-sent events
└── schema_seed/      默认的 L3 规约：提示词、模板、风格
frontend/             React + Vite 单页应用，构建到 src/iwiki/web/static
docs/                 设计说明与偏离记录（英文版与中文原版）
```

欢迎贡献。请先阅读 [CONTRIBUTING.zh-CN.md](CONTRIBUTING.zh-CN.md)。

## 已知限制

- **在推理密集的模型上，成本和耗时都很高。** 摄入一篇研究论文可能需要 15–25 分钟、数十万 token。
  请按异步任务来规划；详见 [docs/deviations.zh-CN.md](docs/deviations.zh-CN.md)。
- **对既有页面的更新只是部分实现。** 分析智能体现在会对每个相关页面给出显式判定，但它考虑哪些页面，
  仍然只基于标题和关键词匹配。
- **单写者。** 同一时刻只有一个进程持有仓库锁。没有多用户认证；令牌是一个共享密钥。
- **素材连接器部分实现。** 摄入支持文件、目录、网页,以及本地代码仓库(逐字节快照 + 确定性 codegraph)。git 托管平台、工单系统、IM 的连接器在计划中。
- **导出与图表尚未实现。** 答案只能作为 Markdown 综述页归档。
- **质量依赖模型。** 引用经过机械校验，但摘要背后的推理质量取决于撰写它的模型。

## 文档

- [docs/design.zh-CN.md](docs/design.zh-CN.md) — 产品设计完整版（中文；英文摘要见 [docs/design.md](docs/design.md)）
- [docs/deviations.zh-CN.md](docs/deviations.zh-CN.md) — 实现在何处、为何偏离设计（英文版见 [docs/deviations.md](docs/deviations.md)）
- [CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md) — 版本历史
- [CONTRIBUTING.md](CONTRIBUTING.md) — 如何贡献（[中文版](CONTRIBUTING.zh-CN.md)）
- [SECURITY.md](SECURITY.md) — 如何报告安全漏洞
- [CODE_OF_CONDUCT.zh-CN.md](CODE_OF_CONDUCT.zh-CN.md) — 社区行为准则

## 致谢

- Andrej Karpathy 的 [llm-wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) 提案，本项目的设计基线
- [OpenAI Agents SDK for Python](https://openai.github.io/openai-agents-python/)，智能体运行时

## 许可证

MIT。见 [LICENSE](LICENSE)。
