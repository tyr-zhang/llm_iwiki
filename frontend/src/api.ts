/**
 * Typed API client.
 *
 * One module owns every call to the backend, so the shapes the UI renders are
 * declared in one place rather than inferred at each call site.
 */

export interface PageSummary {
  slug: string
  type: string
  title: string
  status: string
  confidence: string
  updated: string | null
  schema_version: number
}

export interface SourceRef {
  ref: string
  path: string
  anchor: string | null
  resolves: boolean
}

export interface LinkRow {
  src?: string
  dst?: string
  kind: string
  title: string | null
  exists_target?: number
}

export interface PageDetail {
  slug: string
  title: string
  type: string
  frontmatter: Record<string, unknown>
  body: string
  content_hash: string
  links_out: LinkRow[]
  links_in: LinkRow[]
  sources: SourceRef[]
  history: { sha: string; author: string; date: string; subject: string }[]
  path: string
}

export interface ProposedPage {
  slug: string
  type: string
  action: string
  rationale: string
  target_sections: string[]
  evidence: string[]
  title: string | null
  merge_from: string[]
}

export interface IngestPlan {
  source_slug: string
  source_title: string
  source_summary: string
  entities: ProposedPage[]
  concepts: ProposedPage[]
  syntheses: ProposedPage[]
  links: { src: string; dst: string; kind: string }[]
  contradictions: {
    page_a: string
    page_b: string
    claim_a: string
    claim_b: string
    evidence: string[]
    suggested_resolution: string
  }[]
  needs_human: string[]
}

export interface PageResult {
  slug: string
  action: string
  status: string
  error: string
  problems: string[]
}

export interface IngestOutcome {
  status: string
  /** `parser` or `structurer` — whether a model was needed to shape the plan. */
  plan_source: string
  created: string[]
  updated: string[]
  branch: string | null
  commit: string | null
  cost_usd: number
  tokens_in: number
  tokens_out: number
  duration_s: number
  quarantined: boolean
  notes: string[]
  research_notes: string
  log_entry: string
  pages: PageResult[]
}

export interface ModelsSettings {
  analyst: string
  editor: string
  linter: string
  librarian: string
  injection: string
  api: string
  analyst_reasoning: string | null
  editor_reasoning: string | null
  librarian_reasoning: string | null
  max_output_tokens: number
  price_in_per_mtok: Record<string, number>
  price_out_per_mtok: Record<string, number>
}

export interface RetrievalSettings {
  max_pages_per_query: number
  max_hops: number
  fts_candidates: number
  semantic_candidates: number
  hierarchical_index_threshold: number
  answer_style: string
}

export interface SettingsPayload {
  root: string
  language: string
  models: ModelsSettings
  retrieval: RetrievalSettings
  credentials: Record<string, string>
  schema_version: number
}

export interface SettingsUpdateResult {
  applied: Record<string, string[]>
  saved: boolean
  committed: boolean
  reconfigured: boolean | null
  restart_required: boolean
  settings: { models: ModelsSettings; retrieval: RetrievalSettings; language: string }
}

export interface RunStatus {
  run_id: string
  op: string
  status: string
  awaiting_approval: boolean
  error: string
  started: string
  ended: string | null
  plan?: IngestPlan
  approval_reasons?: string[]
  outcome?: IngestOutcome
}

export interface Citation {
  page: string
  raw_anchor: string | null
  quote: string
}

export interface Answer {
  text: string
  confidence: string
  gaps: string[]
  worth_archiving: boolean
  citations: Citation[]
}

export interface QueryStatus extends RunStatus {
  question: string
  problems: string[]
  pages_read: string[]
  cost_usd: number
  duration_s: number
  answer: Answer | null
}

export interface LintFinding {
  id: string
  check: string
  severity: 'error' | 'warning' | 'info'
  slug: string | null
  message: string
  auto_fixable: boolean
  suggested_patch: string | null
  related: string[]
}

export interface HealthMetrics {
  total_pages: number
  citation_coverage: number
  orphan_rate: number
  link_density: number
  open_contradictions: number
  stale_rate: number
  schema_lag_pages: number
  by_type: Record<string, number>
}

export interface GraphNode {
  id: string
  type: string
  title: string
  status: string
  confidence: string
  in_degree: number
  out_degree: number
  orphan: boolean
  hub: boolean
}

