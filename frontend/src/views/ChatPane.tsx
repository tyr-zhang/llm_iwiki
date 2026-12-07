/**
 * The agent conversation pane (design §7.2 right column).
 *
 * Three things beyond the answer text earn their space here: citation cards
 * that jump to the cited page, the gap list (the loop that turns a failed
 * answer into the next ingest), and the archive button — which exists as a
 * button precisely because write-back must be a human act.
 *
 * While a query runs, the pane streams: every page the librarian reads shows
 * up as a progress line, and the answer itself types out live. The streamed
 * text is a draft — the authoritative answer (citations verified, tidyed)
 * replaces it when the run finishes.
 */

import { useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  App as AntdApp,
  Button,
  Card,
  Form,
  Input,
  Modal,
  Space,
  Tag,
  Typography,
} from 'antd'
import { useEffect, useRef, useState } from 'react'
import { api, QueryStatus, subscribe } from '../api'
import { Markdown } from '../components/Markdown'

interface Turn {
  question: string
  runId: string | null
  status: string
  result: QueryStatus | null
  progress: string[]
  draft: string
}

export function ChatPane({
  onNavigate,
  known,
}: {
  onNavigate: (slug: string) => void
  known: Set<string>
}) {
  const client = useQueryClient()
  const { message } = AntdApp.useApp()
  const [question, setQuestion] = useState('')
  const [turns, setTurns] = useState<Turn[]>([])
  const [archiveTarget, setArchiveTarget] = useState<number | null>(null)
  const [archiveForm] = Form.useForm()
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
      { question: text, runId: null, status: 'running', result: null, progress: [], draft: '' },
    ])

    api
      .startQuery(text)
      .then(({ run_id }) => {
        update(index, (turn) => ({ ...turn, runId: run_id }))
        subscribe(`/api/query/${run_id}/events`, (name, data) => {
          if (name === 'query:tool') {
            const label = describeTool(data)
            if (label) update(index, (turn) => ({ ...turn, progress: [...turn.progress, label] }))
          }
          if (name === 'query:answer_delta') {
            update(index, (turn) => ({ ...turn, draft: turn.draft + (data.text ?? '') }))
          }
          if (name === 'query:structuring') {
            update(index, (turn) => ({
              ...turn,
              progress: [...turn.progress, '笔记格式不合模板,转用模型结构化…'],
            }))
          }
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

  async function submitArchive() {
    if (archiveTarget === null) return
    const turn = turns[archiveTarget]
    if (!turn?.runId || !turn.result?.answer) return
    try {
      const { slug, title } = await archiveForm.validateFields()
      await api.archive(turn.runId, slug, title)
      client.invalidateQueries({ queryKey: ['pages'] })
      setArchiveTarget(null)
      onNavigate(slug)
    } catch (error) {
      if ((error as { errorFields?: unknown }).errorFields) return // form validation; modal stays
      message.error(String(error))
    }
  }

  const archiveTurn = archiveTarget !== null ? turns[archiveTarget] : null

  return (
    <>
      <div className="chat-log">
        {turns.length === 0 ? (
          <Card size="small" variant="borderless" style={{ background: 'transparent' }}>
            <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
              向知识库提问。回答来自完整页面的全文,并带可核查的引用。
              等待期间你能看到馆员正在读哪一页、答案逐字成形;答不了的部分会变成「知识缺口」,
              直接驱动下一轮 ingest。
            </Typography.Paragraph>
          </Card>
        ) : null}

        {turns.map((turn, index) => (
          <div key={index} className="bubble">
            <div className="bubble user">你:{turn.question}</div>

            {turn.status === 'running' ? (
              <div className="query-progress">
                {turn.progress.slice(-3).map((line, position) => (
                  <div key={position} className="small muted">
                    · {line}
                  </div>
                ))}
                {turn.draft ? (
                  <div className="chat-draft">{turn.draft}</div>
                ) : (
                  <div className="stage active">
                    <span className="dot" />
                    <span className="muted small">
                      {turn.progress[turn.progress.length - 1] ?? '检索中…'}
                    </span>
                  </div>
                )}
              </div>
            ) : null}

            {turn.result?.answer ? (
              <>
                {/*
                  The librarian is told to write [[slug|显示名]] wikilinks in the
                  answer "because the frontend renders them clickable" (schema
                  prompts/query.md). The Markdown component is what makes that
                  promise true; raw text with visible brackets is how it breaks.
                */}
                <div className="chat-answer">
                  <Markdown text={turn.result.answer.text} known={known} onNavigate={onNavigate} />
                </div>

                {turn.result.answer.citations.map((citation, position) => (
                  <Card
                    key={position}
                    size="small"
                    className="citation-card"
                    onClick={() => onNavigate(citation.page)}
                    hoverable
                  >
                    <Space size={4} wrap>
                      <Typography.Link>{citation.page}</Typography.Link>
                      {citation.raw_anchor ? (
                        <span className="mono muted small">{citation.raw_anchor}</span>
                      ) : null}
                    </Space>
                    {citation.quote ? (
                      <Typography.Paragraph
                        type="secondary"
                        style={{ fontSize: 12, marginBottom: 0 }}
                        ellipsis={{ rows: 2, expandable: true, symbol: '展开' }}
                      >
                        「{citation.quote}」
                      </Typography.Paragraph>
                    ) : null}
                  </Card>
                ))}

                {turn.result.answer.citations.length === 0 ? (
                  <Alert
                    type="warning"
                    showIcon
                    message="这个答案没有任何引用 —— 请谨慎对待。"
                    style={{ marginTop: 8 }}
                  />
                ) : null}

                {turn.result.answer.gaps.map((gap) => (
                  <div key={gap} className="gap">缺口:{gap}</div>
                ))}

                <div className="row small muted" style={{ marginTop: 8 }}>
                  <Tag>{turn.result.answer.confidence}</Tag>
                  <span>{turn.result.pages_read.length} 页</span>
                  <span>${turn.result.cost_usd.toFixed(4)}</span>
                  {turn.result.answer.worth_archiving ? (
                    <Button size="small" onClick={() => setArchiveTarget(index)}>
                      归档为综述页
                    </Button>
                  ) : null}
                </div>
              </>
            ) : null}

            {turn.status !== 'running' && !turn.result?.answer ? (
              <Alert
                type="error"
                showIcon
                style={{ marginTop: 8 }}
                message={turn.result?.error || turn.progress.join('; ') || '没有得到答案'}
                description={
                  (turn.result?.problems ?? []).length ? (
                    <ul style={{ margin: 0, paddingLeft: 16 }}>
                      {turn.result!.problems.map((problem) => (
                        <li key={problem}>{problem}</li>
                      ))}
                    </ul>
                  ) : undefined
                }
              />
            ) : null}
          </div>
        ))}
        <div ref={bottom} />
      </div>

      <div className="chat-input">
        <Input.TextArea
          rows={3}
          placeholder="问点什么…(⌘/Ctrl + Enter 发送)"
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) ask()
          }}
        />
        <div className="row" style={{ marginTop: 8, justifyContent: 'flex-end' }}>
          <Button type="primary" onClick={ask} disabled={!question.trim()}>
            提问
          </Button>
        </div>
      </div>

      <Modal
        title="归档为综述页"
        open={archiveTarget !== null}
        onCancel={() => setArchiveTarget(null)}
        onOk={submitArchive}
        okText="归档"
        cancelText="取消"
        destroyOnHidden
      >
        <Form
          form={archiveForm}
          layout="vertical"
          initialValues={{
            slug: 'synthesis/' + (
              (archiveTurn?.question ?? '')
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, '-')
                .replace(/^-|-$/g, '')
                .slice(0, 40) || 'note'
            ),
            title: (archiveTurn?.question ?? '').slice(0, 40),
          }}
        >
          <Form.Item
            name="slug"
            label="slug"
            rules={[
              { required: true },
              { pattern: /^synthesis\//, message: '综述页必须位于 synthesis/ 命名空间' },
            ]}
            extra={`答案 ${archiveTurn?.result?.answer?.text.length ?? 0} 字将写入知识库,引用转为页面溯源。`}
          >
            <Input />
          </Form.Item>
          <Form.Item name="title" label="页面标题" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
        </Form>
      </Modal>
    </>
  )
}

function describeTool(data: Record<string, any>): string {
  const name = String(data.tool ?? '')
  const arguments_ = (data.arguments ?? {}) as Record<string, unknown>
  const detail = String(arguments_.slug ?? arguments_.q ?? arguments_.pattern ?? '')
  const labels: Record<string, string> = {
    read_index: '读索引',
    read_page: '读页面',
    search_wiki: '检索',
    grep_wiki: '正则检索',
  }
  const label = labels[name] ?? name
  return detail ? `${label} ${detail}` : label
}
