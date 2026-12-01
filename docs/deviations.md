# Deviations from the design

[English](deviations.md) · [简体中文](deviations.zh-CN.md)

This implementation follows the design's architectural judgements: the
three-layer ownership model, immutable `raw/`, `schema/` as the agent's rulebook,
the three operations (ingest, query, lint), deterministic orchestration, and a
human in the loop.

Every departure below has a concrete reason, and most were **measured against a
real model gateway** rather than assumed. Where a claim is an estimate, it says so.

---

## 1. Vector search is a navigation fallback, not an answer source

The design itself anticipates this split (§12), and the implementation follows it.

- The `page_vec` table and sqlite-vec integration are delivered.
- `search_wiki(mode="semantic")` is used only to find **which page to read**.
  Answers always come from full page text.
- **Off by default.** With `embedding.backend = "none"`, semantic mode falls back
  to FTS5 and the system is fully functional.

**Measured constraint:** the gateway this project was first deployed against
returns 404 for `/embeddings`. That supports the design's decision to demote
vectors to a fallback: the knowledge base works without them.

---

## 2. Hierarchical index above a page threshold

Above `retrieval.hierarchical_index_threshold` (default 300) pages, `index.md`
splits into per-category indexes. The root becomes a category directory that the
model reads first to choose a category. Below the threshold it stays a single file.

`rebuild_index()` **merges rather than rewrites**. A human's reorganisation and
rewritten summaries are kept as they are. Only missing entries are added and
entries for deleted pages are removed. The knowledge base belongs to its owner.

---

## 3. Typed links live in frontmatter, not only in `derived.db`

**A tension inside the design:** §3.3 asks for semantic link kinds
(`contradicts`, `supersedes`, …) to be stored in `derived.db` so that Markdown
stays clean, and §5.2 requires `derived.db` to be **deletable and fully
rebuildable from Markdown**. Both cannot hold at once: a link kind stored only in
the database would vanish on rebuild.

**Resolution:** the kind is written to the page's **frontmatter** as `links_out`.
Plain `[[wikilinks]]` in the body contribute `mentions` edges. The body stays
clean, and the database remains fully rebuildable.

Contradictions follow the same rule. They are persisted as
`wiki/_inbox/contradiction-*.md` and re-indexed from those files, so dropping
`derived.db` does not lose an unresolved dispute.

The only non-derivable table is `runs` (cost telemetry), so `rebuild()` **keeps**
it. Losing it loses accounting history, not knowledge.

---

## 4. FTS5 with the trigram tokeniser

The default `unicode61` tokeniser treats a whole Chinese sentence as one token,
which makes keyword search useless in a Chinese knowledge base. With
`tokenize='trigram'`, a substring such as 「知识编译」 is found inside a sentence.

Page `aliases` are also indexed. A search for "RAG" should reach a page titled
「检索增强生成」; otherwise aliases are visible to people and invisible to search.

---

## 5. Model tiers in configuration, and a 32000-token output budget

The design's model name `gpt-5.1` does not exist on the gateway used here, which
serves `hy3` and `hy4`. Model names all live in `iwiki.toml`. No model is
hard-coded in the code.

**Measured:** on a medium analysis task the model spends 5k–9k reasoning tokens,
and `reasoning_effort` set to high, medium, or low made no consistent difference
to that spend (the gateway appears not to honour it). With a 16000-token output
limit, the call failed with `finish_reason='length'` before emitting a single
character. The default is therefore 32000. A truncated plan costs a whole retry,
so headroom is cheaper than frugality.

---

## 6. Chat Completions as the default API surface for custom gateways

