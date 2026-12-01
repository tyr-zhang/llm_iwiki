/**
 * Markdown rendering with live [[wikilink]] resolution.
 *
 * Links are resolved against the page set so a dead link is *visibly* dead in
 * the reading view, not a surprise at query time. That matters: the failure
 * mode this whole product guards against is a human stopping reading the wiki,
 * and a page full of silently broken links is how that starts.
 */

import { marked } from 'marked'
import { useMemo } from 'react'

marked.setOptions({ gfm: true, breaks: false })

const WIKILINK = /\[\[\s*([^\[\]|]+?)\s*(?:\|\s*([^\[\]]*?)\s*)?\]\]/g

export function Markdown({
  text,
  known,
  onNavigate,
}: {
  text: string
  known?: Set<string>
  onNavigate?: (slug: string) => void
}) {
  const html = useMemo(() => {
    const withLinks = text.replace(WIKILINK, (_match, target: string, display?: string) => {
      const slug = target.split('#')[0].trim()
      const label = (display ?? target).trim()
      const dead = known && !known.has(slug) ? ' dead' : ''
      const title = dead ? `页面不存在:${slug}` : slug
      return `<a class="wikilink${dead}" data-slug="${escapeAttr(slug)}" title="${escapeAttr(title)}">${escapeHtml(label)}</a>`
    })
    return marked.parse(withLinks) as string
  }, [text, known])

  return (
    <div
      className="prose"
      dangerouslySetInnerHTML={{ __html: html }}
      onClick={(event) => {
        const target = event.target as HTMLElement
        const slug = target.dataset?.slug
        if (slug && onNavigate) {
          event.preventDefault()
          onNavigate(slug)
        }
      }}
    />
  )
}

function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (character) => {
    const table: Record<string, string> = {
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }
    return table[character]
  })
}

const escapeAttr = escapeHtml
