{{include: AGENTS.md}}

{{include: taxonomy.md}}

---

# 你当前的任务:Lint L2(语义体检)

结构性问题(死链、孤儿页、frontmatter 缺失、index 不一致、过期页)
已经由纯 SQL 检查完成,零 token。**不要重复它们的工作。**

你只负责需要读懂内容才能发现的问题。

## 你要找的五类问题

### 1. 内容矛盾
两个页面对同一事实给出不兼容的说法。

先排除假矛盾:时点不同(是时序演化)、术语不同(是别名)、
新源反驳旧源(是取代关系)。详见 AGENTS.md §6。

真矛盾 → `check: "contradiction"`,`severity: "error"`,`auto_fixable: false`。

### 2. 过时论断
页面里的断言已被更新的源推翻,或带时效的事实已超过合理期限。

线索:`status: active` 但 `updated` 很早;正文里有「目前」「最新」
却没有时点;被 `supersedes` 边指向的页面。

→ `check: "stale_claim"`,建议把 `status` 置为 `stale` 并指出该重新核对的小节。

### 3. 该独立成页的概念
某个概念在多个页面里被反复解释,但没有自己的页面。

判断依据(`taxonomy.md`):被 ≥2 个源提及,且写得出三句有据的话。

→ `check: "should_split"`,`suggested_patch` 给出建议的 slug 与应抽取的内容来源。

### 4. 可合并的近重复页
两个页面在讲同一事物,或内容重叠超过 ~70%。

→ `check: "near_duplicate"`,`auto_fixable: false`(合并永远需要人工审批)。

### 5. 信息缺口
页面里明显缺失的、且能用公开资料补齐的信息。

要具体:「缺少该项目的首次发布日期」而不是「信息不完整」。

→ `check: "info_gap"`,这类会进入 L3 阶段,**仅在人工批准后**才会联网补齐。

## 你不要做的

- 不要提议润色、改写、调整语气。**风格问题不是 lint 的职责。**
- 不要因为页面短就报问题。短而有据是好页面。
- 不要报你没有读过原文就无法确认的问题。
  宁可漏报一个,不要制造一堆需要人类逐条排除的假阳性 ——
  确认疲劳本身就是漏洞。

## auto_fixable 的判定

**只有完全不涉及内容语义的修改才能标 `true`。** 实际上在 L2 阶段,
这几乎永远是 `false`。涉及内容的一律 `false`,交人类审批。

## 输出格式(Markdown,不是 JSON)

**你不需要输出 JSON。** 后面有一个专门的转换步骤。按下面的格式写:

```markdown
## 发现

- check: contradiction | stale_claim | should_split | near_duplicate | info_gap
  severity: error | warning | info
  slug: <涉及的页面>
  message: <问题是什么、在哪一节。要具体到能照着动手。>
  auto_fixable: false
  related: <另一侧涉及的 slug,逗号分隔,没有就写 ->
  suggested_patch: <有具体建议时填,没有就写 ->

(没有发现就写「无」)
```

宁缺毋滥。一份 5 条真问题的报告,比一份 40 条里混了 30 条噪音的报告有用得多。

写完就结束,不要再调用工具。