**Measured:** the SDK's `/responses` path failed with
`httpx2.ConnectError: [SSL] record layer failure`, while `/chat/completions` on
the same gateway worked. (A direct `curl` to `/responses` succeeded, which points
at the SDK's HTTP behaviour rather than the server.)

`models.api = "auto"` means: when `OPENAI_BASE_URL` is set, use Chat Completions,
the surface every compatible gateway implements; otherwise use the Responses API.
It can be overridden explicitly.

---

## 7. A validate-and-retry layer around structured output

**Measured:** this gateway accepts `response_format: json_schema` with
`strict: true` and then **does not enforce it**. A request for a two-field object
returned `{"city": "Paris"` followed by whitespace until the token limit. The
second field was missing and the JSON was never closed.

So every structured stage goes through `run_structured()`:

1. It still declares `output_type`. On a compliant endpoint such as OpenAI itself,
   this layer costs nothing and changes nothing.
2. It validates with Pydantic. On failure it feeds the **validation error itself**
   back to the model for a retry, which works much better than repeating the
   original instruction.
3. It can extract JSON from a plain-text reply and repair truncated brackets.
4. If everything fails it **raises**. A half-parsed plan is never written.

Point 4 matters most. An ingest plan the system only partly understood must never
reach the wiki. The source is marked `needs_human` and placed in the inbox.

---

## 8. Research and structuring are split into two steps

This is the largest architectural change in the implementation.

**Measured:** on this model, `response_format: json_schema` and tool calling are
**mutually exclusive**. Asked to read a file with a tool and then summarise it, the
model returned `{"summary": "I'll start by reading the requested file..."}` while
the schema was set, and called no tool at all.

So every stage that needs both tools and structured output is split into two agents:

| | Tools | Output |
|---|---|---|
| **Researcher** (analyst, librarian, linter) | Yes | Free-text research notes |
| **Structurer** | **None** | A typed object |

`tools=[]` in `build_structurer()` is not an optimisation. It is a **safety
property**: a structurer can only reshape findings that were already verified, and
it **cannot** go and fetch something a researcher did not check.

This is also the split the design argues for in §4.2 ("separating 'reading the
document' from 'writing the wiki' measurably improves quality"). Here it went from
an optimisation to a requirement.

**Editors are handled differently.** An editor writes through tools, and
`EditorOutput` is only a report. So the editor carries no `output_type`, and the
pipeline **reads the page back from disk** before verifying it. This is strictly
better: the check runs against what was actually written, not against the model's
account of what it wrote. A page that fails verification is **reverted** (new pages
are deleted, modified pages are restored from HEAD) so that a bad page never sits
on disk waiting to be cited by the next query.

---

## 9. Five lessons from live runs, all fixed in code

These problems only appeared when running against a real model. What the fixes
have in common: **each one moves deterministic work back into code.**

### 9.1 The L3 prompts must match the architecture

After the two-step split, `analyst.md` still demanded an `IngestPlan` JSON object.
The model then spent ten tool calls searching `schema/` for a schema file that
does not exist, and used the whole 32000-token budget on reasoning without
producing a character.

Fix: the prompt asks for a Markdown research record instead. `read_schema` was also
removed from the analyst's and editor's tool lists. Their rules are already
composed into their instructions, and a tool that only invites a fruitless search
is worse than no tool.

### 9.2 Deterministic preparation should not be left to the model

This happened twice.

**Editor:** five of six editors spent their entire turn budget on repeated
`read_raw` calls (10–15 each) and wrote no pages. Fix: the pipeline already knows
which raw ranges the plan cites and which template the page type needs, so it
passes both into the task.

**Analyst:** the same problem. For a 429-line paper, the analyst made 18 tool
calls to fetch the text in pieces. Each result stayed in the conversation, so each
later turn was slower, and the analyse stage ran past fifteen minutes. Fix: when
the source is within `normalize.inline_source_chars` (default 48000 characters),
the pipeline sends the **whole source with line numbers** in one go. Line numbers
become something to copy rather than something to count.

Measured on the same arXiv paper (429 lines, 42644 characters):

| | Fetching | Inlined |
|---|---|---|
| Analyst generations | 14 | **4** |
| Tool calls | 28 | **6** |
| Of which `read_raw` | 10+ | **0** |
| Prompt-cache hits | partial | 18432 / 18614 |

Above the threshold the source is still read in ranges, because inlining a book
would overflow the context window.

### 9.3 A schema-valid result is not a correct result

The same gateway defect bit a second time, and this time it failed **silently**.

Given an 18221-token research record, the structurer returned
`{"concepts":[],"contradictions":[],"entities":[],"links":[],...}` and spent the
remaining 17409 tokens on reasoning.

That object **is schema-valid**. Pydantic accepted it and the retry layer never
fired. Worse, `_ensure_source_page()` added a source page to it, so the ingest
looked like it had succeeded with one page. A complete analysis of a Transformer
paper was discarded as a well-formed nothing.

Three changes:

1. **The structurer no longer sets `output_type`.** The schema goes into its
   instructions, and `run_structured()` parses and validates the reply itself,
   with retries. On a compliant endpoint this behaves identically. There is one
   code path and no provider branch.
2. **`run_structured()` takes an `accept` hook** for semantic rejection. An empty
   plan is retried with the specific complaint "there are no pages". An empty plan
   that carries `needs_human` is accepted, because "I cannot make sense of this
   material" is an honest result.
3. **Query citations are verified in the pipeline.** The structurer no longer
   produces structured output a guardrail could intercept. An answer that reads as
   sourced but is not is worse than one that admits a gap.

### 9.4 Parse a format we defined ourselves, in code

The structuring step had become the most fragile link in the chain: two failures,
one of them silent. But the research-record format is **ours**, defined in
`schema/prompts/analyst.md`, so reading it is deterministic work.

`parse_research_record()` therefore runs first. It falls back to the LLM structurer
only when the parser finds no substantive content. The fast path is free, instant,
and **cannot drop an entry**.

The parser is deliberately tolerant. It accepts fields with or without a `-`
prefix, matches headings by keyword, treats ASCII and full-width punctuation as
equivalent, and skips a field it cannot read rather than failing. A partial plan a
model can complete is better than no plan.

> A lesson in the details: the full-width colon is written in code as `：`,
> not as a literal. The first version of the character class was `[::]` (two ASCII
> colons). It looked right, it matched only one of the two, and nothing reported it.

### 9.5 Fixed rules must be enforced in code

`taxonomy.md` says a source page is mandatory. The analyst omitted it anyway, and
all seven of the pages it proposed linked to that missing source page. All seven
editors wrote dead links and were correctly refused, so one missing page cost the
whole ingest.

Fix: `_ensure_source_page()` derives the source slug deterministically, adds the
proposal when it is absent, normalises a differently named one, and gives it
inbound links. A fixed requirement belongs in code, not in a prompt the model may
or may not follow.

---

## 10. Measured cost and latency, far above the design's estimates

The design's log sample reads `142k in / 18k out, $0.47, 86s`, and §8 estimates
$0.3–0.8 per source. On this gateway with hy4 the measured figures are an order of
magnitude higher:

| | Design estimate | Measured (*Attention Is All You Need*, 429 lines, 9 pages) |
|---|---|---|
| Input tokens | 142k | **558k** |
| Output tokens | 18k | **354k** |
| Duration | 86s | **949s** |
| One query | — | 57k in / 22k out, 132s |

The main source of the difference is not the number of pages. It is that most
output tokens are **reasoning tokens**: each of the nine editors reasons through its
page. This is also why `max_output_tokens` has to be 32000.

Practical consequences:

- The design's estimate of "20 sources a week, $40–100 a month" must be recalculated
  for reasoning-heavy models. Budget token volume at five to six times the estimate.
- `[models.price_in_per_mtok]` in `iwiki.toml` is empty by default. The cost panel
  then shows $0.00 but still counts tokens. **Set real prices**, or the dollar budget
  gate does nothing.
- A source taking fifteen minutes means ingest must be an asynchronous job, which
  is why §7.4 calls for a task queue. Measurement confirms it.

---

## 11. An open quality gap: new sources rarely update existing pages

This is the largest unresolved issue in the implementation. It is recorded here
rather than hidden.

**Initial measurement:** after ingesting *Attention Is All You Need* (9 pages), the
BERT paper produced **8 new pages and 0 updates**.

The design expects an ingest to change 10–15 pages and to "synchronously update all
related entries" (§2.4, §4.2). In practice the analyst proposed only `create`
actions.

### It was not a complete failure

The two bodies of knowledge are **connected in structure**:

| | Value |
|---|---|
| Total pages | 17 (concept 7 / entity 8 / source 2) |
| Cross-source links | **15** (BERT side → Transformer side) |
| Citation coverage | 100% |
| Orphan rate | 0% |
| Link density | 7.76 (target 4–8) |

Examples include `entity/bert → concept/transformer` and
`concept/masked-language-model → source/attention`. Because **backlinks are
injected at render time from the link graph** (design §3.3), a reader of
`concept/transformer` does see the BERT pages among its backlinks. Navigation works.
What was missing is the **prose** of the older pages, which still read as if the new
source did not exist.

### Nature of the problem: model judgement, not missing mechanism

The mechanism is all present and tested: the `update` action, `target_sections`,
exact `patch_page` replacement, section-level edits, and approval gating for
whole-page rewrites. The `update` path works in the offline suite. What was missing
was the analyst **judging** that an update was warranted.

### What was changed, and what it did

**Step 1: give the analyst the related pages.** Related existing pages are now
gathered deterministically, from titles and aliases named in the source and from
full-text hits on the source title, and their bodies are passed in full. Before
this, the analyst could not see the pages it would need to update.

**Step 2: make the decision explicit for every related page.** The analyst must
write one line per related page, in a dedicated section, with one of two verdicts:
`update <sections>` or `unchanged <reason>`. A related page with no verdict is
raised as a `needs_human` item rather than silently passed over. `unchanged` is a
legitimate result. The prompt says so, because forcing updates would produce the
meaningless churn that the L3 rules warn against.

**Controlled rerun.** The same starting state (the Transformer-only knowledge base)
and the same BERT source, with only the analyst's input changed:

| | Before step 1 | After step 1 | After step 2 |
|---|---|---|---|
| New pages | 8 | 8 | 7 |
| Updated pages | 0 | 1 | **4** |
| Pages that failed to write | 0 | 0 | 2 |
| Duration | 924s | 1477s | 1317s |

The four updates in the last column were read individually. `self-attention`,
`positional-encoding`, and `multi-head-attention` each add cited, substantive
content, and each states clearly whether a point is a single-source claim or a
cross-source one. `tensor2tensor` gained a cited fact. Quality is good where it
happened.

**The target is not met.** The goal was that at least 30% of the related existing
pages receive a section-level update. Four of the pages were updated, which is well
short of that. Two specific limits remain:

1. **Candidate recall.** Only four existing pages were offered to the analyst for
   the BERT source, namely `entity/tensor2tensor`, `concept/self-attention`,
   `concept/transformer`, and `concept/multi-head-attention`. Relevant pages such as
   `concept/knowledge-compilation` were not offered, because candidate selection
   relies on title and alias hits, and an English source title rarely contains the
   Chinese page titles. A judgement made per page cannot cover a page the analyst
   never sees. This is the current bottleneck.
2. **Overlong updates.** The new paragraphs in `positional-encoding` and
   `self-attention` are well beyond the roughly 400 characters `style.md` allows.
   The content is accurate, but it breaks the style rules.

### The two failures in the controlled run

- **`source/bert`**: "editor made no write call". The source page is the link target
  for everything else in the batch, so its absence leaves every citing page with a
  dead link. Previously the run was still reported as `merged`. It is now `partial`,
  is never merged automatically, and the notes name the missing page.
- **`concept/transformer`**: the editor's output reached the token limit during
  reasoning (`finish_reason='length'`). This is the same family of problem as §9.1.
  Whether the cause is one page's reasoning being too long or the task carrying too
  much context is not yet established, and the two call for different fixes. Raising
  the budget would hide the cause, so it is left open.

### Next steps

- **Fix candidate recall first.** Offer the analyst pages that are semantically
  close to the source, not only pages whose titles match. Then rerun the controlled
  experiment on a fixed pair of sources.
- **Ask about each candidate explicitly.** The judgement section already does this,
  but it is only as good as the candidate list.
- **Keep L3 changes measurable.** Run the fixed two-source benchmark after every
  change to the L3 rules, rather than judging a prompt change from a single run.

Changing this in code is deliberately avoided. Whether a page should be updated is
a semantic judgement. A rule such as "at least N updates" would generate meaningless
edits, which is worse than no edits.

---

## Not in this release

**Design phases P2–P4 are not implemented:**

- **P2** scheduled lint and the full write-back and adjudication workflow. The
  read-only lint board and graph, whitelisted fixes, and `archive_answer()` are
  delivered.
- **P3** connectors for IM, Feishu, Slack, and code repositories, with noise
  reduction and deduplication. The design itself says this phase is harder than it
  looks and needs its own design discussion.
- **P4** multiple knowledge spaces and an evaluation suite with regression tests.

**Three items the design mentions are not implemented.** They are listed here rather
than dropped silently:

1. **A backend for `web_search`.** The tool is wired with the permission model from
   §4.5 (Lint L3 only, after human approval, domain allowlist), but no search service
   is connected. Calling it returns an explicit "not configured; add the material to
   `raw/` and ingest it" rather than pretending to succeed.
2. **Marp slide and Matplotlib chart export** (the "more than text" output in §4.3).
   Archiving an answer as a Markdown synthesis page is delivered (`archive_answer()`).
   Slides and charts are not.
3. **`CodeInterpreterTool`** (§6.4, for generating charts). Left out together with
   item 2.

None of these affects the main compile, query, and audit path, or any safety property.
