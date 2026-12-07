/**
 * Knowledge graph (design §7.3 ②).
 *
 * Obsidian's graph view shows which pages are hubs and which are orphans. This
 * one adds the actions that follow from seeing that: click an orphan to go
 * link it, see a hub flagged as a split candidate, and follow a red
 * `contradicts` edge straight into the adjudication.
 */

import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import { useThemeMode } from '../theme'

const TYPE_COLORS: Record<string, string> = {
  source: '#8a8f98',
  entity: '#2f6f5e',
  concept: '#4a6fa5',
  synthesis: '#8a5fa3',
}

export function GraphView({ onNavigate }: { onNavigate: (slug: string) => void }) {
  const container = useRef<HTMLDivElement>(null)
  const [filter, setFilter] = useState<'all' | 'orphans' | 'hubs' | 'contradicts'>('all')
  const [selected, setSelected] = useState<string | null>(null)
  const { mode } = useThemeMode()
  const graph = useQuery({ queryKey: ['graph'], queryFn: api.graph })

  useEffect(() => {
    if (!graph.data || !container.current) return
    let instance: any
    let cancelled = false

    import('cytoscape').then(({ default: cytoscape }) => {
      if (cancelled || !container.current) return
      const { nodes, edges } = graph.data!

      // Cytoscape styles cannot reference CSS variables, so the neutrals are
      // read from the live palette once per (re)build — `mode` is a
      // dependency, which is what makes a theme toggle re-render the graph.
      // The accents below are saturated mid-tones readable on both themes.
      const styles = getComputedStyle(document.documentElement)
      const muted = styles.getPropertyValue('--muted').trim() || '#6f6a62'
      const line = styles.getPropertyValue('--border').trim() || '#e3dfd8'

      const visible = new Set(
        nodes
          .filter((node) => {
            if (filter === 'orphans') return node.orphan
            if (filter === 'hubs') return node.hub
            if (filter === 'contradicts')
              return edges.some(
                (edge) =>
                  edge.kind === 'contradicts' &&
                  (edge.source === node.id || edge.target === node.id),
              )
            return true
          })
          .map((node) => node.id),
      )

      instance = cytoscape({
        container: container.current,
        elements: [
          ...nodes
            .filter((node) => visible.has(node.id))
            .map((node) => ({
              data: {
                id: node.id,
                label: node.title || node.id,
                type: node.type,
                orphan: node.orphan,
                hub: node.hub,
                size: Math.min(14 + node.in_degree * 3, 48),
              },
            })),
          ...edges
            .filter((edge) => visible.has(edge.source) && visible.has(edge.target))
            .map((edge, index) => ({
              data: {
                id: `e${index}`,
                source: edge.source,
                target: edge.target,
                kind: edge.kind,
              },
            })),
        ],
        style: [
          {
            selector: 'node',
            style: {
              'background-color': (element: any) =>
                TYPE_COLORS[element.data('type')] ?? '#888',
              label: 'data(label)',
              'font-size': 9,
              color: muted,
              width: 'data(size)',
              height: 'data(size)',
              'text-valign': 'bottom',
              'text-margin-y': 3,
            },
          },
          {
            // Orphans are highlighted rather than hidden: they are the pages
            // most in need of a human deciding what should link to them.
            selector: 'node[?orphan]',
            style: { 'border-width': 3, 'border-color': '#d08a2a', 'border-style': 'dashed' },
          },
          {
            selector: 'node[?hub]',
            style: { 'border-width': 2, 'border-color': '#4a6fa5' },
          },
          {
            selector: 'edge',
            style: {
              width: 1,
              'line-color': line,
              'curve-style': 'bezier',
              'target-arrow-shape': 'triangle',
              'target-arrow-color': line,
              'arrow-scale': 0.6,
            },
          },
          {
            selector: 'edge[kind = "contradicts"]',
            style: { 'line-color': '#c0392b', 'target-arrow-color': '#c0392b', width: 2 },
          },
          {
            selector: 'edge[kind = "supersedes"]',
            style: { 'line-color': '#8a5fa3', 'line-style': 'dashed' },
          },
        ],
        layout: { name: 'cose', animate: false, nodeRepulsion: 9000, idealEdgeLength: 90 },
      })

      instance.on('tap', 'node', (event: any) => setSelected(event.target.id()))
      instance.on('dbltap', 'node', (event: any) => onNavigate(event.target.id()))
    })

    return () => {
      cancelled = true
      instance?.destroy()
    }
  }, [graph.data, filter, onNavigate, mode])

  const node = graph.data?.nodes.find((candidate) => candidate.id === selected)
  const orphans = graph.data?.nodes.filter((candidate) => candidate.orphan).length ?? 0
  const hubs = graph.data?.nodes.filter((candidate) => candidate.hub).length ?? 0

  return (
    <div>
      <div className="spread">
        <h1>知识图谱</h1>
        <span className="small muted">
          {graph.data?.nodes.length ?? 0} 节点 · {graph.data?.edges.length ?? 0} 边 ·
          单击选中,双击打开
        </span>
      </div>
      <div className="row wrap" style={{ marginBottom: 10 }}>
        {(
          [
            ['all', '全部'],
            ['orphans', `孤儿页 ${orphans}`],
            ['hubs', `枢纽页 ${hubs}`],
            ['contradicts', '矛盾边'],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            className={filter === key ? 'primary' : ''}
            onClick={() => setFilter(key)}
          >
            {label}
          </button>
        ))}
        {node ? (
          <span className="small">
            <strong>{node.title}</strong>{' '}
            <span className="muted">
              入链 {node.in_degree} · 出链 {node.out_degree}
            </span>{' '}
            <button onClick={() => onNavigate(node.id)}>打开</button>
          </span>
        ) : null}
      </div>

      {filter === 'orphans' && orphans > 0 ? (
        <p className="pill warn">
          孤儿页在实际使用中等于不存在 —— 打开它,从相关页面建立一条指向它的链接。
        </p>
      ) : null}
      {filter === 'hubs' && hubs > 0 ? (
        <p className="pill">枢纽页被大量引用,通常意味着它该拆分成更小的页面。</p>
      ) : null}

      <div id="graph" ref={container} />
    </div>
  )
}
