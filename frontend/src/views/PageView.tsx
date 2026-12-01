/**
 * Page reading view (design §7.2 main column).
 *
 * The four panels below the body are the ones that keep a human reading:
 * provenance that jumps to the actual source lines, backlinks that show who
 * depends on this page, outgoing links with dead ones marked, and the git
 * history of the claim itself.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { api } from '../api'
import { Markdown } from '../components/Markdown'

export function PageView({
  slug,
  known,
  onNavigate,
}: {
  slug: string
  known: Set<string>
  onNavigate: (slug: string) => void
}) {
  const client = useQueryClient()
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [openSource, setOpenSource] = useState<string | null>(null)

  const page = useQuery({ queryKey: ['page', slug], queryFn: () => api.page(slug) })

  useEffect(() => {
    setEditing(false)
    setOpenSource(null)
  }, [slug])

  const save = useMutation({
    mutationFn: () =>
      api.savePage(slug, {
        body: draft,
        content_hash: page.data!.content_hash,
        message: `human edit: ${slug}`,
      }),
    onSuccess: () => {
      setEditing(false)
      client.invalidateQueries({ queryKey: ['page', slug] })
    },
  })

  if (page.isLoading) return <p className="muted">读取中…</p>
  if (page.error) return <p className="pill err">{String(page.error)}</p>
  const data = page.data!

  const frontmatter = data.frontmatter as Record<string, any>

  return (
    <div>
      <div className="spread">
        <div>
          <h1>{data.title}</h1>
          <div className="row wrap small muted">
            <span className="mono">{data.slug}</span>
            <span className={`pill ${frontmatter.status === 'active' ? 'ok' : 'warn'}`}>
              {frontmatter.status ?? 'active'}
            </span>
            <span className="pill">confidence: {frontmatter.confidence ?? '?'}</span>
            <span>更新于 {String(frontmatter.updated ?? '—')}</span>
            {frontmatter.ttl_days ? <span>ttl {frontmatter.ttl_days}d</span> : null}
          </div>
        </div>
        <div className="row">
          {editing ? (
            <>
              <button onClick={() => setEditing(false)}>取消</button>
              <button
                className="primary"
                disabled={save.isPending}
                onClick={() => save.mutate()}
              >
                {save.isPending ? '保存中…' : '保存'}
              </button>
            </>
          ) : (
            <button
              onClick={() => {
                setDraft(data.body)
                setEditing(true)
              }}
            >
              编辑
            </button>
          )}
        </div>
      </div>

      {save.error ? (
        <div className="card" style={{ borderColor: 'var(--danger)' }}>
          <strong className="pill err">保存失败</strong>
          <p className="small">{String(save.error)}</p>
          <p className="small muted">
            这个页面在你编辑期间被改过了。重新加载后再应用你的修改 ——
            直接覆盖会悄悄丢掉别人的编辑。
          </p>
        </div>
      ) : null}

      {editing ? (
        <textarea rows={28} value={draft} onChange={(event) => setDraft(event.target.value)} />
      ) : (
        <Markdown text={data.body} known={known} onNavigate={onNavigate} />
      )}

      <h2>溯源 / Provenance</h2>
      {data.sources.length === 0 ? (
        <p className="pill err">这个页面没有任何溯源。</p>
      ) : (
        <div>
          {data.sources.map((source) => (
            <div key={source.ref} className="row small" style={{ padding: '3px 0' }}>
              <span className={`pill ${source.resolves ? 'ok' : 'err'}`}>
                {source.resolves ? '可定位' : '锚点失效'}
              </span>
              <button
                className="mono"
                style={{ border: 'none', background: 'none', padding: 0, color: 'var(--accent)' }}
                onClick={() => setOpenSource(openSource === source.ref ? null : source.ref)}
              >
                {source.ref}
              </button>
            </div>
          ))}
          {openSource ? <RawExcerpt refString={openSource} /> : null}
        </div>
      )}

      <div className="row" style={{ alignItems: 'flex-start', gap: 24 }}>
        <div style={{ flex: 1 }}>
          <h2>入链 / Backlinks ({data.links_in.length})</h2>
          {data.links_in.length === 0 ? (
            <p className="pill warn">没有入链 —— 这是一个孤儿页,实际使用中走不到它。</p>
          ) : (
            data.links_in.map((link) => (
              <div key={`${link.src}-${link.kind}`} className="small">
                <a onClick={() => onNavigate(link.src!)}>{link.title || link.src}</a>{' '}
                <span className="pill">{link.kind}</span>
              </div>
            ))
          )}
        </div>
        <div style={{ flex: 1 }}>
          <h2>出链 / Outgoing ({data.links_out.length})</h2>
          {data.links_out.map((link) => (
            <div key={`${link.dst}-${link.kind}`} className="small">
              {link.exists_target ? (
                <a onClick={() => onNavigate(link.dst!)}>{link.title || link.dst}</a>
              ) : (
                <span className="pill err">{link.dst}(不存在)</span>
              )}{' '}
              <span className="pill">{link.kind}</span>
            </div>
          ))}
        </div>
      </div>

      <h2>变更历史 / History</h2>
      <table>
        <tbody>
          {data.history.map((commit) => (
            <tr key={commit.sha}>
              <td className="mono small">{commit.sha.slice(0, 8)}</td>
              <td className="small">{commit.subject}</td>
              <td className="small muted">{commit.date.slice(0, 10)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/** The raw source behind a citation, fetched on demand. */
function RawExcerpt({ refString }: { refString: string }) {
  const [path, anchor] = refString.split('#')
  const bounds = anchor?.replace(/L/g, '').split('-').map(Number) ?? []
  const excerpt = useQuery({
    queryKey: ['raw', refString],
    queryFn: () => api.raw(path, bounds[0], bounds[1] ?? bounds[0]),
  })
  if (excerpt.isLoading) return <p className="muted small">读取原文…</p>
  if (excerpt.error) return <p className="pill err">{String(excerpt.error)}</p>
  return <div className="log">{excerpt.data!.text}</div>
}
