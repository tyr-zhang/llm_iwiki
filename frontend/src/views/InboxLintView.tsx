/**
 * Inbox (design §7.3 ③) and the lint board (§7.3 ④).
 *
 * The inbox is the page a human should open every day: every item in it is a
 * judgement the agent deliberately declined to make. The lint board is grouped
 * by severity and marks clearly which fixes are mechanical — anything touching
 * content semantics stays behind a review, and the UI says so rather than
 * hiding it behind a disabled button.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { api, LintFinding, subscribe } from '../api'
import { Markdown } from '../components/Markdown'

const KIND_LABELS: Record<string, string> = {
  contradiction: '矛盾待裁决',
  quarantine: '可疑源已隔离',
  'needs-human': '分析未能完成',
  merge: '建议合并',
  'low-confidence': '证据不足',
}

export function InboxView({ onNavigate }: { onNavigate: (slug: string) => void }) {
  const client = useQueryClient()
  const inbox = useQuery({ queryKey: ['inbox'], queryFn: api.inbox })
  const resolve = useMutation({
    mutationFn: (name: string) => api.resolveInbox(name),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['inbox'] })
      client.invalidateQueries({ queryKey: ['health'] })
    },
  })

  if (inbox.isLoading) return <p className="muted">读取中…</p>
  const items = inbox.data?.items ?? []

  return (
    <div>
      <h1>收件箱</h1>
      <p className="muted small">
        这里每一项都在等你做一个判断。智能体不会自己清空这个目录 ——
        在两个来源都可能有道理时选一个赢家,是人的判断,选错会把一个错误植入所有后续查询。
      </p>

      {items.length === 0 ? (
        <div className="card">
          <p className="pill ok">收件箱是空的。</p>
        </div>
      ) : null}

      {items.map((item) => {
        const frontmatter = item.frontmatter as Record<string, any>
        return (
          <div key={item.name} className="card">
            <div className="spread">
              <strong>
                <span className="pill warn">{KIND_LABELS[item.kind] ?? item.kind}</span>{' '}
                <span className="mono small">{item.name}</span>
              </strong>
              <button onClick={() => resolve.mutate(item.name)}>标记已处理</button>
            </div>
            {frontmatter.page_a ? (
              <div className="row small" style={{ marginTop: 6 }}>
                <a onClick={() => onNavigate(String(frontmatter.page_a))}>{frontmatter.page_a}</a>
                <span className="muted">↔</span>
                <a onClick={() => onNavigate(String(frontmatter.page_b))}>{frontmatter.page_b}</a>
              </div>
            ) : null}
            {frontmatter.source ? (
              <p className="small mono muted">{String(frontmatter.source)}</p>
            ) : null}
            <Markdown text={item.body} onNavigate={onNavigate} />
          </div>
        )
      })}
    </div>
  )
}

export function LintView({ onNavigate }: { onNavigate: (slug: string) => void }) {
  const client = useQueryClient()
  const [semantic, setSemantic] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [progress, setProgress] = useState<string[]>([])
  const health = useQuery({ queryKey: ['health'], queryFn: api.health })

  // Semantic lint is one agent run per category — minutes on a real base — so
  // it runs in the server's run registry and streams progress over SSE, the
  // same way ingest does, instead of holding one blind POST open.
  const run = useMutation({
    mutationFn: async () => {
      const { run_id } = await api.startLint(semantic)
      setProgress([])
      return new Promise<Awaited<ReturnType<typeof api.lintStatus>>>((resolve, reject) => {
        subscribe(`/api/lint/${run_id}/events`, (name, data) => {
          const line = describeLintEvent(name, data)
          if (line) setProgress((current) => [...current, line])
          if (name === 'finished') api.lintStatus(run_id).then(resolve, reject)
        })
      })
    },
    onSuccess: () => {
      setSelected(new Set())
      client.invalidateQueries({ queryKey: ['health'] })
    },
  })
  const fix = useMutation({
    mutationFn: (ids: string[]) => api.fix(ids, 'auto'),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['health'] })
      client.invalidateQueries({ queryKey: ['pages'] })
      run.mutate()
    },
  })

  const findings = run.data?.findings ?? []
  const fixable = findings.filter((finding) => finding.auto_fixable)

  return (
    <div>
      <h1>Lint 看板</h1>
      <p className="muted small">
        L1 结构检查由 SQL 完成,零 token。L2 语义检查才调用模型。
        自动修复只覆盖四项机械操作 —— 一切涉及内容语义的修改都要你过目。
      </p>

      {health.data ? <HealthPanel data={health.data} /> : null}

      <div className="card">
        <div className="row">
          <label className="row small" style={{ width: 'auto' }}>
            <input
              type="checkbox"
              style={{ width: 'auto' }}
              checked={semantic}
              onChange={(event) => setSemantic(event.target.checked)}
            />
            包含 L2 语义检查(调用模型,会花钱)
          </label>
          <button className="primary" disabled={run.isPending} onClick={() => run.mutate()}>
            {run.isPending ? '检查中…' : '开始体检'}
          </button>
          {fixable.length > 0 ? (
            <button
              disabled={fix.isPending}
              onClick={() => fix.mutate(fixable.map((finding) => finding.id))}
            >
              Smart Fix All({fixable.length} 项)
            </button>
          ) : null}
          {selected.size > 0 ? (
            <button className="primary" onClick={() => fix.mutate([...selected])}>
              修复选中的 {selected.size} 项
            </button>
          ) : null}
        </div>
        {run.isPending ? (
          <div className="query-progress" style={{ marginTop: 8 }}>
            {progress.slice(-4).map((line, position) => (
              <div key={position} className="small muted">
                · {line}
              </div>
            ))}
            <div className="stage active">
              <span className="dot" />
              <span className="muted small">{progress[progress.length - 1] ?? '准备中…'}</span>
            </div>
          </div>
        ) : null}
        {run.data ? (
          <p className="small muted" style={{ marginTop: 8 }}>
            {findings.length} 个发现 · ${run.data.cost_usd.toFixed(4)}
            {run.data.recompile_queue.length > 0
              ? ` · ${run.data.recompile_queue.length} 页 schema 落后,可增量重编译`
              : ''}
          </p>
        ) : null}
        {run.error ? <p className="pill err">{String(run.error)}</p> : null}
      </div>

      {(['error', 'warning', 'info'] as const).map((severity) => {
        const group = findings.filter((finding) => finding.severity === severity)
        if (group.length === 0) return null
        return (
          <div key={severity}>
            <h2>
              <span className={`pill ${severity === 'error' ? 'err' : severity === 'warning' ? 'warn' : ''}`}>
                {severity}
              </span>{' '}
              {group.length}
            </h2>
            {group.map((finding) => (
              <FindingRow
                key={finding.id}
                finding={finding}
                checked={selected.has(finding.id)}
                onToggle={(on) => {
                  const next = new Set(selected)
                  if (on) next.add(finding.id)
                  else next.delete(finding.id)
                  setSelected(next)
                }}
                onNavigate={onNavigate}
              />
            ))}
          </div>
        )
      })}

      {run.data && findings.length === 0 ? (
        <p className="pill ok">没有发现问题。</p>
      ) : null}
    </div>
  )
}

function FindingRow({
  finding,
  checked,
  onToggle,
  onNavigate,
}: {
  finding: LintFinding
  checked: boolean
  onToggle: (on: boolean) => void
  onNavigate: (slug: string) => void
}) {
  return (
    <div className="card" style={{ padding: '10px 14px', marginBottom: 8 }}>
      <div className="row" style={{ alignItems: 'flex-start' }}>
        <input
          type="checkbox"
          style={{ width: 'auto', marginTop: 4 }}
          disabled={!finding.auto_fixable}
          checked={checked}
          onChange={(event) => onToggle(event.target.checked)}
          title={finding.auto_fixable ? '可自动修复' : '涉及内容语义,需人工处理'}
        />
        <div style={{ flex: 1 }}>
          <div className="row wrap small">
            <span className="pill">{finding.check}</span>
            {finding.slug ? (
              <a className="mono" onClick={() => onNavigate(finding.slug!)}>
                {finding.slug}
              </a>
            ) : null}
            {finding.auto_fixable ? <span className="pill ok">可自动修复</span> : null}
          </div>
          <div className="small">{finding.message}</div>
          {finding.suggested_patch ? (
            <div className="small muted mono">建议:{finding.suggested_patch}</div>
          ) : null}
        </div>
      </div>
    </div>
  )
}

function describeLintEvent(name: string, data: Record<string, any>): string | null {
  switch (name) {
    case 'lint:l1:start':
      return 'L1 结构检查(SQL,零 token)…'
    case 'lint:l1:done':
      return `L1 完成:${data.findings} 个发现`
    case 'lint:l2:start':
      return `L2 语义检查中(模型:${data.model})…`
    case 'lint:l2:done':
      return `L2 完成:${data.findings} 个发现`
    case 'lint:l2:failed':
      return 'L2 语义检查失败 —— 结果只含结构检查'
    case 'finished':
      return data.error ? `失败:${data.error}` : `检查结束:${data.status}`
    default:
      return null
  }
}

function HealthPanel({ data }: { data: Awaited<ReturnType<typeof api.health>> }) {
  const labels: Record<string, [string, string]> = {
    citation_coverage: ['引用覆盖率', '100%'],
    orphan_rate: ['孤儿率', '<5%'],
    link_density: ['链接密度', '4–8'],
    open_contradictions: ['未决矛盾', '0'],
    stale_rate: ['过期页占比', '<10%'],
  }
  const format = (key: string, value: number) =>
    key === 'link_density'
      ? value.toFixed(2)
      : key === 'open_contradictions'
        ? String(value)
        : `${(value * 100).toFixed(0)}%`

  return (
    <div className="card">
      <div className="spread">
        <strong>健康度 · {data.metrics.total_pages} 页</strong>
        <span className="small muted">
          {Object.entries(data.metrics.by_type)
            .map(([type, count]) => `${type} ${count}`)
            .join(' · ')}
        </span>
      </div>
      <div className="row wrap" style={{ marginTop: 10, gap: 20 }}>
        {Object.entries(data.targets).map(([key, target]) => {
          const [label, goal] = labels[key] ?? [key, '']
          return (
            <div key={key} style={{ minWidth: 120 }}>
              <div className="small muted">{label}</div>
              <div style={{ fontSize: 18, fontVariantNumeric: 'tabular-nums' }}>
                {format(key, target.value)}{' '}
                <span className={`pill ${target.ok ? 'ok' : 'err'}`}>
                  {target.ok ? '✓' : goal}
                </span>
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
