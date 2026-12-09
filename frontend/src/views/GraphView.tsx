/**
 * Knowledge graph (design §7.3 ②), in two datasets.
 *
 * Obsidian's graph view shows which pages are hubs and which are orphans.
 * This one adds the actions that follow from seeing that: click an orphan to
 * go link it, see a hub flagged as a split candidate, and follow a red
 * `contradicts` edge straight into the adjudication. The second dataset is
 * the codegraph of every raw/code/ snapshot — files, symbols, exact
 * defines/imports edges — a different data model (line numbers, not page
 * status), so the build branches rather than pretending one shape fits both.
 */

import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { api, CodeGraphNode, GraphNode } from '../api'
import { useThemeMode } from '../theme'

const TYPE_COLORS: Record<string, string> = {
  source: '#8a8f98',
  entity: '#2f6f5e',
  concept: '#4a6fa5',
  synthesis: '#8a5fa3',
}

const LANG_COLORS: Record<string, string> = {
  python: '#2f6f5e',
  typescript: '#4a6fa5',
  javascript: '#b0852a',
  go: '#3a8ab8',
  markdown: '#8a8f98',
}

const KIND_COLORS: Record<string, string> = {
  class: '#8a5fa3',
  function: '#4a6fa5',
}

export function GraphView({ onNavigate }: { onNavigate: (slug: string) => void }) {
  const container = useRef<HTMLDivElement>(null)
  const [dataset, setDataset] = useState<'pages' | 'code'>('pages')
  const [filter, setFilter] = useState<'all' | 'orphans' | 'hubs' | 'contradicts'>('all')
  const [selected, setSelected] = useState<string | null>(null)
  const { mode } = useThemeMode()
  const graph = useQuery({
    queryKey: ['graph', dataset],
    queryFn: async () => (dataset === 'code' ? api.codeGraph() : api.graph()),
  })

  useEffect(() => {
    if (!graph.data || !container.current) return
    let instance: any
    let cancelled = false

    import('cytoscape').then(({ default: cytoscape }) => {
      if (cancelled || !container.current) return

      // Cytoscape styles cannot reference CSS variables, so the neutrals are
      // read from the live palette once per (re)build — `mode` is a
      // dependency, which is what makes a theme toggle re-render the graph.
      // The accents below are saturated mid-tones readable on both themes.
      const styles = getComputedStyle(document.documentElement)
      const muted = styles.getPropertyValue('--muted').trim() || '#6f6a62'
      const line = styles.getPropertyValue('--border').trim() || '#e3dfd8'

      const elements =
        dataset === 'code' ? codeElements(graph.data as any) : pageElements(graph.data as any, filter)

      instance = cytoscape({
        container: container.current,
        elements,
        style: [
          {
            selector: 'node',
            style: {
              'background-color': (element: any) =>
                dataset === 'code'
                  ? KIND_COLORS[element.data('ntype')] ??
                    LANG_COLORS[element.data('lang')] ??
                    '#888'
                  : TYPE_COLORS[element.data('ntype')] ?? '#888',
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
          {
            // defines edges are containment, not flow: quieter than imports.
            selector: 'edge[kind = "defines"]',
            style: { 'line-style': 'dotted', 'target-arrow-shape': 'none' },
          },
        ],
        layout: { name: 'cose', animate: false, nodeRepulsion: 9000, idealEdgeLength: 90 },
      })

      instance.on('tap', 'node', (event: any) => setSelected(event.target.id()))
      if (dataset === 'pages') {
        instance.on('dbltap', 'node', (event: any) => onNavigate(event.target.id()))
      }
    })

    return () => {
      cancelled = true
      instance?.destroy()
    }
  }, [graph.data, filter, onNavigate, mode, dataset])

  const pageNodes = (dataset === 'pages' ? graph.data?.nodes : []) as GraphNode[]
  const codeNodes = (dataset === 'code' ? graph.data?.nodes : []) as CodeGraphNode[]
  const node =
    dataset === 'pages'
      ? pageNodes.find((candidate) => candidate.id === selected)
      : codeNodes.find((candidate) => candidate.id === selected)
  const orphans = pageNodes.filter((candidate) => candidate.orphan).length
  const hubs = pageNodes.filter((candidate) => candidate.hub).length
  const codeFiles = codeNodes.filter((candidate) => candidate.kind === 'file').length

  return (
    <div>
      <div className="spread">
        <h1>知识图谱</h1>
        <span className="small muted">
          {dataset === 'pages'
            ? `${graph.data?.nodes.length ?? 0} 节点 · ${graph.data?.edges.length ?? 0} 边 · 单击选中,双击打开`
            : `${codeFiles} 文件 · ${codeNodes.length - codeFiles} 符号 · ${graph.data?.edges.length ?? 0} 边 · 悬停看名称`}
        </span>
      </div>
      <div className="row wrap" style={{ marginBottom: 10 }}>
        {(
          [
            ['pages', 'Wiki 图'],
            ['code', '代码图'],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            className={dataset === key ? 'primary' : ''}
            onClick={() => {
              setDataset(key)
              setSelected(null)
            }}
          >
            {label}
          </button>
        ))}
        {dataset === 'pages'
          ? (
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
            ))
          : null}
        {dataset === 'pages' && node ? (
          <span className="small">
            <strong>{(node as GraphNode).title}</strong>{' '}
            <span className="muted">
              入链 {(node as GraphNode).in_degree} · 出链 {(node as GraphNode).out_degree}
            </span>{' '}
            <button onClick={() => onNavigate(node.id)}>打开</button>
          </span>
        ) : null}
        {dataset === 'code' && node ? (
          <span className="small mono">
            <strong>{(node as CodeGraphNode).name}</strong>{' '}
            <span className="muted">
              {(node as CodeGraphNode).kind}
              {(node as CodeGraphNode).line ? ` L${(node as CodeGraphNode).line}` : ''}
            </span>
          </span>
        ) : null}
      </div>

      {dataset === 'pages' && filter === 'orphans' && orphans > 0 ? (
        <p className="pill warn">
          孤儿页在实际使用中等于不存在 —— 打开它,从相关页面建立一条指向它的链接。
        </p>
      ) : null}
      {dataset === 'pages' && filter === 'hubs' && hubs > 0 ? (
        <p className="pill">枢纽页被大量引用,通常意味着它该拆分成更小的页面。</p>
      ) : null}
      {dataset === 'code' && codeNodes.length === 0 && !graph.isLoading ? (
        <p className="pill">还没有代码快照 —— 在 Ingest 工作台摄入一个仓库,这里就有图了。</p>
      ) : null}

      <div id="graph" ref={container} />
    </div>
  )
}

function pageElements(
  data: { nodes: GraphNode[]; edges: { source: string; target: string; kind: string }[] },
  filter: string,
) {
  const visible = new Set(
    data.nodes
      .filter((node) => {
        if (filter === 'orphans') return node.orphan
        if (filter === 'hubs') return node.hub
        if (filter === 'contradicts')
          return data.edges.some(
            (edge) =>
              edge.kind === 'contradicts' &&
              (edge.source === node.id || edge.target === node.id),
          )
        return true
      })
      .map((node) => node.id),
  )
  return [
    ...data.nodes
      .filter((node) => visible.has(node.id))
      .map((node) => ({
        data: {
          id: node.id,
          label: node.title || node.id,
          ntype: node.type,
          lang: '',
          orphan: node.orphan,
          hub: node.hub,
          size: Math.min(14 + node.in_degree * 3, 48),
        },
      })),
    ...data.edges
      .filter((edge) => visible.has(edge.source) && visible.has(edge.target))
      .map((edge, index) => ({
        data: { id: `e${index}`, source: edge.source, target: edge.target, kind: edge.kind },
      })),
  ]
}

function codeElements(data: { nodes: CodeGraphNode[]; edges: { src: string; dst: string; kind: string }[] }) {
  // Hub symbols (most referenced) render largest; files stay mid-sized.
  const degree = new Map<string, number>()
  for (const edge of data.edges) {
    degree.set(edge.dst, (degree.get(edge.dst) ?? 0) + 1)
    degree.set(edge.src, (degree.get(edge.src) ?? 0) + 1)
  }
  return [
    ...data.nodes.map((node) => ({
      data: {
        id: node.id,
        label: node.kind === 'file' ? node.name : `${node.name}`,
        ntype: node.kind,
        lang: node.lang,
        orphan: false,
        hub: false,
        size: node.kind === 'file' ? 22 : Math.min(10 + (degree.get(node.id) ?? 0) * 3, 34),
      },
    })),
    ...data.edges.map((edge, index) => ({
      data: { id: `e${index}`, source: edge.src, target: edge.dst, kind: edge.kind },
    })),
  ]
}
