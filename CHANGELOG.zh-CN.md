# 变更日志

[English](CHANGELOG.md) · [简体中文](CHANGELOG.zh-CN.md)

所有值得注意的变更都记录在此。格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
项目进入 1.0 后使用[语义化版本](https://semver.org/lang/zh-CN/)。

## [未发布]

### 新增

- 侧栏搜索框与搜索视图：`/api/search`（SQLite FTS，零 token，馆员兜底用的是同一个索引）此前在阅读界面没有入口，现在补上。短查询与后端一样走 LIKE 回退。
- macOS/Linux 一键安装脚本（`scripts/install.sh`，可双击的 `scripts/install.command`）与 Windows 一键安装脚本（`scripts/install.ps1`，可双击的 `scripts/install.cmd`）：自动补装 uv、用 uv 装好托管的 Python 3.13、带 `web` 与 `normalize` extra 安装 `iwiki`、有 Node.js 时构建前端、最后跑 `iwiki --help` 自检。可重复执行，绝不代存凭据或自动创建知识库。
- Web 设置页（`/api/settings` 的读写端点 + 前端「设置」视图）：模型分层、推理档、单价、读取限制在保存后对下一次运行即时生效并写回 `iwiki.toml`；凭据（API Key / Base URL）从界面存入系统钥匙串，值只写不读。未知配置键返回 422 而不是被静默忽略。`models.api` 或凭据变更会在无任务运行时即时重配客户端，否则提示需要重启。
- `[models] librarian_reasoning`：查询馆员的推理档可独立于分析档设置（默认沿用分析档）。
- 查询的流式透明化：SSE 新增 `query:tool`（正在读哪一页）、`query:answer_delta`（答案逐字流入）、`query:parsed` / `query:structuring`（笔记被代码解析 / 回退到模型）事件，命令行与 Web 对话面板都会实时展示。
- 前端重构为 Ant Design 管理后台风格：深色侧栏（图标 + 分组菜单 + 页面列表）、顶栏（页数 / 暗色切换，持久化于 localStorage）、常驻右侧对话栏；`window.prompt` / `alert` 全部替换为 antd 的 Modal / message。
- 凭据通过 `iwiki auth set|status|delete` 存入系统钥匙串，环境变量保留为后备。
- `iwiki auth set` 接受常见简写（`BASE_URL`、`API_KEY`），并在存入时校验值：base URL 必须是完整的 `http(s)://` 地址，密钥里混入的空格会在录入时被拒绝，而不是之后以认证错误的形式出现。
- `iwiki sync` 从云盘客户端同步的文件夹中读取新增和变化的文件，只读，支持 `--dry-run`。
- 通过 `uv tool install --editable .` 安装 `iwiki` 命令，不再需要 `uv run`。
- 素材库接口与可回滚的素材撤回：先预览，再以一个提交撤回，只草稿化或删除仅由该素材支撑的页面。
- 逐页更新判定：分析智能体对每个相关的既有页面给出 `update` 或 `unchanged`；未判定的页面会被提出供审查。
- Web API 的令牌认证。绑定到非本机地址时必须提供 `--token` 或 `IWIKI_TOKEN`。
- 未配置模型单价时，成本面板会给出预算未生效的警告。

### 变更

- 对话答案按 Markdown 渲染：查询提示词早就要求馆员在正文里写 `[[slug|显示名]]` 双链（「前端会渲染成可点的引用卡片」），但对话面板此前画的是 pre-wrap 纯文本，括号直接裸露。现在答案走与页面相同的渲染组件，死链照常标红。
- 素材上传与格式转换移出事件循环（`run_in_threadpool`）：此前一次数秒的 PDF 转换会卡住服务器上所有 SSE 流，包括另一个标签页里正在观摩的 ingest 运行。
- **查询再提速（5 题固定集实测：聚合 -5%~-24%，简单事实型问题稳定 -39%（49.8s→30.2s）；单题运行方差大，输出主导型问题受益有限）**：① 馆员推理档默认从「跟随分析档 high」改为独立的 `medium`（实测导航几乎不需要推理，high 档在最终轮空烧约 4k 推理 token）；② `[retrieval] answer_style = "concise" | "thorough"`（默认 concise）——答案答清楚即止，不再铺垫、总结、在正文里复述引用原文（quote 字段已有，写两遍等于同一内容付两遍 token）；③ 根索引直接预载进首轮任务文本（每页一行的目录本就足够小），省掉一整个 read_index 往返，超 30k 字符或分层索引时自动退回工具流程。
- **查询提速（实测 130.5s → 60.9s，输出 token 21,467 → 8,832）**：馆员的模板化研究笔记现在由确定性解析器（`pipelines/answer_notes.py`）转换为 `Answer`，structurer 模型调用只在笔记不合模板时作为回退触发（重试上限 2→1）。质量闸门不变：引用仍逐条机械校验。
- 查询提示词引导一轮并行发出多个 `read_page`，并说明小节标题是机器解析的锚点。
- 差异审查的样式表改为打包进前端，不再从 CDN 加载。
- 只要有计划页面未能写入的摄入，会被报告为 `partial`，并且从不自动合并。
- 已撤回的素材在用 `--force` 重新摄入之前会被拒绝。
- 文档改为英文优先，并提供中文对应版本。

### 修复

- 快速开始里的安装命令少了 `web`/`normalize` extra，导致 `iwiki serve` 报 `No module named 'fastapi'`、Web 上传全部在转换步骤报错。README 与安装脚本现已统一为 `uv tool install --editable '.[web,normalize]'`。
- Ingest 工作台在页面刷新或视图切换后会丢失进行中的任务与审批入口（闸门随后超时自动拒绝）。现在工作台挂载时会重新认领服务器上活着的运行：SSE 重放完整进度、恢复审批卡片，也覆盖跑完等待终审的分支。
- 文件名在 ASCII 下无可读部分时（例如中文文件名），后面的素材会覆盖 `raw/` 中先前的素材。现在此时名字由内容哈希生成。
- 当计划是常规计划时，干运行（dry run）仍可能写入：审批闸门只在计划有风险时才被咨询。
- CLI 回答中的双链和 lint 检查名被 Rich 标记语法吞掉。
- 只要配置了模型，span 就会被导出到托管的收集器。
- 计划中带类型的边可能指向从未被写入的页面。

## [0.1.0] - 2026-12-01

首个公开版本，是 `docs/design.md` 设计的初始实现。

### 新增

- 三层知识库：人工所有的 `raw/`、智能体所有的 `wiki/`，以及共享的 `schema/` 规约，全部位于 git 仓库中。
- 确定性的摄入流水线：转换、分析、审批、逐页编辑、对账。每次摄入是一个分支和一个提交。
- 带索引优先导航与机械校验引用的查询。
- 两层体检：免费的结构检查与基于模型的语义检查，并附带自动修复白名单。
- 派生的 SQLite 索引，可随时从 Markdown 重建。
- 命令行界面，以及带 React 前端的 FastAPI Web 应用。
- 由假模型提供方驱动的离线测试集，以及实时测试集。

### 已知限制

见 README 的「已知限制」一节。
