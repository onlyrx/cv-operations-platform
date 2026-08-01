import { useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, CalendarClock, Camera, CheckCircle2, ClipboardCheck, ClipboardList, Clock3, ExternalLink, GitMerge, ImageIcon, MapPinCheck, Play, Plus, RefreshCw, Search, ShieldCheck, Trash2, Upload, UserCheck } from 'lucide-react'
import { apiRequest, useApi } from '../api/client'
import type { EventAttachment, EventMigrationPlan, EventMigrationRun, EventRecord, ListResponse, OnCallHandoverReport, OnCallShiftListResponse, OnCallShiftRecord, WorkOrderSyncRecord } from '../api/types'
import { Button, InlineState, Metric, Modal, Notice, PageHeader, Segmented, Status } from '../components/Primitives'
import { useConfirmDialog } from '../components/ConfirmDialogProvider'
import { AuthenticatedImage } from '../components/AuthenticatedImage'
import { useAuth } from '../auth/AuthContext'

const emptyEvents: ListResponse<EventRecord> = { items: [], total: 0 }
const emptyMigrations: ListResponse<EventMigrationRun> = { items: [], total: 0 }
const emptyOnCall: OnCallShiftListResponse = { items: [], total: 0, active: [], next: null, available_users: [], server_time: '' }
const emptyHandover: OnCallHandoverReport = {
  generated_at: '', window_start: '', window_end: '', window_hours: 24,
  summary: { shift_count: 0, active_shift_count: 0, events_touched: 0, open_events: 0, overdue_events: 0, escalated_events: 0, closed_events: 0, unassigned_events: 0, average_resolution_minutes: null },
  shifts: [], handover_items: [], handover_total: 0,
}
type EventListResponse = ListResponse<EventRecord> & {
  summary?: { pending: number; processing: number; closed: number; rejected: number; returned: number; operation_overdue: number; escalated: number }
}
const flowStates = ['待研判', '待派单', '待接单', '处置中', '待复核', '已闭环']

const filterMap: Record<string, string> = {
  全部事件: '',
  待研判: '待研判',
  待派单: '待派单',
  待接单: '待接单',
  处置中: '处置中',
  待复核: '待复核',
  已闭环: '已闭环',
}

const actionCopy: Record<string, string> = {
  confirm: '确认告警有效',
  confirm_and_dispatch: '确认并派单',
  reject: '判定误报并回流难例',
  dispatch: '创建处置工单',
  accept: '责任人确认接单',
  arrive: '责任人反馈到场',
  upload_attachment: '上传现场证据',
  reassign: '重新派单',
  resolve: '提交处置结果',
  close: '复核通过并闭环',
  reopen: '重新打开事件',
}
const externalSyncTone = (status: WorkOrderSyncRecord['status']): 'green'|'amber'|'red'|'gray' =>
  status === 'delivered' ? 'green' : status === 'failed' ? 'red' : status === 'cancelled' ? 'gray' : 'amber'

const formatJsonOutput = (value: string) => {
  try {
    return JSON.stringify(JSON.parse(value), null, 2)
  } catch {
    return value
  }
}

type DialogAction = 'dispatch' | 'reassign' | 'arrive' | 'resolve' | 'close'

