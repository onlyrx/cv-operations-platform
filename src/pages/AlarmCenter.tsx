import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, BellOff, BellRing, CheckCircle2, Clock3, Flame, Gauge, Radio, RefreshCw, Search, ShieldAlert, TimerReset, XCircle } from 'lucide-react'
import { apiRequest, useApi } from '../api/client'
import type { AlarmRecord, AlarmTaskRecord, ListResponse } from '../api/types'
import { Button, InlineState, Metric, Modal, Notice, PageHeader, Segmented, Status, Toolbar } from '../components/Primitives'
import { AuthenticatedImage } from '../components/AuthenticatedImage'

type AlarmView = 'all' | 'pending' | 'suppressed' | 'breached' | 'recovered' | 'closed'
type AlarmSummary = {
  all:number; pending:number; high:number; suppressed:number; recovered:number; breached:number; closed:number
  raw_occurrences_24h:number; delivered_24h:number; suppressed_24h:number; suppression_rate_24h:number; returned:number
}
type AlarmListResponse = ListResponse<AlarmRecord> & { summary?: AlarmSummary }
type AlarmRuleListResponse = ListResponse<AlarmTaskRecord> & {
  summary?: {enabled_tasks:number;silenced_tasks:number;raw_occurrences_24h:number;suppressed_24h:number}
}

const empty: AlarmListResponse = { items: [], total: 0 }
const emptyRules: AlarmRuleListResponse = { items: [], total: 0 }
const viewOptions: Array<{key:AlarmView;label:string}> = [
  { key: 'all', label: '全部' },
  { key: 'pending', label: '待处理' },
  { key: 'breached', label: 'SLA 超时' },
  { key: 'suppressed', label: '已抑制' },
  { key: 'recovered', label: '信号已恢复' },
  { key: 'closed', label: '已闭环' },
]

function tone(level: string): 'red' | 'amber' | 'blue' {
  return level === '高' ? 'red' : level === '中' ? 'amber' : 'blue'
}

function runtimeState(item: AlarmRecord) {
  if (item.suppression_state === 'silenced') return { label: '静默留痕', tone: 'amber' as const }
  if (item.suppression_state === 'rate_limited') return { label: '限流留痕', tone: 'amber' as const }
  if (item.sla_status === 'breached') return { label: 'SLA 超时', tone: 'red' as const }
  if (item.signal_state === 'recovered') return { label: '信号已恢复', tone: 'green' as const }
  return { label: item.state, tone: item.state === '已闭环' ? 'green' as const : item.state === '待研判' ? 'amber' as const : 'blue' as const }
}

function slaText(item: AlarmRecord) {
  if (item.sla_status === 'not_applicable') return '不计入响应时限'
  if (item.sla_status === 'met') return '已按时确认'
  if (item.sla_status === 'breached') {
    const seconds = Math.abs(Number(item.sla_remaining_seconds ?? 0))
    return `已超时 ${Math.max(1, Math.ceil(seconds / 60))} 分钟`
  }
  if (item.sla_status === 'pending') return `剩余 ${Math.max(1, Math.ceil(Number(item.sla_remaining_seconds ?? 0) / 60))} 分钟`
  return '旧数据未设置'
}

