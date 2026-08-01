import { AlertCircle, ChevronRight, Copy, Download, Filter, History, LoaderCircle, MoreHorizontal, Plus, RefreshCw, X } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { apiRequest, authenticatedFetch, useApi } from '../api/client'
import type { ApiProblem } from '../api/client'
import type { ExportRequestListResponse, ExportRequestRecord } from '../api/types'
import type { Tone } from '../types'

export function PageHeader({
  title,
  description,
  actions,
  eyebrow,
}: {
  title: string
  description?: string
  actions?: React.ReactNode
  eyebrow?: string
}) {
  return (
    <div className="page-header">
      <div>
        {eyebrow ? <div className="breadcrumb">{eyebrow}<ChevronRight size={13} />{title}</div> : null}
        <h1>{title}</h1>
        {description ? <p>{description}</p> : null}
      </div>
      {actions ? <div className="page-actions">{actions}</div> : null}
    </div>
  )
}

export function Button({
  children,
  variant = 'secondary',
  icon,
  onClick,
  className = '',
  disabled = false,
  title,
  type = 'button',
  'aria-label': ariaLabel,
}: {
  children?: React.ReactNode
  variant?: 'primary' | 'secondary' | 'ghost' | 'danger'
  icon?: React.ReactNode
  onClick?: React.MouseEventHandler<HTMLButtonElement>
  className?: string
  disabled?: boolean
  title?: string
  type?: 'button' | 'submit' | 'reset'
  'aria-label'?: string
}) {
  const accessibleName = ariaLabel ?? (!children ? title : undefined)
  return <button type={type} className={`button ${variant} ${className}`} onClick={onClick} disabled={disabled} title={title ?? accessibleName} aria-label={accessibleName}>{icon}{children}</button>
}

export function Status({ children, tone = 'green' }: { children: React.ReactNode; tone?: Tone }) {
  return <span className={`status ${tone}`}><i />{children}</span>
}

export function Metric({ label, value, delta, tone = 'blue', detail }: { label: string; value: string; delta?: string; tone?: Tone; detail?: string }) {
  return (
    <div className={`metric metric-${tone}`}>
      <div className="metric-label">{label}</div>
      <div className="metric-value">{value}</div>
      <div className="metric-foot"><span>{delta}</span><small>{detail}</small></div>
    </div>
  )
}

const exportResourceLabels: Record<string, string> = {
  overview: '运营总览', video: '视频资源', capture: '截帧策略', data: '数据中心', models: '模型中心',
  training: '训练中心', workflow: '工作流', tasks: '任务配置', deployment: '部署中心', alarms: '告警中心',
  events: '事件研判', evaluation: '评测中心', resources: '资源中心', system: '系统管理',
}
const emptyExportRequests: ExportRequestListResponse = { items: [], total: 0, approval_required: true, can_review: false }
const exportStatusTone = (status: ExportRequestRecord['status']): Tone => status === '已批准' || status === '已下载' ? 'green' : status === '待审批' ? 'amber' : status === '已驳回' || status === '完整性异常' ? 'red' : 'gray'
const formatExportBytes = (bytes: number) => bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(bytes < 10240 ? 1 : 0)} KB`
const currentExportResource = () => {
  const key = window.location.hash.replace(/^#\/?/, '').split(/[/?]/)[0] || 'overview'
  return exportResourceLabels[key] ? key : 'overview'
}
const csvCell = (value: string) => `"${value.replace(/"/g, '""')}"`

interface TableExportPreview {
  resourceKey: string
  resourceLabel: string
  filename: string
  fields: string[]
  rowCount: number
  byteSize: number
  content: string
}