export default function EventCenter() {
  const confirm = useConfirmDialog()
  const { session } = useAuth()
  const canManageEvent = Boolean(session?.permissions.includes('*') || session?.permissions.includes('event.manage'))
  const [filter, setFilter] = useState('全部事件')
  const [query, setQuery] = useState('')
  const path = useMemo(() => {
    const params = new URLSearchParams()
    params.set('limit', '100')
    if (filterMap[filter]) params.set('state', filterMap[filter])
    if (query.trim()) params.set('q', query.trim())
    return `/api/events?${params}`
  }, [filter, query])
  const { data, loading, error, problem, reload } = useApi<EventListResponse>(path, emptyEvents)
  const isUnfiltered = filter === '全部事件' && !query.trim()
  const allEvents = useApi<EventListResponse>(isUnfiltered ? null : '/api/events?limit=1', emptyEvents)
  const onCallApi = useApi<OnCallShiftListResponse>('/api/on-call-shifts', emptyOnCall)
  const migrationsApi = useApi<ListResponse<EventMigrationRun>>('/api/events/migrations', emptyMigrations)
  const [selectedId, setSelectedId] = useState('')
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')
  const [checkedIds, setCheckedIds] = useState<string[]>([])
  const [batching, setBatching] = useState(false)
  const [busy, setBusy] = useState(false)
  const [uploading, setUploading] = useState(false)
  const attachmentInputRef = useRef<HTMLInputElement>(null)
  const [previewAttachment, setPreviewAttachment] = useState<EventAttachment | null>(null)
  const [syncBusy, setSyncBusy] = useState('')
  const [dialogAction, setDialogAction] = useState<DialogAction | ''>('')
  const [assigneeUserId, setAssigneeUserId] = useState('')
  const [actionNote, setActionNote] = useState('')
  const [showOnCall, setShowOnCall] = useState(false)
  const [showHandover, setShowHandover] = useState(false)
  const [handoverHours, setHandoverHours] = useState(24)
  const handoverApi = useApi<OnCallHandoverReport>(showHandover ? `/api/on-call-shifts/handover?hours=${handoverHours}` : null, emptyHandover)
  const [editingShiftId, setEditingShiftId] = useState('')
  const [shiftBusy, setShiftBusy] = useState(false)
  const [shiftFeedback, setShiftFeedback] = useState('')
  const localDateTime = (date: Date) => new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
  const newShiftForm = () => ({
    team_name: '', user_id: '', backup_user_id: '',
    starts_at: localDateTime(new Date()), ends_at: localDateTime(new Date(Date.now() + 8 * 60 * 60 * 1000)), note: '',
  })
  const [shiftForm, setShiftForm] = useState(newShiftForm)
  const [showMigration, setShowMigration] = useState(false)
  const [migrationPlan, setMigrationPlan] = useState<EventMigrationPlan | null>(null)
  const [migrationWindowMinutes, setMigrationWindowMinutes] = useState(5)
  const [migrationHash, setMigrationHash] = useState('')
  const [migrationBusy, setMigrationBusy] = useState(false)
  const [migrationError, setMigrationError] = useState('')

  useEffect(() => {
    if (!data.items.some((item) => item.id === selectedId)) setSelectedId(data.items[0]?.id ?? '')
  }, [data.items, selectedId])

  const selected = data.items.find((item) => item.id === selectedId) ?? data.items[0]
  const metricData = isUnfiltered ? data : allEvents.data
  const total = metricData.total
  const pending = metricData.summary?.pending ?? metricData.items.filter((item) => item.state === '待研判').length
  const processing = metricData.summary?.processing ?? metricData.items.filter((item) => ['待接单','处置中','待复核'].includes(item.state)).length
  const closed = metricData.summary?.closed ?? metricData.items.filter((item) => item.state === '已闭环').length
  const rejected = metricData.summary?.rejected ?? metricData.items.filter((item) => item.state === '已驳回').length
  const valid = total - rejected
  const closeRate = valid ? closed / valid * 100 : 0
  const activeAssignees = useMemo(() => {
    const options = onCallApi.data.active.flatMap((shift) => [
      { user_id: shift.user_id, name: shift.user_name, team_name: shift.team_name, role: '主值班', shift_id: shift.id },
      ...(shift.backup_user_id ? [{ user_id: shift.backup_user_id, name: shift.backup_user_name || shift.backup_user_id, team_name: shift.team_name, role: '备班', shift_id: shift.id }] : []),
    ])
    return options.filter((item, index) => options.findIndex((candidate) => candidate.user_id === item.user_id) === index)
  }, [onCallApi.data.active])
  const reassignmentCandidates = useMemo(
    () => activeAssignees.filter((item) => item.user_id !== selected?.assignee_user_id),
    [activeAssignees, selected?.assignee_user_id],
  )

  const flash = (message: string, tone: 'success' | 'error' = 'success') => {
    setNotice(message)
    setNoticeTone(tone)
    window.setTimeout(() => setNotice(''), 2400)
  }

  const transition = async (action: string, note = '运营台人工操作', assignment?: {assignee_user_id:string}) => {
    if (!selected) return false
    setBusy(true)
    try {
      const updated = await apiRequest<EventRecord>(`/api/events/${selected.id}/transition`, { method: 'POST', body: JSON.stringify({ action, note, ...assignment }) })
      await Promise.all([reload(), allEvents.reload()])
      flash(`事件已更新为“${updated.state}”${updated.work_order_id ? `，工单 ${updated.work_order_id}` : ''}`)
      return true
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '状态更新失败', 'error')
      return false
    } finally { setBusy(false) }
  }

  const uploadAttachments = async (files: FileList | null) => {
    if (!selected || !files?.length) return
    if (files.length > 6) return flash('每次最多上传 6 张现场照片', 'error')
    const form = new FormData()
    Array.from(files).forEach((file) => form.append('files', file))
    form.append('caption', '事件处置现场证据')
    setUploading(true)
    try {
      const result = await apiRequest<{items:EventAttachment[];uploaded:number;duplicates:number}>(`/api/events/${selected.id}/attachments`, { method:'POST', body:form })
      await reload({ silent:true })
      flash(result.duplicates ? `现场照片已核验：新增 ${result.uploaded} 张，重复 ${result.duplicates} 张` : `已上传 ${result.uploaded} 张现场照片`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '现场照片上传失败', 'error')
    } finally {
      setUploading(false)
      if (attachmentInputRef.current) attachmentInputRef.current.value = ''
    }
  }

  const retryExternalWorkOrder = async (sync: WorkOrderSyncRecord) => {
    setSyncBusy(sync.id)
    try {
      const result = await apiRequest<WorkOrderSyncRecord>(`/api/events/${selected?.id || sync.event_id}/work-order-syncs/${sync.id}/retry`, { method: 'POST' })
      await reload({ silent: true })
      flash(result.status === 'delivered' ? `外部工单已同步${result.remote_ticket_id ? `：${result.remote_ticket_id}` : ''}` : `同步未完成：${result.error || result.status_label}`, result.status === 'delivered' ? 'success' : 'error')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '外部工单同步失败', 'error')
    } finally {
      setSyncBusy('')
    }
  }

  const openActionDialog = (action: DialogAction) => {
    setDialogAction(action)
    setActionNote(action === 'dispatch' ? '请尽快确认接单，到场核验并反馈处置结果' : action === 'arrive' ? '已到达告警点位，正在核验现场情况' : '')
    if (action === 'dispatch') {
      setAssigneeUserId(activeAssignees[0]?.user_id ?? '')
    } else if (action === 'reassign') {
      setAssigneeUserId(reassignmentCandidates[0]?.user_id ?? '')
    }
  }

  const submitDialog = async () => {
    if (!dialogAction) return
    if (['dispatch','reassign'].includes(dialogAction) && !assigneeUserId) return flash('当前没有可派单的值班账号，请先配置班次', 'error')
    if (dialogAction === 'reassign' && !actionNote.trim()) return flash('请填写重新派单原因，便于交接和审计', 'error')
    if (['arrive','resolve','close'].includes(dialogAction) && !actionNote.trim()) return flash(dialogAction === 'arrive' ? '请填写到场位置和初步情况' : dialogAction === 'resolve' ? '请填写实际处置结果' : '请填写复核意见', 'error')
    const assignment = ['dispatch','reassign'].includes(dialogAction) ? { assignee_user_id: assigneeUserId } : undefined
    const ok = await transition(dialogAction, actionNote.trim(), assignment)
    if (ok) setDialogAction('')
  }

  const batchReview = async () => {
    const pendingIds = checkedIds.length ? checkedIds : data.items.filter((item) => item.state === '待研判').map((item) => item.id)
    if (!pendingIds.length) return flash('当前范围没有待研判事件', 'error')
    if (!await confirm({title:'批量确认有效事件',message:`将 ${pendingIds.length} 条待研判事件判定为有效。确认后进入“待派单”，不会自动指定处置人。`,confirmLabel:'确认研判',tone:'warning'})) return
    setBatching(true)
    try {
      const result = await apiRequest<{succeeded:EventRecord[];failed:Array<{id:string;error:string}>}>('/api/events/batch-transition', { method:'POST', body:JSON.stringify({ event_ids:pendingIds, action:'confirm', note:'事件中心一键确认有效' }) })
      setCheckedIds([])
      await Promise.all([reload(), allEvents.reload()])
      flash(`研判完成：成功 ${result.succeeded.length} 条${result.failed.length ? `，失败 ${result.failed.length} 条` : ''}`, result.failed.length ? 'error' : 'success')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '批量研判失败', 'error') }
    finally { setBatching(false) }
  }

  const deleteEvent = async () => {
    if (!selected || !await confirm({title:'删除事件记录',message:`将删除事件 ${selected.id}；仅已驳回或已闭环事件允许删除。`,confirmLabel:'确认删除',tone:'danger'})) return
    try {
      await apiRequest(`/api/events/${selected.id}`, { method:'DELETE' })
      setSelectedId('')
      await Promise.all([reload(), allEvents.reload()])
      flash('事件已删除')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '删除事件失败', 'error') }
  }

  const openMigration = () => {
    setMigrationPlan(null)
    setMigrationHash('')
    setMigrationError('')
    setShowMigration(true)
  }

  const previewMigration = async () => {
    setMigrationBusy(true)
    setMigrationError('')
    try {
      const plan = await apiRequest<EventMigrationPlan>('/api/events/migrations/preview', {
        method: 'POST',
        body: JSON.stringify({ window_seconds: Math.round(migrationWindowMinutes * 60) }),
      })
      setMigrationPlan(plan)
      setMigrationHash('')
      await migrationsApi.reload()
    } catch (reason) {
      setMigrationError(reason instanceof Error ? reason.message : '生成历史事件治理预演失败')
    } finally {
      setMigrationBusy(false)
    }
  }

  const executeMigration = async () => {
    if (!migrationPlan || migrationHash !== migrationPlan.plan_hash.slice(-8)) return
    setMigrationBusy(true)
    setMigrationError('')
    try {
      await apiRequest(`/api/events/migrations/${migrationPlan.id}/execute`, {
        method: 'POST', body: JSON.stringify({ plan_hash: migrationPlan.plan_hash }),
      })
      setShowMigration(false)
      setMigrationPlan(null)
      setMigrationHash('')
      await Promise.all([reload(), allEvents.reload(), migrationsApi.reload()])
      flash('历史事件治理完成：原始记录与证据均已保留，列表已按主事件重新统计')
    } catch (reason) {
      setMigrationError(reason instanceof Error ? reason.message : '执行历史事件治理失败')
    } finally {
      setMigrationBusy(false)
    }
  }

  const resetShiftForm = () => {
    setEditingShiftId('')
    setShiftForm({ ...newShiftForm(), user_id: onCallApi.data.available_users[0]?.id ?? '' })
  }

  const openOnCall = () => {
    resetShiftForm()
    setShiftFeedback('')
    setShowOnCall(true)
  }

  const openHandoverEvent = (eventId: string) => {
    setFilter('全部事件')
    setQuery(eventId)
    setSelectedId(eventId)
    setShowHandover(false)
  }

  const editShift = (shift: OnCallShiftRecord) => {
    setEditingShiftId(shift.id)
    setShiftForm({
      team_name: shift.team_name,
      user_id: shift.user_id,
      backup_user_id: shift.backup_user_id,
      starts_at: localDateTime(new Date(shift.starts_at)),
      ends_at: localDateTime(new Date(shift.ends_at)),
      note: shift.note,
    })
  }

  const saveShift = async () => {
    if (!shiftForm.team_name.trim() || !shiftForm.user_id || !shiftForm.starts_at || !shiftForm.ends_at) return flash('请完整填写团队、主值班人和班次时间', 'error')
    setShiftBusy(true)
    try {
      await apiRequest(editingShiftId ? `/api/on-call-shifts/${editingShiftId}` : '/api/on-call-shifts', {
        method: editingShiftId ? 'PATCH' : 'POST',
        body: JSON.stringify({ ...shiftForm, team_name: shiftForm.team_name.trim(), note: shiftForm.note.trim() }),
      })
      await onCallApi.reload()
      resetShiftForm()
      setShiftFeedback(editingShiftId ? '值班班次已更新' : '值班班次已创建')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '保存值班班次失败', 'error') }
    finally { setShiftBusy(false) }
  }

  const cancelShift = async (shift: OnCallShiftRecord) => {
    if (!await confirm({title:'取消值班班次',message:`将取消 ${shift.team_name} 的该班次，取消后不能继续用于派单。`,confirmLabel:'确认取消',tone:'warning'})) return
    setShiftBusy(true)
    try {
      await apiRequest(`/api/on-call-shifts/${shift.id}`, { method:'PATCH', body:JSON.stringify({ status:'已取消' }) })
      await onCallApi.reload()
      if (editingShiftId === shift.id) resetShiftForm()
      setShiftFeedback('班次已取消')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '取消班次失败', 'error') }
    finally { setShiftBusy(false) }
  }

  const deleteShift = async (shift: OnCallShiftRecord) => {
    if (!await confirm({title:'删除值班班次',message:`将删除班次 ${shift.id}，此操作不可恢复。`,confirmLabel:'确认删除',tone:'danger'})) return
    setShiftBusy(true)
    try {
      await apiRequest(`/api/on-call-shifts/${shift.id}`, { method:'DELETE' })
      await onCallApi.reload()
      if (editingShiftId === shift.id) resetShiftForm()
      setShiftFeedback('班次已删除')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '删除班次失败', 'error') }
    finally { setShiftBusy(false) }
  }

  const formatRemaining = (seconds: number | null | undefined) => {
    if (seconds == null) return '未设置截止时间'
    const absolute = Math.abs(seconds)
    const minutes = Math.max(1, Math.ceil(absolute / 60))
    return seconds < 0 ? `已超时 ${minutes} 分钟` : `剩余 ${minutes} 分钟`
  }

  const renderActions = () => {
    if (!selected) return null
    if (!canManageEvent) return <div className="event-assignment-wait"><ShieldCheck size={16}/><span>当前账号为事件只读权限</span></div>
    const isAssignee = session?.user.id === selected.assignee_user_id
    const canResolve = isAssignee || session?.user.role === '平台管理员'
    const canReassign = reassignmentCandidates.length > 0
    if (selected.state === '待研判') return <><Button variant="danger" disabled={busy} onClick={() => void transition('reject', '人工判定为误报，回流难例数据集')}>驳回并回流难例</Button><Button variant="primary" disabled={busy} onClick={() => void transition('confirm', '人工确认告警有效，进入待派单')}>确认有效</Button></>
    if (selected.state === '待派单') return <Button className="full-width" variant="primary" icon={<UserCheck size={15}/>} onClick={() => openActionDialog('dispatch')}>选择人员并派单</Button>
    if (selected.state === '待接单') return <><div className="event-assignment-wait"><Clock3 size={16}/><span>{isAssignee?'该工单已派给你，请确认接单':'等待责任人确认接单'}</span></div>{isAssignee?<Button variant="primary" icon={<UserCheck size={15}/>} disabled={busy} onClick={() => void transition('accept', '处置人已确认接单')}>确认接单</Button>:null}{canReassign?<Button disabled={busy} onClick={() => openActionDialog('reassign')}>重新派单</Button>:null}</>
    if (selected.state === '处置中') return <>
      {!selected.arrived_at && isAssignee ? <Button variant="primary" icon={<MapPinCheck size={15}/>} disabled={busy} onClick={() => openActionDialog('arrive')}>反馈到场</Button> : null}
      {selected.arrived_at && canResolve ? <Button icon={<Upload size={15}/>} disabled={uploading} onClick={() => attachmentInputRef.current?.click()}>{uploading?'上传中…':'上传现场照片'}</Button> : null}
      {canResolve ? <Button variant={selected.disposition_evidence_ready?'primary':'secondary'} disabled={busy||!selected.arrived_at||!selected.disposition_evidence_ready} title={!selected.arrived_at?'请先由责任人反馈到场':!selected.disposition_evidence_ready?'请先上传至少一张本轮现场照片':'填写现场处置结果'} onClick={() => openActionDialog('resolve')}>提交处置结果</Button> : <div className="event-assignment-wait"><Clock3 size={16}/><span>由 {selected.assignee || '责任人'} 现场处置中</span></div>}
      {canReassign?<Button disabled={busy||uploading} onClick={() => openActionDialog('reassign')}>重新派单</Button>:null}
    </>
    if (selected.state === '待复核') return session?.user.id === selected.assignee_user_id ? <div className="event-assignment-wait"><ShieldCheck size={16}/><span>处置人与复核人必须分离，请等待其他研判人员复核</span></div> : <Button className="full-width" variant="primary" onClick={() => openActionDialog('close')}>复核并闭环</Button>
    return <Button className="full-width" disabled={busy} onClick={() => void transition('reopen', '运营人员重新打开事件')}>重新打开事件</Button>
  }

  const currentFlowIndex = selected?.state === '已驳回' ? -1 : Math.max(0, flowStates.indexOf(selected?.state ?? ''))

  return <div className="page events-page">
    <Notice message={notice} tone={noticeTone} />
    <PageHeader title="事件研判" description="有效告警在这里完成派单、接单、现场处置、复核和闭环；每一步记录责任人与意见" actions={<><Button icon={<ClipboardList size={16}/>} onClick={()=>setShowHandover(true)}>交接班</Button><Button icon={<CalendarClock size={16}/>} disabled={onCallApi.loading} onClick={openOnCall}>{canManageEvent?'值班配置':'查看班表'}</Button>{canManageEvent?<><Button icon={<GitMerge size={16}/>} onClick={openMigration}>历史事件治理</Button><Button variant="primary" icon={<ClipboardCheck size={16}/>} disabled={batching} onClick={() => void batchReview()}>{batching?'研判中…':`一键确认有效${checkedIds.length?`（${checkedIds.length}）`:''}`}</Button></>:null}</>} />
    {error ? <InlineState error={error} problem={problem} onRetry={() => void reload()} /> : null}
    <section className="event-purpose"><div><strong>告警中心</strong><span>实时接收模型信号，判断有效或误报</span></div><i>→</i><div className="active"><strong>事件研判</strong><span>明确派给谁、如何处置、谁来复核</span></div><p>同一条记录贯穿全流程，不重复建数据。</p></section>
    <section className={`on-call-strip ${onCallApi.loading?'loading':onCallApi.data.active.length ? 'active' : 'empty'}`}><CalendarClock size={20}/><div><strong>{onCallApi.loading?'正在读取值班状态…':onCallApi.data.active.length ? '当前值班正常' : '当前无人值班'}</strong><span>{onCallApi.loading?'班次数据返回后即可查看或派单':onCallApi.data.active.length ? onCallApi.data.active.map(shift=>`${shift.team_name}：${shift.user_name}${shift.backup_user_name?`（备 ${shift.backup_user_name}）`:''}`).join('；') : onCallApi.data.next ? `下一班 ${new Date(onCallApi.data.next.starts_at).toLocaleString('zh-CN')} 开始` : '请先配置当前或未来班次，未值班人员不能接收派单'}</span></div><Button disabled={onCallApi.loading} onClick={openOnCall}>{onCallApi.data.active.length?'查看班表':'立即排班'}</Button></section>
    <section className="metrics-grid four"><Metric label="事件总数" value={String(total)} delta={`有效 ${valid}`} detail={`驳回 ${rejected}`}/><Metric label="待研判" value={String(pending)} delta="SLA 10m" detail="人工队列" tone="amber"/><Metric label="处置中" value={String(processing)} delta={`超时 ${metricData.summary?.operation_overdue ?? 0}`} detail={`已升级 ${metricData.summary?.escalated ?? 0}`} tone="purple"/><Metric label="闭环率" value={`${closeRate.toFixed(1)}%`} delta={`闭环 ${closed}`} detail="按有效事件" tone="green"/></section>
    {!loading && !data.items.length ? <section className="production-empty"><AlertTriangle size={34}/><h2>{query || filter !== '全部事件' ? '当前筛选没有事件' : '尚未产生业务事件'}</h2><p>{query || filter !== '全部事件' ? '请调整状态筛选或搜索条件。' : '工作流发布并产生真实检测结果后，事件会进入研判、派单和处置流程。'}</p></section> : <div className="event-layout">
      <section className="panel event-table"><div className="events-filter"><Segmented items={Object.keys(filterMap)} active={filter} onChange={setFilter}/>{canManageEvent?<div className="event-selection"><label><input type="checkbox" checked={data.items.filter(item=>item.state==='待研判').length>0 && data.items.filter(item=>item.state==='待研判').every(item=>checkedIds.includes(item.id))} onChange={(event)=>setCheckedIds(event.target.checked?data.items.filter(item=>item.state==='待研判').map(item=>item.id):[])}/>全选待研判</label><span>已选 {checkedIds.length}</span></div>:null}<div className="inner-search"><Search size={15}/><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索事件或点位"/></div></div>{loading ? <InlineState loading /> : <table><thead><tr>{canManageEvent?<th className="check-column"/>:null}<th>事件</th><th>发生位置</th><th>发现时间</th><th>置信度</th><th>等级</th><th>状态</th></tr></thead><tbody>{data.items.map((row,i)=><tr key={row.id} onClick={() => setSelectedId(row.id)} className={`clickable-row ${row.id === selected?.id ? 'selected-row' : ''}`}>{canManageEvent?<td className="check-column"><input type="checkbox" disabled={row.state!=='待研判'} checked={checkedIds.includes(row.id)} onClick={event=>event.stopPropagation()} onChange={event=>setCheckedIds(event.target.checked?[...checkedIds,row.id]:checkedIds.filter(id=>id!==row.id))}/></td>:null}<td><div className="name-cell"><span className={`event-icon ei-${i % 5}`}><AlertTriangle size={16}/></span><p><strong>{row.type}</strong><small>{row.id}</small></p></div></td><td title={row.place}>{row.place}</td><td title={new Date(row.detected_at).toLocaleString('zh-CN')}>{new Date(row.detected_at).toLocaleTimeString('zh-CN', {hour12:false})}</td><td>{Math.round(row.confidence*100)}%</td><td><Status tone={row.level==='高'?'red':row.level==='中'?'amber':'gray'}>{row.level}风险</Status></td><td><Status tone={row.state==='已闭环'?'green':row.state==='已驳回'?'gray':'blue'}>{row.state}</Status></td></tr>)}</tbody></table>}</section>
      {selected ? <aside className="panel event-detail">{selected.evidence_available ? <div className="event-image"><AuthenticatedImage src={selected.evidence_uri} alt="事件证据"/><div className="evidence-box"><span>{selected.type} {selected.confidence.toFixed(2)}</span></div><a href={selected.evidence_uri} target="_blank" rel="noreferrer" title="打开事件证据" aria-label="打开事件证据"><Play size={17}/></a><small>真实事件证据</small></div> : <div className="event-evidence-empty"><AlertTriangle size={28}/><strong>{selected.evidence_uri ? '历史证据文件已缺失' : '该事件未附带证据'}</strong></div>}
        <div className="event-detail-head"><div><Status tone={selected.level==='高'?'red':selected.level==='中'?'amber':'gray'}>{selected.level}风险</Status><h2>{selected.type}</h2><p>{selected.id} · {new Date(selected.detected_at).toLocaleString('zh-CN')}</p></div>{canManageEvent&&['已闭环','已驳回'].includes(selected.state)?<Button variant="ghost" icon={<Trash2 size={15}/>} title="删除事件" onClick={()=>void deleteEvent()}/>:null}</div>
        <div className="event-flow-track" aria-label="事件闭环进度">{flowStates.map((item,index)=><div key={item} className={`${index<currentFlowIndex?'done ':''}${index===currentFlowIndex?'active':''}`}><i>{index<currentFlowIndex?<CheckCircle2 size={13}/>:index+1}</i><span>{item}</span></div>)}</div>
        <dl><div><dt>发生位置</dt><dd>{selected.place}</dd></div><div><dt>检测模型</dt><dd>{selected.model_version || '—'}</dd></div><div><dt>工作流</dt><dd>{selected.workflow_version || '—'}</dd></div><div><dt>连续命中</dt><dd>{selected.occurrence_count ?? 1} 次</dd></div><div><dt>发生区间</dt><dd>{selected.first_detected_at && selected.last_detected_at ? `${new Date(selected.first_detected_at).toLocaleTimeString('zh-CN',{hour12:false})} 至 ${new Date(selected.last_detected_at).toLocaleTimeString('zh-CN',{hour12:false})}` : '单次命中'}</dd></div><div><dt>处置团队</dt><dd>{selected.assignee_team || '尚未派单'}</dd></div><div><dt>处置人</dt><dd>{selected.assignee || '尚未指定'}</dd></div><div><dt>接单状态</dt><dd>{selected.accepted_at ? `已接单 · ${new Date(selected.accepted_at).toLocaleString('zh-CN',{hour12:false})}` : selected.state === '待接单' ? '等待确认' : selected.work_order_id ? '历史工单未记录' : '尚未派单'}</dd></div><div><dt>工单编号</dt><dd>{selected.work_order_id || '尚未创建'}</dd></div><div className="event-vlm-row"><dt>VLM复核</dt><dd>{selected.vlm_result ? <details className="event-vlm-json"><summary>查看原始 JSON</summary><pre>{formatJsonOutput(selected.vlm_result)}</pre></details> : '未启用'}</dd></div></dl>
        {selected.operation_sla ? <div className={`event-operation-sla ${selected.operation_sla.status}`}><Clock3 size={18}/><div><strong>{selected.operation_sla.label} · {formatRemaining(selected.operation_sla.remaining_seconds)}</strong><span>{selected.operation_sla.deadline_at ? `截止 ${new Date(selected.operation_sla.deadline_at).toLocaleString('zh-CN')}` : '完成当前步骤后自动进入下一阶段计时'}{selected.operation_sla.escalation_level ? ` · 已升级 L${selected.operation_sla.escalation_level}` : ''}</span></div><Status tone={['breached','escalated'].includes(selected.operation_sla.status)?'red':selected.operation_sla.status==='complete'?'green':'amber'}>{selected.operation_sla.status==='escalated'?'已升级':selected.operation_sla.status==='breached'?'已超时':selected.operation_sla.status==='complete'?'已完成':'计时中'}</Status></div> : null}
        {selected.work_order_id ? <div className="review-success"><CheckCircle2 size={22}/><div><strong>{selected.assignee_team} · {selected.assignee}</strong><small>{selected.work_order_id} · {selected.state}{selected.reviewer ? ` · 复核人 ${selected.reviewer}` : ''}</small></div></div> : null}
        {selected.work_order_id ? <section className="event-site-evidence">
          <header><div><Camera size={16}/><p><strong>到场与处置证据</strong><span>本轮有效 {selected.valid_attachment_count ?? 0} 张 · 历史共 {selected.attachment_count ?? 0} 张</span></p></div><Status tone={selected.disposition_evidence_ready?'green':selected.arrived_at?'amber':'gray'}>{selected.disposition_evidence_ready?'证据齐全':selected.arrived_at?'等待照片':'等待到场'}</Status></header>
          <div className={`event-arrival-state ${selected.arrived_at?'complete':'pending'}`}><MapPinCheck size={17}/><div><strong>{selected.arrived_at?`已到场 · ${new Date(selected.arrived_at).toLocaleString('zh-CN',{hour12:false})}`:'责任人尚未反馈到场'}</strong><span>{selected.arrival_note || (selected.state==='待接单'?'接单后由责任人反馈实际到场情况':'到场反馈需包含位置与初步核验结果')}</span></div></div>
          {selected.attachments?.length ? <div className="event-attachment-grid">{selected.attachments.map(attachment=><button type="button" key={attachment.id} className={!attachment.available?'missing':''} onClick={()=>attachment.available&&setPreviewAttachment(attachment)} disabled={!attachment.available}><span>{attachment.available?<AuthenticatedImage src={attachment.download_uri} alt={attachment.caption||attachment.filename}/>:<ImageIcon size={24}/>}</span><p><strong title={attachment.filename}>{attachment.filename}</strong><small>{attachment.available?`${attachment.uploaded_by_name} · ${new Date(attachment.created_at).toLocaleString('zh-CN',{hour12:false})}`:'文件已缺失，不能用于复核'}</small></p><Status tone={attachment.available&&selected.arrived_at&&attachment.created_at>=selected.arrived_at?'green':attachment.available?'gray':'red'}>{attachment.available&&selected.arrived_at&&attachment.created_at>=selected.arrived_at?'本轮证据':attachment.available?'历史证据':'文件缺失'}</Status></button>)}</div>:<div className="event-attachment-empty"><ImageIcon size={22}/><div><strong>还没有现场照片</strong><span>{selected.arrived_at?'上传到场后的 JPG、PNG 或 WebP 图片，单张不超过 10MB。':'责任人反馈到场后才能上传本轮处置证据。'}</span></div></div>}
        </section> : null}
        {selected.external_work_orders?.length ? <section className="event-external-work-orders"><header><ClipboardList size={16}/><div><strong>外部工单同步</strong><span>{selected.external_work_orders.length} 条请求证据</span></div></header><div>{selected.external_work_orders.map(sync=><article key={sync.id} className={sync.status}><i/><div><strong>{sync.operation_label}</strong><span>{sync.connector_name} · {new Date(sync.created_at).toLocaleString('zh-CN',{hour12:false})}</span><small>{sync.remote_ticket_id ? `外部单号 ${sync.remote_ticket_id}` : sync.error || '等待外部系统返回单号'}</small></div><aside><Status tone={externalSyncTone(sync.status)}>{sync.status_label}</Status>{sync.remote_ticket_url?<a href={sync.remote_ticket_url} target="_blank" rel="noreferrer" title="打开外部工单" aria-label="打开外部工单"><ExternalLink size={14}/></a>:null}{canManageEvent&&sync.status!=='delivered'&&sync.status!=='sending'?<Button variant="ghost" icon={<RefreshCw size={13}/>} disabled={Boolean(syncBusy)} onClick={()=>void retryExternalWorkOrder(sync)}>{sync.status==='pending'?'同步':'重试'}</Button>:null}</aside></article>)}</div></section> : selected.work_order_id ? <div className="event-external-empty"><ClipboardList size={18}/><div><strong>仅创建了平台内部工单</strong><span>系统管理尚未启用第三方工单连接器。</span></div></div> : null}
        <input ref={attachmentInputRef} className="event-attachment-input" type="file" accept="image/jpeg,image/png,image/webp" multiple onChange={event=>void uploadAttachments(event.target.files)}/>
        <div className="review-actions">{renderActions()}</div>
        <section className="event-timeline"><h3><Clock3 size={15}/>流转记录</h3>{selected.timeline?.length ? selected.timeline.map((item,index)=><div key={`${item.created_at}-${index}`}><i/><p><strong>{actionCopy[item.action] ?? item.action}</strong><span>{item.actor} · {new Date(item.created_at).toLocaleString('zh-CN', {hour12:false})}</span><small>{String(item.details.note || '')}{item.details.assignee ? ` · ${item.details.assignee_team}/${item.details.assignee}` : ''}</small></p></div>) : <p className="timeline-empty">当前只有系统创建记录，后续操作会自动写入时间线。</p>}</section>
      </aside> : null}
    </div>}
    {showHandover ? <Modal title="值班交接报表" description="汇总班次处置表现和仍需接班人员跟进的事件" onClose={()=>setShowHandover(false)} footer={<Button onClick={()=>setShowHandover(false)}>关闭</Button>}>
      <div className="on-call-handover">
        <header className="handover-toolbar"><div><strong>统计范围</strong><span>{handoverApi.data.generated_at ? `生成于 ${new Date(handoverApi.data.generated_at).toLocaleString('zh-CN',{hour12:false})}` : '正在生成交接快照'}</span></div><Segmented items={['8 小时','24 小时','72 小时']} active={`${handoverHours} 小时`} onChange={value=>setHandoverHours(Number.parseInt(value,10))}/><Button icon={<RefreshCw size={14}/>} disabled={handoverApi.loading} onClick={()=>void handoverApi.reload({silent:true})}>刷新</Button></header>
        {handoverApi.error ? <InlineState error={handoverApi.error} problem={handoverApi.problem} onRetry={()=>void handoverApi.reload()} /> : handoverApi.loading && !handoverApi.data.generated_at ? <InlineState loading/> : <>
          <section className="handover-summary" aria-label="交接汇总">
            <div><span>未结事件</span><strong>{handoverApi.data.summary.open_events}</strong><small>待接班处理</small></div>
            <div className={handoverApi.data.summary.overdue_events?'danger':''}><span>已超时</span><strong>{handoverApi.data.summary.overdue_events}</strong><small>优先处置</small></div>
            <div className={handoverApi.data.summary.escalated_events?'warning':''}><span>已升级</span><strong>{handoverApi.data.summary.escalated_events}</strong><small>已触发升级</small></div>
            <div><span>已闭环</span><strong>{handoverApi.data.summary.closed_events}</strong><small>本统计窗口</small></div>
            <div className={handoverApi.data.summary.unassigned_events?'warning':''}><span>未派单</span><strong>{handoverApi.data.summary.unassigned_events}</strong><small>需要指定责任人</small></div>
            <div><span>平均处置</span><strong>{handoverApi.data.summary.average_resolution_minutes == null ? '—' : `${handoverApi.data.summary.average_resolution_minutes} 分`}</strong><small>{handoverApi.data.summary.shift_count} 个相关班次</small></div>
          </section>
          <section className="handover-shifts"><header><div><strong>班次处置表现</strong><span>{new Date(handoverApi.data.window_start).toLocaleString('zh-CN',{hour12:false})} 至 {new Date(handoverApi.data.window_end).toLocaleString('zh-CN',{hour12:false})}</span></div><Status tone={handoverApi.data.summary.active_shift_count?'green':'amber'}>{handoverApi.data.summary.active_shift_count ? `${handoverApi.data.summary.active_shift_count} 班当值` : '当前无人值班'}</Status></header>
            {handoverApi.data.shifts.length ? <div className="handover-shift-list">{handoverApi.data.shifts.map(shift=><article key={shift.id} className={shift.is_active?'active':''}><div className="handover-shift-owner"><Status tone={shift.is_active?'green':'gray'}>{shift.is_active?'当班中':'已结束'}</Status><strong>{shift.team_name}</strong><span>{shift.user_name}{shift.backup_user_name?` · 备班 ${shift.backup_user_name}`:''}</span><small>{new Date(shift.starts_at).toLocaleString('zh-CN',{hour12:false})} 至 {new Date(shift.ends_at).toLocaleString('zh-CN',{hour12:false})}</small></div><dl><div><dt>关联</dt><dd>{shift.linked_events}</dd></div><div><dt>未结</dt><dd>{shift.open_events}</dd></div><div><dt>超时</dt><dd className={shift.overdue_events?'danger':''}>{shift.overdue_events}</dd></div><div><dt>闭环</dt><dd>{shift.closed_events}</dd></div><div><dt>平均处置</dt><dd>{shift.average_resolution_minutes == null?'—':`${shift.average_resolution_minutes} 分`}</dd></div></dl></article>)}</div> : <div className="handover-empty"><CalendarClock size={24}/><strong>统计窗口内没有相关班次</strong><span>未结事件仍会列在下方，接班前请先完成排班。</span></div>}
          </section>
          <section className="handover-events"><header><div><strong>待交接事件</strong><span>按超时、升级等级和截止时间排序</span></div><span>共 {handoverApi.data.handover_total} 条</span></header>
            {handoverApi.data.handover_items.length ? <div className="handover-event-table"><table><thead><tr><th>事件</th><th>点位</th><th>当前阶段</th><th>责任人</th><th>最后更新</th><th>操作</th></tr></thead><tbody>{handoverApi.data.handover_items.map(item=><tr key={item.id} className={item.overdue?'overdue':''}><td><strong>{item.type}</strong><small>{item.id} · {Math.round(item.confidence*100)}%</small></td><td><strong>{item.place}</strong><small>{item.camera_id}</small></td><td><Status tone={item.overdue?'red':item.escalation_level?'amber':'blue'}>{item.state}</Status><small>{item.stage_label} · {formatRemaining(item.remaining_seconds)}{item.escalation_level?` · L${item.escalation_level}`:''}</small></td><td><strong>{item.assignee||'尚未派单'}</strong><small>{item.assignee_team||item.work_order_id||'需要指定责任人'}</small></td><td>{new Date(item.updated_at).toLocaleString('zh-CN',{hour12:false})}</td><td><Button variant="ghost" onClick={()=>openHandoverEvent(item.id)}>查看并处理</Button></td></tr>)}</tbody></table></div> : <div className="handover-empty success"><CheckCircle2 size={24}/><strong>没有待交接事件</strong><span>当前所有事件均已闭环，无需接班人员继续跟进。</span></div>}
          </section>
        </>}
      </div>
    </Modal>:null}
    {showOnCall ? <Modal title={canManageEvent?'事件值班配置':'事件值班表'} description={canManageEvent?'按真实账号排班；只有当前主值班人和备班人可以接收事件工单':'只读查看当前和未来值班安排'} onClose={()=>!shiftBusy&&setShowOnCall(false)} footer={<Button disabled={shiftBusy} onClick={()=>setShowOnCall(false)}>关闭</Button>}>
      <div className="on-call-manager">
        {shiftFeedback?<div className="on-call-feedback"><CheckCircle2 size={16}/><span>{shiftFeedback}</span></div>:null}
        {canManageEvent?<section className="on-call-form"><header><div><strong>{editingShiftId?'修改班次':'新增班次'}</strong><span>同一团队或同一人员的时间不能重叠</span></div>{editingShiftId?<Button onClick={resetShiftForm}>退出编辑</Button>:null}</header><div><label>值班团队<input value={shiftForm.team_name} onChange={event=>setShiftForm({...shiftForm,team_name:event.target.value})} placeholder="例如：消防应急组"/></label><label>主值班人<select value={shiftForm.user_id} onChange={event=>setShiftForm({...shiftForm,user_id:event.target.value,backup_user_id:event.target.value===shiftForm.backup_user_id?'':shiftForm.backup_user_id})}><option value="">请选择账号</option>{onCallApi.data.available_users.map(user=><option key={user.id} value={user.id}>{user.name} · {user.org}</option>)}</select></label><label>备班人<select value={shiftForm.backup_user_id} onChange={event=>setShiftForm({...shiftForm,backup_user_id:event.target.value})}><option value="">不设置备班</option>{onCallApi.data.available_users.filter(user=>user.id!==shiftForm.user_id).map(user=><option key={user.id} value={user.id}>{user.name} · {user.org}</option>)}</select></label><label>开始时间<input type="datetime-local" value={shiftForm.starts_at} onChange={event=>setShiftForm({...shiftForm,starts_at:event.target.value})}/></label><label>结束时间<input type="datetime-local" value={shiftForm.ends_at} onChange={event=>setShiftForm({...shiftForm,ends_at:event.target.value})}/></label><label className="wide">交接说明<input value={shiftForm.note} onChange={event=>setShiftForm({...shiftForm,note:event.target.value})} placeholder="可填写值班范围或交接事项"/></label></div><Button variant="primary" icon={editingShiftId?undefined:<Plus size={15}/>} disabled={shiftBusy} onClick={()=>void saveShift()}>{shiftBusy?'保存中…':editingShiftId?'保存修改':'创建班次'}</Button></section>:null}
        <section className="on-call-list"><header><strong>当前与未来班次</strong><span>{onCallApi.loading?'读取中…':`${onCallApi.data.total} 个班次`}</span></header>{onCallApi.loading?<InlineState loading/>:onCallApi.data.items.length?<div>{onCallApi.data.items.map(shift=><article key={shift.id} className={shift.is_active?'active':''}><div><Status tone={shift.is_active?'green':shift.status==='已取消'?'gray':'blue'}>{shift.is_active?'当班中':shift.status==='已取消'?'已取消':'待开始'}</Status><strong>{shift.team_name}</strong><span>{shift.user_name}{shift.backup_user_name?` · 备班 ${shift.backup_user_name}`:''}</span><small>{new Date(shift.starts_at).toLocaleString('zh-CN')} 至 {new Date(shift.ends_at).toLocaleString('zh-CN')}</small></div>{canManageEvent?<aside>{shift.status==='已排班'?<><Button disabled={shiftBusy} onClick={()=>editShift(shift)}>编辑</Button><Button disabled={shiftBusy} onClick={()=>void cancelShift(shift)}>取消</Button></>:null}{shift.status==='已取消'||shift.state==='scheduled'?<Button variant="ghost" icon={<Trash2 size={14}/>} title="删除班次" disabled={shiftBusy} onClick={()=>void deleteShift(shift)}/>:null}</aside>:null}</article>)}</div>:<div className="on-call-empty"><CalendarClock size={28}/><strong>还没有值班班次</strong><span>{canManageEvent?'在上方建立首个班次后，事件才能受控派单。':'当前没有可查看的班次安排。'}</span></div>}</section>
      </div>
    </Modal>:null}
    {showMigration ? <Modal title="历史事件治理" description="先预演连续命中的聚合结果，再按哈希确认执行" onClose={()=>!migrationBusy&&setShowMigration(false)} footer={<><Button disabled={migrationBusy} onClick={()=>setShowMigration(false)}>取消</Button>{migrationPlan?<Button variant="primary" icon={<ShieldCheck size={15}/>} disabled={migrationBusy||migrationPlan.eligible_count===0||migrationHash!==migrationPlan.plan_hash.slice(-8)} onClick={()=>void executeMigration()}>{migrationBusy?'执行中…':'执行已确认的治理计划'}</Button>:<Button variant="primary" icon={<GitMerge size={15}/>} disabled={migrationBusy} onClick={()=>void previewMigration()}>{migrationBusy?'计算中…':'生成治理预演'}</Button>}</>}>
      <div className="event-migration-modal">
        <div className="event-migration-safety"><ShieldCheck size={20}/><div><strong>不删除任何历史记录</strong><span>只处理从未生成命中明细的“待研判”旧事件。每条旧记录会保留原 ID、状态、模型结果和证据，并可从旧 ID 追到主事件。</span></div></div>
        {!migrationPlan?<><label className="event-window-field">连续命中合并间隔（分钟）<input type="number" min={0.5} max={1440} step={0.5} value={migrationWindowMinutes} onChange={event=>setMigrationWindowMinutes(Math.max(.5,Math.min(1440,Number(event.target.value)||5)))}/><small>同一点位、同一事件类型、同一工作流版本，在该间隔内再次命中时归为同一事件。建议 5 分钟。</small></label>{migrationsApi.data.items[0]?<div className="event-migration-latest"><span>最近一次治理</span><strong>{migrationsApi.data.items[0].status}</strong><small>{new Date(migrationsApi.data.items[0].created_at).toLocaleString('zh-CN')} · 原始 {migrationsApi.data.items[0].eligible_count} 条 → 主事件 {migrationsApi.data.items[0].canonical_count} 条</small></div>:null}</>:<><div className="event-migration-summary"><div><span>符合条件的旧事件</span><strong>{migrationPlan.eligible_count}</strong></div><div><span>治理后主事件</span><strong>{migrationPlan.canonical_count}</strong></div><div><span>合并别名</span><strong>{migrationPlan.alias_count}</strong></div><div><span>保留命中明细</span><strong>{migrationPlan.occurrence_count}</strong></div></div>{migrationPlan.groups.length?<div className="event-migration-table"><table><thead><tr><th>主事件</th><th>点位 / 类型</th><th>发生区间</th><th>原记录</th><th>结果</th></tr></thead><tbody>{migrationPlan.groups.slice(0,100).map(group=><tr key={group.canonical_event_id}><td><strong>{group.canonical_event_id}</strong><small>{group.workflow_version||'未记录工作流版本'}</small></td><td><strong>{group.camera_id}</strong><small>{group.event_type}</small></td><td>{new Date(group.first_detected_at).toLocaleString('zh-CN')}<small>至 {new Date(group.last_detected_at).toLocaleString('zh-CN')}</small></td><td>{group.members.length} 条</td><td><Status tone={group.members.length>1?'blue':'gray'}>{group.members.length>1?'聚合为 1 条':'补齐命中明细'}</Status></td></tr>)}</tbody></table>{migrationPlan.groups.length>100?<small>页面展示前 100 组，完整计划已写入审计记录并纳入哈希。</small>:null}</div>:<div className="event-migration-empty">当前没有需要治理的历史事件。新工作流产生的事件已经自动按连续命中聚合，无需重复处理。</div>}{migrationPlan.eligible_count?<label className="event-migration-confirm">输入计划哈希末 8 位 <code>{migrationPlan.plan_hash.slice(-8)}</code> 确认<input value={migrationHash} maxLength={8} onChange={event=>setMigrationHash(event.target.value.trim().toLowerCase())} placeholder="输入 8 位哈希"/></label>:null}</>}
        {migrationError?<div className="form-error">{migrationError}</div>:null}
      </div>
    </Modal>:null}
    {previewAttachment ? <Modal title="查看现场证据" description={`${previewAttachment.filename} · ${previewAttachment.uploaded_by_name} · ${new Date(previewAttachment.created_at).toLocaleString('zh-CN',{hour12:false})}`} onClose={()=>setPreviewAttachment(null)} footer={<Button onClick={()=>setPreviewAttachment(null)}>关闭</Button>}><div className="event-attachment-preview"><AuthenticatedImage src={previewAttachment.download_uri} alt={previewAttachment.caption||previewAttachment.filename}/><dl><div><dt>图片说明</dt><dd>{previewAttachment.caption||'未填写'}</dd></div><div><dt>文件校验</dt><dd><code>{previewAttachment.sha256}</code></dd></div><div><dt>文件大小</dt><dd>{(previewAttachment.size_bytes/1024).toFixed(1)} KB</dd></div></dl></div></Modal> : null}
    {dialogAction ? <Modal title={dialogAction==='dispatch'?'派发处置工单':dialogAction==='reassign'?'重新派单':dialogAction==='arrive'?'反馈已到场':dialogAction==='resolve'?'提交处置结果':'复核并闭环'} description={dialogAction==='dispatch'?`${selected?.id} · 仅可派给当前主值班或备班账号`:dialogAction==='reassign'?`${selected?.work_order_id} · 保留原工单与完整流转记录`:dialogAction==='arrive'?'记录不可覆盖的到场时间；提交后即可上传本轮现场照片':dialogAction==='resolve'?'填写现场核验与实际处置内容，提交后进入待复核':'复核人必须与处置人不是同一账号'} onClose={()=>!busy&&setDialogAction('')} footer={<><Button disabled={busy} onClick={()=>setDialogAction('')}>取消</Button><Button variant="primary" disabled={busy||(['dispatch','reassign'].includes(dialogAction)&&(dialogAction==='dispatch'?!activeAssignees.length:!reassignmentCandidates.length))} onClick={()=>void submitDialog()}>{busy?'提交中…':dialogAction==='dispatch'?'创建工单并派发':dialogAction==='reassign'?'确认重新派单':dialogAction==='arrive'?'确认已到场':dialogAction==='resolve'?'提交并等待复核':'复核通过并闭环'}</Button></>}><div className="modal-form">{['dispatch','reassign'].includes(dialogAction)?(dialogAction==='dispatch'?activeAssignees:reassignmentCandidates).length?<label>{dialogAction==='dispatch'?'当前值班人员':'改派给'}<select value={assigneeUserId} onChange={event=>setAssigneeUserId(event.target.value)}>{(dialogAction==='dispatch'?activeAssignees:reassignmentCandidates).map(item=><option key={item.user_id} value={item.user_id}>{item.team_name} · {item.name}（{item.role}）</option>)}</select><small>{dialogAction==='dispatch'?'派单后等待责任人确认；确认接单后才开始处置 SLA 计时。':`当前责任人 ${selected?.assignee || '未记录'}；改派后新责任人需重新确认接单并上传本轮现场照片。`}</small></label>:<div className="dispatch-empty"><CalendarClock size={24}/><strong>{dialogAction==='dispatch'?'当前没有有效值班班次':'没有其他可改派的值班人员'}</strong><span>请先在“值班配置”中确认当前班次和人员。</span></div>:null}<label>{dialogAction==='dispatch'?'处置要求':dialogAction==='reassign'?'改派原因':dialogAction==='arrive'?'到场位置与初步情况':dialogAction==='resolve'?'实际处置结果':'复核意见'}<textarea rows={4} value={actionNote} onChange={event=>setActionNote(event.target.value)} placeholder={dialogAction==='dispatch'?'例如：10分钟内确认接单，到场核验明火位置并上传处置照片':dialogAction==='reassign'?'例如：原责任人临时离岗，交接给当前备班人员继续处置':dialogAction==='arrive'?'例如：已到达厂房东侧 2 号门，现场可见烟雾，正在确认火源':dialogAction==='resolve'?'例如：现场确认为焊接火花，已设置隔离区并清理可燃物':'例如：现场证据与处置记录完整，风险已解除'}/></label></div></Modal> : null}
  </div>
}
