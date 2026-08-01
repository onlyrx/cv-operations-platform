import { useEffect, useRef, useState } from 'react'
import { AlertTriangle, Camera, CheckCircle2, CirclePause, CirclePlay, ClipboardCheck, Clock3, Eye, Film, Gauge, History, Image as ImageIcon, MoreHorizontal, Pencil, Play, RadioTower, RotateCcw, Settings2, ShieldCheck, Trash2, Workflow, XCircle } from 'lucide-react'
import { apiRequest, useApi } from '../api/client'
import { createLatestRequestGate } from '../api/requestState'
import type { AlarmTaskAcceptancePreflight, AlarmTaskAcceptanceReport, AlarmTaskAcceptanceResponse, AlarmTaskCapacityPlan, AlarmTaskRecord, CameraRecord, ListResponse, WorkflowRecord, WorkflowRunNodeRecord, WorkflowRunRecord } from '../api/types'
import { Button, InlineState, Modal, Notice, PageHeader, PrimaryCreate, Status, Toolbar } from '../components/Primitives'
import { useConfirmDialog } from '../components/ConfirmDialogProvider'
import { AuthenticatedImage } from '../components/AuthenticatedImage'

const emptyTasks: ListResponse<AlarmTaskRecord> = { items: [], total: 0 }
const emptyCameras: ListResponse<CameraRecord> = { items: [], total: 0 }
const emptyWorkflows: ListResponse<WorkflowRecord> = { items: [], total: 0 }
type RunArtifact = {uri:string;frame_index:number;timestamp_ms:number;detections?:Array<Record<string,unknown>>}
type RunRetryAttempt = {attempt:number;run_id:string;status:string;duration_ms:number;error:string;retryable:boolean;retry_delay_seconds:number}
type RunRetrySummary = {attempts_made:number;max_attempts:number;recovered:boolean;exhausted:boolean;attempts:RunRetryAttempt[]}
const taskObservationSeconds = (task: AlarmTaskRecord) => Number(task.config.observation_seconds ?? 10)
const taskCaptureInterval = (task: AlarmTaskRecord) => Number(task.config.capture_interval_seconds ?? 1)
const taskImagesPerInterval = (task: AlarmTaskRecord) => Number(task.config.images_per_interval ?? 1)
const circuitLabel = (state: AlarmTaskRecord['circuit_state']) => state === 'open' ? '已熔断' : state === 'half_open' ? '恢复试跑' : '运行正常'
const circuitTone = (state: AlarmTaskRecord['circuit_state']) => state === 'open' ? 'red' : state === 'half_open' ? 'amber' : 'green'
const stabilityTone = (status: AlarmTaskRecord['slo']['stability']['status']) => status === 'passed' ? 'green' : status === 'failed' ? 'red' : status === 'collecting' ? 'amber' : 'gray'
const durationLabel = (milliseconds: number | null | undefined) => milliseconds == null ? '—' : milliseconds >= 1000 ? `${(milliseconds / 1000).toFixed(1)} 秒` : `${milliseconds} ms`
const retrySummary = (run: WorkflowRunRecord | null | undefined) => {
  const value = run?.summary.retry
  return value && typeof value === 'object' && !Array.isArray(value) ? value as unknown as RunRetrySummary : null
}
const retryAttemptCount = (run: WorkflowRunRecord) => Number(retrySummary(run)?.attempts_made ?? run.attempt_number ?? 1)
const acceptanceReport = (run: WorkflowRunRecord | null | undefined) => {
  const value = run?.summary.acceptance
  return value && typeof value === 'object' && !Array.isArray(value) ? value as unknown as AlarmTaskAcceptanceReport : null
}

