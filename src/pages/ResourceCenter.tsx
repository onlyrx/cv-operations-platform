import { useEffect, useMemo, useRef, useState } from 'react'
import { Activity, AlertTriangle, CircleDollarSign, Cpu, Eye, FileSearch, Gauge, HardDrive, Pencil, Plus, RefreshCw, Server, ShieldCheck, Thermometer, Trash2, Zap } from 'lucide-react'
import { apiRequest, useApi } from '../api/client'
import { createLatestRequestGate } from '../api/requestState'
import type {
  ListResponse,
  ResourceRecord,
  ResourceTelemetryOverview,
  StorageCleanupPlan,
  StorageDedupPlan,
  StorageOverview,
  StorageState,
} from '../api/types'
import { AreaChart, Donut } from '../components/Charts'
import { Button, InlineState, Metric, Modal, Notice, PageHeader, Progress, Segmented, Status, Toolbar } from '../components/Primitives'
import { useConfirmDialog } from '../components/ConfirmDialogProvider'
import type { Tone } from '../types'

const emptyResources: ListResponse<ResourceRecord> = { items: [], total: 0 }
const emptyResourceDraft = {
  name: '',
  type: 'GPU节点',
  region: '本地机房',
  gpu: '未配置',
  memory: '未采集',
}
const emptyStorage: StorageOverview = {
  state: 'healthy',
  total_bytes: 0,
  used_bytes: 0,
  free_bytes: 0,
  total_gb: 0,
  used_gb: 0,
  free_gb: 0,
  free_percent: 0,
  write_guard_enabled: true,
  large_writes_allowed: true,
  nonessential_writes_allowed: true,
  policy: {
    warning_free_percent: 10,
    warning_free_gb: 20,
    severe_free_percent: 5,
    severe_free_gb: 10,
    critical_free_percent: 2,
    critical_free_gb: 5,
    retention_days: 30,
    orphan_grace_hours: 24,
    enforce_write_guard: true,
  },
  categories: [],
  managed_bytes: 0,
  scanned_at: '',
  scan_status: 'pending',
  scan_error: '',
  cleanup_runs: [],
  dedup_runs: [],
}
const emptyTelemetry: ResourceTelemetryOverview = {
  status: 'unavailable',
  source: 'nvidia-smi',
  sampled_at: null,
  error: '',
  gpus: [],
  summary: {
    gpu_count: 0,
    process_count: 0,
    estimated_4gb_job_slots: 0,
    capacity_state: 'unavailable',
    capacity_message: '等待首次GPU采样',
    queue: {
      training_running: 0,
      training_queued: 0,
      workflow_running: 0,
      alarm_running: 0,
      platform_active: 0,
      platform_queued: 0,
    },
  },
  history: [],
  history_hours: 24,
  retention_hours: 168,
  collection_interval_seconds: 60,
  stale_after_seconds: 180,
  age_seconds: null,
  is_stale: false,
}

const categoryLabels: Record<string, string> = {
  workflow_artifacts: '工作流运行产物',
  captures: '截帧图片',
  inference_artifacts: '模型测试结果',
  evaluation_artifacts: '评测结果',
  training_runs: '训练运行产物',
  model_artifacts: '模型文件',
  dataset_artifacts: '数据集文件',
  uploads: '上传暂存文件',
  wvp_runtime: '国标服务运行目录',
}

const stateLabels: Record<StorageState, string> = {
  healthy: '健康',
  warning: '预警',
  severe: '严重',
  critical: '熔断',
}

const stateTone = (state: StorageState): Tone => (
  state === 'healthy' ? 'green' : state === 'warning' ? 'amber' : 'red'
)