function buildTableExport(root: HTMLDivElement | null, resourceKey: string): TableExportPreview | null {
  const table = root?.closest('section')?.querySelector('table')
  if (!table) return null
  const headerCells = Array.from(table.querySelectorAll<HTMLTableCellElement>('thead tr:first-child th'))
  if (!headerCells.length) return null
  const includedColumns = headerCells
    .map((cell, index) => ({ index, label: cell.innerText.replace(/\s+/g, ' ').trim() }))
    .filter((column) => column.label && column.label !== '操作')
  if (!includedColumns.length) return null
  const rows = Array.from(table.querySelectorAll<HTMLTableRowElement>('tbody tr'))
    .filter((row) => !row.hidden)
    .map((row) => {
      const cells = Array.from(row.querySelectorAll<HTMLTableCellElement>('td'))
      if (cells.length < headerCells.length) return null
      return includedColumns.map(({ index }) => cells[index]?.innerText.replace(/\s+/g, ' ').trim() ?? '')
    })
    .filter((row): row is string[] => Boolean(row))
  if (!rows.length) return null
  const fields = includedColumns.map((column) => column.label)
  const content = [fields, ...rows].map((row) => row.map(csvCell).join(',')).join('\r\n')
  const date = new Date().toISOString().slice(0, 10).replace(/-/g, '')
  return {
    resourceKey,
    resourceLabel: exportResourceLabels[resourceKey],
    filename: `cvops-${resourceKey}-${date}.csv`,
    fields,
    rowCount: rows.length,
    byteSize: new Blob([content]).size,
    content,
  }
}