export interface GraphEdge {
  source: string
  target: string
  kind: string
}

export interface CodeGraphNode {
  id: string
  root: string
  kind: string
  name: string
  lang: string
  line: number | null
  doc: string
}

export interface CodeGraphEdge {
  src: string
  dst: string
  kind: string
}

export interface InboxItem {
  name: string
  kind: string
  frontmatter: Record<string, unknown>
  body: string
  path: string
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  })
  if (!response.ok) {
    const detail = await response.json().catch(() => ({ detail: response.statusText }))
    throw new Error(detail.detail ?? `${response.status} ${response.statusText}`)
  }
  return response.json() as Promise<T>
}

const post = <T,>(path: string, body?: unknown) =>
  request<T>(path, { method: 'POST', body: body ? JSON.stringify(body) : undefined })

export const api = {
  config: () => request<Record<string, any>>('/api/config'),
  index: (category?: string) =>
    request<{ markdown: string; hierarchical: boolean }>(
      `/api/index${category ? `?category=${category}` : ''}`,
    ),
  pages: (params: { type?: string; status?: string } = {}) =>
    request<{ pages: PageSummary[]; total: number }>(
      `/api/pages?${new URLSearchParams(params as Record<string, string>)}`,
    ),
  page: (slug: string) => request<PageDetail>(`/api/pages/${slug}`),
  savePage: (slug: string, body: { body: string; content_hash: string; message?: string }) =>
    request<{ slug: string; content_hash: string }>(`/api/pages/${slug}`, {
      method: 'PATCH',
      body: JSON.stringify({ frontmatter: {}, ...body }),
    }),
  raw: (path: string, start?: number | null, end?: number | null) => {
    const query = new URLSearchParams()
    if (start) query.set('start', String(start))
    if (end) query.set('end', String(end))
    return request<{ text: string; path: string }>(`/api/raw/${path}?${query}`)
  },
  search: (q: string, mode = 'keyword') =>
    request<{ hits: { slug: string; title: string; snippet: string; mode: string }[] }>(
      `/api/search?q=${encodeURIComponent(q)}&mode=${mode}`,
    ),

  normalize: (source: string, is_url = false) =>
    post<{
      path: string
      title: string
      lines: number
      cached: boolean
      normalizer: string
      notes: string[]
      markdown: string
    }>('/api/sources/normalize', { source, is_url }),
  upload: async (file: File) => {
    const data = new FormData()
    data.append('file', file)
    const response = await fetch('/api/sources', { method: 'POST', body: data })
    if (!response.ok) throw new Error(await response.text())
    return response.json() as Promise<{ source_id: string; bytes: number; note?: string | null }>
  },
  startIngest: (body: { source: string; is_url?: boolean; force?: boolean }) =>
    post<{ run_id: string }>('/api/ingest', body),
  ingestStatus: (runId: string) => request<RunStatus>(`/api/ingest/${runId}`),
  approve: (runId: string, body: { approved: boolean; rejected_pages?: string[]; note?: string }) =>
    post<{ approved: boolean }>(`/api/ingest/${runId}/approve`, body),
  diff: (runId: string) =>
    request<{ branch: string; files: string[]; diff: string }>(`/api/ingest/${runId}/diff`),
  merge: (runId: string) => post<{ merged: boolean; commit: string }>(`/api/ingest/${runId}/merge`),
  discard: (runId: string) => post<{ discarded: boolean }>(`/api/ingest/${runId}/discard`),

  startQuery: (question: string) => post<{ run_id: string }>('/api/query', { question }),
  queryStatus: (runId: string) => request<QueryStatus>(`/api/query/${runId}`),
  archive: (runId: string, slug: string, title: string) =>
    post<{ archived: string }>(`/api/query/${runId}/archive`, { slug, title }),

  startLint: (semantic: boolean) => post<{ run_id: string }>('/api/lint/run', { semantic }),
  lintStatus: (runId: string) =>
    request<{
      run_id: string
      op: string
      status: string
      error: string
      findings: LintFinding[]
      health: HealthMetrics
      recompile_queue: string[]
      cost_usd: number
      duration_s?: number
    }>(`/api/lint/${runId}`),
  fix: (ids: string[], mode = 'auto') =>
    post<{ applied: number; results: { check: string; slug: string; applied: boolean; detail: string }[] }>(
      '/api/lint/fix',
      { finding_ids: ids, mode },
    ),

  graph: () => request<{ nodes: GraphNode[]; edges: GraphEdge[] }>('/api/graph'),
  codeGraph: () =>
    request<{ nodes: CodeGraphNode[]; edges: CodeGraphEdge[] }>('/api/code-graph'),
  inbox: () => request<{ items: InboxItem[]; contradictions: any[] }>('/api/inbox'),
  resolveInbox: (name: string) =>
    request<{ resolved: string }>(`/api/inbox/${name}`, { method: 'DELETE' }),
  resolveContradiction: (id: string) => post<{ resolved: string }>(`/api/contradictions/${id}/resolve`, {}),
  health: () =>
    request<{
      metrics: HealthMetrics
      targets: Record<string, { value: number; ok: boolean }>
      history: any[]
    }>('/api/health'),
  cost: () =>
    request<{
      pricing_configured: boolean
      unpriced_models: string[]
      today: { cost_usd: number; tokens: number }
      limits: { per_run_usd: number; per_day_usd: number }
      breakdown: { by_op: any[]; by_day: any[] }
      runs: any[]
    }>('/api/cost'),
  log: () => request<{ log: string }>('/api/log'),
  runs: () => request<{ live: RunStatus[]; recorded: any[]; traces: string[] }>('/api/runs'),
  trace: (runId: string) => request<{ spans: any[] }>(`/api/runs/${runId}/trace`),
  settings: () => request<SettingsPayload>('/api/settings'),
  saveSettings: (body: {
    models?: Partial<{
      analyst: string
      editor: string
      linter: string
      librarian: string
      injection: string
      api: string
      analyst_reasoning: string | null
      editor_reasoning: string | null
      librarian_reasoning: string | null
      max_output_tokens: number
      price_in_per_mtok: Record<string, number>
      price_out_per_mtok: Record<string, number>
    }>
    retrieval?: Partial<RetrievalSettings>
    language?: string
  }) =>
    request<SettingsUpdateResult>('/api/settings', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  setCredential: (name: string, value: string) =>
    post<{
      name: string
      credentials: Record<string, string>
      reconfigured: boolean
      restart_required: boolean
    }>('/api/settings/credentials', { name, value }),
  deleteCredential: (name: string) =>
    request<{ name: string; deleted: boolean; credentials: Record<string, string> }>(
      `/api/settings/credentials/${encodeURIComponent(name)}`,
      { method: 'DELETE' },
    ),
}

/**
 * Subscribe to a run's SSE stream.
 *
 * Returns an unsubscribe function. The backend replays buffered events on
 * connect, so a late subscriber still sees the earlier stages — and a
 * connection that drops mid-run is left to EventSource's native
 * auto-reconnect: the replay then restores the full story, and the terminal
 * `finished` event is (re)delivered. Closing on the first error would turn a
 * transient blip into a permanently silent, stuck-looking run.
 */
export function subscribe(
  url: string,
  onEvent: (name: string, data: Record<string, any>) => void,
): () => void {
  const source = new EventSource(url)
  const names = [
    'normalize:start', 'normalize:done', 'screen:start', 'screen:done', 'screen:skipped',
    'analyze:start', 'analyze:done', 'analyze:failed',
    'approval:waiting', 'approval:done',
    'edit:start', 'edit:page:start', 'edit:page:done', 'edit:page:rejected',
    'edit:page:failed', 'edit:page:noop',
    'reconcile:start', 'reconcile:done',
    'query:start', 'query:tool', 'query:answer_delta', 'query:parsed', 'query:structuring',
    'query:done', 'query:rejected', 'query:failed', 'answer',
    'lint:l1:start', 'lint:l1:done', 'lint:l2:start', 'lint:l2:done', 'lint:l2:failed',
    'skipped', 'finished', 'end',
  ]
  for (const name of names) {
    source.addEventListener(name, (event) => {
      const payload = JSON.parse((event as MessageEvent).data || '{}')
      onEvent(name, payload)
      if (name === 'end' || name === 'finished') source.close()
    })
  }
  return () => source.close()
}
