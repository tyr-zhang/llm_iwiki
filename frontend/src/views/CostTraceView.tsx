/**
 * Cost panel (design §7.3 ⑥) and trace replay (§7.3 ⑤).
 *
 * "Burning more on tokens than on salaries" is a real failure mode, so spend
 * is a first-class screen rather than a log line. Trace replay is the other
 * half: when a page comes out wrong, the question is which rule the model was
 * following and what it read, and only the span sequence answers that.
 */

import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { api } from '../api'

export function CostView() {
  const cost = useQuery({ queryKey: ['cost'], queryFn: api.cost, refetchInterval: 15000 })
  if (cost.isLoading) return <p className="muted">读取中…</p>
  const data = cost.data!
  const dayFraction = data.limits.per_day_usd
    ? Math.min(data.today.cost_usd / data.limits.per_day_usd, 1)
    : 0

  return (
    <div>
      <h1>成本面板</h1>
      <p className="muted small">
        一次 ingest 会触及 10–15 个页面,成本很容易失控。预算是硬闸门:
        超限会中止运行,而不是事后在日志里告诉你。
      </p>

      <div className="card">
        <div className="spread">
          <strong>今日</strong>
          <span className="small muted">
            ${data.today.cost_usd.toFixed(4)} / ${data.limits.per_day_usd.toFixed(2)} 上限 ·{' '}
            {data.today.tokens.toLocaleString()} tokens
          </span>
        </div>
        <div className={`meter ${dayFraction > 0.8 ? 'bad' : ''}`} style={{ marginTop: 8 }}>
          <span style={{ width: `${dayFraction * 100}%` }} />
        </div>
        {!data.pricing_configured ? (
          <p className="pill err" style={{ marginTop: 10 }}>
            ⚠ 预算金额未生效:未配置模型单价,美元上限形同虚设。
            已统计的 token 仍可用于判断规模。请在 iwiki.toml 的
            [models.price_in_per_mtok] 中填入单价。
          </p>
        ) : null}
        {data.today.cost_usd === 0 && data.today.tokens > 0 && data.pricing_configured ? (
          <p className="small muted" style={{ marginTop: 8 }}>
            已统计 token 但金额为 $0.00 —— 在 <span className="mono">iwiki.toml</span> 的{' '}
            <span className="mono">[models.price_in_per_mtok]</span> 填入你的单价即可看到真实花费。
          </p>
        ) : null}
      </div>

      <h2>按操作</h2>
      <table>
        <thead>
          <tr>
            <th>操作</th>
            <th className="num">次数</th>
            <th className="num">tokens in</th>
            <th className="num">tokens out</th>
            <th className="num">成本</th>
          </tr>
        </thead>
        <tbody>
          {data.breakdown.by_op.map((row: any) => (
            <tr key={row.op}>
              <td>{row.op}</td>
              <td className="num">{row.runs}</td>
              <td className="num">{Number(row.tokens_in).toLocaleString()}</td>
              <td className="num">{Number(row.tokens_out).toLocaleString()}</td>
              <td className="num">${Number(row.cost).toFixed(4)}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <h2>按天</h2>
      <table>
        <thead>
          <tr>
            <th>日期</th>
            <th className="num">运行</th>
            <th className="num">tokens</th>
            <th className="num">成本</th>
          </tr>
        </thead>
        <tbody>
          {data.breakdown.by_day.map((row: any) => (
            <tr key={row.day}>
              <td className="mono small">{row.day}</td>
              <td className="num">{row.runs}</td>
              <td className="num">{Number(row.tokens).toLocaleString()}</td>
              <td className="num">${Number(row.cost).toFixed(4)}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <h2>最近的运行</h2>
      <table>
        <thead>
          <tr>
            <th>run</th>
            <th>操作</th>
            <th>状态</th>
            <th>源</th>
            <th className="num">页面</th>
            <th className="num">成本</th>
          </tr>
        </thead>
        <tbody>
          {data.runs.map((row: any) => (
            <tr key={row.run_id}>
              <td className="mono small">{row.run_id}</td>
              <td className="small">{row.op}</td>
              <td>
                <span className={`pill ${row.status === 'failed' ? 'err' : ''}`}>{row.status}</span>
              </td>
              <td className="small muted">{(row.source ?? '').slice(0, 40)}</td>
              <td className="num">{row.pages_touched}</td>
              <td className="num">${Number(row.cost_usd).toFixed(4)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function TraceView() {
  const [selected, setSelected] = useState<string | null>(null)
  const runs = useQuery({ queryKey: ['runs'], queryFn: api.runs })
  const trace = useQuery({
    queryKey: ['trace', selected],
    queryFn: () => api.trace(selected!),
    enabled: Boolean(selected),
  })

  return (
    <div>
      <h1>Trace 回放</h1>
      <p className="muted small">
        选一次运行,看智能体读了哪些页、做了什么判断、每步花了多少 token。
        这是调 schema 时唯一有效的工具 —— 页面写错时,问题总是「它当时在遵守哪条规则、看到了什么」。
      </p>

      <div className="card">
        <div className="row wrap">
          {(runs.data?.traces ?? []).slice(0, 24).map((name) => (
            <button
              key={name}
              className={selected === name ? 'primary' : ''}
              onClick={() => setSelected(name)}
            >
              <span className="mono small">{name.replace('trace_', '').slice(0, 12)}</span>
            </button>
          ))}
          {(runs.data?.traces ?? []).length === 0 ? (
            <span className="muted small">还没有 trace。</span>
          ) : null}
        </div>
      </div>

      {trace.isLoading && selected ? <p className="muted">读取中…</p> : null}
      {trace.data ? <Spans spans={trace.data.spans} /> : null}
    </div>
  )
}

function Spans({ spans }: { spans: any[] }) {
  const ended = spans.filter((span) => span.kind === 'span_end')
  let tokensIn = 0
  let tokensOut = 0
  for (const span of ended) {
    const usage = span.data?.usage
    if (usage) {
      tokensIn += usage.input_tokens ?? 0
      tokensOut += usage.output_tokens ?? 0
    }
  }

  return (
    <div className="card">
      <div className="spread">
        <strong>{ended.length} 个 span</strong>
        <span className="small muted">
          {tokensIn.toLocaleString()} in / {tokensOut.toLocaleString()} out
        </span>
      </div>
      {ended.map((span, index) => {
        const data = span.data ?? {}
        if (span.type === 'function') {
          return (
            <details key={index} style={{ padding: '3px 0' }}>
              <summary className="small">
                <span className="pill">tool</span> <span className="mono">{data.name}</span>{' '}
                <span className="muted">{String(data.input ?? '').slice(0, 70)}</span>
              </summary>
              <div className="log">{String(data.output ?? '').slice(0, 4000)}</div>
            </details>
          )
        }
        if (span.type === 'generation') {
          const usage = data.usage ?? {}
          return (
            <details key={index} style={{ padding: '3px 0' }}>
              <summary className="small">
                <span className="pill">llm</span> <span className="mono">{data.model}</span>{' '}
                <span className="muted">
                  in {usage.input_tokens ?? 0} / out {usage.output_tokens ?? 0}
                  {usage.output_tokens_details?.reasoning_tokens
                    ? ` (reasoning ${usage.output_tokens_details.reasoning_tokens})`
                    : ''}
                </span>
              </summary>
              <div className="log">{JSON.stringify(data.output, null, 2)?.slice(0, 4000)}</div>
            </details>
          )
        }
        if (span.error) {
          return (
            <p key={index} className="pill err">
              {JSON.stringify(span.error).slice(0, 300)}
            </p>
          )
        }
        return null
      })}
    </div>
  )
}
