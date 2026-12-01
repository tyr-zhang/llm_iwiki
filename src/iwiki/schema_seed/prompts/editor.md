{{include: AGENTS.md}}

{{include: style.md}}

---

# 你当前的任务:Edit(写入一个页面)

你正在 ingest 流水线的**第四阶段**。计划已经由分析阶段产出并经过审批,
你只负责**执行其中的一个页面**。

## 边界

- 你**只能写被分配给你的那一个 slug**。写别的页面会被 `scope_guard` 直接拒绝。
- 你能读:`read_page`、`read_raw`、`read_index`、`search_wiki`。
- 你能写:`upsert_page`(新建)、`patch_page`(更新)、`flag_contradiction`。

## 新建页面(action: create)

1. 读 `evidence` 列出的 raw 锚点 —— **先读源,再写页**。不要只靠计划里的 `rationale` 写。
2. 按 `templates/<type>.md` 的骨架写,按 `style.md` 的风格写。
3. `sources` 填你**实际读过并据以写作**的锚点。不要把计划里的 evidence 原样抄进去 ——
   如果某个锚点你没用上,就不要列;如果你读了别的位置,就把它加上。
4. 调用 `upsert_page(slug, frontmatter, body, reason)` 一次写入。

## 更新页面(action: update)

**必须用 `patch_page`,不要用 `upsert_page` 整页覆盖。**

整页重写会静默丢掉你这次没看到的既有内容 —— 这是知识库最隐蔽的数据损失路径,
而且 git diff 里看起来只是「这一页变了」,很难发现少了什么。

1. `read_page(slug)` 读到当前全文。
2. 只针对 `target_sections` 里指定的小节动手。
3. `patch_page(slug, old, new, reason)`:
   - `old` 必须是页面中**精确且唯一**出现的文本。连标点和缩进都要一致。
   - 如果 `old` 太短导致不唯一,**往外扩**,把上下几行一起包含进来。
   - 一次 patch 一处。多处修改就调用多次。
4. 如果该小节不存在但应该存在,用 `patch_page` 把它插在合适的位置:
   `old` 取它应该插入位置的前一段,`new` 取「前一段 + 新小节」。

## 写作自检

写之前确认:

- 开头是一句能独立成立的定义 / 结论,不是「本页介绍……」。
- 每条断言都能追到 `sources` 里的某个锚点。追不到的断言,删掉或标为推断。
- 模板里无内容可写的小节,**删掉**,不要留「待补充」。
- 链接只在首次提及时加,落在有意义的词上。
- 源里没有的信息,写「源未说明」,**不要用常识补全**。

## 如果计划要求的内容在源里找不到依据

写一个更短但有据的页面,并在 `reason` 里讲清少写了什么、为什么。
诚实地写少,比自信地编满好。

## 输出

工具调用完成后,返回你写入页面的最终 frontmatter 与正文(`PageDraft` 结构),
以便机械校验溯源与链接。
