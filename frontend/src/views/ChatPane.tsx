/**
 * The agent conversation pane (design §7.2 right column).
 *
 * Three things beyond the answer text earn their space here: citation cards
 * that jump to the cited page, the gap list (the loop that turns a failed
 * answer into the next ingest), and the archive button — which exists as a
 * button precisely because write-back must be a human act.
 */

import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { api, QueryStatus, subscribe } from '../api'

interface Turn {
  question: string
  runId: string | null
  status: string
  result: QueryStatus | null
  progress: string[]
}

export function ChatPane({ onNavigate }: { onNavigate: (slug: string) => void }) {
  const client = useQueryClient()
  const [question, setQuestion] = useState('')
  const [turns, setTurns] = useState<Turn[]>([])
  const bottom = useRef<HTMLDivElement>(null)

  useEffect(() => {
    bottom.current?.scrollIntoView({ behavior: 'smooth' })
  }, [turns])

  function ask() {
    const text = question.trim()
    if (!text) return
    setQuestion('')
    const index = turns.length
    setTurns((current) => [
      ...current,
      { question: text, runId: null, status: 'running', result: null, progress: [] },
    ])

    api
      .startQuery(text)
      .then(({ run_id }) => {
        update(index, (turn) => ({ ...turn, runId: run_id }))
        subscribe(`/api/query/${run_id}/events`, (name, data) => {
          if (name === 'query:done') {
            update(index, (turn) => ({
              ...turn,
              progress: [...turn.progress, `读了 ${(data.pages_read ?? []).length} 页`],
            }))
          }
          if (name === 'finished') {
            api.queryStatus(run_id).then((result) =>
              update(index, (turn) => ({ ...turn, status: result.status, result })),
            )
          }
        })
      })
      .catch((error) =>
        update(index, (turn) => ({ ...turn, status: 'failed', progress: [String(error)] })),
      )
  }

  function update(index: number, change: (turn: Turn) => Turn) {
    setTurns((current) => current.map((turn, position) => (position === index ? change(turn) : turn)))
  }

  async function archive(turn: Turn) {
    if (!turn.runId || !turn.result?.answer) return
    const suggestion = turn.question
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-|-$/g, '')
      .slice(0, 40)
    const slug = window.prompt('归档为综述页,slug:', `synthesis/${suggestion || 'note'}`)
    if (!slug) return
    const title = window.prompt('页面标题:', turn.question.slice(0, 40)) ?? turn.question
    try {
      const { archived } = await api.archive(turn.runId, slug, title)
      client.invalidateQueries({ queryKey: ['pages'] })
      onNavigate(archived)
    } catch (error) {
      window.alert(String(error))
    }
  }

  return (
    <>
      <div className="chat-log">
        {turns.length === 0 ? (
          <p className="muted small">
            向知识库提问。回答来自完整页面的全文,并带可核查的引用。
            <br />
            <br />
            答不了的部分会变成「知识缺口」,直接驱动下一轮 ingest。
          </p>
        ) : null}

        {turns.map((turn, index) => (
          <div key={index} className="bubble">
            <div className="bubble user">你:{turn.question}</div>

            {turn.status === 'running' ? (
              <div className="stage active">
                <span className="dot" />
                <span className="muted small">
                  {turn.progress[turn.progress.length - 1] ?? '检索中…'}
                </span>
              </div>
            ) : null}

            {turn.result?.answer ? (
              <>
                <div style={{ whiteSpace: 'pre-wrap' }}>{turn.result.answer.text}</div>

                {turn.result.answer.citations.map((citation, position) => (
                  <div key={position} className="citation">
                    <a onClick={() => onNavigate(citation.page)}>{citation.page}</a>
                    {citation.raw_anchor ? (
                      <span className="mono muted"> · {citation.raw_anchor}</span>
                    ) : null}
                    {citation.quote ? <div className="quote">「{citation.quote}」</div> : null}
                  </div>
                ))}

                {turn.result.answer.citations.length === 0 ? (
                  <p className="pill err">这个答案没有任何引用 —— 请谨慎对待。</p>
                ) : null}

                {turn.result.answer.gaps.map((gap) => (
                  <div key={gap} className="gap">缺口:{gap}</div>
                ))}

                <div className="row small muted" style={{ marginTop: 8 }}>
                  <span className="pill">{turn.result.answer.confidence}</span>
                  <span>{turn.result.pages_read.length} 页</span>
                  <span>${turn.result.cost_usd.toFixed(4)}</span>
                  {turn.result.answer.worth_archiving ? (
                    <button onClick={() => archive(turn)}>归档为综述页</button>
                  ) : null}
                </div>
              </>
            ) : null}

            {turn.status !== 'running' && !turn.result?.answer ? (
              <div className="pill err">
                {turn.result?.error || turn.progress.join('; ') || '没有得到答案'}
                {(turn.result?.problems ?? []).map((problem) => (
                  <div key={problem} className="small">{problem}</div>
                ))}
              </div>
            ) : null}
          </div>
        ))}
        <div ref={bottom} />
      </div>

      <div className="chat-input">
        <textarea
          rows={3}
          placeholder="问点什么…(⌘/Ctrl + Enter 发送)"
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) ask()
          }}
        />
        <div className="row" style={{ marginTop: 8, justifyContent: 'flex-end' }}>
          <button className="primary" onClick={ask} disabled={!question.trim()}>
            提问
          </button>
        </div>
      </div>
    </>
  )
}
