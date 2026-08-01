import { AlertTriangle, ArrowUpRight, BellRing, Box as BoxIcon, Camera, CheckCircle2 as CheckIcon, Cpu, DatabaseBackup, GitBranch, HardDrive, Server, Sparkles } from 'lucide-react'
import { AreaChart, Bars, Donut } from '../components/Charts'
import { Button, InlineState, Metric, PageHeader, Progress, Status } from '../components/Primitives'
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
  trend: [],
  algorithms: [],
  pending_items: [],
  generated_at: '',
}

export default function Overview() {
  const { data, loading, error, problem, reload } = useApi<OverviewData>('/api/overview', emptyOverview)
  const trendValues=data.trend.map((item)=>item.events)
  const closedValues=data.trend.map((item)=>item.closed)
  const trendMax=Math.max(1,...trendValues)
  const trendBars=(data.trend.filter((_,index)=>index%4===0).slice(-7).map((item)=>Math.round(item.events/trendMax*100)).concat([0,0,0,0,0,0,0])).slice(0,7)
  const hasCameras=data.cameras.total>0
  const hasResources=data.resources.total>0
  const hasModels=data.models.total>0
  const hasContinuousTasks=data.tasks.continuous>0
  const modelTone=!hasModels?'gray':data.models.production_ready===data.models.total?'green':data.models.production_ready?'blue':'amber'
  const modelLabel=!hasModels?'未登记':data.models.production_ready===data.models.total?'全部准入':data.models.production_ready?'部分准入':'未准入'
  const taskTone=!hasContinuousTasks?'gray':data.tasks.stability_qualified===data.tasks.continuous?'green':data.tasks.enabled_continuous?'blue':'amber'
  const taskLabel=!hasContinuousTasks?'未配置':data.tasks.stability_qualified===data.tasks.continuous?'长稳通过':data.tasks.enabled_continuous?'采集中':'未启用'
  const storageTone=data.storage.state==='healthy'?'green':data.storage.state==='warning'?'amber':'red'
  const storageLabel={healthy:'容量正常',warning:'容量预警',severe:'容量严重',critical:'容量临界'}[data.storage.state]
  const taskSuccess=data.tasks.success_rate_24h
  const notificationTone=data.notifications.state==='healthy'?'green':data.notifications.state==='critical'?'red':data.notifications.state==='degraded'?'amber':'gray'
  const notificationLabel={unconfigured:'未配置',disabled:'已停用',healthy:'正常',degraded:'处理中',critical:'有失败'}[data.notifications.state]
  return (
    <div className="page overview-page">
      <PageHeader
        title="运营总览"
        description="实时掌握视频、算法、事件和算力的整体运行状态"
        actions={<><Status tone="gray">今日 00:00 — 现在</Status><Button variant="primary" onClick={() => { window.location.hash = '/wallboard' }}>进入运营大屏</Button></>}
      />
      {error ? <InlineState error={error} problem={problem} onRetry={() => void reload()} /> : null}
      <section className="metrics-grid five">
        <Metric label="视频在线率" value={loading ? '—' : hasCameras ? `${data.cameras.online} / ${data.cameras.total}` : '未接入'} delta={hasCameras?'实时统计':'尚未登记视频点位'} detail={hasCameras?`${data.cameras.rate}%`:'无在线率数据'} tone={hasCameras?'green':'gray'} />
        <Metric label="生产可用模型" value={loading?'—':hasModels?`${data.models.production_ready} / ${data.models.total}`:'未登记'} delta={hasModels?`可调用 ${data.models.callable}`:'尚未登记模型版本'} detail={`评测通过 ${data.models.evaluation_passed} · 已批准 ${data.models.approved}`} tone={modelTone} />
        <Metric label="持续告警任务" value={loading?'—':hasContinuousTasks?`${data.tasks.enabled_continuous} / ${data.tasks.continuous}`:'未配置'} delta={hasContinuousTasks?`长稳通过 ${data.tasks.stability_qualified}`:'无法采集24小时证据'} detail={`任务总数 ${data.tasks.total}`} tone={taskTone} />
        <Metric label="近24小时任务成功率" value={loading?'—':taskSuccess===null?'暂无运行':`${taskSuccess}%`} delta={`${data.tasks.successful_runs_24h} 成功 / ${data.tasks.failed_runs_24h} 失败`} detail={`${data.tasks.runs_24h} 次持续任务运行`} tone={taskSuccess===null?'gray':taskSuccess>=99?'green':'amber'} />
        <Metric label="待研判事件" value={loading?'—':String(data.events.pending)} delta={data.events.pending?'需要运营处理':'当前无积压'} detail={`今日新增 ${data.events.today_total}`} tone={data.events.pending?'amber':'green'} />
      </section>

      <section className="overview-main-grid">
        <div className="panel trend-panel">
          <div className="panel-header"><div><h2>今日事件发现与闭环趋势</h2><p>只统计本地当天事件，避免历史数据混入当前态势</p></div><div className="legend"><span className="blue">有效事件</span><span className="gray">闭环事件</span></div></div>
          <AreaChart primaryValues={trendValues} secondaryValues={closedValues} />
          <div className="chart-summary"><strong>{data.events.today_valid}</strong><span>今日有效事件</span><i /> <strong>{data.events.today_close_rate}%</strong><span>今日闭环率</span><small>{data.events.today_total?'来自今日真实事件记录':'今日尚无事件'}</small></div>
        </div>
        <div className="panel status-panel">
          <div className="panel-header"><div><h2>生产运行门禁</h2><p>模型、任务、容量与基础设施真实状态</p></div><Status tone={modelTone}>{data.models.production_ready?'存在可用模型':'尚未形成准入'}</Status></div>
          <div className="status-list">
            <div><span className="service-icon"><Camera size={17} /></span><p><strong>视频接入</strong><small>{hasCameras?`${data.cameras.online} / ${data.cameras.total} 路在线`:'尚未登记视频点位'}</small></p><Status tone={!hasCameras?'gray':data.cameras.total===data.cameras.online?'green':'amber'}>{!hasCameras?'未接入':data.cameras.total===data.cameras.online?'正常':'存在离线'}</Status></div>
            <div><span className="service-icon"><Sparkles size={17} /></span><p><strong>模型生产准入</strong><small>{data.models.production_ready} / {data.models.total} 个版本 · 稳定调用 {data.models.reliable}</small></p><Status tone={modelTone}>{modelLabel}</Status></div>
            <div><span className="service-icon"><GitBranch size={17} /></span><p><strong>持续告警任务</strong><small>{data.tasks.enabled_continuous} / {data.tasks.continuous} 个启用 · 长稳通过 {data.tasks.stability_qualified}</small></p><Status tone={taskTone}>{taskLabel}</Status></div>
            <div><span className={`service-icon ${data.storage.state==='healthy'?'':'warn'}`}><HardDrive size={17} /></span><p><strong>证据存储容量</strong><small>剩余 {data.storage.free_gb.toFixed(2)} GB · {data.storage.free_percent.toFixed(2)}%</small></p><Status tone={storageTone}>{storageLabel}</Status></div>
            <div><span className={`service-icon ${data.resilience.database_verified?'':'warn'}`}><DatabaseBackup size={17} /></span><p><strong>数据库灾备</strong><small>{data.resilience.backup_current?'24小时内已有备份':'缺少24小时内备份'} · {data.resilience.restore_drill_current?'30天内已演练':'缺少30天内恢复演练'}</small></p><Status tone={data.resilience.database_verified?'green':'amber'}>{data.resilience.database_verified?'已验证':'待演练'}</Status></div>
            <div><span className={`service-icon ${data.resilience.assets_verified?'':'warn'}`}><HardDrive size={17} /></span><p><strong>业务资产异盘灾备</strong><small>{data.resilience.asset_target_configured?(data.resilience.asset_target_separate_volume?'异盘目标已配置':'目标未跨磁盘'):'尚未配置目标'} · {data.resilience.asset_restore_drill_current?'恢复演练有效':'恢复演练待执行'}</small></p><Status tone={data.resilience.assets_verified?'green':'amber'}>{data.resilience.assets_verified?'已验证':'待闭环'}</Status></div>
            <div><span className={`service-icon ${data.notifications.state==='healthy'?'':'warn'}`}><BellRing size={17} /></span><p><strong>外部通知链路</strong><small>启用 {data.notifications.enabled_channels} 个 · 24小时送达 {data.notifications.delivered_24h} / 失败 {data.notifications.failed_24h}</small></p><Status tone={notificationTone}>{notificationLabel}</Status></div>
            <div><span className="service-icon warn"><Server size={17} /></span><p><strong>计算与边缘节点</strong><small>{hasResources?`${data.resources.healthy} / ${data.resources.total} 健康`:'尚未接入资源监控'}</small></p><Status tone={!hasResources?'gray':data.resources.total===data.resources.healthy?'green':'amber'}>{!hasResources?'未接入监控':data.resources.total===data.resources.healthy?'正常':'存在告警'}</Status></div>
          </div>
          <Button variant="ghost" onClick={() => { window.location.hash = '/resources' }}>查看容量与资源 <ArrowUpRight size={15} /></Button>
        </div>
      </section>

      <section className="overview-lower-grid">
        <div className="panel algorithm-panel">
          <div className="panel-header"><div><h2>算法评测表现</h2><p>仅展示已有真实评测分的模型，不代表生产准入</p></div><Button variant="ghost" onClick={() => { window.location.hash = '/models' }}>全部算法</Button></div>
          <div className="algorithm-list">
            {data.algorithms.map((item, i) => <div key={item.id}><b>{i + 1}</b><p><strong>{item.name}</strong><small>{item.version} · {item.status} · 引用 {item.references_count} 次</small></p><Progress value={item.score} tone={i === 0 ? 'green' : 'blue'} /><span>{item.score.toFixed(1)}%</span></div>)}
            {!data.algorithms.length?<div className="overview-empty"><BoxIcon/><p><strong>还没有真实评测分</strong><small>先在评测中心完成真实任务；训练基座和未评测模型不会进入排行</small></p></div>:null}
          </div>
        </div>
        <div className="panel resource-panel">
          <div className="panel-header"><div><h2>算力与容量</h2><p>真实监控和本机证据存储</p></div><Button variant="ghost" onClick={() => { window.location.hash = '/resources' }}>资源详情</Button></div>
          <div className="resource-body">{hasResources?<Donut value={Math.round(data.resources.gpu_utilization)}/>:<div className="overview-resource-empty"><Cpu size={22}/><strong>未接入监控</strong><small>不展示伪利用率</small></div>}<div className="resource-facts"><div><span>计算节点</span><strong>{hasResources?`${data.resources.total} 个`:'未登记'}</strong></div><div><span>GPU 利用率</span><strong>{hasResources?`${data.resources.gpu_utilization.toFixed(1)}%`:'无数据'}</strong></div><div><span>磁盘剩余</span><strong>{data.storage.free_gb.toFixed(2)} GB<small>{storageLabel}</small></strong></div></div></div>
        </div>
        <div className="panel alerts-panel">
          <div className="panel-header"><div><h2>待处理事项</h2><p>需要关注的运营任务</p></div><span className="count-circle" aria-label={`${data.pending_items.length} 项待处理`}>{data.pending_items.length}</span></div>
          {data.pending_items.slice(0,6).map((item)=><button className={`alert-item ${item.kind==='camera'||item.kind==='storage'||item.kind==='resilience'||item.kind==='notification'?'high':''}`} key={item.id} onClick={()=>{window.location.hash=`/${item.target||item.module}`}}>{item.kind==='camera'?<AlertTriangle size={17}/>:item.kind==='task'?<GitBranch size={17}/>:item.kind==='storage'?<HardDrive size={17}/>:item.kind==='resilience'?<DatabaseBackup size={17}/>:item.kind==='notification'?<BellRing size={17}/>:<Sparkles size={17}/>}<p><strong>{item.title}</strong><small>{item.detail}</small></p><span>{item.action}<ArrowUpRight size={12}/></span></button>)}
          {!data.pending_items.length?<div className="overview-empty"><CheckIcon/><p><strong>当前没有待办</strong><small>离线点位、模型门禁和事件积压会显示在这里</small></p></div>:null}
          <div className="sparkline-row"><span>分时事件量</span><Bars values={trendBars} color="#e8a23a" /></div>
        </div>
      </section>
    </div>
  )
}
