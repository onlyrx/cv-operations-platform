import { useEffect, useMemo, useState } from 'react'
import { Activity, AlertTriangle, ArrowRight, Boxes, CheckCircle2, CloudCog, ExternalLink, Eye, GitBranch, Gauge, Pencil, RefreshCw, RotateCcw, Server, ShieldCheck, SlidersHorizontal, Trash2, XCircle } from 'lucide-react'
import { apiRequest, useApi } from '../api/client'
import type { DeploymentPreflight, DeploymentRecord, DeploymentServiceRecord, ListResponse, ModelRecord, WorkflowRecord } from '../api/types'
import { Button, InlineState, Metric, Modal, Notice, PageHeader, PrimaryCreate, Progress, Segmented, Status } from '../components/Primitives'
import { useConfirmDialog } from '../components/ConfirmDialogProvider'

const emptyDeployments: ListResponse<DeploymentRecord> = { items: [], total: 0 }
const emptyModels: ListResponse<ModelRecord> = { items: [], total: 0 }
const emptyWorkflows: ListResponse<WorkflowRecord> = { items: [], total: 0 }
const emptyServices: ListResponse<DeploymentServiceRecord> = { items: [], total: 0 }

type LaunchMode = 'plan' | 'managed'

const initialDraft = {
  name: '', source_type: '模型服务', launch_mode: 'plan' as LaunchMode, model_id: '', workflow_id: '', integration_id: '', runtime: 'auto', replicas: 1,
  target: '中心生产集群', image: '', cpu: '2', memory: '8Gi', gpu_count: 1, port: 8000,
}

function statusTone(status: string): 'green' | 'blue' | 'amber' | 'red' | 'gray' {
  if (status === '健康') return 'green'
  if (status === '部署中' || status === '灰度中') return 'blue'
  if (status === '降级' || status === '待部署' || status === '待接入') return 'amber'
  if (status === '失败' || status === '已停止') return 'red'
  return 'gray'
}

function formatTime(value?: string) {
  return value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—'
}

