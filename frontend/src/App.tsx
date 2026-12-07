/**
 * App shell: dark sidebar, top bar, main content, and a permanently mounted
 * agent conversation column (design §7.2).
 *
 * The chat pane stays mounted across view changes on purpose. Asking a
 * question and then navigating to the page it cited is the core reading loop,
 * and losing the conversation on every click would break it. That is why it
 * is a fixed column, not a drawer: a drawer unmounts on close.
 *
 * View switching stays a plain discriminated union on useState — no router.
 * The URLs stay clean, the back button was never part of the loop, and views
 * that hold live SSE state (the ingest workbench reattaching to a run) count
 * on mounting fresh rather than on revisiting a URL.
 */

import { useQuery } from '@tanstack/react-query'
import {
  ApartmentOutlined,
  BookOutlined,
  CloudUploadOutlined,
  DollarOutlined,
  HistoryOutlined,
  InboxOutlined,
  MedicineBoxOutlined,
  MoonOutlined,
  NotificationOutlined,
  SettingOutlined,
  SunOutlined,
} from '@ant-design/icons'
import { Layout, Menu, Switch, Tag, Typography } from 'antd'
import { useMemo, useState } from 'react'
import { api } from './api'
import { Markdown } from './components/Markdown'
import { ChatPane } from './views/ChatPane'
import { CostView, TraceView } from './views/CostTraceView'
import { GraphView } from './views/GraphView'
import { IngestView } from './views/IngestView'
import { InboxView, LintView } from './views/InboxLintView'
import { PageView } from './views/PageView'
import { SearchView } from './views/SearchView'
import { SettingsView } from './views/SettingsView'
import { useThemeMode } from './theme'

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
  | { kind: 'search'; q: string }
  | { kind: 'settings' }

/** Views reachable from a menu key — 'page' needs a slug, 'search' needs a query. */
type MenuView = Exclude<View, { kind: 'page' } | { kind: 'search' }>

const { Sider, Header, Content } = Layout

export default function App() {
  const [view, setView] = useState<View>({ kind: 'index' })
  const [collapsed, setCollapsed] = useState(false)
  const [searchText, setSearchText] = useState('')
  const { mode, setMode } = useThemeMode()

  const pages = useQuery({ queryKey: ['pages'], queryFn: () => api.pages() })
  const inbox = useQuery({ queryKey: ['inbox'], queryFn: api.inbox, refetchInterval: 30000 })
  const config = useQuery({ queryKey: ['config'], queryFn: api.config })

  const known = useMemo(
    () => new Set((pages.data?.pages ?? []).map((page) => page.slug)),
    [pages.data],
  )
  const navigate = (slug: string) => setView({ kind: 'page', slug })
  const inboxCount = (inbox.data?.items ?? []).length

  const selectedKey =
    view.kind === 'page' ? `page:${view.slug}` : view.kind

  const items = useMemo(
    () => [
      {
        key: 'group-knowledge',
        type: 'group' as const,
        label: '知识',
        children: [
          { key: 'index', icon: <BookOutlined />, label: '目录' },
          { key: 'graph', icon: <ApartmentOutlined />, label: '知识图谱' },
          { key: 'changes', icon: <HistoryOutlined />, label: '最近变更' },
          {
            key: 'inbox',
            icon: <InboxOutlined />,
            label: (
              <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                收件箱
                {inboxCount > 0 ? <Tag color="red" style={{ marginInlineEnd: 0 }}>{inboxCount}</Tag> : null}
              </span>
            ),
          },
          { key: 'lint', icon: <MedicineBoxOutlined />, label: 'Lint' },
        ],
      },
      {
        key: 'group-ops',
        type: 'group' as const,
        label: '操作',
        children: [
          { key: 'ingest', icon: <CloudUploadOutlined />, label: 'Ingest 工作台' },
          { key: 'cost', icon: <DollarOutlined />, label: '成本' },
          { key: 'trace', icon: <NotificationOutlined />, label: 'Trace 回放' },
          { key: 'settings', icon: <SettingOutlined />, label: '设置' },
        ],
      },
      {
        key: 'group-pages',
        type: 'group' as const,
        label: `页面 · ${(pages.data?.pages ?? []).length}`,
        children: (pages.data?.pages ?? []).map((page) => ({
          key: `page:${page.slug}`,
          icon: <BookOutlined />,
          label: (
            <span
              style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}
              title={page.slug}
            >
              <span
                style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
              >
                {page.title}
              </span>
              <span style={{ opacity: 0.55, fontSize: 11, flex: 'none' }}>
                {page.type.slice(0, 3)}
              </span>
            </span>
          ),
        })),
      },
    ],
    [pages.data, inboxCount],
  )

  return (
    <Layout style={{ height: '100vh' }}>
      <Sider
        collapsible
        collapsed={collapsed}
        onCollapse={setCollapsed}
        width={232}
        theme="dark"
        style={{ overflowY: 'auto' }}
      >
        <input
          className="side-search"
          placeholder="搜索…"
          aria-label="搜索知识库"
          value={searchText}
          onChange={(event) => setSearchText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && searchText.trim()) {
              setView({ kind: 'search', q: searchText.trim() })
            }
          }}
        />
        <Menu
          mode="inline"
          theme="dark"
          selectedKeys={[selectedKey]}
          items={items}
          onClick={({ key }) => {
            if (key.startsWith('page:')) navigate(key.slice(5))
            else setView({ kind: key as MenuView['kind'] })
          }}
        />
      </Sider>

      <Layout>
        <Header
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            padding: '0 20px',
            background: 'transparent',
            height: 52,
            lineHeight: '52px',
          }}
        >
          <span style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <Typography.Title level={4} style={{ margin: 0 }}>
              iwiki
            </Typography.Title>
            <Tag>
              {config.data?.pages ?? 0} 页 · schema v{config.data?.schema_version ?? '?'}
            </Tag>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {config.data?.root}
            </Typography.Text>
          </span>
          <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Switch
              checkedChildren={<MoonOutlined />}
              unCheckedChildren={<SunOutlined />}
              checked={mode === 'dark'}
              onChange={(checked) => setMode(checked ? 'dark' : 'light')}
            />
          </span>
        </Header>

        <Content style={{ minHeight: 0, display: 'flex', flexDirection: 'row' }}>
          <div className="workspace-main">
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
            {view.kind === 'search' ? (
              <SearchView key={view.q} initialQuery={view.q} onNavigate={navigate} />
            ) : null}
            {view.kind === 'settings' ? <SettingsView /> : null}
          </div>

          <aside className="workspace-chat">
            <ChatPane onNavigate={navigate} known={known} />
          </aside>
        </Content>
      </Layout>
    </Layout>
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
