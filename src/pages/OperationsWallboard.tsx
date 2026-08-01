import { useEffect, useMemo, useState } from 'react'
import { Activity, ArrowLeft, ArrowUpRight, BellRing, Camera, HardDrive, Maximize2, Minimize2, Radio, RefreshCw, Siren } from 'lucide-react'
import { AreaChart, Bars, Donut } from '../components/Charts'
import { useApi } from '../api/client'
import type { OverviewData } from '../api/types'

const emptyOverview: OverviewData = {
  cameras: { online: 0, total: 0, rate: 0 },
  workflows: { configured: 0, active_runs: 0, deployments: 0, healthy_deployments: 0 },
  events: { total: 0, valid: 0, pending: 0, closed: 0, close_rate: 0, today_total: 0, today_valid: 0, today_pending: 0, today_closed: 0, today_close_rate: 0 },
  resources: { gpu_utilization: 0, total: 0, healthy: 0, gpu_nodes: 0 },
  assets: { models: 0, datasets: 0, deployments: 0 },
  models: { total: 0, callable: 0, reliable: 0, contract_valid: 0, evaluated: 0, evaluation_passed: 0, approved: 0, production_ready: 0 },
  tasks: { total: 0, continuous: 0, enabled_continuous: 0, stability_qualified: 0, runs_24h: 0, successful_runs_24h: 0, failed_runs_24h: 0, success_rate_24h: null, capacity_blocked: 0 },
  storage: { state: 'healthy', free_gb: 0, free_percent: 0, large_writes_allowed: true },
  resilience: { verified: false, database_verified: false, assets_verified: false, backup_current: false, restore_drill_current: false, backup_age_hours: null, drill_age_hours: null, rpo_target_hours: 24, rto_target_seconds: 300, asset_backup_current: false, asset_restore_drill_current: false, asset_backup_age_hours: null, asset_drill_age_hours: null, asset_rpo_target_hours: 24, asset_rto_target_seconds: 1800, asset_target_configured: false, asset_target_separate_volume: false },
  notifications: { state: 'unconfigured', total_channels: 0, enabled_channels: 0, delivered_24h: 0, failed_24h: 0, pending: 0, retrying: 0, delivery_rate_24h: null },
  trend: [], algorithms: [], pending_items: [], generated_at: '',
}

function WallboardClock() {
  const [now, setNow] = useState(new Date())
  useEffect(() => {
    const clock = window.setInterval(() => setNow(new Date()), 1000)
    return () => window.clearInterval(clock)
  }, [])
  return <div className="wallboard-clock"><strong>{now.toLocaleTimeString('zh-CN', {hour12:false})}</strong><span>{now.toLocaleDateString('zh-CN', {year:'numeric',month:'2-digit',day:'2-digit',weekday:'short'})}</span></div>
}