const formatBytes = (bytes: number) => {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${bytes} B`
}

const formatMemoryMb = (value: number | undefined) => `${((value ?? 0) / 1024).toFixed(1)} GB`

const formatSampleTime = (value: string | null, compact = false) => {
  if (!value) return '尚未采样'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', compact
    ? { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }
    : { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
}

const capacityTone = (state: ResourceTelemetryOverview['summary']['capacity_state']): Tone => (
  state === 'healthy' ? 'green' : state === 'warning' || state === 'stale' ? 'amber' : state === 'critical' ? 'red' : 'gray'
)

const telemetryStatusLabel: Record<ResourceTelemetryOverview['status'], string> = {
  ready: '实时采集中',
  stale: '采样已过期',
  unavailable: '采集不可用',
}

export default function ResourceCenter() {
  const confirm = useConfirmDialog()
  const resourcesApi = useApi<ListResponse<ResourceRecord>>('/api/resources', emptyResources)
  const storageApi = useApi<StorageOverview>('/api/storage/overview', emptyStorage)
  const telemetryApi = useApi<ResourceTelemetryOverview>('/api/resource-telemetry?hours=24&limit=288', emptyTelemetry)
  const [selectedId, setSelectedId] = useState('')
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')
  const [showCost, setShowCost] = useState(false)
  const [showCleanup, setShowCleanup] = useState(false)
  const [optimizationMode, setOptimizationMode] = useState<'cleanup' | 'dedup'>('dedup')
  const [cleanupPlan, setCleanupPlan] = useState<StorageCleanupPlan | null>(null)
  const [retentionDays, setRetentionDays] = useState(30)
  const [orphanGraceHours, setOrphanGraceHours] = useState(24)
  const [hashConfirmation, setHashConfirmation] = useState('')
  const [cleanupBusy, setCleanupBusy] = useState(false)
  const [cleanupError, setCleanupError] = useState('')
  const [dedupPlan, setDedupPlan] = useState<StorageDedupPlan | null>(null)
  const [dedupHashConfirmation, setDedupHashConfirmation] = useState('')
  const [dedupBusy, setDedupBusy] = useState(false)
  const [dedupError, setDedupError] = useState('')
  const [showResourceCreate, setShowResourceCreate] = useState(false)
  const [showResourceEdit, setShowResourceEdit] = useState(false)
  const [showResourceDetail, setShowResourceDetail] = useState(false)
  const [resourceDetail, setResourceDetail] = useState<ResourceRecord | null>(null)
  const [resourceDetailBusyId, setResourceDetailBusyId] = useState('')
  const [resourceDraft, setResourceDraft] = useState({ ...emptyResourceDraft })
  const [resourceBusy, setResourceBusy] = useState(false)
  const [telemetryBusy, setTelemetryBusy] = useState(false)
  const resourceDetailRequests = useRef(createLatestRequestGate()).current

  useEffect(() => {
    if (!selectedId && resourcesApi.data.items.length) setSelectedId(resourcesApi.data.items[0].id)
  }, [resourcesApi.data.items, selectedId])
  useEffect(() => {
    setRetentionDays(storageApi.data.policy.retention_days)
    setOrphanGraceHours(storageApi.data.policy.orphan_grace_hours)
  }, [storageApi.data.policy.retention_days, storageApi.data.policy.orphan_grace_hours])
  useEffect(() => {
    const timer = window.setInterval(() => {
      void telemetryApi.reload({ silent: true })
    }, 30_000)
    return () => window.clearInterval(timer)
  }, [telemetryApi.reload])

  const selected = resourcesApi.data.items.find((item) => item.id === selectedId) ?? resourcesApi.data.items[0]
  const telemetry = telemetryApi.data
  const telemetryReady = (telemetry.status === 'ready' || telemetry.status === 'stale') && telemetry.gpus.length > 0
  const telemetrySummary = telemetry.summary
  const telemetryQueue = telemetrySummary.queue
  const telemetryHistory = telemetry.history.filter((item) => (
    item.status === 'ready'
    && typeof item.summary.average_utilization_percent === 'number'
    && typeof item.summary.memory_percent === 'number'
  ))
  const telemetryLabels = telemetryHistory.map((item) => formatSampleTime(item.sampled_at, true))
  const telemetryUtilization = telemetryHistory.map((item) => item.summary.average_utilization_percent ?? 0)
  const telemetryMemory = telemetryHistory.map((item) => item.summary.memory_percent ?? 0)
  const usedPercent = storageApi.data.total_bytes ? Math.round(storageApi.data.used_bytes / storageApi.data.total_bytes * 100) : 0
  const confirmationSuffix = cleanupPlan?.plan_hash.slice(-8) ?? ''
  const dedupConfirmationSuffix = dedupPlan?.plan_hash.slice(-8) ?? ''
  const latestCleanup = storageApi.data.cleanup_runs[0]
  const latestDedup = storageApi.data.dedup_runs?.[0]
  const latestExecutedCleanup = storageApi.data.cleanup_runs.find((run) => run.status === '已执行')
  const latestExecutedDedup = storageApi.data.dedup_runs?.find((run) => run.status === '已执行')
  const completedDedupIsLatest = Boolean(latestExecutedDedup && (!latestExecutedCleanup || new Date(latestExecutedDedup.executed_at ?? latestExecutedDedup.created_at).getTime() >= new Date(latestExecutedCleanup.executed_at ?? latestExecutedCleanup.created_at).getTime()))
  const latestOptimization = completedDedupIsLatest && latestExecutedDedup
    ? { value: `${latestExecutedDedup.result.deduplicated_files ?? latestExecutedDedup.candidate_file_count} 个路径`, delta: formatBytes(latestExecutedDedup.result.released_bytes ?? 0), detail: '证据去重 · 已执行' }
    : latestExecutedCleanup
      ? { value: `${latestExecutedCleanup.result.deleted_count ?? latestExecutedCleanup.candidate_count} 项`, delta: formatBytes(latestExecutedCleanup.result.released_bytes ?? 0), detail: '无引用清理 · 已执行' }
      : latestDedup && (!latestCleanup || new Date(latestDedup.created_at).getTime() >= new Date(latestCleanup.created_at).getTime())
        ? { value: `${latestDedup.candidate_count} 组`, delta: formatBytes(latestDedup.candidate_bytes), detail: `证据去重 · ${latestDedup.status}` }
        : latestCleanup
          ? { value: `${latestCleanup.candidate_count} 项`, delta: formatBytes(latestCleanup.candidate_bytes), detail: `无引用清理 · ${latestCleanup.status}` }
          : null
  const optimizationBusy = cleanupBusy || dedupBusy
  const previewItems = useMemo(() => cleanupPlan?.items.slice(0, 200) ?? [], [cleanupPlan])

  const flash = (message: string, tone: 'success' | 'error' = 'success') => {
    setNotice(message)
    setNoticeTone(tone)
    window.setTimeout(() => setNotice(''), 2800)
  }

  const reloadAll = async () => {
    await Promise.all([resourcesApi.reload(), storageApi.reload(), telemetryApi.reload()])
    flash('资源与存储状态已更新')
  }

  const collectTelemetry = async () => {
    setTelemetryBusy(true)
    try {
      await apiRequest('/api/resource-telemetry/collect', { method: 'POST' })
      await Promise.all([telemetryApi.reload(), resourcesApi.reload(), storageApi.reload()])
      flash('GPU、显存、温度、功耗和平台队列已重新采样')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '刷新资源监控失败', 'error')
    } finally {
      setTelemetryBusy(false)
    }
  }

  const openResourceDetail = async (resource: ResourceRecord) => {
    const requestId = resourceDetailRequests.begin()
    setSelectedId(resource.id)
    setResourceDetailBusyId(resource.id)
    try {
      const detail = await apiRequest<ResourceRecord>(`/api/resources/${resource.id}`)
      if (!resourceDetailRequests.isCurrent(requestId)) return
      setResourceDetail(detail)
      setShowResourceDetail(true)
    } catch (reason) {
      if (resourceDetailRequests.isCurrent(requestId)) flash(reason instanceof Error ? reason.message : '读取资源详情失败', 'error')
    } finally {
      if (resourceDetailRequests.isCurrent(requestId)) setResourceDetailBusyId('')
    }
  }

  const openResourceEdit = (resource: ResourceRecord) => {
    setSelectedId(resource.id)
    setResourceDraft({
      name: resource.name,
      type: resource.type,
      region: resource.region,
      gpu: resource.gpu,
      memory: resource.memory,
    })
    setShowResourceEdit(true)
  }

  const saveResource = async () => {
    if (!resourceDraft.name.trim() || !resourceDraft.type.trim() || !resourceDraft.region.trim()) {
      return flash('资源名称、类型和区域为必填项', 'error')
    }
    setResourceBusy(true)
    try {
      const editingId = showResourceEdit ? selected?.id : ''
      const saved = await apiRequest<ResourceRecord>(editingId ? `/api/resources/${editingId}` : '/api/resources', {
        method: editingId ? 'PATCH' : 'POST',
        body: JSON.stringify(resourceDraft),
      })
      await resourcesApi.reload()
      setSelectedId(saved.id)
      setShowResourceCreate(false)
      setShowResourceEdit(false)
      setResourceDraft({ ...emptyResourceDraft })
      flash(editingId ? '资源台账已更新；运行指标仍由监控采集' : '资源已登记，等待监控接入')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '保存资源失败', 'error')
    } finally {
      setResourceBusy(false)
    }
  }

  const deleteResource = async (resource: ResourceRecord) => {
    if (!await confirm({ title: '删除资源台账', message: `将删除“${resource.name}”的平台登记；不会删除真实机器或云资源，审计记录继续保留。`, confirmLabel: '确认删除', tone: 'danger' })) return
    setResourceBusy(true)
    try {
      await apiRequest(`/api/resources/${resource.id}`, { method: 'DELETE' })
      if (selectedId === resource.id) setSelectedId('')
      await resourcesApi.reload()
      flash('资源台账已删除，机器和云资源未受影响')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '删除资源失败', 'error')
    } finally {
      setResourceBusy(false)
    }
  }

  const openCleanup = () => {
    setOptimizationMode(['severe', 'critical'].includes(storageApi.data.state) ? 'dedup' : 'cleanup')
    setCleanupPlan(null)
    setHashConfirmation('')
    setCleanupError('')
    setDedupPlan(null)
    setDedupHashConfirmation('')
    setDedupError('')
    setShowCleanup(true)
  }

  const switchOptimizationMode = (label: string) => {
    setOptimizationMode(label === '历史证据去重' ? 'dedup' : 'cleanup')
    setCleanupError('')
    setDedupError('')
  }

  const previewCleanup = async () => {
    setCleanupBusy(true)
    setCleanupError('')
    try {
      const plan = await apiRequest<StorageCleanupPlan>('/api/storage/cleanup/preview', {
        method: 'POST',
        body: JSON.stringify({ retention_days: retentionDays, orphan_grace_hours: orphanGraceHours, categories: [] }),
      })
      setCleanupPlan(plan)
      setHashConfirmation('')
    } catch (reason) {
      setCleanupError(reason instanceof Error ? reason.message : '生成清理预演失败')
    } finally {
      setCleanupBusy(false)
    }
  }

  const executeCleanup = async () => {
    if (!cleanupPlan || hashConfirmation !== confirmationSuffix) return
    setCleanupBusy(true)
    setCleanupError('')
    try {
      const response = await apiRequest<{result: {deleted_count: number; released_bytes: number}}>(
        `/api/storage/cleanup/${cleanupPlan.id}/execute`,
        { method: 'POST', body: JSON.stringify({ plan_hash: cleanupPlan.plan_hash }) },
      )
      setShowCleanup(false)
      setCleanupPlan(null)
      setHashConfirmation('')
      await storageApi.reload()
      flash(`清理完成：删除 ${response.result.deleted_count} 个无引用对象，释放 ${formatBytes(response.result.released_bytes)}`)
    } catch (reason) {
      setCleanupError(reason instanceof Error ? reason.message : '执行清理失败')
    } finally {
      setCleanupBusy(false)
    }
  }

  const previewDedup = async () => {
    setDedupBusy(true)
    setDedupError('')
    try {
      const plan = await apiRequest<StorageDedupPlan>('/api/storage/dedup/preview', {
        method: 'POST',
        body: JSON.stringify({ minimum_size_bytes: 1024 }),
      })
      setDedupPlan(plan)
      setDedupHashConfirmation('')
    } catch (reason) {
      setDedupError(reason instanceof Error ? reason.message : '扫描历史重复证据失败')
    } finally {
      setDedupBusy(false)
    }
  }

  const executeDedup = async () => {
    if (!dedupPlan || dedupHashConfirmation !== dedupConfirmationSuffix) return
    setDedupBusy(true)
    setDedupError('')
    try {
      const response = await apiRequest<{result: {deduplicated_objects: number; deduplicated_files: number; released_bytes: number; skipped: Array<{path:string;reason:string}>}}>(
        `/api/storage/dedup/${dedupPlan.id}/execute`,
        { method: 'POST', body: JSON.stringify({ plan_hash: dedupPlan.plan_hash }) },
      )
      setShowCleanup(false)
      setDedupPlan(null)
      setDedupHashConfirmation('')
      await storageApi.reload()
      const skipped = response.result.skipped.length ? `，${response.result.skipped.length} 组因文件变化已安全跳过` : ''
      flash(`证据去重完成：合并 ${response.result.deduplicated_files} 个路径，释放 ${formatBytes(response.result.released_bytes)}${skipped}`)
    } catch (reason) {
      setDedupError(reason instanceof Error ? reason.message : '执行历史证据去重失败')
    } finally {
      setDedupBusy(false)
    }
  }

  return (
    <div className="page resources-page">
      <Notice message={notice} tone={noticeTone} />
      <PageHeader
        title="资源中心"
        description="查看真实计算资源、磁盘水位和业务产物占用"
        actions={<><Button icon={<RefreshCw size={15} />} disabled={telemetryBusy} onClick={() => void collectTelemetry()}>{telemetryBusy ? '采集中...' : '刷新监控'}</Button><Button variant="primary" icon={<Plus size={15}/>} onClick={() => { setResourceDraft({ ...emptyResourceDraft }); setShowResourceCreate(true) }}>登记资源</Button></>}
      />
      {resourcesApi.error || storageApi.error || telemetryApi.error ? (
        <InlineState error={resourcesApi.error || storageApi.error || telemetryApi.error} problem={resourcesApi.problem || storageApi.problem || telemetryApi.problem} onRetry={() => void reloadAll()} />
      ) : null}

      <section className="metrics-grid four storage-metrics">
        <Metric label="磁盘剩余" value={`${storageApi.data.free_gb.toFixed(2)} GB`} delta={`${storageApi.data.free_percent.toFixed(2)}% 可用`} detail={`总量 ${storageApi.data.total_gb.toFixed(1)} GB`} tone={stateTone(storageApi.data.state)} />
        <Metric label="容量状态" value={stateLabels[storageApi.data.state]} delta={storageApi.data.write_guard_enabled ? '写入保护已启用' : '写入保护未启用'} detail={storageApi.data.large_writes_allowed ? '训练与评测可写入' : '已阻止高增长任务'} tone={stateTone(storageApi.data.state)} />
        <Metric label="平台产物" value={formatBytes(storageApi.data.managed_bytes)} delta={`${storageApi.data.categories.reduce((sum, item) => sum + item.file_count, 0)} 个文件`} detail="不含数据库与容器镜像" tone="blue" />
        <Metric label="最近存储优化" value={latestOptimization?.value ?? '尚未预演'} delta={latestOptimization?.delta ?? '先查看再决定'} detail={latestOptimization?.detail ?? '不会自动修改业务证据'} tone="amber" />
      </section>

      <section className={`panel storage-governance storage-${storageApi.data.state}`}>
        <div className="panel-header storage-head">
          <div>
            <h2><HardDrive size={18} />存储治理</h2>
            <p>按业务引用和保留期保护模型、数据集、告警证据与运行产物</p>
          </div>
          <div className="storage-head-actions">
            <Status tone={stateTone(storageApi.data.state)}>{stateLabels[storageApi.data.state]}</Status>
            <Button icon={<FileSearch size={15} />} onClick={openCleanup}>存储优化</Button>
          </div>
        </div>
        {['severe', 'critical'].includes(storageApi.data.state) ? <div className="storage-pressure-note"><AlertTriangle size={18}/><div><strong>工作流证据已进入省空间模式</strong><span>识别与告警继续运行，节点JSON、检测框和Trace完整保留；每个节点只保存1张代表图，相同图片只占用一份物理空间。磁盘恢复到安全水位后会自动恢复每节点最多4张。</span></div></div> : null}
        <div className="storage-usage-line">
          <div><span>磁盘已使用</span><strong>{storageApi.data.used_gb.toFixed(2)} / {storageApi.data.total_gb.toFixed(2)} GB</strong></div>
          <Progress value={usedPercent} tone={storageApi.data.state === 'healthy' ? 'blue' : 'amber'} />
          <small>{storageApi.data.scan_status === 'ready' ? `扫描时间 ${storageApi.data.scanned_at}` : storageApi.data.scan_status === 'failed' ? `扫描失败：${storageApi.data.scan_error}` : '后台采集中，页面可继续操作'}</small>
        </div>
        <div className="table-scroll storage-category-table">
          <table>
            <thead><tr><th>数据类别</th><th>占用</th><th>文件数</th><th>清理策略</th><th>存储位置</th></tr></thead>
            <tbody>
              {storageApi.data.categories.map((row) => (
                <tr key={row.category}>
                  <td><strong>{categoryLabels[row.category] ?? row.category}</strong></td>
                  <td>{formatBytes(row.bytes)}</td>
                  <td>{row.file_count}</td>
                  <td>{row.managed_cleanup ? <Status tone="green">受控清理</Status> : <Status tone="gray">仅监控</Status>}</td>
                  <td><code className="storage-path">{row.path}</code></td>
                </tr>
              ))}
              {!storageApi.data.categories.length ? <tr><td colSpan={5}>{storageApi.data.scan_status === 'failed' ? '存储分类采集失败，请查看错误并重试' : '存储分类正在后台采集，不会阻塞页面'}</td></tr> : null}
            </tbody>
          </table>
        </div>
      </section>

      <section className="metrics-grid four compute-metrics">
        <Metric label="GPU利用率" value={telemetryReady ? `${(telemetrySummary.average_utilization_percent ?? 0).toFixed(1)}%` : '--'} delta={telemetryReady ? `${telemetrySummary.gpu_count} 张GPU` : telemetryStatusLabel[telemetry.status]} detail={`采样 ${formatSampleTime(telemetry.sampled_at, true)}`} tone={capacityTone(telemetrySummary.capacity_state)} />
        <Metric label="显存占用" value={telemetryReady ? `${formatMemoryMb(telemetrySummary.memory_used_mb)} / ${formatMemoryMb(telemetrySummary.memory_total_mb)}` : '--'} delta={telemetryReady ? `${(telemetrySummary.memory_percent ?? 0).toFixed(1)}% 已用` : '等待有效采样'} detail={telemetryReady ? `剩余 ${formatMemoryMb(telemetrySummary.memory_available_mb)}` : '不展示估算值'} tone={(telemetrySummary.memory_percent ?? 0) >= 80 ? 'amber' : 'blue'} />
        <Metric label="温度 / 功耗" value={telemetryReady ? `${(telemetrySummary.maximum_temperature_c ?? 0).toFixed(0)}°C` : '--'} delta={telemetryReady ? `${(telemetrySummary.power_draw_w ?? 0).toFixed(1)} / ${(telemetrySummary.power_limit_w ?? 0).toFixed(0)} W` : '等待有效采样'} detail="GPU最高温度 / 整机GPU功耗" tone={(telemetrySummary.maximum_temperature_c ?? 0) >= 78 ? 'amber' : 'green'} />
        <Metric label="平台任务队列" value={String(telemetryQueue.platform_active)} delta={`排队 ${telemetryQueue.platform_queued}`} detail={`预计可再运行 ${telemetrySummary.estimated_4gb_job_slots} 个4GB任务`} tone={capacityTone(telemetrySummary.capacity_state)} />
      </section>

      <div className="resource-grid">
        <section className="panel gpu-overview telemetry-gpu-panel">
          <div className="panel-header"><div><h2><Cpu size={17}/>真实GPU状态</h2><p>{telemetry.source} 本机采集，台账值不参与计算</p></div><Status tone={capacityTone(telemetrySummary.capacity_state)}>{telemetryStatusLabel[telemetry.status]}</Status></div>
          {telemetryApi.loading && !telemetry.sampled_at ? <InlineState loading /> : telemetryReady ? (
            <div className="telemetry-gpu-content">
              <div className="telemetry-capacity-summary">
                <Donut value={Math.round(telemetrySummary.average_utilization_percent ?? 0)} label="GPU利用率" />
                <div>
                  <span>容量判断</span>
                  <strong>{telemetrySummary.capacity_state === 'healthy' ? '当前可承载新任务' : telemetrySummary.capacity_state === 'stale' ? '数据过期，暂缓调度判断' : telemetrySummary.capacity_state === 'warning' ? '接近容量阈值' : '暂不建议新增任务'}</strong>
                  <small>{telemetrySummary.capacity_message}</small>
                </div>
              </div>
              <div className="telemetry-gpu-list">
                {telemetry.gpus.map((gpu) => (
                  <article key={gpu.uuid} className="telemetry-gpu-card">
                    <header>
                      <span><Cpu size={15}/></span>
                      <p><strong>GPU {gpu.index} · {gpu.name}</strong><small>驱动 {gpu.driver_version} · {gpu.uuid}</small></p>
                      <b>{gpu.utilization_percent.toFixed(0)}%</b>
                    </header>
                    <div className="telemetry-gpu-bars">
                      <label><span>计算利用率</span><Progress value={gpu.utilization_percent} tone={gpu.utilization_percent >= 95 ? 'amber' : 'blue'} /><strong>{gpu.utilization_percent.toFixed(1)}%</strong></label>
                      <label><span>显存占用</span><Progress value={gpu.memory_percent} tone={gpu.memory_percent >= 80 ? 'amber' : 'blue'} /><strong>{formatMemoryMb(gpu.memory_used_mb)} / {formatMemoryMb(gpu.memory_total_mb)}</strong></label>
                    </div>
                    <div className="telemetry-gpu-facts">
                      <span><Thermometer size={13}/><b>{gpu.temperature_c.toFixed(0)}°C</b> 温度</span>
                      <span><Zap size={13}/><b>{gpu.power_draw_w.toFixed(1)} W</b> / {gpu.power_limit_w.toFixed(0)} W</span>
                      <span><Activity size={13}/><b>{gpu.processes.length}</b> 个计算进程</span>
                    </div>
                    {gpu.processes.length ? <div className="telemetry-process-list">{gpu.processes.slice(0, 6).map((process) => <div key={`${gpu.uuid}-${process.pid}`}><code>{process.name}</code><span>PID {process.pid}</span><strong>{process.memory_used_mb === null ? '显存未知' : `${process.memory_used_mb.toFixed(0)} MB`}</strong></div>)}</div> : <div className="telemetry-process-empty">当前未发现GPU计算进程</div>}
                  </article>
                ))}
              </div>
            </div>
          ) : <div className="resource-monitor-empty"><Server size={24}/><strong>GPU实时采集不可用</strong><span>{telemetry.error || '当前主机没有可读取的nvidia-smi数据。请检查NVIDIA驱动和API服务账户权限。'}</span></div>}
        </section>
        <section className="panel cost-trend">
          <div className="panel-header"><div><h2><Gauge size={17}/>24小时利用趋势</h2><p>实线为GPU利用率，虚线为显存占用</p></div><Button variant="ghost" onClick={() => setShowCost(true)}>口径说明</Button></div>
          {telemetryHistory.length >= 2 ? <div className="telemetry-chart-wrap">
            <AreaChart primaryValues={telemetryUtilization} secondaryValues={telemetryMemory} labels={telemetryLabels} maxValue={100} ariaLabel="最近24小时GPU利用率和显存占用趋势" />
            <div className="telemetry-chart-legend"><span className="gpu-line">GPU利用率 <strong>{telemetryUtilization[telemetryUtilization.length - 1].toFixed(1)}%</strong></span><span className="memory-line">显存占用 <strong>{telemetryMemory[telemetryMemory.length - 1].toFixed(1)}%</strong></span><small>{telemetryHistory.length} 个有效采样点</small></div>
          </div> : <div className="resource-monitor-empty telemetry-sampling"><Activity size={24}/><strong>真实时序采样中</strong><span>至少需要2个有效采样点后才绘制曲线。后台每 {telemetry.collection_interval_seconds.toFixed(0)} 秒采样一次，不会使用演示数据补线。</span></div>}
          <div className="telemetry-capacity-grid">
            <div><Activity size={15}/><span>运行中<strong>{telemetryQueue.platform_active}</strong><small>训练 {telemetryQueue.training_running} · 工作流 {telemetryQueue.workflow_running} · 告警 {telemetryQueue.alarm_running}</small></span></div>
            <div><Gauge size={15}/><span>排队中<strong>{telemetryQueue.platform_queued}</strong><small>当前仅统计待执行训练任务</small></span></div>
            <div><Cpu size={15}/><span>4GB任务槽位<strong>{telemetrySummary.estimated_4gb_job_slots}</strong><small>预留2GB后按剩余显存保守估算</small></span></div>
            <div><Activity size={15}/><span>GPU进程<strong>{telemetrySummary.process_count}</strong><small>来源为nvidia-smi计算进程列表</small></span></div>
          </div>
          <div className={`telemetry-freshness ${telemetry.status}`}><span>{telemetryStatusLabel[telemetry.status]}</span><strong>{formatSampleTime(telemetry.sampled_at)}</strong><small>超过 {Math.round(telemetry.stale_after_seconds)} 秒未更新将标记过期</small></div>
        </section>
      </div>

      <section className="panel resource-table">
        <Toolbar><strong>计算节点</strong><Status tone="gray">{resourcesApi.data.total} 个节点</Status></Toolbar>
        {resourcesApi.loading ? <InlineState loading /> : <div className="table-scroll"><table><thead><tr><th>节点</th><th>类型/区域</th><th>GPU</th><th>GPU利用率</th><th>显存</th><th>工作负载</th><th>状态</th><th>操作</th></tr></thead><tbody>{resourcesApi.data.items.map((row) => <tr key={row.id} onClick={() => setSelectedId(row.id)} className={`clickable-row ${row.id === selected?.id ? 'selected-row' : ''}`}><td><div className="name-cell"><span className="server-icon"><Server size={16} /></span><p><strong>{row.name}</strong><small>{row.id}</small></p></div></td><td>{row.type}<small className="block">{row.region}</small></td><td>{row.gpu}</td><td><div className="table-progress"><Progress value={row.utilization} tone={row.utilization > 80 ? 'amber' : 'blue'} /><span>{row.utilization}%</span></div></td><td>{row.memory}</td><td>{row.workload}</td><td><Status tone={row.status === '健康' ? 'green' : row.status === '待接入' ? 'amber' : 'red'}>{row.status}</Status></td><td onClick={(event)=>event.stopPropagation()}><div className="row-actions"><Button variant="ghost" icon={resourceDetailBusyId===row.id?<RefreshCw className="spin" size={14}/>:<Eye size={14}/>} title={resourceDetailBusyId===row.id?'正在读取资源详情':'查看资源详情'} aria-label={`查看 ${row.name}`} disabled={resourceDetailBusyId===row.id} onClick={()=>void openResourceDetail(row)}/><Button variant="ghost" icon={<Pencil size={14}/>} title="编辑资源台账" aria-label={`编辑 ${row.name}`} onClick={()=>openResourceEdit(row)}/><Button variant="ghost" icon={<Trash2 size={14}/>} title="删除资源台账" aria-label={`删除 ${row.name}`} disabled={resourceBusy} onClick={()=>void deleteResource(row)}/></div></td></tr>)}{!resourcesApi.data.items.length ? <tr><td colSpan={8}><div className="resource-table-empty"><Server size={18}/><span><strong>尚未登记计算资源</strong><small>点击“登记资源”建立台账；接入监控采集器前不会显示伪造的健康和利用率。</small></span></div></td></tr> : null}</tbody></table></div>}
      </section>

      {showCleanup ? (
        <Modal
          title="存储优化"
          description={optimizationMode === 'cleanup' ? '清理无业务引用且超过保留期的派生产物' : '合并内容完全一致的历史工作流图片，路径与业务记录保持不变'}
          onClose={() => !optimizationBusy && setShowCleanup(false)}
          footer={<><Button onClick={() => setShowCleanup(false)} disabled={optimizationBusy}>取消</Button>{optimizationMode === 'cleanup' ? cleanupPlan ? <Button variant="danger" icon={<Trash2 size={15} />} disabled={cleanupBusy || cleanupPlan.candidate_count === 0 || hashConfirmation !== confirmationSuffix} onClick={() => void executeCleanup()}>{cleanupBusy ? '执行中…' : '执行已确认的清理'}</Button> : <Button variant="primary" icon={<FileSearch size={15} />} disabled={cleanupBusy} onClick={() => void previewCleanup()}>{cleanupBusy ? '扫描中…' : '生成清理预演'}</Button> : dedupPlan ? <Button variant="primary" icon={<ShieldCheck size={15}/>} disabled={dedupBusy || dedupPlan.candidate_count === 0 || dedupHashConfirmation !== dedupConfirmationSuffix} onClick={() => void executeDedup()}>{dedupBusy ? '执行中…' : '执行已确认的去重'}</Button> : <Button variant="primary" icon={<FileSearch size={15}/>} disabled={dedupBusy} onClick={() => void previewDedup()}>{dedupBusy ? '正在计算文件哈希…' : '扫描重复证据'}</Button>}</>}
        >
          <div className="storage-cleanup-modal">
            <Segmented items={['无引用清理','历史证据去重']} active={optimizationMode === 'cleanup' ? '无引用清理' : '历史证据去重'} onChange={(label) => { if (!optimizationBusy) switchOptimizationMode(label) }}/>
            {optimizationMode === 'cleanup' ? <>
              <div className="storage-safety-note"><ShieldCheck size={19} /><div><strong>业务引用优先保护</strong><span>模型、数据集版本、运行记录和告警证据只要仍被数据库引用，就不会进入可删除清单；国标运行目录仅监控，不参与自动清理。</span></div></div>
              {!cleanupPlan ? <div className="storage-policy-form"><label>最短保留天数<input type="number" min={1} max={3650} value={retentionDays} onChange={(event) => setRetentionDays(Math.max(1, Number(event.target.value) || 1))} /><small>无引用对象也必须超过该天数</small></label><label>孤立文件保护小时<input type="number" min={1} max={720} value={orphanGraceHours} onChange={(event) => setOrphanGraceHours(Math.max(1, Number(event.target.value) || 1))} /><small>用于防止刚产生、尚未来得及入库的文件被删除</small></label></div> : <><div className="cleanup-summary"><div><span>可清理</span><strong>{cleanupPlan.candidate_count} 项</strong></div><div><span>预计释放</span><strong>{formatBytes(cleanupPlan.candidate_bytes)}</strong></div><div><span>受保护</span><strong>{cleanupPlan.protected_count} 项</strong></div></div><div className="cleanup-item-table"><table><thead><tr><th>对象</th><th>类别</th><th>大小</th><th>状态</th><th>原因</th></tr></thead><tbody>{previewItems.map((item) => <tr key={`${item.category}:${item.relative_path}`}><td><code>{item.relative_path}</code></td><td>{categoryLabels[item.category] ?? item.category}</td><td>{formatBytes(item.bytes)}</td><td><Status tone={item.deletable ? 'amber' : 'green'}>{item.deletable ? '可清理' : '受保护'}</Status></td><td>{item.reason}</td></tr>)}</tbody></table>{cleanupPlan.items.length > previewItems.length ? <small>清单较大，页面仅展示前 {previewItems.length} 项；执行仍以完整预演哈希为准。</small> : null}</div>{cleanupPlan.candidate_count ? <label className="cleanup-confirm">输入计划哈希末 8 位 <code>{confirmationSuffix}</code> 确认<input value={hashConfirmation} maxLength={8} onChange={(event) => setHashConfirmation(event.target.value.trim().toLowerCase())} placeholder="输入 8 位哈希" /></label> : <div className="cleanup-empty">当前没有超过保留期且无业务引用的可清理对象。</div>}</>}
              {cleanupError ? <div className="form-error">{cleanupError}</div> : null}
            </> : <>
              <div className="storage-safety-note dedup"><ShieldCheck size={19}/><div><strong>不删除证据，不改变访问地址</strong><span>只处理工作流JPEG图片；先按大小筛选，再逐文件计算SHA-256。执行时为每组重复内容保留一份物理数据，所有运行目录、图片URL和审计记录保持不变；预演后发生变化的文件会自动跳过。</span></div></div>
              {!dedupPlan && storageApi.data.dedup_runs?.length ? <section className="dedup-run-history"><header><div><strong>去重审计记录</strong><small>预演与执行分开记录，已执行项展示实际结果</small></div><span>最近 {Math.min(5, storageApi.data.dedup_runs.length)} 条</span></header><div>{storageApi.data.dedup_runs.slice(0,5).map((run) => { const executed = run.status === '已执行'; return <article key={run.id}><p><strong>{run.id}</strong><small>{run.executed_at ?? run.created_at}</small></p><Status tone={executed ? 'green' : run.status === '已失效' ? 'red' : run.status === '执行中' ? 'amber' : 'gray'}>{run.status}</Status><span><small>{executed ? '实际合并' : '候选路径'}</small><strong>{executed ? (run.result.deduplicated_files ?? 0).toLocaleString() : run.candidate_file_count.toLocaleString()}</strong></span><span><small>{executed ? '实际释放' : '预计释放'}</small><strong>{formatBytes(executed ? run.result.released_bytes ?? 0 : run.candidate_bytes)}</strong></span><span><small>安全跳过</small><strong>{executed ? run.result.skipped?.length ?? 0 : '-'}</strong></span></article> })}</div></section> : null}
              {!dedupPlan ? <div className="dedup-scope"><div><span>扫描范围</span><strong>工作流历史图片</strong><small>不扫描模型、数据集、训练、评测或国标目录</small></div><div><span>判定标准</span><strong>SHA-256 完全一致</strong><small>文件名相同或画面相似都不会合并</small></div><div><span>执行方式</span><strong>分片硬链接替换</strong><small>每个物理基准最多 900 条，任一组失败会恢复原路径</small></div>{latestDedup ? <div><span>最近一次</span><strong>{latestDedup.status}</strong><small>{latestDedup.id} · 预计 {formatBytes(latestDedup.candidate_bytes)}</small></div> : null}</div> : <><div className="cleanup-summary dedup-summary"><div><span>扫描图片</span><strong>{dedupPlan.scanned_file_count.toLocaleString()}</strong></div><div><span>重复物理对象</span><strong>{dedupPlan.candidate_count.toLocaleString()} 组</strong></div><div><span>保持可访问路径</span><strong>{dedupPlan.candidate_file_count.toLocaleString()} 个</strong></div><div><span>预计释放</span><strong>{formatBytes(dedupPlan.candidate_bytes)}</strong></div></div><div className="cleanup-item-table dedup-item-table"><table><thead><tr><th>保留基准</th><th>合并路径</th><th>路径数</th><th>可释放</th><th>内容哈希</th></tr></thead><tbody>{dedupPlan.items.map((item)=><tr key={`${item.sha256}:${item.duplicate_paths[0]}`}><td><code>{item.canonical_path}</code></td><td><code>{item.duplicate_paths[0]}</code>{item.duplicate_paths.length>1?<small>另有 {item.duplicate_paths.length-1} 个同inode路径</small>:null}</td><td>{item.logical_file_count}</td><td>{formatBytes(item.bytes)}</td><td><code>{item.sha256.slice(0,12)}</code></td></tr>)}</tbody></table>{dedupPlan.items_truncated?<small>完整计划共 {dedupPlan.candidate_count.toLocaleString()} 组，页面仅展示前 {dedupPlan.item_preview_count} 组；执行仍以服务端完整计划和哈希为准。</small>:null}</div>{dedupPlan.candidate_count?<label className="cleanup-confirm dedup-confirm">输入计划哈希末 8 位 <code>{dedupConfirmationSuffix}</code> 确认<input value={dedupHashConfirmation} maxLength={8} onChange={(event)=>setDedupHashConfirmation(event.target.value.trim().toLowerCase())} placeholder="输入 8 位哈希"/><small>确认后只合并内容完全一致且预演后未变化的文件。</small></label>:<div className="cleanup-empty">当前工作流历史图片没有可释放的重复物理内容。</div>}</>}
              {dedupError ? <div className="form-error">{dedupError}</div> : null}
            </>}
          </div>
        </Modal>
      ) : null}

      {showResourceDetail && resourceDetail ? <Modal title="资源详情" description={`${resourceDetail.name} · ${resourceDetail.id}`} onClose={() => setShowResourceDetail(false)} footer={<><Button onClick={() => setShowResourceDetail(false)}>关闭</Button><Button variant="primary" icon={<Pencil size={14}/>} onClick={() => { setShowResourceDetail(false); openResourceEdit(resourceDetail) }}>编辑台账</Button></>}><div className="resource-detail-grid"><dl><div><dt>资源名称</dt><dd>{resourceDetail.name}</dd></div><div><dt>资源类型</dt><dd>{resourceDetail.type}</dd></div><div><dt>区域</dt><dd>{resourceDetail.region}</dd></div><div><dt>GPU</dt><dd>{resourceDetail.gpu}</dd></div><div><dt>显存</dt><dd>{resourceDetail.memory}</dd></div><div><dt>监控状态</dt><dd>{resourceDetail.status}</dd></div><div><dt>GPU利用率</dt><dd>{resourceDetail.utilization}%</dd></div><div><dt>工作负载</dt><dd>{resourceDetail.workload}</dd></div><div><dt>登记时间</dt><dd>{resourceDetail.created_at ? new Date(resourceDetail.created_at).toLocaleString('zh-CN', {hour12:false}) : '未记录'}</dd></div><div><dt>最近更新</dt><dd>{resourceDetail.updated_at ? new Date(resourceDetail.updated_at).toLocaleString('zh-CN', {hour12:false}) : '未记录'}</dd></div></dl><div className="resource-detail-note"><ShieldCheck size={18}/><span><strong>台账与监控指标分离</strong><small>名称、类型、区域和硬件说明可人工维护；健康状态、利用率和工作负载只能由监控采集器上报。</small></span></div></div></Modal> : null}

      {showResourceCreate || showResourceEdit ? <Modal title={showResourceEdit ? '编辑资源台账' : '登记计算资源'} description={showResourceEdit ? '只修改资源身份信息，运行指标继续由监控采集' : '登记后状态为“待接入”，不会伪造健康和利用率'} onClose={() => !resourceBusy && (setShowResourceCreate(false), setShowResourceEdit(false))} footer={<><Button disabled={resourceBusy} onClick={() => { setShowResourceCreate(false); setShowResourceEdit(false) }}>取消</Button><Button variant="primary" disabled={resourceBusy} onClick={() => void saveResource()}>{resourceBusy ? '保存中…' : '保存资源'}</Button></>}><div className="modal-form two resource-edit-form"><label className="span-two">资源名称<input value={resourceDraft.name} onChange={(event)=>setResourceDraft({...resourceDraft,name:event.target.value})} placeholder="例如：火情推理节点-01"/></label><label>资源类型<select value={resourceDraft.type} onChange={(event)=>setResourceDraft({...resourceDraft,type:event.target.value})}><option>GPU节点</option><option>边缘计算节点</option><option>CPU节点</option><option>对象存储</option><option>消息队列</option></select></label><label>区域<input value={resourceDraft.region} onChange={(event)=>setResourceDraft({...resourceDraft,region:event.target.value})} placeholder="例如：本地机房A区"/></label><label>GPU说明<input value={resourceDraft.gpu} onChange={(event)=>setResourceDraft({...resourceDraft,gpu:event.target.value})} placeholder="例如：NVIDIA T4 × 1"/></label><label>显存/内存说明<input value={resourceDraft.memory} onChange={(event)=>setResourceDraft({...resourceDraft,memory:event.target.value})} placeholder="例如：16 GB"/></label></div></Modal> : null}

      {showCost ? <Modal title="监控口径说明" description="实时采集、容量估算与资源台账的边界" onClose={() => setShowCost(false)} footer={<Button variant="primary" onClick={() => setShowCost(false)}>完成</Button>}><div className="resource-cost-detail"><div className="billing-warning"><CircleDollarSign size={18} /><div><strong>监控数据不等于计费账单</strong><span>当前指标来自本机nvidia-smi和平台任务队列，不生成金额。接入云账单、FinOps或内部单价后才能核算费用。</span></div></div><section><h3>实时监控</h3><dl><div><dt>采集源</dt><dd>{telemetry.source}</dd></div><div><dt>采集状态</dt><dd>{telemetryStatusLabel[telemetry.status]}</dd></div><div><dt>采样时间</dt><dd>{formatSampleTime(telemetry.sampled_at)}</dd></div><div><dt>采集周期 / 过期阈值</dt><dd>{telemetry.collection_interval_seconds.toFixed(0)}秒 / {telemetry.stale_after_seconds.toFixed(0)}秒</dd></div><div><dt>GPU / 平均利用率</dt><dd>{telemetrySummary.gpu_count} 张 / {telemetryReady ? `${(telemetrySummary.average_utilization_percent ?? 0).toFixed(1)}%` : '--'}</dd></div><div><dt>显存</dt><dd>{telemetryReady ? `${formatMemoryMb(telemetrySummary.memory_used_mb)} / ${formatMemoryMb(telemetrySummary.memory_total_mb)}` : '--'}</dd></div><div><dt>最高温度 / 功耗</dt><dd>{telemetryReady ? `${(telemetrySummary.maximum_temperature_c ?? 0).toFixed(0)}°C / ${(telemetrySummary.power_draw_w ?? 0).toFixed(1)} W` : '--'}</dd></div><div><dt>GPU进程</dt><dd>{telemetrySummary.process_count} 个</dd></div></dl></section><section><h3>容量估算</h3><dl><div><dt>预留显存</dt><dd>2 GB</dd></div><div><dt>单任务估算</dt><dd>4 GB</dd></div><div><dt>预计可新增槽位</dt><dd>{telemetrySummary.estimated_4gb_job_slots} 个</dd></div><div><dt>平台运行 / 排队</dt><dd>{telemetryQueue.platform_active} / {telemetryQueue.platform_queued}</dd></div></dl></section>{selected ? <section><h3>当前选中台账</h3><dl><div><dt>节点</dt><dd>{selected.name}</dd></div><div><dt>类型 / 区域</dt><dd>{selected.type} / {selected.region}</dd></div><div><dt>硬件说明</dt><dd>{selected.gpu} / {selected.memory}</dd></div><div><dt>台账状态</dt><dd>{selected.status}</dd></div></dl></section> : null}</div></Modal> : null}
    </div>
  )
}