export default function AlarmCenter() {
  const [view, setView] = useState<AlarmView>('pending')
  const alarmsApi = useApi<AlarmListResponse>(`/api/alarms?limit=100&view=${view}`, empty)
  const rulesApi = useApi<AlarmRuleListResponse>('/api/alarms/rules', emptyRules)
  const [selectedId, setSelectedId] = useState('')
  const [query, setQuery] = useState('')
  const [busy, setBusy] = useState('')
  const [refreshing, setRefreshing] = useState(false)
  const [newAlarmIds, setNewAlarmIds] = useState<string[]>([])
  const [lastUpdatedAt, setLastUpdatedAt] = useState('')
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')
  const [silenceTask, setSilenceTask] = useState<AlarmTaskRecord | null>(null)
  const [silenceDuration, setSilenceDuration] = useState(30)
  const [silenceReason, setSilenceReason] = useState('')
  const refreshInFlight = useRef(false)
  const highlightTimer = useRef<number | null>(null)

  useEffect(() => {
    if (!selectedId && alarmsApi.data.items.length) setSelectedId(alarmsApi.data.items[0].id)
  }, [alarmsApi.data.items, selectedId])

  useEffect(() => () => {
    if (highlightTimer.current) window.clearTimeout(highlightTimer.current)
  }, [])

  const rows = useMemo(() => alarmsApi.data.items.filter((item) => {
    const text = `${item.id} ${item.type} ${item.place} ${item.task_name ?? ''} ${item.camera_name ?? ''} ${item.device_code ?? ''} ${item.channel_code ?? ''}`.toLowerCase()
    return text.includes(query.trim().toLowerCase())
  }), [alarmsApi.data.items, query])
  const selected = alarmsApi.data.items.find((item) => item.id === selectedId) ?? rows[0]
  const summary = alarmsApi.data.summary

  const flash = (message: string, nextTone: 'success' | 'error' = 'success') => {
    setNotice(message); setNoticeTone(nextTone); window.setTimeout(() => setNotice(''), 2800)
  }

  const refreshQuietly = useCallback(async (announce = false) => {
    if (refreshInFlight.current) return
    refreshInFlight.current = true
    if (announce) setRefreshing(true)
    try {
      const [next, nextRules] = await Promise.all([
        apiRequest<AlarmListResponse>(`/api/alarms?limit=100&view=${view}`),
        apiRequest<AlarmRuleListResponse>('/api/alarms/rules'),
      ])
      alarmsApi.setData((current) => {
        const known = new Set(current.items.map((item) => item.id))
        const inserted = next.items.filter((item) => !known.has(item.id)).map((item) => item.id)
        if (inserted.length) {
          setNewAlarmIds(inserted)
          if (highlightTimer.current) window.clearTimeout(highlightTimer.current)
          highlightTimer.current = window.setTimeout(() => setNewAlarmIds([]), 3200)
        }
        return next
      })
      rulesApi.setData(nextRules)
      setLastUpdatedAt(new Date().toLocaleTimeString('zh-CN', { hour12: false }))
      if (announce) flash(`告警已更新，当前视图 ${next.total} 条`)
    } catch (reason) {
      if (announce) flash(reason instanceof Error ? reason.message : '告警刷新失败', 'error')
    } finally {
      refreshInFlight.current = false
      setRefreshing(false)
    }
  }, [alarmsApi.setData, rulesApi.setData, view])

  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refreshQuietly(false)
    }, 3000)
    return () => window.clearInterval(timer)
  }, [refreshQuietly])

  const transition = async (action: 'confirm' | 'reject') => {
    if (!selected) return
    setBusy(action)
    try {
      const result = await apiRequest<AlarmRecord>(`/api/events/${selected.id}/transition`, { method: 'POST', body: JSON.stringify({ action, note: action === 'reject' ? '告警中心人工判定为误报' : '告警中心确认告警有效，转入事件派单' }) })
      await refreshQuietly(false)
      flash(`${result.id} 已更新为“${result.state}”`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '告警状态更新失败', 'error')
    } finally { setBusy('') }
  }

  const submitSilence = async () => {
    if (!silenceTask) return
    if (!silenceReason.trim()) return flash('请填写静默原因', 'error')
    setBusy(`${silenceTask.id}:silence`)
    try {
      await apiRequest(`/api/alarm-tasks/${silenceTask.id}/actions`, { method: 'POST', body: JSON.stringify({ action: 'silence', duration_minutes: silenceDuration, reason: silenceReason.trim() }) })
      setSilenceTask(null); setSilenceReason('')
      await refreshQuietly(false)
      flash(`${silenceTask.name} 已静默 ${silenceDuration} 分钟`)
    } catch (reason) { flash(reason instanceof Error ? reason.message : '静默失败', 'error') } finally { setBusy('') }
  }

  const unsilence = async (task: AlarmTaskRecord) => {
    setBusy(`${task.id}:unsilence`)
    try {
      await apiRequest(`/api/alarm-tasks/${task.id}/actions`, { method: 'POST', body: JSON.stringify({ action: 'unsilence' }) })
      await refreshQuietly(false)
      flash(`${task.name} 已恢复告警通知`)
    } catch (reason) { flash(reason instanceof Error ? reason.message : '解除静默失败', 'error') } finally { setBusy('') }
  }

  const openSilence = (task: AlarmTaskRecord) => {
    setSilenceTask(task); setSilenceDuration(30); setSilenceReason('')
  }

  const selectedTask = selected?.task_id ? rulesApi.data.items.find((task) => task.id === selected.task_id) : undefined
  const selectedRuntime = selected ? runtimeState(selected) : null

  return <div className="page alarm-page">
    <Notice message={notice} tone={noticeTone}/>
    <PageHeader title="告警中心" description="机器命中、规则抑制、信号恢复与人工响应分层展示" actions={<div className="alarm-live-actions"><span className="alarm-live-status"><Radio size={14}/>自动更新{lastUpdatedAt ? ` · ${lastUpdatedAt}` : ''}</span><Button title="只更新告警数据，不刷新页面" icon={<RefreshCw className={refreshing ? 'spin' : ''} size={15}/>} disabled={refreshing} onClick={() => void refreshQuietly(true)}>{refreshing ? '更新中…' : '立即更新'}</Button></div>}/>
    <section className="metrics-grid five alarm-runtime-metrics">
      <Metric label="24 小时原始命中" value={String(summary?.raw_occurrences_24h ?? 0)} delta="每次模型命中均留痕" detail={`正常投递 ${summary?.delivered_24h ?? 0} 条`}/>
      <Metric label="待处理" value={String(summary?.pending ?? 0)} delta="需要运营响应" detail={`高等级 ${summary?.high ?? 0} 条`} tone="amber"/>
      <Metric label="SLA 超时" value={String(summary?.breached ?? 0)} delta="未在时限内确认" detail="优先处理" tone="red"/>
      <Metric label="已抑制" value={String(summary?.suppressed ?? 0)} delta={`24小时抑制 ${summary?.suppression_rate_24h ?? 0}%`} detail="证据仍保留" tone="blue"/>
      <Metric label="信号已恢复" value={String(summary?.recovered ?? 0)} delta="机器侧已无新命中" detail="不自动关闭事件" tone="green"/>
    </section>

    <section className="panel alarm-rule-board">
      <header><div><Gauge size={18}/><span><strong>告警规则运行效果</strong><small>最近 24 小时 · {rulesApi.data.summary?.enabled_tasks ?? 0} 个任务运行 · {rulesApi.data.summary?.silenced_tasks ?? 0} 个任务静默</small></span></div><Status tone={rulesApi.data.summary?.silenced_tasks ? 'amber' : 'green'}>{rulesApi.data.summary?.silenced_tasks ? '存在静默任务' : '通知正常'}</Status></header>
      {rulesApi.loading ? <InlineState loading/> : rulesApi.error ? <InlineState error={rulesApi.error} problem={rulesApi.problem} onRetry={() => void rulesApi.reload()}/> : rulesApi.data.items.length ? <div className="alarm-rule-list">{rulesApi.data.items.map((task) => <article key={task.id} className={task.rule.is_silenced ? 'silenced' : ''}>
        <span className="alarm-rule-icon">{task.rule.is_silenced ? <BellOff size={17}/> : <BellRing size={17}/>}</span>
        <p><strong>{task.name}</strong><small>{task.camera_name || task.camera_id} · {task.device_code || '—'} / {task.channel_code || '—'}</small></p>
        <div className="alarm-rule-contract"><span>{Math.round(task.rule.incident_merge_window_seconds / 60)} 分钟合并</span><span>{Math.round(task.rule.alert_window_seconds / 60)} 分钟最多 {task.rule.max_alerts_per_window} 条</span><span>SLA {task.rule.alert_sla_minutes} 分钟</span></div>
        <div className="alarm-rule-effect"><strong>{task.effect_24h?.raw_occurrences ?? 0}</strong><small>命中</small><strong>{task.effect_24h?.suppressed ?? 0}</strong><small>抑制</small><strong>{task.effect_24h?.open_events ?? 0}</strong><small>待办</small></div>
        {task.rule.is_silenced ? <Button icon={<BellRing size={14}/>} disabled={!!busy} onClick={() => void unsilence(task)}>解除静默</Button> : <Button icon={<BellOff size={14}/>} disabled={!!busy} onClick={() => openSilence(task)}>临时静默</Button>}
      </article>)}</div> : <div className="alarm-rule-empty">尚未创建视频告警任务</div>}
    </section>

    <div className="alarm-layout">
      <section className="panel alarm-table-panel">
        <Toolbar onRefresh={() => refreshQuietly(true)} refreshing={refreshing}><Segmented items={viewOptions.map((item) => item.label)} active={viewOptions.find((item) => item.key === view)?.label ?? '全部'} onChange={(label) => setView(viewOptions.find((item) => item.label === label)?.key ?? 'all')}/><div className="inner-search"><Search size={14}/><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索告警、任务、设备或通道编码"/></div><span className="alarm-window-note">当前视图 {alarmsApi.data.total} 条</span></Toolbar>
        {alarmsApi.loading ? <InlineState loading/> : alarmsApi.error ? <InlineState error={alarmsApi.error} problem={alarmsApi.problem} onRetry={() => void alarmsApi.reload()}/> : rows.length ? <div className="table-scroll"><table><thead><tr><th>告警</th><th>任务 / 设备通道</th><th>等级</th><th>置信度</th><th>运行状态</th><th>最近命中</th></tr></thead><tbody>{rows.map((item) => { const state = runtimeState(item); return <tr key={item.id} className={`clickable-row ${selected?.id === item.id ? 'selected-row' : ''} ${newAlarmIds.includes(item.id) ? 'alarm-row-new' : ''}`} onClick={() => setSelectedId(item.id)}><td><strong>{item.type}</strong>{newAlarmIds.includes(item.id) ? <em className="new-alarm-label">新告警</em> : null}<small className="block">{item.id} · 累计命中 {item.occurrence_count ?? 1} 次</small></td><td>{item.task_name || item.camera_name || item.camera_id}<small className="block">{item.device_code || '—'} / {item.channel_code || '—'}</small></td><td><Status tone={tone(item.level)}>{item.level}</Status></td><td><strong>{(item.confidence * 100).toFixed(1)}%</strong></td><td><Status tone={state.tone}>{state.label}</Status><small className="block">{slaText(item)}</small></td><td>{new Date(item.last_detected_at || item.detected_at).toLocaleString('zh-CN', { hour12: false })}</td></tr>})}</tbody></table></div> : <div className="production-empty"><ShieldAlert size={34}/><h2>当前视图没有告警</h2><p>切换其他状态可查看已抑制、已恢复或已闭环记录。</p></div>}
      </section>
      <aside className="panel alarm-inspector">
        {selected ? <><div className="alarm-detail-head"><span className={selected.level === '高' ? 'high' : ''}><Flame size={20}/></span><div><h2>{selected.type}</h2><p>{selected.id} · {selectedRuntime?.label}</p></div></div>
          <div className="alarm-evidence">{selected.evidence_available ? <AuthenticatedImage src={selected.evidence_uri} alt={`${selected.type} 告警证据`}/> : <div><AlertTriangle size={26}/><strong>{selected.evidence_uri ? '历史证据文件已缺失' : '暂无证据图片'}</strong><span>{selected.evidence_uri ? '事件记录仍保留，但原图片文件已不在存储中。' : '新工作流运行会自动保留带框图。'}</span></div>}</div>
          {selected.suppression_state !== 'normal' ? <div className="alarm-suppression-note"><BellOff size={16}/><span><strong>{selected.suppression_state === 'silenced' ? '静默期间命中' : '超过通知频率上限'}</strong><small>{selected.suppression_reason || '本条只保留证据，不进入待处理数量'}</small></span></div> : null}
          {selected.signal_state === 'recovered' ? <div className="alarm-recovery-note"><TimerReset size={16}/><span><strong>机器信号已恢复</strong><small>{selected.recovered_at ? new Date(selected.recovered_at).toLocaleString('zh-CN', {hour12:false}) : '已连续一段时间没有新命中'}；人工事件仍需完成研判。</small></span></div> : null}
          <dl className="alarm-facts"><div><dt>告警任务</dt><dd>{selected.task_name || '历史告警未关联任务'}</dd></div><div><dt>设备通道</dt><dd>{selected.device_code || '—'} / {selected.channel_code || '—'}</dd></div><div><dt>视频点位</dt><dd>{selected.camera_name || selected.camera_id}</dd></div><div><dt>累计命中</dt><dd>{selected.occurrence_count ?? 1} 次</dd></div><div><dt>模型版本</dt><dd>{selected.model_version}</dd></div><div><dt>工作流</dt><dd>{selected.workflow_version}</dd></div><div><dt>识别置信度</dt><dd>{(selected.confidence * 100).toFixed(2)}%</dd></div><div><dt>响应时限</dt><dd className={selected.sla_status === 'breached' ? 'danger-text' : ''}>{slaText(selected)}</dd></div></dl>
          {selected.vlm_result ? <details className="alarm-json"><summary>查看识别返回信息</summary><pre>{selected.vlm_result}</pre></details> : null}
          {selectedTask ? <div className="alarm-task-control"><Clock3 size={15}/><span><strong>{selectedTask.rule.is_silenced ? `静默至 ${new Date(selectedTask.rule.silenced_until).toLocaleString('zh-CN',{hour12:false})}` : `${Math.round(selectedTask.rule.alert_window_seconds / 60)} 分钟最多通知 ${selectedTask.rule.max_alerts_per_window} 条`}</strong><small>{selectedTask.rule.is_silenced ? selectedTask.rule.silence_reason : `同类事件合并 ${Math.round(selectedTask.rule.incident_merge_window_seconds / 60)} 分钟 · SLA ${selectedTask.rule.alert_sla_minutes} 分钟`}</small></span>{selectedTask.rule.is_silenced ? <Button icon={<BellRing size={14}/>} disabled={!!busy} onClick={() => void unsilence(selectedTask)}>解除</Button> : <Button icon={<BellOff size={14}/>} disabled={!!busy} onClick={() => openSilence(selectedTask)}>静默</Button>}</div> : null}
          {selected.suppression_state === 'normal' && selected.state === '待研判' ? <div className="alarm-actions"><Button variant="danger" icon={<XCircle size={15}/>} disabled={!!busy} onClick={() => void transition('reject')}>{busy === 'reject' ? '处理中…' : '判定误报'}</Button><Button variant="primary" icon={<CheckCircle2 size={15}/>} disabled={!!busy} onClick={() => void transition('confirm')}>{busy === 'confirm' ? '处理中…' : '确认有效，进入派单'}</Button></div> : selected.state === '待派单' ? <div className="alarm-next-step"><CheckCircle2 size={16}/><span>告警已确认有效，请到“事件研判”选择处置团队和处置人。</span></div> : null}</> : <div className="production-empty"><ShieldAlert size={30}/><h2>选择一条告警</h2></div>}
      </aside>
    </div>
    {silenceTask ? <Modal title="临时静默告警任务" description={`${silenceTask.name} · 静默期间的模型命中仍会保存证据`} onClose={() => !busy && setSilenceTask(null)} footer={<><Button disabled={!!busy} onClick={() => setSilenceTask(null)}>取消</Button><Button variant="primary" icon={<BellOff size={15}/>} disabled={!!busy || !silenceReason.trim()} onClick={() => void submitSilence()}>{busy ? '正在保存…' : '确认静默'}</Button></>}><div className="modal-form two alarm-silence-form"><label>静默时长（分钟）<select value={silenceDuration} onChange={(event) => setSilenceDuration(Number(event.target.value))}><option value={15}>15 分钟</option><option value={30}>30 分钟</option><option value={60}>1 小时</option><option value={240}>4 小时</option><option value={1440}>24 小时</option></select></label><label className="span-two">静默原因<textarea rows={3} value={silenceReason} onChange={(event) => setSilenceReason(event.target.value)} placeholder="例如：现场计划内动火测试，值班负责人已知悉"/></label></div></Modal> : null}
  </div>
}
