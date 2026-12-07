/**
 * Search view — the human-facing surface of /api/search.
 *
 * The endpoint has existed since the FTS index did (the librarian uses it as
 * its retrieval fallback), but the reading UI had no box for it: a human who
 * half-remembers a phrase had to scroll the sidebar page list. Keyword mode
 * uses SQLite FTS — free, no model calls. Semantic mode is only offered when
 * the embeddings backend is actually configured (the endpoint reports that),
 * since selecting it without one would silently run keyword anyway.
 */

import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { api } from '../api'

export function SearchView({
  initialQuery,
  onNavigate,
}: {
  initialQuery: string
  onNavigate: (slug: string) => void
}) {
  const [query, setQuery] = useState(initialQuery)
  const [submitted, setSubmitted] = useState(initialQuery)
  const hits = useQuery({
    queryKey: ['search', submitted],
    queryFn: () => api.search(submitted),
    enabled: submitted.trim().length > 0,
  })

  return (
    <div>
      <h1>搜索</h1>
      <p className="muted small">
        全文检索由 SQLite FTS 完成,零 token —— 和馆员兜底用的是同一个索引。
      </p>
      <form
        className="row"
        onSubmit={(event) => {
          event.preventDefault()
          setSubmitted(query.trim())
        }}
      >
        <input
          value={query}
          placeholder="搜一个词、一句话…"
          onChange={(event) => setQuery(event.target.value)}
          autoFocus
        />
        <button className="primary" disabled={!query.trim()}>
          搜索
        </button>
      </form>

      {hits.isFetching ? <p className="muted small">检索中…</p> : null}
      {hits.error ? <p className="pill err">{String(hits.error)}</p> : null}
      {hits.data && submitted ? (
        hits.data.hits.length === 0 ? (
          <p className="pill warn" style={{ marginTop: 12 }}>
            没有命中。换个说法,或者到 Ingest 工作台补一个相关来源。
          </p>
        ) : (
          <div style={{ marginTop: 12 }}>
            {hits.data.hits.map((hit) => (
              <div key={hit.slug} className="card" style={{ padding: '10px 14px' }}>
                <a onClick={() => onNavigate(hit.slug)}>{hit.title || hit.slug}</a>{' '}
                <span className="mono small muted">{hit.slug}</span>
                {/* Snippets are plain text — the FTS marker args are empty strings. */}
                <div className="small muted" style={{ marginTop: 4 }}>
                  {hit.snippet}
                </div>
              </div>
            ))}
          </div>
        )
      ) : null}
    </div>
  )
}