export function Toolbar({ children, onRefresh, refreshing = false }: { children?: React.ReactNode; onRefresh?: () => unknown | Promise<unknown>; refreshing?: boolean }) {
  const rootRef = useRef<HTMLDivElement>(null)
  const [filterOpen, setFilterOpen] = useState(false)
  const [filterText, setFilterText] = useState('')
  const [exportOpen, setExportOpen] = useState(false)
  const [exportPreview, setExportPreview] = useState<TableExportPreview | null>(null)
  const [exportReason, setExportReason] = useState('')
  const [exportBusy, setExportBusy] = useState(false)
  const [exportMessage, setExportMessage] = useState<{ text: string; tone: 'success'|'error' }>({ text: '', tone: 'success' })
  const resourceKey = currentExportResource()
  const exportRequestsApi = useApi<ExportRequestListResponse>(
    exportOpen ? `/api/export-requests?mine=true&resource_key=${encodeURIComponent(resourceKey)}&limit=8` : null,
    emptyExportRequests,
  )
  useEffect(() => {
    const rows = Array.from(rootRef.current?.closest('section')?.querySelectorAll<HTMLTableRowElement>('tbody tr') ?? [])
    const query = filterText.trim().toLowerCase()
    rows.forEach((row) => { row.hidden = Boolean(query) && !row.innerText.toLowerCase().includes(query) })
    return () => rows.forEach((row) => { row.hidden = false })
  }, [filterText])
  const openExport = () => {
    setExportPreview(buildTableExport(rootRef.current, resourceKey))
    setExportReason('')
    setExportMessage({ text: '', tone: 'success' })
    setExportOpen(true)
  }
  const downloadExport = async (item: ExportRequestRecord) => {
    const authorization = await apiRequest<{ token: string }>(`/api/export-requests/${item.id}/download-token`, { method: 'POST' })
    const response = await authenticatedFetch(`/api/export-requests/${item.id}/download`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: authorization.token }),
    })
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}))
      throw new Error(typeof payload.detail === 'string' ? payload.detail : `下载失败（${response.status}）`)
    }
    const url = URL.createObjectURL(await response.blob())
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = item.filename
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    setExportMessage({ text: `${item.filename} 已下载，本次授权已消费`, tone: 'success' })
    await exportRequestsApi.reload({ silent: true })
  }
  const handleDownload = async (item: ExportRequestRecord) => {
    setExportBusy(true)
    try {
      await downloadExport(item)
    } catch (reason) {
      setExportMessage({ text: reason instanceof Error ? reason.message : '下载导出文件失败', tone: 'error' })
    } finally {
      setExportBusy(false)
    }
  }
  const submitExport = async () => {
    if (!exportPreview) return setExportMessage({ text: '当前区域没有可导出的表格数据', tone: 'error' })
    if (exportReason.trim().length < 3) return setExportMessage({ text: '请填写至少3个字的导出用途', tone: 'error' })
    setExportBusy(true)
    try {
      const result = await apiRequest<ExportRequestRecord>('/api/export-requests', {
        method: 'POST',
        body: JSON.stringify({
          resource_key: exportPreview.resourceKey,
          filename: exportPreview.filename,
          reason: exportReason.trim(),
          content: exportPreview.content,
        }),
      })
      await exportRequestsApi.reload({ silent: true })
      if (result.status === '已批准') {
        await downloadExport(result)
      } else {
        setExportMessage({
          text: result.reused ? `相同内容已在申请 ${result.id} 中等待审批` : `已提交 ${result.id}，审批通过后可在这里下载`,
          tone: 'success',
        })
      }
    } catch (reason) {
      setExportMessage({ text: reason instanceof Error ? reason.message : '提交导出申请失败', tone: 'error' })
    } finally {
      setExportBusy(false)
    }
  }
  return (
    <>
      <div className="toolbar" ref={rootRef}>
        <div className="toolbar-left">{children}</div>
        <div className="toolbar-right">
          {filterOpen ? <input className="toolbar-inline-filter" autoFocus value={filterText} onChange={(event) => setFilterText(event.target.value)} placeholder="筛选当前表格" /> : null}
          {onRefresh ? <Button title="只更新当前列表，不刷新页面" variant="ghost" icon={<RefreshCw className={refreshing ? 'spin' : ''} size={15} />} disabled={refreshing} onClick={() => void onRefresh()}>{refreshing ? '更新中…' : '刷新列表'}</Button> : null}
          <Button variant="ghost" icon={<Download size={15} />} onClick={openExport}>导出</Button>
          <Button variant="ghost" icon={<Filter size={15} />} onClick={() => { setFilterOpen((value) => !value); if (filterOpen) setFilterText('') }}>筛选</Button>
        </div>
      </div>
      {exportOpen ? <Modal
        title={`导出${exportPreview?.resourceLabel ?? exportResourceLabels[resourceKey]}`}
        description="文件由服务端固化内容与SHA-256，批准后只能下载一次"
        onClose={() => !exportBusy && setExportOpen(false)}
        footer={<><Button disabled={exportBusy} onClick={() => setExportOpen(false)}>关闭</Button><Button variant="primary" disabled={exportBusy || !exportPreview} onClick={() => void submitExport()}>{exportBusy ? '提交中…' : exportRequestsApi.data.approval_required ? '提交审批' : '生成并下载'}</Button></>}
      >
        <div className="export-request-dialog">
          <Notice message={exportMessage.text} tone={exportMessage.tone}/>
          {exportPreview ? <div className="export-preview-summary">
            <div><strong>{exportPreview.rowCount}</strong><span>数据行</span></div>
            <div><strong>{exportPreview.fields.length}</strong><span>字段</span></div>
            <div><strong>{formatExportBytes(exportPreview.byteSize)}</strong><span>提交大小</span></div>
            <p><span>导出字段</span><strong>{exportPreview.fields.join('、')}</strong></p>
          </div> : <div className="export-empty"><AlertCircle size={20}/><div><strong>当前区域没有可导出的表格</strong><span>等待列表加载完成，或切换到包含数据的列表后重试。</span></div></div>}
          <label className="export-reason">导出用途<textarea value={exportReason} onChange={(event) => setExportReason(event.target.value)} maxLength={500} placeholder="例如：交付消防专班复核本周火情样本"/></label>
          <section className="export-history">
            <header><div><History size={16}/><strong>当前模块最近申请</strong></div><span>{exportRequestsApi.data.approval_required ? '需要管理员审批' : '按查看权限直接授权'}</span></header>
            {exportRequestsApi.loading ? <InlineState loading/> : exportRequestsApi.error ? <InlineState error={exportRequestsApi.error} problem={exportRequestsApi.problem} onRetry={() => void exportRequestsApi.reload()}/> : exportRequestsApi.data.items.length ? <div className="export-history-list">{exportRequestsApi.data.items.map((item) => <article key={item.id}>
              <div><strong>{item.filename}</strong><span>{item.id} · {item.row_count}行 · {new Date(item.requested_at).toLocaleString('zh-CN', { hour12: false })}</span><code title={item.content_sha256}>{item.content_sha256.slice(0, 12)}…</code></div>
              <Status tone={exportStatusTone(item.status)}>{item.status}</Status>
              {item.download_ready ? <Button variant="ghost" icon={<Download size={14}/>} disabled={exportBusy} onClick={() => void handleDownload(item)}>下载</Button> : null}
            </article>)}</div> : <p className="export-history-empty">还没有导出申请</p>}
          </section>
        </div>
      </Modal> : null}
    </>
  )
}

