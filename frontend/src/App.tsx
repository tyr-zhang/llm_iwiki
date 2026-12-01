/**
 * App shell: three columns — navigation, main content, agent conversation
 * (design §7.2).
 *
 * The chat pane stays mounted across view changes on purpose. Asking a
 * question and then navigating to the page it cited is the core reading loop,
 * and losing the conversation on every click would break it.
 */

import { useQuery } from '@tanstack/react-query'
import { useMemo, useState } from 'react'
import { api } from './api'
import { Markdown } from './components/Markdown'
import { ChatPane } from './views/ChatPane'
import { CostView, TraceView } from './views/CostTraceView'
import { GraphView } from './views/GraphView'
import { IngestView } from './views/IngestView'
import { InboxView, LintView } from './views/InboxLintView'
import { PageView } from './views/PageView'

type View =
  | { kind: 'index' }
  | { kind: 'page'; slug: string }
  | { kind: 'ingest' }
  | { kind: 'graph' }
  | { kind: 'inbox' }
  | { kind: 'lint' }
  | { kind: 'cost' }
  | { kind: 'trace' }
  | { kind: 'changes' }

export default function App() {
  const [view, setView] = useState<View>({ kind: 'index' })
  const [search, setSearch] = useState('')

  const pages = useQuery({ queryKey: ['pages'], queryFn: () => api.pages() })
  const inbox = useQuery({ queryKey: ['inbox'], queryFn: api.inbox, refetchInterval: 30000 })
  const config = useQuery({ queryKey: ['config'], queryFn: api.config })

  const known = useMemo(
    () => new Set((pages.data?.pages ?? []).map((page) => page.slug)),
    [pages.data],
  )
  const navigate = (slug: string) => setView({ kind: 'page', slug })
  const inboxCount = (inbox.data?.items ?? []).length

  return (
    <div className="app">
      <nav className="nav">
        <div className="brand">
          iwiki
          <small>{config.data?.pages ?? 0} 页 · schema v{config.data?.schema_version ?? '?'}</small>
        </div>

        <NavItem active={view.kind === 'index'} onClick={() => setView({ kind: 'index' })}>
          目录
        </NavItem>
        <NavItem active={view.kind === 'graph'} onClick={() => setView({ kind: 'graph' })}>
          知识图谱
        </NavItem>
        <NavItem active={view.kind === 'changes'} onClick={() => setView({ kind: 'changes' })}>
          最近变更
        </NavItem>
        <NavItem
          active={view.kind === 'inbox'}
          onClick={() => setView({ kind: 'inbox' })}
          badge={inboxCount || undefined}
          alert={inboxCount > 0}
        >
          收件箱
        </NavItem>
        <NavItem active={view.kind === 'lint'} onClick={() => setView({ kind: 'lint' })}>
          Lint
        </NavItem>

        <div className="nav-section">操作</div>
        <NavItem active={view.kind === 'ingest'} onClick={() => setView({ kind: 'ingest' })}>
          Ingest 工作台
        </NavItem>
        <NavItem active={view.kind === 'cost'} onClick={() => setView({ kind: 'cost' })}>
          成本
        </NavItem>
        <NavItem active={view.kind === 'trace'} onClick={() => setView({ kind: 'trace' })}>
          Trace 回放
        </NavItem>

        <div className="nav-section">页面</div>
        <input
          placeholder="筛选…"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          style={{ marginBottom: 6 }}
        />
        {(pages.data?.pages ?? [])
          .filter(
            (page) =>
              !search ||
              page.title.toLowerCase().includes(search.toLowerCase()) ||
              page.slug.includes(search.toLowerCase()),
          )
          .slice(0, 200)
          .map((page) => (
            <div
              key={page.slug}
              className={`nav-item ${view.kind === 'page' && view.slug === page.slug ? 'active' : ''}`}
              onClick={() => navigate(page.slug)}
              title={page.slug}
            >
              <span
                style={{
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                  fontSize: 13,
                }}
              >
                {page.title}
              </span>
              <span className="badge">{page.type.slice(0, 3)}</span>
            </div>
          ))}
      </nav>

      <main className="main">
        {view.kind === 'index' ? <IndexView onNavigate={navigate} known={known} /> : null}
        {view.kind === 'page' ? (
          <PageView slug={view.slug} known={known} onNavigate={navigate} />
        ) : null}
        {view.kind === 'ingest' ? <IngestView onNavigate={navigate} /> : null}
        {view.kind === 'graph' ? <GraphView onNavigate={navigate} /> : null}
        {view.kind === 'inbox' ? <InboxView onNavigate={navigate} /> : null}
        {view.kind === 'lint' ? <LintView onNavigate={navigate} /> : null}
        {view.kind === 'cost' ? <CostView /> : null}
        {view.kind === 'trace' ? <TraceView /> : null}
        {view.kind === 'changes' ? <ChangesView /> : null}
      </main>

      <aside className="agent-pane">
        <ChatPane onNavigate={navigate} />
      </aside>
    </div>
  )
}

function NavItem({
  children,
  active,
  onClick,
  badge,
  alert,
}: {
  children: React.ReactNode
  active: boolean
  onClick: () => void
  badge?: number
  alert?: boolean
}) {
  return (
    <div className={`nav-item ${active ? 'active' : ''}`} onClick={onClick}>
      <span>{children}</span>
      {badge ? <span className={`badge ${alert ? 'alert' : ''}`}>{badge}</span> : null}
    </div>
  )
}

/** The table of contents — the same file the agent reads first. */
function IndexView({
  onNavigate,
  known,
}: {
  onNavigate: (slug: string) => void
  known: Set<string>
}) {
  const index = useQuery({ queryKey: ['index'], queryFn: () => api.index() })
  if (index.isLoading) return <p className="muted">读取中…</p>
  const markdown = index.data?.markdown ?? ''
  return (
    <div>
      {index.data?.hierarchical ? (
        <p className="pill">页数已超过阈值,索引按类目切分。</p>
      ) : null}
      {markdown.trim() ? (
        <Markdown text={markdown} known={known} onNavigate={onNavigate} />
      ) : (
        <div className="card">
          <h1>知识库还是空的</h1>
          <p className="muted">
            把源文件放进 <span className="mono">raw/</span>,然后到 Ingest 工作台开始第一次编译。
          </p>
        </div>
      )}
    </div>
  )
}

/** The activity log — how a human sees what the agent has been doing. */
function ChangesView() {
  const log = useQuery({ queryKey: ['log'], queryFn: api.log, refetchInterval: 20000 })
  return (
    <div>
      <h1>最近变更</h1>
      <p className="muted small">
        append-only 的时序日志。每次 ingest / query / lint 都会追加一条 ——
        这是你了解「智能体最近干了什么」的入口。
      </p>
      <div className="log" style={{ maxHeight: 'none' }}>
        {log.data?.log ?? ''}
      </div>
    </div>
  )
}