export default function TaskConfiguration() {
  const confirm = useConfirmDialog()
  const tasksApi = useApi<ListResponse<AlarmTaskRecord>>('/api/alarm-tasks', emptyTasks)
  const camerasApi = useApi<ListResponse<CameraRecord>>('/api/cameras', emptyCameras)
  const workflowsApi = useApi<ListResponse<WorkflowRecord>>('/api/workflows', emptyWorkflows)
  const [showCreate, setShowCreate] = useState(false)
  const [showDetail, setShowDetail] = useState(false)
  const [selectedTask, setSelectedTask] = useState<AlarmTaskRecord | null>(null)
  const [editingId, setEditingId] = useState('')
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')
  const [runResult, setRunResult] = useState<WorkflowRunRecord | null>(null)
  const [runNodes, setRunNodes] = useState<WorkflowRunNodeRecord[]>([])
  const [selectedRunNodeId, setSelectedRunNodeId] = useState('')
  const [showRunResult, setShowRunResult] = useState(false)
  const [taskRuns, setTaskRuns] = useState<WorkflowRunRecord[]>([])
  const [runsLoading, setRunsLoading] = useState(false)
  const [runResultLoadingId, setRunResultLoadingId] = useState('')
  const [showAcceptance, setShowAcceptance] = useState(false)
  const [acceptanceTask, setAcceptanceTask] = useState<AlarmTaskRecord | null>(null)
  const [acceptanceMode, setAcceptanceMode] = useState<'functional' | 'production'>('functional')
  const [acceptanceExpectedAlarm, setAcceptanceExpectedAlarm] = useState(true)
  const [acceptancePreflight, setAcceptancePreflight] = useState<AlarmTaskAcceptancePreflight | null>(null)
  const [acceptanceLoading, setAcceptanceLoading] = useState(false)
  const [acceptanceError, setAcceptanceError] = useState('')
  const [acceptanceKey, setAcceptanceKey] = useState('')
  const [capacityPlan, setCapacityPlan] = useState<AlarmTaskCapacityPlan | null>(null)
  const [capacityLoading, setCapacityLoading] = useState(false)
  const [capacityError, setCapacityError] = useState('')
  const [draft, setDraft] = useState({ name: '', camera_id: '', workflow_id: '', workflow_version: 0, severity: '高', min_interval_seconds: 60, observation_seconds: 10, capture_interval_seconds: 1, images_per_interval: 1, incident_merge_minutes: 5, alert_window_minutes: 5, max_alerts_per_window: 20, alert_sla_minutes: 10, signal_recovery_minutes: 5, silenced_until: '', silence_reason: '', max_retries: 2, retry_base_seconds: 2, max_consecutive_failures: 5, circuit_recovery_minutes: 15, enabled: true })
  const taskHistoryRequests = useRef(createLatestRequestGate()).current
  const runResultRequests = useRef(createLatestRequestGate()).current
  const acceptancePreflightRequests = useRef(createLatestRequestGate()).current
  const expectedDraftImages = Math.max(1, Math.min(100, Math.ceil(draft.observation_seconds / draft.capture_interval_seconds) * draft.images_per_interval))
  const retryDelays = Array.from({ length: draft.max_retries }, (_, index) => Math.min(30, draft.retry_base_seconds * (2 ** index)))

  useEffect(() => {
    if (!showCreate || !draft.workflow_id) {
      setCapacityPlan(null)
      setCapacityError('')
      setCapacityLoading(false)
      return
    }
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      setCapacityLoading(true)
      setCapacityError('')
      void apiRequest<AlarmTaskCapacityPlan>('/api/alarm-tasks/capacity/preflight', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({
          workflow_id: draft.workflow_id,
          workflow_version: draft.workflow_version || undefined,
          schedule_mode: 'continuous',
          min_interval_seconds: draft.min_interval_seconds,
          config: {
            observation_seconds: draft.observation_seconds,
            capture_interval_seconds: draft.capture_interval_seconds,
            images_per_interval: draft.images_per_interval,
            max_inference_frames: expectedDraftImages,
          },
        }),
      }).then((plan) => {
        if (!controller.signal.aborted) setCapacityPlan(plan)
      }).catch((reason) => {
        if (!controller.signal.aborted) {
          setCapacityPlan(null)
          setCapacityError(reason instanceof Error ? reason.message : '吞吐预算计算失败')
        }
      }).finally(() => {
        if (!controller.signal.aborted) setCapacityLoading(false)
      })
    }, 250)
    return () => {
      window.clearTimeout(timer)
      controller.abort()
    }
  }, [showCreate, draft.workflow_id, draft.workflow_version, draft.min_interval_seconds, draft.observation_seconds, draft.capture_interval_seconds, draft.images_per_interval, expectedDraftImages])

  const flash = (message: string, tone: 'success' | 'error' = 'success') => { setNotice(message); setNoticeTone(tone); window.setTimeout(() => setNotice(''), 2800) }
  const openCreate = () => {
    const camera = camerasApi.data.items.find((item) => item.status === '在线' && item.stream_uri) ?? camerasApi.data.items.find((item) => item.status === '在线')
    const workflow = workflowsApi.data.items.find((item) => item.published_version > 0) ?? workflowsApi.data.items[0]
    setDraft({ name: camera && workflow ? `${camera.name} · ${workflow.name}` : '', camera_id: camera?.id ?? '', workflow_id: workflow?.id ?? '', workflow_version: workflow?.published_version ?? 0, severity: '高', min_interval_seconds: 60, observation_seconds: 10, capture_interval_seconds: 1, images_per_interval: 1, incident_merge_minutes: 5, alert_window_minutes: 5, max_alerts_per_window: 20, alert_sla_minutes: 10, signal_recovery_minutes: 5, silenced_until: '', silence_reason: '', max_retries: 2, retry_base_seconds: 2, max_consecutive_failures: 5, circuit_recovery_minutes: 15, enabled: true })
    setEditingId('')
    setShowCreate(true)
  }
  const openEdit = (task: AlarmTaskRecord) => {
    setDraft({
      name: task.name,
      camera_id: task.camera_id,
      workflow_id: task.workflow_id,
      workflow_version: task.workflow_version,
      severity: task.severity,
      min_interval_seconds: task.min_interval_seconds,
      observation_seconds: taskObservationSeconds(task),
      capture_interval_seconds: taskCaptureInterval(task),
      images_per_interval: taskImagesPerInterval(task),
      incident_merge_minutes: Math.max(1, Math.round(Number(task.rule?.incident_merge_window_seconds ?? task.config.incident_merge_window_seconds ?? 300) / 60)),
      alert_window_minutes: Math.max(1, Math.round(Number(task.rule?.alert_window_seconds ?? task.config.alert_window_seconds ?? 300) / 60)),
      max_alerts_per_window: Number(task.rule?.max_alerts_per_window ?? task.config.max_alerts_per_window ?? 20),
      alert_sla_minutes: Number(task.rule?.alert_sla_minutes ?? task.config.alert_sla_minutes ?? 10),
      signal_recovery_minutes: Math.max(1, Math.round(Number(task.rule?.recovery_after_seconds ?? task.config.recovery_after_seconds ?? 300) / 60)),
      silenced_until: task.rule?.silenced_until ?? '',
      silence_reason: task.rule?.silence_reason ?? '',
      max_retries: Number(task.config.max_retries ?? 2),
      retry_base_seconds: Number(task.config.retry_base_seconds ?? 2),
      max_consecutive_failures: Number(task.config.max_consecutive_failures ?? 5),
      circuit_recovery_minutes: Math.max(1, Math.round(Number(task.config.circuit_recovery_seconds ?? 900) / 60)),
      enabled: task.status === '已启用',
    })
    setEditingId(task.id)
    setShowCreate(true)
  }
  const submitTask = async () => {
    if (!draft.name.trim() || !draft.camera_id || !draft.workflow_id) return flash('请填写任务名称并选择视频通道和工作流', 'error')
    if (draft.enabled) {
      if (capacityLoading || !capacityPlan) return flash(capacityError || '正在核算任务吞吐，请稍后再启用', 'error')
      if (!capacityPlan.can_enable) return flash(capacityPlan.blocking_reasons[0] || '当前任务未通过生产运行门禁，可先保存为停用', 'error')
    }
    setBusy(editingId ? `${editingId}:edit` : 'create')
    try {
      const saved = await apiRequest<AlarmTaskRecord>(editingId ? `/api/alarm-tasks/${editingId}` : '/api/alarm-tasks', { method: editingId ? 'PATCH' : 'POST', body: JSON.stringify({ name: draft.name.trim(), camera_id: draft.camera_id, workflow_id: draft.workflow_id, workflow_version: draft.workflow_version || undefined, severity: draft.severity, status: draft.enabled ? '已启用' : '已停用', schedule_mode: 'continuous', min_interval_seconds: draft.min_interval_seconds, config: { observation_seconds: draft.observation_seconds, capture_interval_seconds: draft.capture_interval_seconds, images_per_interval: draft.images_per_interval, max_inference_frames: expectedDraftImages, incident_merge_window_seconds: draft.incident_merge_minutes * 60, alert_window_seconds: draft.alert_window_minutes * 60, max_alerts_per_window: draft.max_alerts_per_window, alert_sla_minutes: draft.alert_sla_minutes, recovery_after_seconds: draft.signal_recovery_minutes * 60, silenced_until: draft.silenced_until, silence_reason: draft.silence_reason, max_retries: draft.max_retries, retry_base_seconds: draft.retry_base_seconds, retry_max_seconds: 30, max_consecutive_failures: draft.max_consecutive_failures, circuit_recovery_seconds: draft.circuit_recovery_minutes * 60 } }) })
      await tasksApi.reload(); setShowCreate(false); setEditingId(''); flash(editingId ? `任务 ${saved.name} 已更新` : `任务 ${saved.name} 已创建${draft.enabled ? '并进入调度' : ''}`)
    } catch (reason) { flash(reason instanceof Error ? reason.message : editingId ? '任务修改失败' : '任务创建失败', 'error') } finally { setBusy('') }
  }
  const loadRunResult = async (task: AlarmTaskRecord, run: WorkflowRunRecord) => {
    const requestId = runResultRequests.begin()
    setRunResultLoadingId(run.id)
    try {
      const trace = await apiRequest<ListResponse<WorkflowRunNodeRecord>>(`/api/workflows/${task.workflow_id}/runs/${run.id}/nodes`)
      if (!runResultRequests.isCurrent(requestId)) return false
      setRunResult(run)
      setRunNodes(trace.items)
      setSelectedRunNodeId(trace.items[0]?.node_id ?? '')
      setShowRunResult(true)
      return true
    } catch (reason) {
      if (!runResultRequests.isCurrent(requestId)) return false
      throw reason
    } finally {
      if (runResultRequests.isCurrent(requestId)) setRunResultLoadingId('')
    }
  }
  const openDetail = async (task: AlarmTaskRecord) => {
    const requestId = taskHistoryRequests.begin()
    setSelectedTask(task)
    setTaskRuns([])
    setShowDetail(true)
    setRunsLoading(true)
    try {
      const history = await apiRequest<ListResponse<WorkflowRunRecord>>(`/api/alarm-tasks/${task.id}/runs?limit=20`)
      if (taskHistoryRequests.isCurrent(requestId)) setTaskRuns(history.items)
    } catch (reason) {
      if (taskHistoryRequests.isCurrent(requestId)) flash(reason instanceof Error ? reason.message : '运行历史加载失败', 'error')
    } finally {
      if (taskHistoryRequests.isCurrent(requestId)) setRunsLoading(false)
    }
  }
  const newAcceptanceKey = (task: AlarmTaskRecord, mode: 'functional' | 'production', expectedAlarm: boolean) => `acceptance-ui:${task.id}:${mode}:${expectedAlarm ? 'alarm' : 'clear'}:${window.crypto.randomUUID()}`
  const loadAcceptancePreflight = async (task: AlarmTaskRecord, mode: 'functional' | 'production') => {
    const requestId = acceptancePreflightRequests.begin()
    setAcceptanceLoading(true)
    setAcceptanceError('')
    setAcceptancePreflight(null)
    try {
      const preflight = await apiRequest<AlarmTaskAcceptancePreflight>(`/api/alarm-tasks/${task.id}/acceptance/preflight?mode=${mode}`)
      if (acceptancePreflightRequests.isCurrent(requestId)) setAcceptancePreflight(preflight)
    } catch (reason) {
      if (acceptancePreflightRequests.isCurrent(requestId)) setAcceptanceError(reason instanceof Error ? reason.message : '验收前置检查失败')
    } finally {
      if (acceptancePreflightRequests.isCurrent(requestId)) setAcceptanceLoading(false)
    }
  }
  const openAcceptance = (task: AlarmTaskRecord) => {
    const mode: 'functional' | 'production' = 'functional'
    setAcceptanceTask(task)
    setAcceptanceMode(mode)
    setAcceptanceExpectedAlarm(true)
    setAcceptanceKey(newAcceptanceKey(task, mode, true))
    setShowAcceptance(true)
    void loadAcceptancePreflight(task, mode)
  }
  const chooseAcceptanceMode = (mode: 'functional' | 'production') => {
    if (!acceptanceTask || mode === acceptanceMode) return
    setAcceptanceMode(mode)
    setAcceptanceKey(newAcceptanceKey(acceptanceTask, mode, acceptanceExpectedAlarm))
    void loadAcceptancePreflight(acceptanceTask, mode)
  }
  const chooseAcceptanceExpectation = (expectedAlarm: boolean) => {
    if (!acceptanceTask || expectedAlarm === acceptanceExpectedAlarm) return
    setAcceptanceExpectedAlarm(expectedAlarm)
    setAcceptanceKey(newAcceptanceKey(acceptanceTask, acceptanceMode, expectedAlarm))
  }
  const runAcceptance = async () => {
    if (!acceptanceTask || !acceptancePreflight?.can_execute) return
    setBusy(`${acceptanceTask.id}:acceptance`)
    try {
      const result = await apiRequest<AlarmTaskAcceptanceResponse>(`/api/alarm-tasks/${acceptanceTask.id}/acceptance`, {
        method: 'POST',
        body: JSON.stringify({ mode: acceptanceMode, expected_alarm: acceptanceExpectedAlarm, idempotency_key: acceptanceKey }),
      })
      setShowAcceptance(false)
      await tasksApi.reload()
      await loadRunResult(acceptanceTask, result.run)
      flash(`${result.report.id} ${result.report.verdict}：通过 ${result.report.passed_count} 项，失败 ${result.report.failed_count} 项${result.reused ? '（复用原运行）' : ''}`, result.report.verdict === '通过' ? 'success' : 'error')
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : '端到端验收失败'
      setAcceptanceError(message)
    } finally { setBusy('') }
  }
  const action = async (task: AlarmTaskRecord, name: 'enable' | 'disable' | 'run_once' | 'reset_circuit') => {
    setBusy(`${task.id}:${name}`)
    try {
      const result = await apiRequest<AlarmTaskRecord | {task_id:string;run:WorkflowRunRecord}>(`/api/alarm-tasks/${task.id}/actions`, { method: 'POST', body: JSON.stringify({ action: name }) })
      const refreshed = await tasksApi.reload()
      if (name === 'run_once' && 'run' in result) {
        await loadRunResult(task, result.run)
        flash(`执行完成：截取 ${Number(result.run.summary.sampled_images ?? 0)} 张，输出 ${result.run.candidate_events} 个候选告警`)
      } else {
        if (!('run' in result)) setSelectedTask(refreshed?.items.find((item) => item.id === task.id) ?? result)
        flash(name === 'enable' ? '任务已启用并进入持续调度' : name === 'disable' ? '任务已停用' : '熔断已解除，任务可以重新执行')
      }
    } catch (reason) { flash(reason instanceof Error ? reason.message : '任务操作失败', 'error') } finally { setBusy('') }
  }
  const remove = async (task: AlarmTaskRecord) => {
    if (!await confirm({ title: '删除告警任务', message: `将删除“${task.name}”的任务配置；历史告警与运行记录继续保留。`, confirmLabel: '确认删除', tone: 'danger' })) return
    setBusy(`${task.id}:delete`)
    try { await apiRequest(`/api/alarm-tasks/${task.id}`, { method: 'DELETE' }); await tasksApi.reload(); flash('任务已删除') } catch (reason) { flash(reason instanceof Error ? reason.message : '删除失败', 'error') } finally { setBusy('') }
  }
  const selectedRunNode = runNodes.find((node) => node.node_id === selectedRunNodeId) ?? runNodes[0]
  const runArtifacts = (Array.isArray(selectedRunNode?.output_summary.artifacts) ? selectedRunNode.output_summary.artifacts : []) as unknown as RunArtifact[]
  const inferenceNode = runNodes.find((node) => String(node.output_summary.executor ?? '') || node.node_title.includes('检测') || node.node_title.includes('模型'))
  const sampleNode = runNodes.find((node) => node.node_title.includes('抽帧') || node.node_title.includes('采样'))
  const sourceNode = runNodes[0]
  const runSampledImages = Number(runResult?.summary.sampled_images ?? sampleNode?.output_summary.records ?? 0)
  const runInferenceImages = Number(runResult?.summary.inference_images ?? inferenceNode?.output_summary.records ?? 0)
  const runObservationSeconds = Number((runResult?.summary.input as Record<string, unknown> | undefined)?.observation_seconds ?? sourceNode?.output_summary.observation_seconds ?? sourceNode?.output_summary.decoded_duration_seconds ?? 0)
  const runArtifactMode = String(runResult?.summary.artifact_retention_mode ?? '')
  const runArtifactCount = Number(runResult?.summary.artifact_count ?? 0)
  const runArtifactUniqueCount = Number(runResult?.summary.artifact_unique_count ?? runArtifactCount)
  const runRetry = retrySummary(runResult)
  const runRetryAttempts = Array.isArray(runRetry?.attempts) ? runRetry.attempts : []
  const runAcceptanceResult = acceptanceReport(runResult)
  const unpublishedTasks = tasksApi.data.items.filter((task) => task.workflow_version < 1)
  const continuousTasks = tasksApi.data.items.filter((task) => task.schedule_mode === 'continuous')
  const stabilityQualifiedCount = continuousTasks.filter((task) => task.slo.stability.qualified).length
  const stabilityCollectingCount = continuousTasks.filter((task) => task.slo.stability.status === 'collecting').length

  return <div className="page task-page">
    <Notice message={notice} tone={noticeTone}/>
    <PageHeader title="任务配置中心" description="按设备通道绑定已保存工作流，持续执行识别并将命中结果写入告警中心" actions={<PrimaryCreate onClick={openCreate}>新建告警任务</PrimaryCreate>}/>
    <section className="task-summary-band"><div><Settings2 size={18}/><span>任务总数<strong>{tasksApi.data.total}</strong></span></div><div><CirclePlay size={18}/><span>持续运行<strong>{tasksApi.data.items.filter((item) => item.status === '已启用').length}</strong></span></div><div><Camera size={18}/><span>已绑定通道<strong>{new Set(tasksApi.data.items.map((item) => item.camera_id)).size}</strong></span></div><div><Workflow size={18}/><span>已绑定工作流<strong>{new Set(tasksApi.data.items.map((item) => item.workflow_id)).size}</strong></span></div></section>
    {!tasksApi.loading && continuousTasks.length ? <section className={`task-stability-overview ${stabilityQualifiedCount === continuousTasks.length ? 'passed' : ''}`}><ShieldCheck size={19}/><div><strong>生产长稳：{stabilityQualifiedCount} / {continuousTasks.length} 个持续任务通过</strong><span>{stabilityCollectingCount ? `${stabilityCollectingCount} 个任务仍在采集24小时证据；` : ''}打开任务详情可查看调度覆盖率、成功率、P95、缺口和熔断检查。</span></div><Status tone={stabilityQualifiedCount === continuousTasks.length ? 'green' : 'amber'}>{stabilityQualifiedCount === continuousTasks.length ? '全部通过' : '证据未闭环'}</Status></section> : null}
    {!tasksApi.loading && unpublishedTasks.length ? <section className="task-readiness-alert"><AlertTriangle size={19}/><div><strong>{unpublishedTasks.length} 个任务因工作流未发布而停用</strong><span>草稿可以在工作流编辑器中试运行，但持续告警任务只执行通过校验的不可变发布版本。</span></div><Button onClick={() => { window.location.hash = '/workflow' }}>打开工作流处理</Button></section> : null}
    <section className="panel task-table"><Toolbar><strong>视频告警任务</strong><Status tone="green">调度器每 3 秒检查到期任务</Status></Toolbar>{tasksApi.loading ? <InlineState loading/> : tasksApi.error ? <InlineState error={tasksApi.error} problem={tasksApi.problem} onRetry={() => void tasksApi.reload()}/> : tasksApi.data.items.length ? <div className="table-scroll"><table><thead><tr><th>任务</th><th>设备 / 通道编码</th><th>工作流版本</th><th>执行周期</th><th>等级</th><th>最近运行</th><th>运行保障</th><th>状态</th><th>操作</th></tr></thead><tbody>{tasksApi.data.items.map((task) => <tr key={task.id}><td><strong>{task.name}</strong><small className="block">{task.id}</small></td><td>{task.camera_name}<small className="block">{task.device_code || '—'} / {task.channel_code || '—'}</small></td><td>{task.workflow_name}<small className="block">{task.workflow_id} · v{task.workflow_version || '草稿'}</small></td><td>每次检查 {taskObservationSeconds(task)} 秒<small className="block">每 {taskCaptureInterval(task)} 秒截 {taskImagesPerInterval(task)} 张 · 最短间隔 {task.min_interval_seconds} 秒</small></td><td><Status tone={task.severity === '高' ? 'red' : 'amber'}>{task.severity}</Status><small className="block">{Math.round(task.rule.incident_merge_window_seconds / 60)} 分钟合并 · SLA {task.rule.alert_sla_minutes} 分钟</small></td><td>{task.last_run_at ? new Date(task.last_run_at).toLocaleString('zh-CN', { hour12: false }) : '尚未运行'}{task.last_error ? <small className="block task-error">{task.last_error}</small> : task.last_run_id ? <small className="block">{task.last_run_id}</small> : null}</td><td><div className="task-runtime-status"><Status tone={stabilityTone(task.slo.stability.status)}>{task.slo.stability.label}</Status>{task.slo.stability.status === 'not_applicable' ? <small>手动执行任务，不参加24小时持续运行门禁</small> : <small>窗口 {task.slo.stability.progress_percent}% · 执行 {task.slo.stability.actual_runs}/{task.slo.stability.required_runs} 次</small>}<small>成功率 {task.slo.success_rate == null ? '—' : `${task.slo.success_rate}%`} · P95 {durationLabel(task.slo.p95_duration_ms)}</small><small>{circuitLabel(task.circuit_state)} · 连续失败 {task.consecutive_failures} 次</small></div></td><td><Status tone={task.rule.is_silenced ? 'amber' : task.status === '已启用' ? 'green' : 'gray'}>{task.rule.is_silenced ? '告警静默' : task.status}</Status></td><td><div className="task-actions"><Button title="查看任务与运行历史" icon={<Eye size={14}/>} disabled={!!busy} onClick={() => void openDetail(task)}/><Button title="立即运行一次" icon={<Play size={14}/>} disabled={!!busy} onClick={() => void action(task, 'run_once')}/><Button title="端到端验收" icon={<ClipboardCheck size={14}/>} disabled={!!busy} onClick={() => openAcceptance(task)}/><details className="more-menu task-more-menu"><summary aria-label="更多操作" title="更多操作"><MoreHorizontal size={17}/></summary><div role="menu"><button role="menuitem" disabled={!!busy} onClick={() => openEdit(task)}><Pencil size={13}/>编辑任务</button><button role="menuitem" disabled={!!busy} onClick={() => void action(task, task.status === '已启用' ? 'disable' : 'enable')}>{task.status === '已启用' ? <CirclePause size={13}/> : <CirclePlay size={13}/>} {task.status === '已启用' ? '停用任务' : '启用任务'}</button>{task.circuit_state !== 'closed' || task.consecutive_failures ? <button role="menuitem" disabled={!!busy} onClick={() => void action(task, 'reset_circuit')}><RotateCcw size={13}/>解除熔断并重试</button> : null}<button role="menuitem" className="danger" disabled={!!busy} onClick={() => void remove(task)}><Trash2 size={13}/>删除任务</button></div></details></div></td></tr>)}</tbody></table></div> : <div className="production-empty"><Settings2 size={34}/><h2>还没有视频告警任务</h2><p>选择真实视频设备通道和已保存工作流，平台会按配置持续执行并产出告警。</p><Button variant="primary" onClick={openCreate}>新建任务</Button></div>}</section>
    {showDetail && selectedTask ? <Modal
      title={selectedTask.name}
      description={`${selectedTask.id} · ${selectedTask.status} · ${circuitLabel(selectedTask.circuit_state)}`}
      onClose={() => setShowDetail(false)}
      footer={<>{selectedTask.circuit_state !== 'closed' || selectedTask.consecutive_failures ? <Button icon={<RotateCcw size={14}/>} disabled={!!busy} onClick={() => void action(selectedTask,'reset_circuit')}>解除熔断</Button> : null}<Button icon={<ClipboardCheck size={14}/>} onClick={() => { setShowDetail(false); openAcceptance(selectedTask) }}>端到端验收</Button><Button onClick={() => setShowDetail(false)}>关闭</Button><Button variant="primary" icon={<Pencil size={14}/>} onClick={() => { setShowDetail(false); openEdit(selectedTask) }}>编辑任务</Button></>}
    ><div className="task-detail-body">
      <dl className="task-detail-list">
        <div><dt>设备 / 通道</dt><dd>{selectedTask.camera_name}<small>{selectedTask.device_code || '—'} / {selectedTask.channel_code || '—'}</small></dd></div>
        <div><dt>工作流</dt><dd>{selectedTask.workflow_name}<small>{selectedTask.workflow_id} · v{selectedTask.workflow_version || '草稿'}</small></dd></div>
        <div><dt>执行方式</dt><dd>持续检测，最短间隔 {selectedTask.min_interval_seconds} 秒</dd></div>
        <div><dt>单次检查</dt><dd>连续读取 {taskObservationSeconds(selectedTask)} 秒<small>每 {taskCaptureInterval(selectedTask)} 秒截 {taskImagesPerInterval(selectedTask)} 张用于识别</small></dd></div>
        <div><dt>告警合并与限流</dt><dd>{Math.round(selectedTask.rule.incident_merge_window_seconds / 60)} 分钟内同类命中合并<small>{Math.round(selectedTask.rule.alert_window_seconds / 60)} 分钟最多通知 {selectedTask.rule.max_alerts_per_window} 条，超出仍保留证据</small></dd></div>
        <div><dt>响应与恢复</dt><dd>{selectedTask.rule.alert_sla_minutes} 分钟内完成确认<small>连续 {Math.round(selectedTask.rule.recovery_after_seconds / 60)} 分钟无新命中，机器信号标为已恢复</small></dd></div>
        <div><dt>运行保护</dt><dd><Status tone={circuitTone(selectedTask.circuit_state)}>{circuitLabel(selectedTask.circuit_state)}</Status><small>临时异常最多重试 {Number(selectedTask.config.max_retries ?? 2)} 次，首次等待 {Number(selectedTask.config.retry_base_seconds ?? 2)} 秒</small><small>连续失败 {selectedTask.consecutive_failures} 次；{Number(selectedTask.config.max_consecutive_failures ?? 5)} 次后暂停</small></dd></div>
        <div><dt>下次调度</dt><dd>{selectedTask.next_run_at ? new Date(selectedTask.next_run_at).toLocaleString('zh-CN',{hour12:false}) : '未安排'}<small>{selectedTask.circuit_open_until ? `自动恢复试跑：${new Date(selectedTask.circuit_open_until).toLocaleString('zh-CN',{hour12:false})}` : '按正常周期执行'}</small></dd></div>
        <div><dt>24 小时成功率</dt><dd>{selectedTask.slo?.success_rate == null ? '暂无运行' : `${selectedTask.slo.success_rate}%`}<small>成功 {selectedTask.slo?.successful_runs ?? 0} · 失败 {selectedTask.slo?.failed_runs ?? 0}</small></dd></div>
        <div><dt>24 小时 P95</dt><dd>{durationLabel(selectedTask.slo?.p95_duration_ms)}<small>候选告警 {selectedTask.slo?.candidate_events ?? 0} 个</small></dd></div>
        <div><dt>24 小时重试恢复</dt><dd>{selectedTask.slo?.recovered_runs ?? 0} 次<small>共重试 {selectedTask.slo?.retry_attempts ?? 0} 次 · 触发率 {selectedTask.slo?.retry_rate == null ? '—' : `${selectedTask.slo.retry_rate}%`}</small></dd></div>
        <div><dt>最近运行</dt><dd>{selectedTask.last_run_at ? new Date(selectedTask.last_run_at).toLocaleString('zh-CN', { hour12: false }) : '尚未运行'}<small>{selectedTask.last_run_id || '暂无运行编号'}</small></dd></div>
        <div><dt>累计执行</dt><dd>{selectedTask.total_runs} 次<small>成功 {selectedTask.successful_runs} · 失败 {selectedTask.failed_runs}</small></dd></div>
        {selectedTask.last_error ? <div className="span-two"><dt>最近错误</dt><dd className="task-error">{selectedTask.last_error}</dd></div> : null}
      </dl>
      <section className={`task-stability-evidence ${selectedTask.slo.stability.status}`}>
        <header><div><ShieldCheck size={18}/><span><strong>生产长稳证据</strong><small>{new Date(selectedTask.slo.stability.window_start).toLocaleString('zh-CN',{hour12:false})} 至 {new Date(selectedTask.slo.stability.window_end).toLocaleString('zh-CN',{hour12:false})}</small></span></div><Status tone={stabilityTone(selectedTask.slo.stability.status)}>{selectedTask.slo.stability.label}</Status></header>
        {selectedTask.slo.stability.status === 'not_applicable' ? <div className="task-stability-not-applicable"><CirclePlay size={18}/><span><strong>当前是手动执行任务</strong><small>仍可查看每次运行结果和成功率；改为持续调度并启用后，平台才开始采集24小时长稳证据。</small></span></div> : <>
          <div className="task-stability-metrics"><div><span>窗口覆盖</span><strong>{selectedTask.slo.stability.coverage_hours} / 24 小时</strong></div><div><span>计划执行</span><strong>{selectedTask.slo.stability.actual_runs} / {selectedTask.slo.stability.expected_runs} 次</strong></div><div><span>成功率</span><strong>{selectedTask.slo.success_rate == null ? '—' : `${selectedTask.slo.success_rate}%`}</strong></div><div><span>P95耗时</span><strong>{durationLabel(selectedTask.slo.p95_duration_ms)}</strong></div></div>
          <div className="task-stability-progress"><span style={{width:`${selectedTask.slo.stability.progress_percent}%`}}/></div>
          <div className="task-stability-checks">{selectedTask.slo.stability.checks.map((check)=><article className={check.passed?'passed':'failed'} key={check.key}>{check.passed?<CheckCircle2 size={14}/>:<XCircle size={14}/>}<span><strong>{check.label}</strong><small>{check.detail}</small></span></article>)}</div>
          {selectedTask.slo.stability.blocking_reasons.length?<p>当前不能作为生产长稳证据：{selectedTask.slo.stability.blocking_reasons.slice(0,3).join('；')}</p>:<p>调度覆盖、成功率、耗时和熔断状态均满足当前24小时门禁。</p>}
        </>}
      </section>
      <section className="task-run-history"><header><div><History size={17}/><span><strong>运行历史</strong><small>持续任务和手动执行都可回看逐节点结果</small></span></div><Status tone="blue">最近 {taskRuns.length} 次</Status></header>{runsLoading ? <InlineState loading/> : taskRuns.length ? <div>{taskRuns.map(run => {
        const attempts = retryAttemptCount(run)
        return <button type="button" title="查看本次逐节点结果" key={run.id} disabled={runResultLoadingId===run.id} onClick={()=>{void loadRunResult(selectedTask,run).then((opened)=>{if(opened)setShowDetail(false)}).catch((reason)=>flash(reason instanceof Error ? reason.message : '运行结果加载失败','error'))}}><span className={runResultLoadingId===run.id?'success':run.status==='已完成'?'success':'failed'}>{runResultLoadingId===run.id?<RotateCcw className="spin" size={15}/>:run.status==='已完成'?<CheckCircle2 size={15}/>:<XCircle size={15}/>}</span><p><strong>{run.id}</strong><small>{runResultLoadingId===run.id?'正在读取逐节点结果':`${run.task_trigger==='scheduled'?'持续调度':run.task_trigger==='acceptance'?'端到端验收':'手动执行'} · ${new Date(run.started_at).toLocaleString('zh-CN',{hour12:false})}`}</small></p><em>{durationLabel(run.duration_ms)}<small>{run.candidate_events} 个候选告警 · {attempts > 1 ? `${attempts} 次尝试` : '未重试'}</small></em></button>
      })}</div> : <div className="task-run-history-empty">任务还没有运行记录</div>}</section>
    </div></Modal> : null}
    {showAcceptance && acceptanceTask ? <Modal
      title="端到端验收"
      description={`${acceptanceTask.name} · ${acceptanceTask.camera_name || acceptanceTask.camera_id} · ${acceptanceTask.workflow_name || acceptanceTask.workflow_id} v${acceptanceTask.workflow_version}`}
      onClose={() => !busy && setShowAcceptance(false)}
      footer={<><Button disabled={!!busy} onClick={() => setShowAcceptance(false)}>取消</Button><Button variant="primary" icon={<ClipboardCheck size={15}/>} disabled={!!busy || acceptanceLoading || !acceptancePreflight?.can_execute} onClick={() => void runAcceptance()}>{busy ? '正在执行验收…' : `开始${acceptanceMode === 'production' ? '真实国标' : '录像功能'}验收`}</Button></>}
    ><div className="task-acceptance-setup">
      <section><h3>验收范围</h3><div className="task-acceptance-segments"><button type="button" className={acceptanceMode === 'functional' ? 'active' : ''} onClick={() => chooseAcceptanceMode('functional')}><Film size={17}/><span><strong>录像功能验收</strong><small>验证解码、截帧、识别、分支、告警和事件</small></span></button><button type="button" className={acceptanceMode === 'production' ? 'active' : ''} onClick={() => chooseAcceptanceMode('production')}><RadioTower size={17}/><span><strong>真实国标验收</strong><small>额外验证注册、心跳、目录、INVITE、RTP 和停止释放</small></span></button></div></section>
      <section><h3>本段视频的正确结果</h3><div className="task-acceptance-expectation"><button type="button" className={acceptanceExpectedAlarm ? 'active alarm' : ''} onClick={() => chooseAcceptanceExpectation(true)}><AlertTriangle size={16}/>应识别到火情</button><button type="button" className={!acceptanceExpectedAlarm ? 'active clear' : ''} onClick={() => chooseAcceptanceExpectation(false)}><CheckCircle2 size={16}/>不应产生火情告警</button></div></section>
      <section className="task-acceptance-preflight"><header><div><ShieldCheck size={18}/><span><strong>执行前检查</strong><small>{acceptanceMode === 'production' ? '任一生产硬门禁失败都不会启动模型或写入告警' : '模型未获生产审批会提示风险，但允许做隔离功能验收'}</small></span></div>{acceptancePreflight ? <Status tone={acceptancePreflight.can_execute ? acceptancePreflight.warning_count ? 'amber' : 'green' : 'red'}>{acceptancePreflight.can_execute ? acceptancePreflight.warning_count ? `${acceptancePreflight.warning_count} 项提醒` : '可以执行' : `${acceptancePreflight.failed_count} 项阻断`}</Status> : null}</header>
        {acceptanceLoading ? <InlineState loading/> : acceptanceError ? <InlineState error={acceptanceError} onRetry={() => void loadAcceptancePreflight(acceptanceTask, acceptanceMode)}/> : acceptancePreflight ? <div>{acceptancePreflight.checks.map((check) => <article key={check.key} className={check.status}><span>{check.status === 'passed' ? <CheckCircle2 size={15}/> : check.status === 'failed' ? <XCircle size={15}/> : <AlertTriangle size={15}/>}</span><p><strong>{check.label}</strong><small>{check.detail}</small></p><Status tone={check.status === 'passed' ? 'green' : check.status === 'failed' ? 'red' : 'amber'}>{check.status === 'passed' ? '通过' : check.status === 'failed' ? '阻断' : '提醒'}</Status></article>)}</div> : null}
      </section>
    </div></Modal> : null}
    {showCreate ? <Modal
      title={editingId ? '编辑视频告警任务' : '新建视频告警任务'}
      description="绑定关系以设备编码和通道编码为准；启用后由服务端持续调度"
      onClose={() => !busy && setShowCreate(false)}
      footer={<><Button disabled={!!busy} onClick={() => setShowCreate(false)}>取消</Button><Button variant="primary" disabled={!!busy || (draft.enabled && (capacityLoading || !capacityPlan?.can_enable))} onClick={() => void submitTask()}>{busy ? '正在保存…' : editingId ? '保存修改' : '创建任务'}</Button></>}
    ><div className="modal-form two">
      <label className="span-two">任务名称<input value={draft.name} onChange={(event) => setDraft({...draft, name:event.target.value})} placeholder="例如：仓库东门火情持续检测"/></label>
      <label className="span-two">视频设备通道<select value={draft.camera_id} onChange={(event) => setDraft({...draft, camera_id:event.target.value})}><option value="">请选择在线通道</option>{camerasApi.data.items.map((camera) => <option key={camera.id} value={camera.id} disabled={camera.status !== '在线'}>{camera.name} · {camera.device_code || '无设备编码'} / {camera.channel_code || '无通道编码'} · {camera.status}</option>)}</select></label>
      <label className="span-two">已发布工作流<select value={draft.workflow_id} onChange={(event) => { const workflow = workflowsApi.data.items.find((item) => item.id === event.target.value); setDraft({...draft, workflow_id:event.target.value, workflow_version:workflow?.published_version ?? 0}) }}><option value="">请选择已发布工作流</option>{workflowsApi.data.items.map((workflow) => <option key={workflow.id} value={workflow.id} disabled={workflow.published_version < 1}>{workflow.name} · {workflow.status} · v{workflow.published_version || workflow.draft_version}{workflow.published_version < 1 ? '（需先发布）' : ''}</option>)}</select></label>
      <label>告警等级<select value={draft.severity} onChange={(event) => setDraft({...draft, severity:event.target.value})}><option>高</option><option>中</option><option>低</option></select></label>
      <label>最短运行间隔（秒）<input type="number" min="5" value={draft.min_interval_seconds} onChange={(event) => setDraft({...draft, min_interval_seconds:Math.max(5,Number(event.target.value)||5)})}/></label>
      <label>每次连续检查（秒）<input type="number" min="1" max="300" value={draft.observation_seconds} onChange={(event) => setDraft({...draft, observation_seconds:Math.max(1,Number(event.target.value)||1)})}/></label>
      <label>每多少秒截一次<input type="number" min="0.1" max="3600" step="0.1" value={draft.capture_interval_seconds} onChange={(event) => setDraft({...draft, capture_interval_seconds:Math.max(0.1,Number(event.target.value)||0.1)})}/></label>
      <label>每次截多少张<input type="number" min="1" max="60" value={draft.images_per_interval} onChange={(event) => setDraft({...draft, images_per_interval:Math.max(1,Number(event.target.value)||1)})}/></label>
      <div className="span-two task-sampling-contract"><ImageIcon size={17}/><span><strong>预计每次截取并识别 {expectedDraftImages} 张图片</strong><small>连续检查 {draft.observation_seconds} 秒，每 {draft.capture_interval_seconds} 秒截 {draft.images_per_interval} 张；不需要知道原视频帧率。</small></span></div>
      <section className={`span-two task-capacity-plan ${capacityPlan?.state ?? (capacityError ? 'blocked' : 'loading')}`}>
        <header><div><Gauge size={18}/><span><strong>生产吞吐预算</strong><small>按工作流内所有模型的单张 P95 累加估算，启用时服务端会再次校验</small></span></div>{capacityPlan ? <Status tone={capacityPlan.can_enable ? capacityPlan.state === 'warning' ? 'amber' : 'green' : 'red'}>{capacityPlan.can_enable ? capacityPlan.state === 'warning' ? '余量偏低' : '可以启用' : '禁止启用'}</Status> : null}</header>
        {capacityLoading ? <InlineState loading/> : capacityError ? <div className="task-capacity-error"><AlertTriangle size={16}/><span>{capacityError}</span></div> : capacityPlan ? <>
          <div className="task-capacity-metrics"><div><span>单轮图片</span><strong>{capacityPlan.expected_images} 张</strong></div><div><span>单张模型 P95</span><strong>{durationLabel(capacityPlan.model_p95_per_image_ms)}</strong></div><div><span>预计每轮</span><strong>{capacityPlan.estimated_total_seconds.toFixed(1)} 秒</strong></div><div><span>周期占用</span><strong>{capacityPlan.schedule_utilization_percent.toFixed(1)}%</strong></div></div>
          {capacityPlan.models.length ? <div className="task-capacity-models">{capacityPlan.models.map((model) => <div key={model.node_id}><span><strong>{model.model_name || model.node_title}</strong><small>{model.model_version || '未绑定版本'} · {model.latency_source}</small></span><em>{model.p95_latency_ms ? durationLabel(model.p95_latency_ms) : '待实测'}</em><Status tone={model.production_ready ? 'green' : 'amber'}>{model.production_ready ? '生产就绪' : '未准入'}</Status></div>)}</div> : null}
          {capacityPlan.blocking_reasons.length || capacityPlan.warnings.length ? <div className="task-capacity-reasons">{[...capacityPlan.blocking_reasons, ...capacityPlan.warnings].map((reason) => <p key={reason}><AlertTriangle size={13}/><span>{reason}</span></p>)}</div> : <div className="task-capacity-ok"><CheckCircle2 size={14}/><span>预计每轮推理 {capacityPlan.estimated_inference_seconds.toFixed(1)} 秒，剩余 {capacityPlan.headroom_seconds.toFixed(1)} 秒，不会积压下一轮。</span></div>}
        </> : <div className="task-capacity-error"><Clock3 size={16}/><span>选择已发布工作流后自动计算</span></div>}
      </section>
      <section className="span-two task-alert-rule">
        <header><div><AlertTriangle size={18}/><span><strong>告警去重与响应规则</strong><small>减少连续画面重复告警，同时保留每一次模型命中证据</small></span></div></header>
        <div>
          <label>同一事件多久内合并（分钟）<input type="number" min="1" max="1440" value={draft.incident_merge_minutes} onChange={(event) => setDraft({...draft, incident_merge_minutes:Math.max(1,Math.min(1440,Number(event.target.value)||1))})}/></label>
          <label>通知数量统计窗口（分钟）<input type="number" min="1" max="1440" value={draft.alert_window_minutes} onChange={(event) => setDraft({...draft, alert_window_minutes:Math.max(1,Math.min(1440,Number(event.target.value)||1))})}/></label>
          <label>窗口内最多通知（条）<input type="number" min="1" max="1000" value={draft.max_alerts_per_window} onChange={(event) => setDraft({...draft, max_alerts_per_window:Math.max(1,Math.min(1000,Number(event.target.value)||1))})}/></label>
          <label>告警确认时限（分钟）<input type="number" min="1" max="10080" value={draft.alert_sla_minutes} onChange={(event) => setDraft({...draft, alert_sla_minutes:Math.max(1,Math.min(10080,Number(event.target.value)||1))})}/></label>
          <label className="span-two">多久没有新命中算信号恢复（分钟）<input type="number" min="1" max="1440" value={draft.signal_recovery_minutes} onChange={(event) => setDraft({...draft, signal_recovery_minutes:Math.max(1,Math.min(1440,Number(event.target.value)||1))})}/></label>
        </div>
        <p>当前规则：{draft.incident_merge_minutes} 分钟内合并同类事件；每 {draft.alert_window_minutes} 分钟最多通知 {draft.max_alerts_per_window} 条；通知后 {draft.alert_sla_minutes} 分钟内需要确认。</p>
      </section>
      <label>单次异常最多再试几次<input type="number" min="0" max="5" value={draft.max_retries} onChange={(event) => setDraft({...draft, max_retries:Math.max(0,Math.min(5,Number(event.target.value)||0))})}/></label>
      <label>第一次重试等待（秒）<input type="number" min="1" max="60" value={draft.retry_base_seconds} onChange={(event) => setDraft({...draft, retry_base_seconds:Math.max(1,Math.min(60,Number(event.target.value)||1))})}/></label>
      <div className="span-two task-retry-contract"><RotateCcw size={17}/><span><strong>{draft.max_retries ? `异常后最多再试 ${draft.max_retries} 次` : '单次异常不自动重试'}</strong><small>{retryDelays.length ? `等待节奏：${retryDelays.map((seconds) => `${seconds} 秒`).join('、')}。` : ''}仅重试连接、超时、断流或服务暂不可用；最终仍失败才累计连续失败。</small></span></div>
      <label>连续失败多少次后暂停<input type="number" min="1" max="20" value={draft.max_consecutive_failures} onChange={(event) => setDraft({...draft, max_consecutive_failures:Math.max(1,Math.min(20,Number(event.target.value)||1))})}/></label>
      <label>暂停多少分钟后自动试跑<input type="number" min="1" max="1440" value={draft.circuit_recovery_minutes} onChange={(event) => setDraft({...draft, circuit_recovery_minutes:Math.max(1,Math.min(1440,Number(event.target.value)||1))})}/></label>
      <div className="span-two task-circuit-contract"><ShieldCheck size={17}/><span><strong>连续失败保护已开启</strong><small>连续失败 {draft.max_consecutive_failures} 次后暂停任务，{draft.circuit_recovery_minutes} 分钟后自动试跑一次；试跑成功后恢复持续调度。</small></span></div>
      <label className="span-two task-enable"><span><strong>{editingId ? '任务启用状态' : '创建后立即启用'}</strong><small>服务端调度器会自动执行，不依赖浏览器保持打开</small></span><input type="checkbox" checked={draft.enabled} onChange={(event) => setDraft({...draft, enabled:event.target.checked})}/></label>
    </div></Modal> : null}
    {showRunResult && runResult ? <Modal title={runAcceptanceResult ? `端到端验收结果 · ${runAcceptanceResult.verdict}` : '任务单次执行结果'} description={`${runResult.id} · ${runResult.status} · ${new Date(runResult.started_at).toLocaleString('zh-CN', {hour12:false})}`} onClose={()=>setShowRunResult(false)} footer={<Button onClick={()=>setShowRunResult(false)}>关闭</Button>}><div className={`task-run-result${runRetryAttempts.length > 1 ? ' has-retries' : ''}${runAcceptanceResult ? ' has-acceptance' : ''}`}>
      <div className="task-run-summary"><div><Clock3 size={17}/><span>检查视频<strong>{runObservationSeconds.toFixed(1)} 秒</strong></span></div><div><ImageIcon size={17}/><span>生成截帧<strong>{runSampledImages} 张</strong></span></div><div><Workflow size={17}/><span>完成识别<strong>{runInferenceImages} 张</strong></span></div><div><AlertTriangle size={17}/><span>候选告警<strong>{runResult.candidate_events} 个</strong></span></div></div>
      {runResult.error?<div className="task-run-conclusion error"><XCircle size={18}/><div><strong>工作流执行失败</strong><span>{runResult.error}</span></div></div>:runResult.candidate_events?<div className="task-run-conclusion hit"><AlertTriangle size={18}/><div><strong>本次命中 {runResult.candidate_events} 个候选告警</strong><span>已按任务配置写入告警中心，可继续研判和派单。</span></div></div>:<div className="task-run-conclusion"><CheckCircle2 size={18}/><div><strong>本次未生成告警</strong><span>{inferenceNode ? `模型节点“${inferenceNode.node_title}”处理 ${String(inferenceNode.output_summary.records ?? 0)} 张图片，返回 ${String(inferenceNode.output_summary.detections ?? 0)} 个检测框，后续条件节点因此没有输出。` : '视频已读取，但流程没有产出候选事件。请逐节点查看输出定位。'}</span></div></div>}
      {runAcceptanceResult ? <section className={`task-acceptance-result ${runAcceptanceResult.verdict === '通过' ? 'passed' : 'failed'}`}><header><div><ClipboardCheck size={18}/><span><strong>{runAcceptanceResult.id} · {runAcceptanceResult.mode === 'production' ? '真实国标验收' : '录像功能验收'}</strong><small>预期{runAcceptanceResult.expected_alarm ? '识别到火情并写入事件' : '不产生火情告警'} · 相同验收键不会重复落库</small></span></div><Status tone={runAcceptanceResult.verdict === '通过' ? 'green' : 'red'}>{runAcceptanceResult.verdict} · {runAcceptanceResult.passed_count}/{runAcceptanceResult.checks.length}</Status></header><div className="task-acceptance-checks">{runAcceptanceResult.checks.map((check) => <article key={check.key} className={check.status}><span>{check.status === 'passed' ? <CheckCircle2 size={14}/> : check.status === 'failed' ? <XCircle size={14}/> : <AlertTriangle size={14}/>}</span><p><strong>{check.label}</strong><small>{check.detail}</small></p></article>)}</div>{runAcceptanceResult.timeline.length ? <div className="task-acceptance-timeline">{runAcceptanceResult.timeline.map((stage) => <span key={stage.stage} className={stage.state === 'completed' || stage.state === 'registered' || stage.state === 'healthy' || stage.state === 'synced' ? 'complete' : ''}><b>{stage.stage}</b><small>{stage.at ? new Date(stage.at).toLocaleString('zh-CN',{hour12:false}) : stage.state}</small></span>)}</div> : null}</section> : null}
      {runRetryAttempts.length > 1 ? <section className="task-run-retries"><header><div><RotateCcw size={16}/><span><strong>{runRetry?.recovered ? `第 ${runRetry.attempts_made} 次尝试恢复成功` : `共执行 ${runRetry?.attempts_made ?? runRetryAttempts.length} 次尝试`}</strong><small>每次尝试都有独立运行编号；任务成功率只统计最终结果</small></span></div><Status tone={runRetry?.recovered ? 'green' : runRetry?.exhausted ? 'red' : 'amber'}>{runRetry?.recovered ? '自动恢复' : runRetry?.exhausted ? '重试耗尽' : '已重试'}</Status></header><div>{runRetryAttempts.map((attempt) => <article key={`${attempt.attempt}-${attempt.run_id}`} className={attempt.status === '已完成' ? 'success' : 'failed'}><span>{attempt.status === '已完成' ? <CheckCircle2 size={15}/> : <XCircle size={15}/>}</span><p><strong>第 {attempt.attempt} 次 · {attempt.status}</strong><small>{attempt.run_id || '未生成运行记录'} · {durationLabel(attempt.duration_ms)}</small>{attempt.error ? <em>{attempt.error}</em> : null}</p><b>{attempt.retry_delay_seconds ? `${attempt.retry_delay_seconds} 秒后重试` : '最终结果'}</b></article>)}</div></section> : null}
      <div className="task-run-layout"><aside>{runNodes.map((node,index)=><button key={node.node_id} className={node.node_id===selectedRunNode?.node_id?'active':''} onClick={()=>setSelectedRunNodeId(node.node_id)}><span>{node.status==='已完成'?<CheckCircle2 size={15}/>:<XCircle size={15}/>}</span><p><strong>{index+1}. {node.node_title}</strong><small>输入 {String(node.input_summary.records ?? 0)} · 输出 {String(node.output_summary.records ?? 0)} · {node.duration_ms} ms</small></p></button>)}</aside><main>{runArtifactMode==='space_saving'?<div className="task-run-storage-note"><AlertTriangle size={15}/><span><strong>证据省空间模式</strong><small>本次保留 {runArtifactCount} 张节点图片，其中 {runArtifactUniqueCount} 份唯一内容；结构化结果和告警不受影响。</small></span></div>:null}{selectedRunNode?<><header><div><h3>{selectedRunNode.node_title}</h3><p>{selectedRunNode.node_id}</p></div><Status tone={selectedRunNode.status==='已完成'?'green':'red'}>{selectedRunNode.status}</Status></header>{runArtifacts.length?<div className="task-run-images">{runArtifacts.map((artifact,index)=><figure key={`${artifact.uri}-${index}`}><AuthenticatedImage src={artifact.uri} alt={`${selectedRunNode.node_title} 输出帧`}/><figcaption>帧 #{artifact.frame_index} · {(artifact.timestamp_ms/1000).toFixed(2)} 秒 · {artifact.detections?.length??0} 个框</figcaption></figure>)}</div>:<div className="task-run-no-image"><ImageIcon size={19}/><span>该节点没有图片输出</span></div>}<section><h4>节点输出 JSON</h4><pre>{JSON.stringify(selectedRunNode.output_summary,null,2)}</pre></section>{selectedRunNode.error?<div className="task-run-node-error">{selectedRunNode.error}</div>:null}</>:null}</main></div>
    </div></Modal>:null}
  </div>
}
