/**
 * Settings: models, prices, credentials — the knobs a person actually turns.
 *
 * Scope is deliberate (design conversation, 2026-12): models + prices +
 * keychain credentials, plus the retrieval limits that shape query behaviour.
 * Budget/approval stay CLI/TOML-only — they are safety rails, and safety
 * rails should not be one careless click away.
 *
 * Live semantics: model names, reasoning, prices and retrieval apply to the
 * *next* run without a restart (agents are built per run). `models.api` and
 * credentials swap the gateway client immediately — unless a run is active,
 * in which case the response says a restart is required, and this view says
 * so loudly.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  App as AntdApp,
  Button,
  Card,
  Col,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Radio,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Typography,
} from 'antd'
import { PlusOutlined, ReloadOutlined, SaveOutlined } from '@ant-design/icons'
import { useState } from 'react'
import { api, ModelsSettings, RetrievalSettings } from '../api'

const REASONING_OPTIONS = [
  { value: 'minimal', label: 'minimal(最快)' },
  { value: 'low', label: 'low' },
  { value: 'medium', label: 'medium' },
  { value: 'high', label: 'high(最深思)' },
]

type ModelsForm = {
  analyst: string
  editor: string
  linter: string
  librarian: string
  injection: string
  api: string
  analyst_reasoning: string
  editor_reasoning: string
  librarian_reasoning: string | undefined
  max_output_tokens: number
}

const CREDENTIAL_LABELS: Record<string, string> = {
  OPENAI_API_KEY: 'API Key(模型网关密钥)',
  OPENAI_BASE_URL: 'Base URL(网关地址,留空用官方)',
}

export function SettingsView() {
  const { message } = AntdApp.useApp()
  const client = useQueryClient()
  const settings = useQuery({ queryKey: ['settings'], queryFn: api.settings })
  const [restartNote, setRestartNote] = useState<string | null>(null)

  const save = useMutation({
    mutationFn: (body: Parameters<typeof api.saveSettings>[0]) => api.saveSettings(body),
    onSuccess: (result) => {
      client.invalidateQueries({ queryKey: ['settings'] })
      client.invalidateQueries({ queryKey: ['config'] })
      client.invalidateQueries({ queryKey: ['cost'] })
      if (result.restart_required) {
        setRestartNote(
          '网关或 API 形态的改动在有任务运行时未能即时生效 —— 等任务结束后再保存一次,或重启 iwiki serve。',
        )
      } else {
        setRestartNote(null)
      }
      message.success('设置已保存(模型与单价对下一次运行即生效)')
    },
    onError: (error: Error) => message.error(String(error)),
  })

  if (settings.isLoading) return <p className="muted">读取中…</p>
  if (settings.error) return <Alert type="error" message={String(settings.error)} />
  const data = settings.data!

  return (
    <div style={{ maxWidth: 920 }}>
      <Typography.Title level={3} style={{ marginTop: 0 }}>
        系统设置
      </Typography.Title>
      <Typography.Paragraph type="secondary" style={{ fontSize: 13 }}>
        改动写入 <code>iwiki.toml</code> 并立即作用于活进程:模型、推理档、单价与读取限制在
        下一次 ingest / query / lint 生效,无需重启。密钥只进系统钥匙串,永不落盘。
      </Typography.Paragraph>

      {restartNote ? <Alert type="warning" showIcon message={restartNote} style={{ marginBottom: 16 }} /> : null}
      {!Object.keys(data.models.price_in_per_mtok).length ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="没有配置任何模型单价"
          description="成本面板与美元预算需要单价才能生效 —— 在「单价」页填写你网关的价格。"
        />
      ) : null}

      <ModelsCard
        models={data.models}
        saving={save.isPending}
        onSave={(models) => save.mutate({ models })}
      />
      <PricesCard
        models={data.models}
        saving={save.isPending}
        onSave={(price_in_per_mtok, price_out_per_mtok) =>
          save.mutate({ models: { price_in_per_mtok, price_out_per_mtok } })
        }
      />
      <CredentialsCard
        credentials={data.credentials}
        onChanged={() => {
          client.invalidateQueries({ queryKey: ['settings'] })
          message.info('凭据已更新')
        }}
      />
      <RetrievalCard
        retrieval={data.retrieval}
        saving={save.isPending}
        onSave={(retrieval) => save.mutate({ retrieval })}
      />
    </div>
  )
}

function ModelsCard({
  models,
  saving,
  onSave,
}: {
  models: ModelsSettings
  saving: boolean
  onSave: (models: Partial<ModelsForm>) => void
}) {
  const [form] = Form.useForm<ModelsForm>()

  const initial: ModelsForm = {
    analyst: models.analyst,
    editor: models.editor,
    linter: models.linter,
    librarian: models.librarian,
    injection: models.injection,
    api: models.api,
    analyst_reasoning: models.analyst_reasoning ?? 'high',
    editor_reasoning: models.editor_reasoning ?? 'medium',
    librarian_reasoning: models.librarian_reasoning ?? undefined,
    max_output_tokens: models.max_output_tokens,
  }

  return (
    <Card title="模型" style={{ marginBottom: 16 }} size="small">
      <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
        分层是设计(§8):分析用最强的模型,注入筛查用最便宜的,馆员(查询)可单独调推理档。
      </Typography.Paragraph>
      <Form
        form={form}
        layout="vertical"
        initialValues={initial}
        onFinish={(values) => onSave(values)}
      >
        <Row gutter={12}>
          <Col span={8}>
            <Form.Item name="analyst" label="分析 analyst" rules={[{ required: true }]}>
              <Input placeholder="模型名" />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="editor" label="编辑 editor" rules={[{ required: true }]}>
              <Input />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="injection" label="注入筛查 injection(便宜档)" rules={[{ required: true }]}>
              <Input />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="linter" label="体检 linter">
              <Input />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="librarian" label="馆员 librarian(查询)">
              <Input />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="api" label="API 形态">
              <Radio.Group
                options={[
                  { value: 'auto', label: 'auto' },
                  { value: 'chat_completions', label: 'chat' },
                  { value: 'responses', label: 'responses' },
                ]}
                optionType="button"
                size="small"
              />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="analyst_reasoning" label="分析推理档">
              <Select options={REASONING_OPTIONS} />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="editor_reasoning" label="编辑推理档">
              <Select options={REASONING_OPTIONS} />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="librarian_reasoning" label="馆员推理档(默认跟随分析档)">
              <Select
                options={[{ value: undefined, label: '(跟随分析档)' }, ...REASONING_OPTIONS]}
                allowClear
              />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="max_output_tokens" label="单次输出上限 token">
              <InputNumber min={1024} step={1024} style={{ width: '100%' }} />
            </Form.Item>
          </Col>
        </Row>
        <Button type="primary" htmlType="submit" icon={<SaveOutlined />} loading={saving}>
          保存模型设置
        </Button>
      </Form>
    </Card>
  )
}

interface PriceRow {
  key: string
  model: string
  price_in: number | null
  price_out: number | null
}

function PricesCard({
  models,
  saving,
  onSave,
}: {
  models: ModelsSettings
  saving: boolean
  onSave: (priceIn: Record<string, number>, priceOut: Record<string, number>) => void
}) {
  const knownModels = Array.from(
    new Set([
      models.analyst,
      models.editor,
      models.linter,
      models.librarian,
      models.injection,
      ...Object.keys(models.price_in_per_mtok),
      ...Object.keys(models.price_out_per_mtok),
    ]),
  )

  const [rows, setRows] = useState<PriceRow[]>(() =>
    knownModels.map((model) => ({
      key: model,
      model,
      price_in: models.price_in_per_mtok[model] ?? null,
      price_out: models.price_out_per_mtok[model] ?? null,
    })),
  )

  const columns = [
    { title: '模型', dataIndex: 'model', width: 220 },
    {
      title: '输入 $/百万 token',
      dataIndex: 'price_in',
      width: 180,
      render: (_: unknown, row: PriceRow) => (
        <InputNumber
          value={row.price_in}
          min={0}
          step={0.25}
          style={{ width: '100%' }}
          onChange={(value) =>
            setRows((current) =>
              current.map((item) => (item.key === row.key ? { ...item, price_in: value } : item)),
            )
          }
        />
      ),
    },
    {
      title: '输出 $/百万 token',
      dataIndex: 'price_out',
      width: 180,
      render: (_: unknown, row: PriceRow) => (
        <InputNumber
          value={row.price_out}
          min={0}
          step={0.25}
          style={{ width: '100%' }}
          onChange={(value) =>
            setRows((current) =>
              current.map((item) => (item.key === row.key ? { ...item, price_out: value } : item)),
            )
          }
        />
      ),
    },
    {
      title: '',
      key: 'remove',
      width: 60,
      render: (_: unknown, row: PriceRow) => (
        <Popconfirm title="移除这一行的两个单价?" onConfirm={() => setRows((r) => r.filter((item) => item.key !== row.key))}>
          <Button type="text" danger size="small">
            移除
          </Button>
        </Popconfirm>
      ),
    },
  ]

  function persist() {
    const priceIn: Record<string, number> = {}
    const priceOut: Record<string, number> = {}
    for (const row of rows) {
      if (row.price_in != null) priceIn[row.model] = row.price_in
      if (row.price_out != null) priceOut[row.model] = row.price_out
    }
    onSave(priceIn, priceOut)
  }

  return (
    <Card title="单价(成本面板与预算的开关)" style={{ marginBottom: 16 }} size="small">
      <Table
        size="small"
        pagination={false}
        columns={columns}
        dataSource={rows}
        rowKey="key"
      />
      <Space style={{ marginTop: 12 }}>
        <Button
          type="primary"
          icon={<SaveOutlined />}
          loading={saving}
          onClick={persist}
        >
          保存单价
        </Button>
        <Button
          icon={<PlusOutlined />}
          onClick={() => {
            const model = window.prompt('模型名:')
            if (model && !rows.some((row) => row.model === model)) {
              setRows((current) => [...current, { key: model, model, price_in: null, price_out: null }])
            }
          }}
        >
          添加模型
        </Button>
      </Space>
    </Card>
  )
}

function CredentialsCard({
  credentials,
  onChanged,
}: {
  credentials: Record<string, string>
  onChanged: () => void
}) {
  const { message } = AntdApp.useApp()
  const [editing, setEditing] = useState<string | null>(null)
  const [value, setValue] = useState('')

  const setCredential = useMutation({
    mutationFn: ({ name, value }: { name: string; value: string }) =>
      api.setCredential(name, value),
    onSuccess: (result) => {
      setEditing(null)
      setValue('')
      if (result.restart_required) {
        message.warning('已写入钥匙串,但有任务在跑 —— 完成后重试或重启服务生效')
      } else {
        message.success('已写入钥匙串并即时生效')
      }
      onChanged()
    },
    onError: (error: Error) => message.error(String(error)),
  })

  const deleteCredential = useMutation({
    mutationFn: (name: string) => api.deleteCredential(name),
    onSuccess: () => {
      message.success('已从钥匙串删除')
      onChanged()
    },
    onError: (error: Error) => message.error(String(error)),
  })

  const sourceTag = (source: string) => {
    if (source === 'keychain') return <Tag color="green">钥匙串</Tag>
    if (source === 'environment') return <Tag color="blue">环境变量</Tag>
    return <Tag color="red">缺失</Tag>
  }

  return (
    <Card title="凭据(系统钥匙串)" style={{ marginBottom: 16 }} size="small">
      <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
        存入 macOS 钥匙串 / Windows 凭据管理器,不写 iwiki.toml、git 或日志。留空删除后回退环境变量。
      </Typography.Paragraph>
      {Object.entries(credentials).map(([name, source]) => (
        <Row key={name} style={{ marginBottom: 8 }} gutter={12} align="middle">
          <Col span={10}>
            <Typography.Text strong>{CREDENTIAL_LABELS[name] ?? name}</Typography.Text>
          </Col>
          <Col span={6}>{sourceTag(source)}</Col>
          <Col span={8}>
            <Space>
              <Button
                size="small"
                onClick={() => {
                  setEditing(name)
                  setValue('')
                }}
              >
                {source === 'missing' ? '设置' : '更新'}
              </Button>
              {source === 'keychain' ? (
                <Popconfirm
                  title="从钥匙串删除?"
                  onConfirm={() => deleteCredential.mutate(name)}
                >
                  <Button size="small" danger icon={<ReloadOutlined />}>
                    删除
                  </Button>
                </Popconfirm>
              ) : null}
            </Space>
          </Col>
        </Row>
      ))}

      <Modal
        title={editing ? `${CREDENTIAL_LABELS[editing] ?? editing}` : ''}
        open={editing !== null}
        onCancel={() => setEditing(null)}
        onOk={() => {
          if (editing && value.trim()) setCredential.mutate({ name: editing, value: value.trim() })
        }}
        confirmLoading={setCredential.isPending}
        okButtonProps={{ disabled: !value.trim() }}
        destroyOnHidden
      >
        <Input.Password
          autoFocus
          placeholder={editing === 'OPENAI_BASE_URL' ? 'https://your-gateway/v1' : 'sk-…'}
          value={value}
          onChange={(event) => setValue(event.target.value)}
        />
        <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginTop: 8 }}>
          只写不读:保存后界面不会回显该值。
        </Typography.Paragraph>
      </Modal>
    </Card>
  )
}

function RetrievalCard({
  retrieval,
  saving,
  onSave,
}: {
  retrieval: RetrievalSettings
  saving: boolean
  onSave: (retrieval: RetrievalSettings) => void
}) {
  const [form] = Form.useForm<RetrievalSettings>()
  return (
    <Card title="读取(query 行为)" size="small">
      <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
        馆员一次查询能读多少页、展开几跳。页数越少越快,但答案可能缺上下文。
      </Typography.Paragraph>
      <Form
        form={form}
        layout="vertical"
        initialValues={retrieval}
        onFinish={(values) => onSave(values)}
      >
        <Row gutter={12}>
          <Col span={8}>
            <Form.Item name="max_pages_per_query" label="每次查询最多读页数">
              <InputNumber min={1} style={{ width: '100%' }} />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="max_hops" label="最多展开跳数">
              <InputNumber min={0} style={{ width: '100%' }} />
            </Form.Item>
          </Col>
          <Col span={8}>
            <Form.Item name="fts_candidates" label="全文检索候选数">
              <InputNumber min={1} style={{ width: '100%' }} />
            </Form.Item>
          </Col>
          <Col span={24}>
            <Form.Item
              name="answer_style"
              label="答案风格"
              extra="concise:答清楚即止(快)。thorough:完整综合,可归档质量(慢,输出 token 数倍)。"
            >
              <Radio.Group
                options={[
                  { value: 'concise', label: 'concise(快)' },
                  { value: 'thorough', label: 'thorough(详)' },
                ]}
                optionType="button"
              />
            </Form.Item>
          </Col>
        </Row>
        <Button type="primary" htmlType="submit" loading={saving} icon={<SaveOutlined />}>
          保存读取设置
        </Button>
      </Form>
    </Card>
  )
}
