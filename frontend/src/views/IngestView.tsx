/**
 * Ingest workbench (design §7.3 ①).
 *
 *   drop a file → [Normalize] preview, free → [Analyze] streamed →
 *   plan preview with risk checkboxes → [Edit] live progress → [Diff review]
 *
 * The normalize preview comes before any model call on purpose: it is the last
 * point where a bad PDF extraction can be fixed for nothing. And the plan
 * preview is where the graded approval lands — high-risk proposals are listed
 * separately and must be unchecked deliberately, because a confirmation
 * dialog people click through is not a control.
 *
 * Runs are minutes-long, so the bench reattaches: on mount it adopts the
 * live run from the server instead of showing an empty page. A reload or a
 * view switch unmounts this component and drops its state, but the backend
 * keeps the run (and its SSE stream replays every buffered event), so the
 * workbench can pick the story back up exactly where it left off.
 */

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import 'diff2html/bundles/css/diff2html.min.css'
import { api, ProposedPage, RunStatus, subscribe } from '../api'

type Stage = 'idle' | 'normalize' | 'screen' | 'analyze' | 'approval' | 'edit' | 'reconcile' | 'done'

interface StageEvent {
  name: string
  text: string
  tone?: 'ok' | 'warn' | 'err'
}

export function IngestView({ onNavigate }: { onNavigate: (slug: string) => void }) {
  const client = useQueryClient()
  const [source, setSource] = useState('')
  const [preview, setPreview] = useState<Awaited<ReturnType<typeof api.normalize>> | null>(null)
  const [runId, setRunId] = useState<string | null>(null)
  const [stage, setStage] = useState<Stage>('idle')
  const [events, setEvents] = useState<StageEvent[]>([])
  const [status, setStatus] = useState<RunStatus | null>(null)
  const [rejected, setRejected] = useState<Set<string>>(new Set())
  const [diff, setDiff] = useState<{ files: string[]; diff: string } | null>(null)
  const unsubscribe = useRef<(() => void) | null>(null)

  useEffect(() => () => unsubscribe.current?.(), [])

  const normalize = useMutation({
    mutationFn: (input: string) =>
      api.normalize(input, input.startsWith('http://') || input.startsWith('https://')),
    onSuccess: (data) => setPreview(data),
  })

  const upload = useMutation({
    mutationFn: (file: File) => api.upload(file),
    onSuccess: (data) => {
      // Same-name uploads never overwrite a different source server-side;
      // the note says where the upload actually landed.
      if (data.note) pushEvent('upload', data.note, 'warn')
      setSource(data.source_id)
      normalize.mutate(data.source_id)
    },
  })

  function pushEvent(name: string, text: string, tone?: StageEvent['tone']) {
    setEvents((current) => [...current, { name, text, tone }])
  }

  async function refreshStatus(id: string) {
    const next = await api.ingestStatus(id)
    setStatus(next)
    return next
  }

  function start() {
    if (!preview) return
    setEvents([])
    setDiff(null)
    setRejected(new Set())
    api
      .startIngest({ source: preview.path })
      .then(({ run_id }) => {
        setRunId(run_id)
        setStage('normalize')
        unsubscribe.current = subscribe(`/api/ingest/${run_id}/events`, (name, data) => {
          handleEvent(name, data, run_id)
        })
      })
      .catch((error) => pushEvent('error', String(error), 'err'))
  }

  function handleEvent(name: string, data: Record<string, any>, id: string) {
    switch (name) {
      case 'normalize:done':
        setStage('screen')
        pushEvent(name, `① 转换完成 · ${data.path} · ${data.lines} 行${data.cached ? '(缓存命中)' : ''}`)
        for (const note of data.notes ?? []) pushEvent(name, `⚠ ${note}`, 'warn')
        break
      case 'screen:done':
        if (data.verdict === 'injection') {
          pushEvent(name, `⚠ 注入检测命中,源已隔离:${data.reason}`, 'err')
          setStage('done')
        }
        break
      case 'analyze:start':
        setStage('analyze')
        pushEvent(name, `② 分析中(${data.model},只读工具)`)
        break
      case 'analyze:done':
        pushEvent(
          name,
          `② 计划影响 ${data.pages} 个页面` +
            (data.contradictions ? `,${data.contradictions} 处矛盾` : '') +
            ` · $${Number(data.cost ?? 0).toFixed(4)}`,
        )
        break
      case 'analyze:failed':
        pushEvent(name, `② 未能产出可用计划:${data.error}`, 'err')
        setStage('done')
        break
      case 'approval:waiting':
        setStage('approval')
        pushEvent(name, '③ 等待你的审批', 'warn')
        void refreshStatus(id)
        break
      case 'approval:done':
        pushEvent(name, `③ ${data.approved ? '已通过' : '已拒绝'} ${data.note ?? ''}`)
        break
      case 'edit:start':
        setStage('edit')
        pushEvent(name, `④ 并行写入 ${(data.pages ?? []).length} 个页面`)
        break
      case 'edit:page:done':
        pushEvent(name, `   ✓ ${data.slug}`, 'ok')
        break
      case 'edit:page:rejected':
      case 'edit:page:failed':
      case 'edit:page:noop':
        pushEvent(
          name,
          `   ✗ ${data.slug} — ${(data.problems ?? []).join('; ') || data.error || '未写入'}`,
          'err',
        )
        break
      case 'reconcile:start':
        setStage('reconcile')
        break
      case 'reconcile:done':
        pushEvent(name, `⑤ 反链 / 索引 / 日志已更新 · commit ${String(data.commit ?? '').slice(0, 8)}`)
        break
      case 'skipped':
        pushEvent(name, '↷ 源未改动,跳过(零成本)')
        setStage('done')
        break
      case 'finished':
        setStage('done')
        void refreshStatus(id).then((next) => {
          client.invalidateQueries({ queryKey: ['pages'] })
          if (next.outcome?.branch) api.diff(id).then(setDiff).catch(() => undefined)
        })
        break
    }
  }

  function approve(approved: boolean) {
    if (!runId) return
    api
      .approve(runId, { approved, rejected_pages: [...rejected] })
      .then(() => setStage('edit'))
      .catch((error) => pushEvent('error', String(error), 'err'))
  }

  // Reattach: adopt the server's live run on mount. Without this, a reload or
  // view switch during a minutes-long ingest parks the run at its approval
  // gate with no UI left to resolve it (the gate then times out and rejects).
  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const { live } = await api.runs()
        const run = live.find((r) => r.op === 'ingest') // registry: newest first
        if (cancelled || !run) return
        if (run.status === 'running') {
          setRunId(run.run_id)
          // Replay drives everything: progress events, the approval card,
          // and — once the stream finishes — outcome + diff review.
          unsubscribe.current = subscribe(`/api/ingest/${run.run_id}/events`, (name, data) => {
            handleEvent(name, data, run.run_id)
          })
          return
        }
        // Finished run: reattach only if its review branch still exists.
        // A merged or discarded run has nothing left to decide.
        const detail = await api.ingestStatus(run.run_id)
        if (cancelled || !detail.outcome?.branch) return
        const branchDiff = await api.diff(run.run_id).catch(() => null)
        if (cancelled || !branchDiff) return
        setRunId(run.run_id)
        setStatus(detail)
        setStage('done')
        setDiff(branchDiff)
      } catch {
        // Server unreachable: an empty bench is the honest state.
      }
    })()
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const plan = status?.plan
  const proposals: ProposedPage[] = plan
    ? [...plan.syntheses, ...plan.entities, ...plan.concepts]
    : []

  return (
    <div>
      <h1>Ingest 工作台</h1>
      <p className="muted small">
        读源 → 产出计划 → 你审批 → 逐页写入 → 更新索引与日志。
        一次 ingest 是一个「知识 PR」:写在分支上,合并前你能看到完整 diff。
      </p>

      <div className="card">
        <div className="row">
          <input
            placeholder="raw/docs/paper.pdf 或 https://…"
            value={source}
            onChange={(event) => setSource(event.target.value)}
            onKeyDown={(event) => event.key === 'Enter' && normalize.mutate(source)}
          />
          <button onClick={() => normalize.mutate(source)} disabled={!source || normalize.isPending}>
            {normalize.isPending ? '转换中…' : '① 转换'}
          </button>
          <label className="small muted" style={{ whiteSpace: 'nowrap' }}>
            <input
              type="file"
              style={{ display: 'none' }}
              onChange={(event) => {
                const file = event.target.files?.[0]
                if (file) upload.mutate(file)
              }}
            />
            <span style={{ cursor: 'pointer', textDecoration: 'underline' }}>或上传文件</span>
          </label>
        </div>
        {normalize.error ? <p className="pill err">{String(normalize.error)}</p> : null}
      </div>

      {preview ? (
        <div className="card">
          <div className="spread">
            <strong>① 转换预览 · {preview.title}</strong>
            <span className="small muted">
              {preview.normalizer} · {preview.lines} 行 {preview.cached ? '· 缓存命中' : ''}
            </span>
          </div>
          <p className="small muted">
            此时还没有花任何 LLM 的钱。先看一眼转换质量 —— 这里改正一个糟糕的抽取是免费的。
          </p>
          {preview.notes.map((note) => (
            <p key={note} className="pill warn">{note}</p>
          ))}
          <div className="log">{preview.markdown.slice(0, 4000)}</div>
          <div className="row" style={{ marginTop: 10 }}>
            <button className="primary" onClick={start} disabled={stage !== 'idle' && stage !== 'done'}>
              ② 开始分析
            </button>
          </div>
        </div>
      ) : null}

      {events.length > 0 ? (
        <div className="card">
          <strong>执行进度</strong>
          {events.map((event, index) => (
            <div
              key={index}
              className={`stage ${event.tone === 'err' ? 'fail' : 'done'}`}
            >
              <span className="dot" />
              <span className={event.tone === 'err' ? 'pill err' : ''}>{event.text}</span>
            </div>
          ))}
          {stage !== 'done' && stage !== 'approval' ? (
            <div className="stage active">
              <span className="dot" />
              <span className="muted">进行中…</span>
            </div>
          ) : null}
        </div>
      ) : null}

      {stage === 'approval' && plan ? (
        <div className="card" style={{ borderColor: 'var(--warn)' }}>
          <h2 style={{ marginTop: 0 }}>③ 计划预览 — 需要你的裁决</h2>
          <p className="small muted">{plan.source_summary}</p>
          {(status?.approval_reasons ?? []).map((reason) => (
            <p key={reason} className="pill warn">{reason}</p>
          ))}

          <table>
            <thead>
              <tr>
                <th style={{ width: 40 }}>通过</th>
                <th>操作</th>
                <th>页面</th>
                <th>理由</th>
              </tr>
            </thead>
            <tbody>
              {proposals.map((proposal) => {
                const risky = isRisky(proposal)
                const accepted = !rejected.has(proposal.slug)
                return (
                  <tr key={proposal.slug}>
                    <td>
                      <input
                        type="checkbox"
                        style={{ width: 'auto' }}
                        checked={accepted}
                        onChange={(event) => {
                          const next = new Set(rejected)
                          if (event.target.checked) next.delete(proposal.slug)
                          else next.add(proposal.slug)
                          setRejected(next)
                        }}
                      />
                    </td>
                    <td>
                      <span className={`pill ${risky ? 'err' : ''}`}>
                        {risky && proposal.action === 'update' ? '整页重写' : proposal.action}
                      </span>
                    </td>
                    <td className="mono small">
                      {proposal.slug}
                      {proposal.target_sections.length > 0 ? (
                        <span className="muted"> §{proposal.target_sections.join(' §')}</span>
                      ) : null}
                    </td>
                    <td className="small muted">{proposal.rationale}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>

          {plan.contradictions.map((contradiction, index) => (
            <div key={index} className="card" style={{ borderColor: 'var(--danger)' }}>
              <strong className="pill err">🔴 矛盾</strong>
              <p className="small">
                <span className="mono">{contradiction.page_a}</span>:{contradiction.claim_a}
                <br />
                <span className="mono">{contradiction.page_b}</span>:{contradiction.claim_b}
              </p>
              <p className="small muted">建议:{contradiction.suggested_resolution}</p>
            </div>
          ))}
          {plan.needs_human.map((item) => (
            <p key={item} className="gap">需人工:{item}</p>
          ))}

          <div className="row" style={{ marginTop: 12 }}>
            <button className="primary" onClick={() => approve(true)}>
              审批通过({proposals.length - rejected.size} / {proposals.length} 页)
            </button>
            <button className="danger" onClick={() => approve(false)}>
              全部拒绝
            </button>
          </div>
        </div>
      ) : null}

      {status?.outcome ? (
        <div className="card">
          <div className="spread">
            <strong>
              结果:<span className="pill">{status.outcome.status}</span>
            </strong>
            <span className="small muted">
              ${status.outcome.cost_usd.toFixed(4)} · {status.outcome.duration_s.toFixed(0)}s ·{' '}
              {status.outcome.tokens_in.toLocaleString()} in /{' '}
              {status.outcome.tokens_out.toLocaleString()} out
              {status.outcome.plan_source ? (
                <>
                  {' · '}
                  <span className="pill" title="计划由代码解析得出,还是由模型结构化得出">
                    {status.outcome.plan_source === 'parser' ? '计划:代码解析' : '计划:模型结构化'}
                  </span>
                </>
              ) : null}
            </span>
          </div>
          <div className="row wrap small" style={{ marginTop: 6 }}>
            {status.outcome.created.map((slug) => (
              <a key={slug} className="pill ok" onClick={() => onNavigate(slug)}>
                新建 {slug}
              </a>
            ))}
            {status.outcome.updated.map((slug) => (
              <a key={slug} className="pill" onClick={() => onNavigate(slug)}>
                更新 {slug}
              </a>
            ))}
          </div>
          {status.outcome.pages
            .filter((page) => page.status !== 'ok')
            .map((page) => (
              <p key={page.slug} className="pill err">
                {page.slug}:{page.problems.join('; ') || page.error}
              </p>
            ))}
          {status.outcome.research_notes ? (
            <details>
              <summary className="small muted">智能体的调研记录</summary>
              <div className="log">{status.outcome.research_notes}</div>
            </details>
          ) : null}
        </div>
      ) : null}

      {diff ? <DiffReview runId={runId!} diff={diff} onDone={() => setDiff(null)} /> : null}
    </div>
  )
}

function isRisky(proposal: ProposedPage): boolean {
  if (proposal.action === 'merge' || proposal.action === 'split') return true
  return proposal.action === 'update' && proposal.target_sections.length === 0
}

/** Review the branch like a pull request, then merge or throw it away. */
function DiffReview({
  runId,
  diff,
  onDone,
}: {
  runId: string
  diff: { files: string[]; diff: string }
  onDone: () => void
}) {
  const client = useQueryClient()
  const [html, setHtml] = useState('')

  useEffect(() => {
    let cancelled = false
    import('diff2html').then(({ html: render }) => {
      if (cancelled) return
      setHtml(
        render(diff.diff, {
          drawFileList: false,
          outputFormat: 'line-by-line',
          matching: 'lines',
        }),
      )
    })
    return () => {
      cancelled = true
    }
  }, [diff.diff])

  const merge = useMutation({
    mutationFn: () => api.merge(runId),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['pages'] })
      onDone()
    },
  })
  const discard = useMutation({
    mutationFn: () => api.discard(runId),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['pages'] })
      onDone()
    },
  })

  return (
    <div className="card">
      <div className="spread">
        <strong>⑤ Diff Review — 像看 PR 一样</strong>
        <span className="small muted">{diff.files.length} 个文件</span>
      </div>
      <div dangerouslySetInnerHTML={{ __html: html }} />
      <div className="row" style={{ marginTop: 12 }}>
        <button className="primary" disabled={merge.isPending} onClick={() => merge.mutate()}>
          合并到 main
        </button>
        <button className="danger" disabled={discard.isPending} onClick={() => discard.mutate()}>
          丢弃这次 ingest
        </button>
      </div>
      {merge.error ? <p className="pill err">{String(merge.error)}</p> : null}
    </div>
  )
}