export default function DeploymentCenter() {
  const confirm = useConfirmDialog()
  const deploymentsApi = useApi<ListResponse<DeploymentRecord>>('/api/deployments', emptyDeployments)
  const modelsApi = useApi<ListResponse<ModelRecord>>('/api/models', emptyModels)
  const workflowsApi = useApi<ListResponse<WorkflowRecord>>('/api/workflows', emptyWorkflows)
  const servicesApi = useApi<ListResponse<DeploymentServiceRecord>>('/api/deployment-services', emptyServices)
  const [selectedId, setSelectedId] = useState('')
  const [showCreate, setShowCreate] = useState(false)
  const [showScale, setShowScale] = useState(false)
  const [showRollout, setShowRollout] = useState(false)
  const [showDetail, setShowDetail] = useState(false)
  const [showEdit, setShowEdit] = useState(false)
  const [draft, setDraft] = useState(initialDraft)
  const [editDraft, setEditDraft] = useState({ name: '', version: '', target: '', runtime: 'auto', image: '', cpu: '2', memory: '8Gi', gpu_count: 0, port: 8000 })
  const [replicas, setReplicas] = useState(1)
  const [rollout, setRollout] = useState({ version: '', image: '', canary_percent: 10 })
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')

  const connectedServices = useMemo(() => servicesApi.data.items.filter((item) => item.status === '已连接'), [servicesApi.data.items])
  const preflightPath = useMemo(() => {
    if (!showCreate) return null
    const modelId = draft.source_type === '模型服务' ? draft.model_id : ''
    const workflowId = draft.source_type === '工作流' ? draft.workflow_id : ''
    if (!modelId && !workflowId) return null
    const params = new URLSearchParams({ model_id: modelId, workflow_id: workflowId, integration_id: draft.launch_mode === 'managed' ? draft.integration_id : '' })
    return `/api/deployments/preflight?${params.toString()}`
  }, [draft.integration_id, draft.launch_mode, draft.model_id, draft.source_type, draft.workflow_id, showCreate])
  const preflightApi = useApi<DeploymentPreflight | null>(preflightPath, null)

  useEffect(() => {
    if (!selectedId && deploymentsApi.data.items.length) {
      setSelectedId((deploymentsApi.data.items.find((item) => item.external_name) ?? deploymentsApi.data.items[0]).id)
    }
  }, [deploymentsApi.data.items, selectedId])

  const selected = deploymentsApi.data.items.find((item) => item.id === selectedId) ?? deploymentsApi.data.items[0]
  const managed = deploymentsApi.data.items.filter((item) => item.external_name)
  const healthy = managed.filter((item) => item.status === '健康').length
  const totalDesired = managed.reduce((sum, item) => sum + item.desired_replicas, 0)
  const totalReady = managed.reduce((sum, item) => sum + item.ready_replicas, 0)
  const alertCount = managed.reduce((sum, item) => sum + item.alerts.length, 0)
  const availability = totalDesired ? totalReady / totalDesired * 100 : 0
  const liveAlerts = useMemo(() => managed.flatMap((item) => item.alerts.map((alert) => ({ ...alert, deployment: item.name, id: item.id }))).slice(0, 6), [managed])
  const hasOrchestrator = connectedServices.length > 0

  const flash = (message: string, tone: 'success' | 'error' = 'success') => {
    setNotice(message); setNoticeTone(tone); window.setTimeout(() => setNotice(''), 2800)
  }

  const openCreate = () => {
    setDraft({
      ...initialDraft,
      model_id: modelsApi.data.items[0]?.id ?? '',
      workflow_id: workflowsApi.data.items.find((item) => item.published_version > 0)?.id ?? '',
      launch_mode: 'plan',
      integration_id: '',
      target: '待选择生产集群',
    })
    setShowCreate(true)
  }

  const openDetail = (item: DeploymentRecord) => {
    setSelectedId(item.id)
    setShowDetail(true)
  }

  const openEdit = (item: DeploymentRecord) => {
    setSelectedId(item.id)
    setEditDraft({
      name: item.name,
      version: item.version,
      target: item.target,
      runtime: item.runtime || 'auto',
      image: String(item.config.image ?? ''),
      cpu: String(item.config.cpu ?? '2'),
      memory: String(item.config.memory ?? '8Gi'),
      gpu_count: Number(item.config.gpu_count ?? 0),
      port: Number(item.config.port ?? 8000),
    })
    setShowEdit(true)
  }

  const saveEdit = async () => {
    if (!selected || !editDraft.name.trim() || !editDraft.target.trim()) return flash('部署名称和目标环境不能为空', 'error')
    setBusy('edit')
    try {
      const body: Record<string, unknown> = { name: editDraft.name.trim(), target: editDraft.target.trim() }
      if (!selected.external_name) {
        body.version = editDraft.version.trim()
        body.runtime = editDraft.runtime
        body.config = { ...selected.config, image: editDraft.image.trim(), cpu: editDraft.cpu.trim(), memory: editDraft.memory.trim(), gpu_count: editDraft.gpu_count, port: editDraft.port }
      }
      await apiRequest<DeploymentRecord>(`/api/deployments/${selected.id}`, { method: 'PATCH', body: JSON.stringify(body) })
      await deploymentsApi.reload()
      setShowEdit(false)
      flash('部署配置已保存')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '保存部署失败', 'error') }
    finally { setBusy('') }
  }

  const deleteDeployment = async (item: DeploymentRecord) => {
    const warning = item.external_name
      ? `下线并删除“${item.name}”？系统会清理 Kubernetes Deployment、Service 和灰度资源，此操作不可恢复。`
      : `删除本地部署记录“${item.name}”？此操作不可恢复。`
    if (!await confirm({ title: item.external_name ? '下线并删除托管部署' : '删除部署记录', message: warning, confirmLabel: '确认删除', tone: 'danger' })) return
    setBusy(`delete-${item.id}`)
    try {
      await apiRequest(`/api/deployments/${item.id}`, { method: 'DELETE' })
      setSelectedId('')
      await deploymentsApi.reload()
      setShowDetail(false)
      flash(item.external_name ? '部署及集群资源已下线删除' : '本地部署记录已删除')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '删除部署失败', 'error') }
    finally { setBusy('') }
  }

  const createDeployment = async () => {
    if (!draft.name.trim()) return flash('请输入部署名称', 'error')
    if (draft.source_type === '模型服务' && !draft.model_id) return flash('请选择模型版本', 'error')
    if (draft.source_type === '工作流' && !draft.workflow_id) return flash('请选择已发布工作流', 'error')
    if (draft.launch_mode === 'managed' && !draft.integration_id) return flash('请选择已连通的 Kubernetes 编排器', 'error')
    setBusy('create')
    try {
      const created = await apiRequest<DeploymentRecord>('/api/deployments', {
        method: 'POST',
        body: JSON.stringify({
          name: draft.name.trim(), kind: draft.source_type, model_id: draft.source_type === '模型服务' ? draft.model_id : '',
          workflow_id: draft.source_type === '工作流' ? draft.workflow_id : '', integration_id: draft.launch_mode === 'managed' ? draft.integration_id : '',
          runtime: draft.runtime, replicas: draft.replicas, target: draft.target,
          config: { image: draft.image, cpu: draft.cpu, memory: draft.memory, gpu_count: draft.gpu_count, port: draft.port },
        }),
      })
      await deploymentsApi.reload()
      setSelectedId(created.id)
      setShowCreate(false)
      flash(created.integration_id ? '托管部署计划已保存，请核对配置后再启动部署' : '上线计划已保存，未创建任何集群资源')
    } catch (reason) {
      await deploymentsApi.reload()
      flash(reason instanceof Error ? reason.message : '创建部署失败', 'error')
    } finally { setBusy('') }
  }

  const action = async (name: 'start' | 'stop' | 'scale' | 'rollout' | 'promote' | 'rollback', body: Record<string, unknown> = {}) => {
    if (!selected) return
    setBusy(name)
    try {
      const result = await apiRequest<DeploymentRecord>(`/api/deployments/${selected.id}/actions`, { method: 'POST', body: JSON.stringify({ action: name, ...body }) })
      await deploymentsApi.reload()
      setShowScale(false); setShowRollout(false)
      const messages = { start: '部署已提交到集群', stop: '已将稳定版本缩容至 0', scale: `目标副本已调整为 ${result.desired_replicas}`, rollout: `灰度版本 ${result.version} 已创建`, promote: '灰度版本正在转正', rollback: `正在回滚到 ${result.version}` }
      flash(messages[name])
    } catch (reason) { flash(reason instanceof Error ? reason.message : '部署操作失败', 'error') }
    finally { setBusy('') }
  }

  const syncOne = async (item: DeploymentRecord) => {
    if (!item.external_name) return flash('历史部署记录没有可同步的集群资源', 'error')
    setBusy(`sync-${item.id}`)
    try {
      const result = await apiRequest<DeploymentRecord>(`/api/deployments/${item.id}/sync`, { method: 'POST' })
      await deploymentsApi.reload()
      flash(`已同步 ${result.external_name}：${result.ready_replicas}/${result.desired_replicas} Ready`)
    } catch (reason) { flash(reason instanceof Error ? reason.message : '集群状态同步失败', 'error') }
    finally { setBusy('') }
  }

  const syncAll = async () => {
    if (!managed.length) return deploymentsApi.reload()
    setBusy('sync-all')
    const results = await Promise.allSettled(managed.map((item) => apiRequest<DeploymentRecord>(`/api/deployments/${item.id}/sync`, { method: 'POST' })))
    await deploymentsApi.reload(); setBusy('')
    const failed = results.filter((result) => result.status === 'rejected').length
    flash(failed ? `同步完成，${failed} 个部署失败` : `已同步 ${results.length} 个集群部署`, failed ? 'error' : 'success')
  }

  const readyPercent = selected?.desired_replicas ? Math.min(100, selected.ready_replicas / selected.desired_replicas * 100) : 0
  const primaryLabel = !selected?.integration_id ? '上线计划（不可执行）' : selected.status === '已停止' || selected.status === '待部署' ? '启动部署' : '停止部署'
  const createReady = Boolean(
    draft.name.trim()
    && preflightApi.data
    && (draft.launch_mode === 'managed'
      ? draft.integration_id && preflightApi.data.can_deploy
      : preflightApi.data.can_save_plan),
  )

  return <div className="page deployment-page">
    <Notice message={notice} tone={noticeTone}/>
    <PageHeader title="部署中心" description="先验证生产准入，再把模型或工作流发布为可监控、可灰度、可回滚的服务" actions={<><Button title={hasOrchestrator ? '从 Kubernetes 获取最新副本、健康和积压状态' : '尚未接入 Kubernetes，暂无集群可同步'} icon={<RefreshCw size={15}/>} disabled={!!busy || !hasOrchestrator} onClick={() => void syncAll()}>{busy === 'sync-all' ? '同步中…' : '同步集群'}</Button><PrimaryCreate onClick={openCreate}>{hasOrchestrator ? '新建托管部署' : '新建上线计划'}</PrimaryCreate></>} />
    {deploymentsApi.error ? <InlineState error={deploymentsApi.error} problem={deploymentsApi.problem} onRetry={() => void deploymentsApi.reload()}/> : null}

    <section className="deployment-purpose">
      <div><span><Boxes size={19}/></span><p><strong>模型中心</strong><small>保存模型文件、版本、输入输出和运行配置</small></p></div>
      <i>→</i>
      <div><span><GitBranch size={19}/></span><p><strong>工作流</strong><small>定义视频、截帧、识别、条件判断和告警输出</small></p></div>
      <i>→</i>
      <div className="active"><span><CloudCog size={19}/></span><p><strong>部署中心</strong><small>生成服务地址，负责副本健康、灰度发布和回滚</small></p></div>
      <div className={`deployment-capability ${hasOrchestrator ? 'ready' : 'not-ready'}`}><strong>{hasOrchestrator ? '生产编排已连接' : '当前只能制定上线计划'}</strong><small>{hasOrchestrator ? '通过准入后可执行真实 Kubernetes 发布' : '计划不会生成服务地址，也不会显示伪运行指标'}</small></div>
    </section>

    <section className="deployment-entry-boundary">
      <div><Server size={18}/><p><strong>已有 HTTP、Triton 或 OpenAI 兼容服务</strong><span>不在这里重复部署；到模型中心登记接口、鉴权、输入输出契约和健康探测。</span></p><Button icon={<ArrowRight size={14}/>} onClick={() => { window.location.hash = '/models' }}>去模型中心登记</Button></div>
      <div><CloudCog size={18}/><p><strong>本地模型文件或已发布工作流</strong><span>在这里先保存上线计划，再由有权限的人员核对准入结果并显式启动 Kubernetes 部署。</span></p></div>
    </section>

    <section className="metrics-grid four">
      <Metric label="受管部署" value={String(managed.length)} delta={`${healthy} 个健康`} detail={`上线计划 ${deploymentsApi.data.total - managed.length}`} tone="green"/>
      <Metric label="Ready 副本" value={`${totalReady}/${totalDesired}`} delta={`${availability.toFixed(1)}% 可用`} detail="来自 Kubernetes"/>
      <Metric label="灰度发布" value={String(managed.filter((item) => item.canary_name).length)} delta="稳定 + Canary" detail="按副本权重分流" tone="purple"/>
      <Metric label="运行告警" value={String(alertCount)} delta={alertCount ? '需要处理' : '无活动告警'} detail="健康与积压" tone={alertCount ? 'amber' : 'green'}/>
    </section>

    <div className="deployment-runtime-layout">
      <section className="panel deployment-runtime-panel">
        <div className="panel-header"><div><h2>{selected?.external_name ? '集群运行态' : '上线计划'}</h2><p>{selected?.external_name ? `${selected.namespace}/${selected.external_name}` : '尚未创建任何 Kubernetes 资源'}</p></div><Status tone={statusTone(selected?.status ?? '')}>{selected?.status ?? '无部署'}</Status></div>
        <div className="runtime-identity"><span><CloudCog size={23}/></span><div><strong>{selected?.name ?? '尚无部署'}</strong><small>{selected?.runtime || '待选择运行时'} · {selected?.kind ?? '—'} · {selected?.version ?? '—'}</small></div>{selected?.endpoint ? <a className="button secondary" href={selected.endpoint.startsWith('http') ? selected.endpoint : undefined} target="_blank" rel="noreferrer"><ExternalLink size={14}/>服务端点</a> : null}</div>
        {selected?.external_name ? <>
          <div className="replica-overview"><div><span>Ready / Desired</span><strong>{selected.ready_replicas}<small> / {selected.desired_replicas}</small></strong></div><div className="replica-progress"><Progress value={readyPercent} tone={selected.status === '降级' ? 'red' : 'green'}/><span>Available {selected.available_replicas} · Canary {selected.canary_percent}%</span></div></div>
          <div className="runtime-health-grid"><div><Gauge size={17}/><span>P95 延迟<strong>{selected.p95_latency_ms ? `${selected.p95_latency_ms} ms` : '尚无指标'}</strong></span></div><div><Activity size={17}/><span>推理积压<strong>{selected.backlog}</strong></span></div><div><Boxes size={17}/><span>服务资源<strong>{selected.service_name || '未创建'}</strong></span></div><div><ShieldCheck size={17}/><span>最近同步<strong>{formatTime(selected.updated_at)}</strong></span></div></div>
        </> : <div className="deployment-plan-state"><CloudCog size={28}/><div><strong>{selected?.integration_id ? '托管部署计划已保存，尚未创建集群资源' : '这是一份离线上线计划，不是运行中的服务'}</strong><span>{selected?.integration_id ? '核对模型准入、目标集群和资源配置后，在右侧显式点击“启动部署”。' : '选择并测试 Kubernetes 编排器后，可新建托管部署计划；只有启动成功才会生成服务地址和运行指标。'}</span></div></div>}
        {selected?.error ? <div className="deployment-error"><AlertTriangle size={15}/>{selected.error}</div> : null}
      </section>

      <aside className="panel deployment-actions-panel">
        <div className="panel-header"><div><h2>发布操作</h2><p>{selected?.integration_id ? '所有集群操作写入审计日志' : '上线计划没有可执行的集群操作'}</p></div></div>
        <div className="deployment-action-stack">
          <Button variant={primaryLabel === '停止部署' ? 'danger' : 'primary'} disabled={!selected?.integration_id || !!busy} onClick={() => void action(primaryLabel === '停止部署' ? 'stop' : 'start')}>{primaryLabel}</Button>
          <Button icon={<SlidersHorizontal size={14}/>} disabled={!selected?.external_name || !!busy} onClick={() => { setReplicas(Math.max(1, selected?.desired_replicas || 1)); setShowScale(true) }}>扩缩容</Button>
          <Button icon={<GitBranch size={14}/>} disabled={!selected?.external_name || !!busy || !!selected.canary_name} onClick={() => { setRollout({ version: selected ? `${selected.version}-next` : '', image: String(selected?.config.image ?? ''), canary_percent: 10 }); setShowRollout(true) }}>灰度新版本</Button>
          {selected?.canary_name ? <Button variant="primary" disabled={!!busy} onClick={() => void action('promote')}>灰度转正</Button> : null}
          <Button icon={<RotateCcw size={14}/>} disabled={!selected?.previous_version || !!busy} onClick={() => void action('rollback')}>回滚到 {selected?.previous_version || '上一版本'}</Button>
          <Button icon={<Eye size={14}/>} disabled={!selected || !!busy} onClick={() => selected && openDetail(selected)}>查看配置详情</Button>
          <Button icon={<Pencil size={14}/>} disabled={!selected || !!busy} onClick={() => selected && openEdit(selected)}>编辑部署信息</Button>
          <Button variant="danger" icon={<Trash2 size={14}/>} disabled={!selected || !!busy || Boolean(selected.external_name && (selected.status !== '已停止' || selected.desired_replicas !== 0))} title={selected?.external_name && selected.status !== '已停止' ? '请先停止部署并确认副本为 0' : '删除部署记录和对应资源'} onClick={() => selected && void deleteDeployment(selected)}>{selected?.external_name ? '下线并删除' : '删除记录'}</Button>
        </div>
        <dl className="deployment-meta"><div><dt>稳定资源</dt><dd>{selected?.external_name || '未创建'}</dd></div><div><dt>灰度资源</dt><dd>{selected?.canary_name || '未创建'}</dd></div><div><dt>命名空间</dt><dd>{selected?.namespace || '未分配'}</dd></div><div><dt>创建人</dt><dd>{selected?.created_by || '历史数据'}</dd></div></dl>
      </aside>
    </div>

    <div className="deployment-lower-grid">
      <section className="panel deploy-table">
        <div className="deployment-section-head"><div><h2>部署与上线计划</h2><p>运行中部署有真实集群指标；托管计划与离线计划都不会在保存时自动创建资源</p></div><Status tone="blue">{managed.length} 个集群资源</Status></div>
        {deploymentsApi.loading ? <InlineState loading/> : <div className="table-scroll"><table><thead><tr><th>服务 / 工作流</th><th>运行时</th><th>版本</th><th>Ready</th><th>P95</th><th>积压</th><th>状态</th><th>操作</th></tr></thead><tbody>{deploymentsApi.data.items.map((row) => <tr key={row.id} onClick={() => setSelectedId(row.id)} className={`clickable-row ${row.id === selected?.id ? 'selected-row' : ''}`}><td><div className="name-cell"><span className="deploy-icon"><Server size={16}/></span><p><strong>{row.name}</strong><small>{row.external_name || `${row.id} · ${row.integration_id ? '托管部署计划' : '离线上线计划'}`}</small></p></div></td><td>{row.runtime}</td><td>{row.version}{row.canary_percent ? <small className="block">Canary {row.canary_percent}%</small> : null}</td><td>{row.external_name ? `${row.ready_replicas}/${row.desired_replicas}` : '—'}</td><td>{row.external_name ? row.p95_latency_ms ? `${row.p95_latency_ms}ms` : '尚无指标' : '—'}</td><td>{row.external_name ? row.backlog : '—'}</td><td><Status tone={statusTone(row.status)}>{row.status}</Status></td><td onClick={(event) => event.stopPropagation()}><div className="row-actions"><Button variant="ghost" icon={<Eye size={14}/>} title="查看部署详情" aria-label={`查看 ${row.name}`} onClick={() => openDetail(row)}/><Button variant="ghost" icon={<Pencil size={14}/>} title="编辑部署" aria-label={`编辑 ${row.name}`} onClick={() => openEdit(row)}/><Button variant="ghost" icon={<RefreshCw size={13}/>} title="同步集群状态" aria-label={`同步 ${row.name}`} disabled={!row.external_name || !!busy} onClick={() => void syncOne(row)}/><Button variant="ghost" icon={<Trash2 size={14}/>} title={row.external_name && row.status !== '已停止' ? '请先停止部署' : '删除部署'} aria-label={`删除 ${row.name}`} disabled={!!busy || Boolean(row.external_name && (row.status !== '已停止' || row.desired_replicas !== 0))} onClick={() => void deleteDeployment(row)}/></div></td></tr>)}</tbody></table></div>}
      </section>
      <aside className="panel deployment-alerts"><div className="panel-header"><div><h2>运行告警</h2><p>副本、探针与推理积压</p></div><Status tone={liveAlerts.length ? 'amber' : 'green'}>{liveAlerts.length ? `${liveAlerts.length} 条` : '正常'}</Status></div>{liveAlerts.length ? <div className="deployment-alert-list">{liveAlerts.map((alert, index) => <button key={`${alert.id}-${index}`} onClick={() => setSelectedId(alert.id)}><AlertTriangle size={15}/><span><strong>{alert.deployment}</strong><small>{alert.message}</small></span></button>)}</div> : <div className="deployment-alert-empty"><ShieldCheck size={27}/><strong>没有活动运行告警</strong><span>同步集群后会根据副本、条件和积压生成告警</span></div>}</aside>
    </div>

    {showCreate ? <Modal
      title={draft.launch_mode === 'managed' ? '新建托管部署计划' : '新建离线上线计划'}
      description="保存只写入平台计划；任何 Kubernetes 资源都必须在计划详情中再次确认并启动"
      onClose={() => !busy && setShowCreate(false)}
      footer={<><Button disabled={!!busy} onClick={() => setShowCreate(false)}>取消</Button><Button variant="primary" disabled={!!busy || preflightApi.loading || !createReady} onClick={() => void createDeployment()}>{busy === 'create' ? '正在保存计划…' : draft.launch_mode === 'managed' ? '保存并进入发布确认' : '保存离线上线计划'}</Button></>}
    >
      <div className="modal-form two deployment-create-form">
        <section className="span-two deployment-launch-mode"><header><strong>发布模式</strong><span>两种模式都只保存计划，不会立即操作集群</span></header><Segmented items={['仅保存上线计划', 'Kubernetes 托管部署']} active={draft.launch_mode === 'managed' ? 'Kubernetes 托管部署' : '仅保存上线计划'} onChange={(value) => setDraft({ ...draft, launch_mode: value === 'Kubernetes 托管部署' ? 'managed' : 'plan', integration_id: value === 'Kubernetes 托管部署' ? connectedServices[0]?.id ?? '' : '', target: value === 'Kubernetes 托管部署' ? '中心生产集群' : '待选择生产集群' })}/><p>{draft.launch_mode === 'managed' ? '保存后回到部署详情，再由操作者显式启动；服务端会重新执行生产准入检查。' : '用于整理运行时、资源和版本配置；没有编排器引用，不能执行启动、扩缩容、灰度或回滚。'}</p></section>
        <label className="span-two">名称<input value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} placeholder={draft.launch_mode === 'managed' ? '例如：城市烟火检测生产服务' : '例如：火情工作流上线计划'}/></label>
        <label>部署对象<select value={draft.source_type} onChange={(event) => setDraft({ ...draft, source_type: event.target.value })}><option>模型服务</option><option>工作流</option></select></label>
        {draft.launch_mode === 'managed' ? <label>Kubernetes 编排器<select value={draft.integration_id} onChange={(event) => setDraft({ ...draft, integration_id: event.target.value })}><option value="">请选择已连通编排器</option>{connectedServices.map((service) => <option value={service.id} key={service.id}>{service.name} · {service.provider}</option>)}</select></label> : <label>上线状态<input value="离线计划 · 不创建服务" disabled/></label>}
        {draft.source_type === '模型服务' ? <label className="span-two">模型版本<select value={draft.model_id} onChange={(event) => setDraft({ ...draft, model_id: event.target.value })}><option value="">请选择模型</option>{modelsApi.data.items.map((model) => <option value={model.id} key={model.id}>{model.name} {model.version} · {model.format} · {model.status}</option>)}</select></label> : <label className="span-two">已发布工作流<select value={draft.workflow_id} onChange={(event) => setDraft({ ...draft, workflow_id: event.target.value })}><option value="">请选择工作流</option>{workflowsApi.data.items.filter((workflow) => workflow.published_version > 0).map((workflow) => <option value={workflow.id} key={workflow.id}>{workflow.name} · v{workflow.published_version}</option>)}</select></label>}
        {!hasOrchestrator ? <div className="span-two deployment-service-warning">当前没有已连通的 Kubernetes 编排。可先保存上线计划；系统不会把计划显示成运行中的生产服务。</div> : null}
        {preflightApi.error ? <div className="span-two deployment-service-warning error">准入检查失败：{preflightApi.error}</div> : null}
        <section className="span-two deployment-preflight">
          <div className="deployment-preflight-head">
            <span className={preflightApi.data && (draft.launch_mode === 'managed' ? Boolean(draft.integration_id) && preflightApi.data.can_deploy : preflightApi.data.can_save_plan) ? 'passed' : 'blocked'}>{preflightApi.loading ? <RefreshCw size={17}/> : preflightApi.data && (draft.launch_mode === 'managed' ? Boolean(draft.integration_id) && preflightApi.data.can_deploy : preflightApi.data.can_save_plan) ? <CheckCircle2 size={17}/> : <AlertTriangle size={17}/>}</span>
            <div><strong>{preflightApi.loading ? '正在检查生产准入…' : draft.launch_mode === 'managed' ? !draft.integration_id ? '先选择已连通的 Kubernetes 编排器' : preflightApi.data?.can_deploy ? '生产准入已通过，可保存待启动计划' : '存在阻断项，不能保存托管部署计划' : preflightApi.data?.can_save_plan ? '可保存离线计划，仍需完成上线门禁' : '计划配置尚不完整'}</strong><small>{draft.launch_mode === 'managed' ? '保存不会创建资源；启动前服务端会再次检查全部门禁' : '保存计划不代表服务已上线，失败项是后续生产发布清单'}</small></div>
          </div>
          {preflightApi.data ? <div className="deployment-preflight-list">{preflightApi.data.checks.map((check) => <div key={check.key} className={check.passed ? 'passed' : 'blocked'}>{check.passed ? <CheckCircle2 size={16}/> : <XCircle size={16}/>}<p><strong>{check.label}</strong><small>{check.detail}</small></p></div>)}</div> : null}
        </section>
        <label>运行时<select value={draft.runtime} onChange={(event) => setDraft({ ...draft, runtime: event.target.value })}><option value="auto">自动识别</option><option value="triton">Triton</option><option value="vllm">vLLM</option><option value="workflow">工作流运行时</option></select></label>
        <label>初始副本<input type="number" min="1" max="128" value={draft.replicas} onChange={(event) => setDraft({ ...draft, replicas: Number(event.target.value) })}/></label>
        <label className="span-two">容器镜像（可选）<input value={draft.image} onChange={(event) => setDraft({ ...draft, image: event.target.value })} placeholder="留空使用运行时默认镜像"/></label>
        <label>CPU<input value={draft.cpu} onChange={(event) => setDraft({ ...draft, cpu: event.target.value })}/></label>
        <label>内存<input value={draft.memory} onChange={(event) => setDraft({ ...draft, memory: event.target.value })}/></label>
        <label>GPU 数量<input type="number" min="0" max="16" value={draft.gpu_count} onChange={(event) => setDraft({ ...draft, gpu_count: Number(event.target.value) })}/></label>
        <label>服务端口<input type="number" min="1" max="65535" value={draft.port} onChange={(event) => setDraft({ ...draft, port: Number(event.target.value) })}/></label>
      </div>
    </Modal> : null}
    {showDetail && selected ? <Modal title={selected.external_name ? '部署详情' : '上线计划详情'} description={`${selected.name} · ${selected.id}`} onClose={() => setShowDetail(false)} footer={<Button onClick={() => setShowDetail(false)}>关闭</Button>}><div className="deployment-detail-grid"><dl><div><dt>发布模式</dt><dd>{selected.external_name ? 'Kubernetes 受管部署' : selected.integration_id ? '托管部署计划 · 待启动' : '离线上线计划 · 不可执行'}</dd></div><div><dt>部署对象</dt><dd>{selected.kind}</dd></div><div><dt>绑定资产</dt><dd>{selected.model_id || selected.workflow_id || '未绑定'}</dd></div><div><dt>版本 / 运行时</dt><dd>{selected.version} / {selected.runtime}</dd></div><div><dt>目标环境</dt><dd>{selected.target}</dd></div><div><dt>服务地址</dt><dd>{selected.endpoint || '未生成'}</dd></div><div><dt>Kubernetes 资源</dt><dd>{selected.external_name ? `${selected.namespace}/${selected.external_name}` : '未创建（上线计划）'}</dd></div><div><dt>副本状态</dt><dd>{selected.external_name ? `${selected.ready_replicas}/${selected.desired_replicas} Ready` : '不适用'}</dd></div><div><dt>最后更新</dt><dd>{formatTime(selected.updated_at)}</dd></div></dl><section><strong>运行配置 JSON</strong><pre>{JSON.stringify(selected.config, null, 2)}</pre></section>{selected.error ? <div className="deployment-error"><AlertTriangle size={15}/>{selected.error}</div> : null}</div></Modal> : null}
    {showEdit && selected ? <Modal title={selected.external_name ? '编辑部署' : '编辑上线计划'} description={selected.external_name ? '受管部署仅允许修改展示名称和目标说明；版本与运行配置请走灰度发布' : '上线计划可修改名称、版本、运行时和资源配置'} onClose={() => !busy && setShowEdit(false)} footer={<><Button disabled={!!busy} onClick={() => setShowEdit(false)}>取消</Button><Button variant="primary" disabled={!!busy} onClick={() => void saveEdit()}>{busy === 'edit' ? '保存中…' : '保存修改'}</Button></>}><div className="modal-form two deployment-edit-form"><label className="span-two">部署名称<input value={editDraft.name} onChange={(event) => setEditDraft({ ...editDraft, name: event.target.value })}/></label><label className="span-two">目标环境<input value={editDraft.target} onChange={(event) => setEditDraft({ ...editDraft, target: event.target.value })}/></label><label>版本<input disabled={Boolean(selected.external_name)} value={editDraft.version} onChange={(event) => setEditDraft({ ...editDraft, version: event.target.value })}/></label><label>运行时<select disabled={Boolean(selected.external_name)} value={editDraft.runtime} onChange={(event) => setEditDraft({ ...editDraft, runtime: event.target.value })}><option value="auto">自动识别</option><option value="triton">Triton</option><option value="vllm">vLLM</option><option value="workflow">工作流运行时</option></select></label><label className="span-two">容器镜像<input disabled={Boolean(selected.external_name)} value={editDraft.image} onChange={(event) => setEditDraft({ ...editDraft, image: event.target.value })}/></label><label>CPU<input disabled={Boolean(selected.external_name)} value={editDraft.cpu} onChange={(event) => setEditDraft({ ...editDraft, cpu: event.target.value })}/></label><label>内存<input disabled={Boolean(selected.external_name)} value={editDraft.memory} onChange={(event) => setEditDraft({ ...editDraft, memory: event.target.value })}/></label><label>GPU 数量<input disabled={Boolean(selected.external_name)} type="number" min="0" max="16" value={editDraft.gpu_count} onChange={(event) => setEditDraft({ ...editDraft, gpu_count: Number(event.target.value) })}/></label><label>服务端口<input disabled={Boolean(selected.external_name)} type="number" min="1" max="65535" value={editDraft.port} onChange={(event) => setEditDraft({ ...editDraft, port: Number(event.target.value) })}/></label></div></Modal> : null}
    {showScale && selected ? <Modal title="调整副本数" description={`${selected.name} · 当前 ${selected.ready_replicas}/${selected.desired_replicas} Ready`} onClose={() => !busy && setShowScale(false)} footer={<><Button disabled={!!busy} onClick={() => setShowScale(false)}>取消</Button><Button variant="primary" disabled={!!busy} onClick={() => void action('scale', { replicas })}>{busy === 'scale' ? '正在提交…' : '确认扩缩容'}</Button></>}><div className="deployment-scale-form"><label>目标副本数<input type="number" min="0" max="128" value={replicas} onChange={(event) => setReplicas(Number(event.target.value))}/></label><div><span>当前副本</span><strong>{selected.desired_replicas}</strong><span>目标副本</span><strong>{replicas}</strong></div></div></Modal> : null}
    {showRollout && selected ? <Modal title="灰度发布新版本" description="创建独立 Canary Deployment，Service 按副本比例分流" onClose={() => !busy && setShowRollout(false)} footer={<><Button disabled={!!busy} onClick={() => setShowRollout(false)}>取消</Button><Button variant="primary" disabled={!!busy} onClick={() => void action('rollout', rollout)}>{busy === 'rollout' ? '正在创建 Canary…' : '开始灰度'}</Button></>}><div className="modal-form two"><label>目标版本<input value={rollout.version} onChange={(event) => setRollout({ ...rollout, version: event.target.value })}/></label><label>灰度流量<select value={rollout.canary_percent} onChange={(event) => setRollout({ ...rollout, canary_percent: Number(event.target.value) })}><option value={5}>5%</option><option value={10}>10%</option><option value={25}>25%</option><option value={50}>50%</option></select></label><label className="span-two">目标镜像<input value={rollout.image} onChange={(event) => setRollout({ ...rollout, image: event.target.value })} placeholder="registry.example.com/model:v2"/></label><div className="span-two rollout-summary"><GitBranch size={18}/><span>稳定版本 {selected.version} 保留；灰度通过后可转正，异常时直接删除 Canary 并恢复稳定副本。</span></div></div></Modal> : null}
  </div>
}