export function PrimaryCreate({ children, onClick }: { children: React.ReactNode; onClick?: () => void }) {
  return <Button variant="primary" icon={<Plus size={16} />} onClick={onClick}>{children}</Button>
}

export function MoreButton() {
  const copyRow = async (event: React.MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation()
    const details = event.currentTarget.closest('details')
    const container = details?.closest('tr, .release-item, .event-detail-head, .camera-inspector')
    const value = (container?.textContent ?? '').replace(/\s+/g, ' ').trim()
    if (value) await navigator.clipboard.writeText(value)
    details?.removeAttribute('open')
  }
  return <details className="more-menu" onClick={(event) => event.stopPropagation()}><summary aria-label="更多" title="更多操作"><MoreHorizontal size={17} /></summary><div role="menu"><button role="menuitem" onClick={(event) => void copyRow(event)}><Copy size={13}/>复制信息</button></div></details>
}

export function Segmented({ items, active, onChange }: { items: string[]; active: string; onChange: (value: string) => void }) {
  return <div className="segmented">{items.map((item) => <button key={item} onClick={() => onChange(item)} className={active === item ? 'active' : ''}>{item}</button>)}</div>
}

export function Progress({ value, tone = 'blue' }: { value: number; tone?: Tone }) {
  return <div className={`progress ${tone}`}><span style={{ width: `${value}%` }} /></div>
}

export function EmptyLine({ width = '80%' }: { width?: string }) {
  return <span className="empty-line" style={{ width }} />
}

export function Modal({
  title,
  description,
  children,
  onClose,
  footer,
}: {
  title: string
  description?: string
  children: React.ReactNode
  onClose: () => void
  footer?: React.ReactNode
}) {
  return (
    <div className="modal-backdrop" role="presentation" onMouseDown={(event) => event.target === event.currentTarget && onClose()}>
      <section className="modal" role="dialog" aria-modal="true" aria-label={title}>
        <header><div><h2>{title}</h2>{description ? <p>{description}</p> : null}</div><button aria-label="关闭" onClick={onClose}><X size={17} /></button></header>
        <div className="modal-body">{children}</div>
        {footer ? <footer>{footer}</footer> : null}
      </section>
    </div>
  )
}

export function InlineState({ loading, error, problem, onRetry }: { loading?: boolean; error?: string; problem?: ApiProblem | null; onRetry?: () => void }) {
  if (loading) return <div className="inline-state" role="status"><LoaderCircle size={18} className="spin" /><span>正在加载数据…</span></div>
  if (error) {
    const retryLabel = problem?.kind === 'authorization' ? '重新检查' : '重试'
    const relogin = () => window.dispatchEvent(new Event('cvops:auth-expired'))
    return <div className={`inline-state error${problem ? ` api-problem ${problem.kind}` : ''}`} role="alert">
      <AlertCircle size={19}/>
      <div className="inline-state-copy">
        {problem ? <strong>{problem.title}</strong> : null}
        <span>{error}</span>
        {problem?.action ? <small>{problem.action}</small> : null}
        {problem?.permission || problem?.code || problem?.requestId ? <div className="api-problem-meta">
          {problem.permission ? <code>缺少权限 {problem.permission}</code> : null}
          {problem.code ? <code>错误码 {problem.code}</code> : null}
          {problem.requestId ? <code>请求ID {problem.requestId}</code> : null}
        </div> : null}
      </div>
      <div className="inline-state-actions">
        {problem?.kind === 'authentication' ? <button type="button" onClick={relogin}>重新登录</button> : onRetry ? <button type="button" onClick={onRetry}>{retryLabel}</button> : null}
      </div>
    </div>
  }
  return null
}

export function Notice({ message, tone = 'success' }: { message: string; tone?: 'success' | 'error' }) {
  return message ? <div className={`notice ${tone}`}>{message}</div> : null
}