export default function OperationsWallboard() {
  const { data, loading, error, reload } = useApi<OverviewData>('/api/overview', emptyOverview)
  const [fullscreen, setFullscreen] = useState(Boolean(document.fullscreenElement))
  useEffect(() => {
    const refresh = window.setInterval(() => void reload(), 15000)
    const onFullscreen = () => setFullscreen(Boolean(document.fullscreenElement))
    document.addEventListener('fullscreenchange', onFullscreen)
    return () => { window.clearInterval(refresh); document.removeEventListener('fullscreenchange', onFullscreen) }
  }, [reload])
  const toggleFullscreen = async () => {
    if (document.fullscreenElement) await document.exitFullscreen()
    else await document.documentElement.requestFullscreen()
  }
  const trend = data.trend.map(item => item.events)
  const closed = data.trend.map(item => item.closed)
  const hasCameras = data.cameras.total > 0
  const hasResources = data.resources.total > 0
  const hasDeployments = data.workflows.deployments > 0
  const taskSuccess = data.tasks.success_rate_24h
  const bars = useMemo(() => {
    const max = Math.max(1, ...trend)
    return (trend.map(value => Math.round(value / max * 100)).slice(-12).concat(Array(12).fill(0))).slice(0, 12)
  }, [trend])
  const updated = data.generated_at ? new Date(data.generated_at).toLocaleTimeString('zh-CN', { hour12: false }) : '等待首批数据'
  return <main className="operations-wallboard">
    <header className="wallboard-header">
      <div className="wallboard-brand"><span><Radio size={22}/></span><div><h1>CV运营管理平台</h1><p>生产运营态势</p></div></div>
      <WallboardClock/>
      <div className="wallboard-actions">
        <button title="刷新数据" onClick={() => void reload()}><RefreshCw size={18}/></button>
        <button title={fullscreen ? '退出全屏' : '全屏显示'} onClick={() => void toggleFullscreen()}>{fullscreen ? <Minimize2 size={18}/> : <Maximize2 size={18}/>}</button>
        <button title="返回控制台" onClick={() => { window.location.hash='/overview' }}><ArrowLeft size={18}/><span>返回控制台</span></button>
      </div>
    </header>
    {error ? <div className="wallboard-error">数据读取失败：{error}</div> : null}
    <section className="wallboard-kpis">
      <article><Camera/><span>视频在线率</span><strong>{loading ? '—' : hasCameras ? `${data.cameras.rate.toFixed(1)}%` : '未接入'}</strong><small>{hasCameras?`${data.cameras.online} / ${data.cameras.total} 路在线`:'尚未登记视频点位'}</small></article>
      <article><Siren/><span>待研判事件</span><strong>{loading ? '—' : data.events.pending}</strong><small>今日新增 {data.events.today_total}</small></article>
      <article><Activity/><span>近24小时任务成功率</span><strong>{loading?'—':taskSuccess===null?'暂无运行':`${taskSuccess.toFixed(1)}%`}</strong><small>{data.tasks.successful_runs_24h} 成功 / {data.tasks.failed_runs_24h} 失败</small></article>
      <article><HardDrive/><span>证据存储剩余</span><strong>{loading?'—':`${data.storage.free_gb.toFixed(2)} GB`}</strong><small>{data.storage.free_percent.toFixed(2)}% · {{healthy:'容量正常',warning:'容量预警',severe:'容量严重',critical:'容量临界'}[data.storage.state]}</small></article>
    </section>
    <section className="wallboard-grid">
      <article className="wallboard-panel wallboard-trend"><header><div><h2>今日事件发现与闭环趋势</h2><p>按小时聚合本地当天真实事件</p></div><span>自动刷新 15s</span></header><AreaChart primaryValues={trend} secondaryValues={closed}/><footer><i className="primary"/>有效事件 <i/>闭环事件</footer></article>
      <article className="wallboard-panel wallboard-health"><header><div><h2>生产运行门禁</h2><p>模型、任务、部署与计算资源</p></div></header><div className="wallboard-health-list">
        <div><span>工作流</span><strong>{data.workflows.configured}</strong><small>已配置 · 运行中 {data.workflows.active_runs}</small></div>
        <div><span>生产可用模型</span><strong>{data.models.production_ready}/{data.models.total}</strong><small>稳定调用 {data.models.reliable} · 评测通过 {data.models.evaluation_passed}</small></div>
        <div><span>持续告警任务</span><strong>{data.tasks.enabled_continuous}/{data.tasks.continuous}</strong><small>24小时长稳通过 {data.tasks.stability_qualified}</small></div>
        <div><span>外部通知链路</span><strong>{data.notifications.enabled_channels}/{data.notifications.total_channels}</strong><small>24小时送达 {data.notifications.delivered_24h} · 失败 {data.notifications.failed_24h}</small></div>
        <div><span>运行基础设施</span><strong>{hasDeployments?`${data.workflows.healthy_deployments}/${data.workflows.deployments}`:hasResources?`${data.resources.healthy}/${data.resources.total}`:'未接入'}</strong><small>{hasDeployments?'健康部署':hasResources?'健康计算节点':'没有真实运行监控'}</small></div>
        <div><span>灾备闭环</span><strong>{data.resilience.verified?'2/2':'未闭环'}</strong><small>数据库 {data.resilience.database_verified?'已验证':'待验证'} · 业务资产 {data.resilience.assets_verified?'已验证':'待验证'}</small></div>
      </div></article>
      <article className="wallboard-panel wallboard-events"><header><div><h2>高优先级待办</h2><p>来自当前平台的真实异常和运营任务</p></div><b>{data.pending_items.length}</b></header><div className="wallboard-event-list">
        {data.pending_items.slice(0,6).map(item => <button type="button" className="wallboard-event-item" data-module={item.module} aria-label={`${item.action}：${item.title}`} key={item.id} onClick={() => { window.location.hash = `/${item.target||item.module}` }}><span className={item.kind}>{item.kind==='notification'?<BellRing size={13}/>:null}</span><p><strong>{item.title}</strong><small>{item.detail}</small></p><em>{item.action}<ArrowUpRight size={12}/></em></button>)}
        {!data.pending_items.length ? <div className="wallboard-empty"><Siren size={24}/><strong>当前没有待处理事项</strong><span>接入视频、模型和工作流后，这里显示实时风险</span></div> : null}
      </div></article>
      <article className="wallboard-panel wallboard-assets"><header><div><h2>资产与数据闭环</h2><p>资产规模与生产准入分开统计</p></div></header><div className="wallboard-assets-body"><Donut value={data.cameras.rate}/><dl><div><dt>视频点位</dt><dd>{data.cameras.total}</dd></div><div><dt>生产模型</dt><dd>{data.models.production_ready}/{data.models.total}</dd></div><div><dt>数据集</dt><dd>{data.assets.datasets}</dd></div><div><dt>生产部署</dt><dd>{data.assets.deployments}</dd></div></dl></div></article>
      <article className="wallboard-panel wallboard-volume"><header><div><h2>分时事件量</h2><p>最近 12 个时间窗口</p></div></header><Bars values={bars} color="#35d6aa"/></article>
    </section>
    <footer className="wallboard-footer"><span className={error ? 'error' : 'live'}/>{error ? '数据源异常' : 'API 实时数据'}<i/>最后更新 {updated}<i/>未接入项明确标记，不填充演示值</footer>
  </main>
}
