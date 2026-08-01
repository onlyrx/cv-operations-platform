import { useEffect, useMemo, useState } from 'react'
import { AlertTriangle, ArrowRight, BellRing, Check, ChevronLeft, ChevronRight, Clock3, Copy, ExternalLink, Frame, Gauge, History, Images, Play, Save, ScanLine, SearchCheck, Sparkles, Timer, Trash2, UploadCloud, Video } from 'lucide-react'
import { apiRequest, getActiveProjectId, useApi } from '../api/client'
import type { CameraRecord, CapturePolicy, CapturePolicyVersionRecord, CaptureRun, DatasetRecord, ListResponse } from '../api/types'
import { Button, InlineState, Modal, Notice, PageHeader, Status } from '../components/Primitives'
import { useConfirmDialog } from '../components/ConfirmDialogProvider'
import { AuthenticatedImage } from '../components/AuthenticatedImage'

const emptyPolicies: ListResponse<CapturePolicy> = { items: [], total: 0 }
const emptyDatasets:ListResponse<DatasetRecord>={items:[],total:0}
const emptyCameras:ListResponse<CameraRecord>={items:[],total:0}
const emptyVersions:ListResponse<CapturePolicyVersionRecord>={items:[],total:0}
const executableTriggers = new Set(['固定FPS', '时间间隔', '场景变化'])
const triggerOptions = [
  { id: '时间间隔', label: '定时截帧', description: '直接设置每多少秒截多少张', icon: Timer, executable: true },
  { id: '场景变化', label: '画面变化', description: '画面变化超过阈值时截帧', icon: ScanLine, executable: true },
  { id: '算法事件', label: '算法事件', description: '由告警或检测事件触发', icon: BellRing, executable: false },
  { id: '低置信度', label: '低置信度', description: '收集模型难以判断的画面', icon: SearchCheck, executable: false },
]

type CapturePreviewFrame = CaptureRun['preview'][number]
type FrameFilter = 'all' | 'kept' | 'filtered'

function frameDisposition(frame: CapturePreviewFrame) {
  if (frame.disposition === 'quality_filtered') return { label: '质量过滤', tone: 'amber' }
  if (frame.disposition === 'deduped') return { label: '相似去重', tone: 'amber' }
  return { label: '已保留', tone: 'green' }
}

function normalizeTrigger(value:string){
  return value==='固定时间间隔'||value==='固定FPS'?'时间间隔':value
}

function captureArtifactUrl(uri:string){
  const projectId=getActiveProjectId()
  if(!projectId)return uri
  return `${uri}${uri.includes('?')?'&':'?'}project_id=${encodeURIComponent(projectId)}`
}

export default function FrameCapture() {
  const confirm = useConfirmDialog()
  const { data, loading, error, problem, reload } = useApi<ListResponse<CapturePolicy>>('/api/capture-policies', emptyPolicies)
  const datasetsApi=useApi<ListResponse<DatasetRecord>>('/api/datasets',emptyDatasets)
  const camerasApi=useApi<ListResponse<CameraRecord>>('/api/cameras',emptyCameras)
  const [selectedId, setSelectedId] = useState('')
  const [trigger, setTrigger] = useState('时间间隔')
  const [intervalSeconds,setIntervalSeconds]=useState(5)
  const [imagesPerInterval,setImagesPerInterval]=useState(1)
  const [sceneThreshold,setSceneThreshold]=useState(0.12)
  const [minimumInterval,setMinimumInterval]=useState(1)
  const [qualityFilter,setQualityFilter]=useState(true)
  const [dedup,setDedup]=useState(true)
  const [privacyMask,setPrivacyMask]=useState(false)
  const [run, setRun] = useState<CaptureRun | null>(null)
  const [selectedPreviewIndex, setSelectedPreviewIndex] = useState(0)
  const [viewerIndex, setViewerIndex] = useState<number | null>(null)
  const [testingEffect, setTestingEffect] = useState(false)
  const [testSeconds, setTestSeconds] = useState(10)
  const [frameFilter, setFrameFilter] = useState<FrameFilter>('all')
  const [saving, setSaving] = useState(false)
  const [showCreate, setShowCreate] = useState(false)
  const [showUpload, setShowUpload] = useState(false)
  const [showVersions,setShowVersions]=useState(false)
  const [videoFile, setVideoFile] = useState<File | null>(null)
  const [uploading, setUploading] = useState(false)
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')
  const [policyName,setPolicyName]=useState('')
  const [draftName, setDraftName] = useState('新截帧策略')
  const [outputTarget,setOutputTarget]=useState('难例候选池')
  const [datasetId,setDatasetId]=useState('')
  const [retentionDays,setRetentionDays]=useState(30)
  const [cameraId,setCameraId]=useState('')

  useEffect(() => {
    if (!selectedId && data.items.length) setSelectedId(data.items[0].id)
  }, [data.items, selectedId])

  const selected = data.items.find((item) => item.id === selectedId) ?? data.items[0]
  const selectedCamera = camerasApi.data.items.find((item) => item.id === cameraId)
  const versionsApi=useApi<ListResponse<CapturePolicyVersionRecord>>(selected?`/api/capture-policies/${selected.id}/versions`:null,emptyVersions)

  useEffect(() => {
    const current = data.items.find((item) => item.id === selectedId)
    if (!current) return
    setPolicyName(current.name)
    setTrigger(normalizeTrigger(current.trigger_type))
    setOutputTarget(current.output_target)
    setDatasetId(String(current.config.dataset_id??datasetsApi.data.items[0]?.id??''))
    setRetentionDays(Number(current.config.retention_days??30))
    const legacyRate = Math.max(0.1, Number(current.fps || 1))
    setIntervalSeconds(Number(current.config.interval_seconds ?? (legacyRate >= 1 ? 1 : 1 / legacyRate)))
    setImagesPerInterval(Number(current.config.images_per_interval ?? (legacyRate >= 1 ? Math.max(1, Math.round(legacyRate)) : 1)))
    setSceneThreshold(Number(current.config.scene_change_threshold??0.12))
    setMinimumInterval(Number(current.config.min_interval_seconds??1))
    setQualityFilter(current.quality_filter)
    setDedup(current.dedup)
    setPrivacyMask(current.privacy_mask)
  }, [data.items,datasetsApi.data.items,selectedId])
  useEffect(() => { setRun(null); setViewerIndex(null) }, [selectedId, trigger, intervalSeconds, imagesPerInterval, sceneThreshold, minimumInterval, qualityFilter, dedup, privacyMask, cameraId])
  useEffect(()=>{if(!cameraId&&camerasApi.data.items.length)setCameraId(camerasApi.data.items[0].id)},[cameraId,camerasApi.data.items])

  const triggerAvailable=executableTriggers.has(trigger)
  const effectiveFps=trigger==='时间间隔'?Math.max(1,imagesPerInterval)/Math.max(intervalSeconds,0.1):trigger==='场景变化'?Math.min(1/Math.max(minimumInterval,0.1),0.2):1
  const estimate = useMemo(() => run?.estimate_hourly ?? Math.round((selected?.scope_count ?? 0) * effectiveFps * 3600 * 0.018), [effectiveFps, run, selected?.scope_count])
  const datasetName=datasetsApi.data.items.find((item)=>item.id===datasetId)?.name
  const triggerSummary=trigger==='时间间隔'?`每 ${intervalSeconds} 秒截 ${imagesPerInterval} 张`:trigger==='场景变化'?`画面变化达到 ${Math.round(sceneThreshold*100)}% 时截帧，间隔不少于 ${minimumInterval} 秒`:trigger==='算法事件'?'由已绑定算法事件触发':`收集置信度 ${selected?.confidence_min??0.35}–${selected?.confidence_max??0.65} 的检测结果`
  const filterSummary=[qualityFilter?'过滤低质量帧':'保留全部画质',dedup?'去除相似帧':'不去重',privacyMask?'遮挡人脸':'不做隐私遮挡'].join('、')
  const outputSummary=`保存到${datasetName?`“${datasetName}”`:`${outputTarget}`}，保留 ${retentionDays} 天`

  const captureConfig=()=>({
    ...(selected?.config??{}),
    dataset_id:outputTarget.includes('数据集')||outputTarget.includes('难例')?datasetId:'',
    retention_days:retentionDays,
    interval_seconds:intervalSeconds,
    images_per_interval:imagesPerInterval,
    scene_change_threshold:sceneThreshold,
    min_interval_seconds:minimumInterval,
  })

  const policyPayload=()=>({
    name:policyName.trim()||selected?.name,
    trigger_type:trigger,
    fps:trigger==='时间间隔'?effectiveFps:trigger==='场景变化'?1/Math.max(minimumInterval,0.1):effectiveFps,
    representative_rule:trigger==='场景变化'?'每次场景变化保留1帧':'每个采样时刻保留1帧',
    quality_filter:qualityFilter,
    dedup,
    privacy_mask:privacyMask,
    output_target:outputTarget,
    config:captureConfig(),
  })

  const flash = (message: string, tone: 'success' | 'error' = 'success') => {
    setNotice(message)
    setNoticeTone(tone)
    window.setTimeout(() => setNotice(''), 2400)
  }

  const savePolicy = async () => {
    if (!selected) return
    if(!triggerAvailable)return flash('该触发方式尚未绑定执行器，请选择可执行方式','error')
    setSaving(true)
    try {
      await apiRequest<CapturePolicy>(`/api/capture-policies/${selected.id}`, { method: 'PATCH', body: JSON.stringify(policyPayload()) })
      await Promise.all([reload(),versionsApi.reload()])
      flash('配置已保存为草稿，可试运行后发布')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '保存失败', 'error')
    } finally {
      setSaving(false)
    }
  }

  const deletePolicy = async () => {
    if (!selected || !await confirm({ title: '删除截帧策略', message: `将删除“${selected.name}”及其测试运行记录；已写入数据集的样本会保留。`, confirmLabel: '确认删除', tone: 'danger' })) return
    setSaving(true)
    try {
      await apiRequest(`/api/capture-policies/${selected.id}`, { method: 'DELETE' })
      setSelectedId('')
      setRun(null)
      await reload()
      flash('截帧策略已删除')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '删除截帧策略失败', 'error')
    } finally {
      setSaving(false)
    }
  }

  const publishPolicy = async () => {
    if (!selected) return
    if(!triggerAvailable)return flash('当前触发方式没有可执行运行时，不能发布','error')
    try {
      const published = await apiRequest<CapturePolicy>(`/api/capture-policies/${selected.id}/publish`, { method: 'POST' })
      await Promise.all([reload(),versionsApi.reload()])
      flash(`策略已发布为 v${published.version}`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '发布失败', 'error')
    }
  }

  const testCaptureEffect = async () => {
    if (!selected) return
    if (!cameraId) return flash('请先选择一个真实视频点位', 'error')
    if(!triggerAvailable)return flash('该触发方式需先绑定模型或事件执行器','error')
    setTestingEffect(true)
    try {
      const result = await apiRequest<CaptureRun>(`/api/capture-policies/${selected.id}/preview-run`, {
        method: 'POST',
        body: JSON.stringify({
          source_id:cameraId,
          seconds:testSeconds,
          trigger_type:trigger,
          fps:policyPayload().fps,
          quality_filter:qualityFilter,
          dedup,
          privacy_mask:privacyMask,
          config:captureConfig(),
        }),
      })
      setRun(result)
      setFrameFilter('all')
      setSelectedPreviewIndex(0)
      flash(`真实测试完成：读取 ${result.tested_seconds?.toFixed(1) ?? testSeconds} 秒，保留 ${result.kept} 张图片`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '截帧效果测试失败', 'error')
    } finally {
      setTestingEffect(false)
    }
  }

  const createPolicy = async () => {
    if (!draftName.trim()) return
    try {
      const created = await apiRequest<CapturePolicy>('/api/capture-policies', {
        method: 'POST',
        body: JSON.stringify({ name: draftName, trigger_type: '时间间隔', scope: '全部点位', scope_count: camerasApi.data.total, fps: 0.2, output_target:'数据集候选池', config:{dataset_id:datasetsApi.data.items[0]?.id??'',retention_days:30,interval_seconds:5,images_per_interval:1} }),
      })
      await reload()
      setSelectedId(created.id)
      setShowCreate(false)
      flash('新截帧策略已创建')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '创建失败', 'error')
    }
  }

  const extractUploadedVideo = async () => {
    if (!selected || !videoFile) return flash('请选择视频文件', 'error')
    if(!triggerAvailable)return flash('该触发方式需先绑定模型或事件执行器','error')
    setUploading(true)
    try {
      await apiRequest<CapturePolicy>(`/api/capture-policies/${selected.id}`, { method: 'PATCH', body: JSON.stringify(policyPayload()) })
      const form = new FormData()
      form.append('file', videoFile)
      if(cameraId)form.append('camera_id',cameraId)
      const result = await apiRequest<CaptureRun>(`/api/capture-policies/${selected.id}/extract-video`, { method: 'POST', body: form })
      setRun(result)
      setFrameFilter('all')
      setSelectedPreviewIndex(0)
      await Promise.all([reload(),versionsApi.reload(),datasetsApi.reload()])
      setShowUpload(false)
      setVideoFile(null)
      flash(`真实视频截帧完成，保存 ${result.kept} 帧${result.dataset_result?`并写入数据集 v${result.dataset_result.version}`:''}`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '视频截帧失败', 'error')
    } finally {
      setUploading(false)
    }
  }

  const rollbackPolicy=async(version:number)=>{
    if(!selected)return
    try{const restored=await apiRequest<CapturePolicy&{rolled_back_from:number}>(`/api/capture-policies/${selected.id}/rollback`,{method:'POST',body:JSON.stringify({version})});await Promise.all([reload(),versionsApi.reload()]);flash(`已从 v${version} 恢复并发布为 v${restored.version}`)}catch(reason){flash(reason instanceof Error?reason.message:'回滚失败','error')}
  }

  const copyEstimate=async()=>{
    const dailyGb=(run?.estimate_daily_gb ?? estimate * 0.00019 * 24).toFixed(1)
    const content=[
      `截帧策略：${selected?.name ?? '未选择'}`,
      `触发规则：${triggerSummary}`,
      `处理规则：${filterSummary}`,
      `每小时生成：${estimate.toLocaleString()} 帧`,
      `每日存储：${dailyGb} GB`,
      `输出目标：${outputTarget}`,
      `保留期限：${retentionDays} 天`,
    ].join('\n')
    try{
      await navigator.clipboard.writeText(content)
      flash('估算结果已复制')
    }catch{
      flash('浏览器未允许访问剪贴板，请检查站点权限','error')
    }
  }

  const allPreviewFrames = run?.preview ?? []
  const previewFrames = useMemo(() => allPreviewFrames.filter((frame) => {
    if (frameFilter === 'kept') return !frame.disposition || frame.disposition === 'kept'
    if (frameFilter === 'filtered') return frame.disposition === 'quality_filtered' || frame.disposition === 'deduped'
    return true
  }), [allPreviewFrames, frameFilter])
  const filteredPreviewCount = allPreviewFrames.filter((frame) => frame.disposition === 'quality_filtered' || frame.disposition === 'deduped').length
  const activePreview = previewFrames[Math.min(selectedPreviewIndex, Math.max(previewFrames.length - 1, 0))]
  const viewerFrame = viewerIndex == null ? null : previewFrames[Math.min(viewerIndex, Math.max(previewFrames.length - 1, 0))]
  const changeViewerFrame=(direction:-1|1)=>setViewerIndex((current)=>current==null?null:(current+direction+previewFrames.length)%previewFrames.length)

  useEffect(()=>{
    if(viewerIndex==null)return
    const handleKey=(event:KeyboardEvent)=>{
      if(event.key==='Escape')setViewerIndex(null)
      if(event.key==='ArrowLeft')changeViewerFrame(-1)
      if(event.key==='ArrowRight')changeViewerFrame(1)
    }
    window.addEventListener('keydown',handleKey)
    return()=>window.removeEventListener('keydown',handleKey)
  },[viewerIndex,previewFrames.length])

  useEffect(()=>{
    setSelectedPreviewIndex(0)
    setViewerIndex(null)
  },[frameFilter,run?.id])

  return (
    <div className="page capture-page">
      <Notice message={notice} tone={noticeTone} />
      <PageHeader
        title="历史视频真实截帧"
        description="定义视频如何取帧、过滤和入库；发布后由任务或工作流引用执行"
        actions={<>
          <Button disabled={!selected || saving} variant="danger" icon={<Trash2 size={16}/>} onClick={() => void deletePolicy()}>删除策略</Button>
          <Button disabled={!selected} icon={<History size={16}/>} onClick={()=>setShowVersions(true)}>版本历史</Button>
          <Button disabled={!selected || !triggerAvailable} icon={<UploadCloud size={16}/>} onClick={() => setShowUpload(true)}>上传视频执行</Button>
          <Button disabled={!selected || !triggerAvailable || saving} onClick={() => void savePolicy()} icon={<Save size={16}/>}>{saving ? '正在保存…' : '保存草稿'}</Button>
          <Button disabled={!selected || !triggerAvailable} variant="primary" onClick={() => void publishPolicy()}>发布版本</Button>
        </>}
      />
      {error ? <InlineState error={error} problem={problem} onRetry={() => void reload()} /> : null}
      <div className="capture-workspace">
        <aside className="panel strategy-list">
          <div className="panel-header"><div><h2>策略列表</h2><p>{data.total} 个策略 · {data.items.filter((item) => item.status === '已发布').length} 个已发布</p></div><button className="square-add" aria-label="创建截帧策略" title="创建截帧策略" onClick={() => setShowCreate(true)}>+</button></div>
          {loading ? <InlineState loading /> : data.items.map((item) => <button key={item.id} onClick={() => setSelectedId(item.id)} className={item.id === selected?.id ? 'strategy-row active' : 'strategy-row'}><div><span className="strategy-icon"><Frame size={17}/></span><p><strong>{item.name}</strong><small>{item.trigger_type} · v{item.version}</small></p><ChevronRight size={15}/></div><div><span>{item.scope_count} 路视频</span><Status tone={item.status === '已发布' ? 'green' : item.status === '草稿' ? 'amber' : 'gray'}>{item.status}</Status></div></button>)}
          <div className="strategy-stats"><small>累计已保存</small><strong>{data.items.reduce((sum, item) => sum + item.total_saved, 0).toLocaleString()} <span>帧</span></strong><p>{data.total ? '统计来自真实截帧任务' : '创建策略后开始统计'}</p></div>
        </aside>

        {selected ? <>
        <section className="panel capture-form">
          <div className="form-head"><div><h2>{selected?.name ?? '请选择策略'}</h2><p>版本 v{selected?.version ?? 0} · {selected?.status ?? '—'}</p></div><Status tone={selected?.status === '已发布' ? 'green' : 'amber'}>{selected?.status ?? '未加载'}</Status></div>
          <div className="capture-rule-summary">
            <div className="capture-rule-summary-icon"><Sparkles size={18}/></div>
            <div><span>当前规则</span><strong>对“{selected.scope}”内的视频，{triggerSummary}；{filterSummary}；{outputSummary}。</strong></div>
          </div>
          <div className="capture-rule-flow" aria-label="截帧处理流程">
            <span><Video size={16}/><small>视频来源</small><strong>{selected.scope}</strong></span><ArrowRight size={16}/>
            <span><Gauge size={16}/><small>触发</small><strong>{triggerOptions.find((item)=>item.id===trigger)?.label}</strong></span><ArrowRight size={16}/>
            <span><SearchCheck size={16}/><small>处理</small><strong>过滤与去重</strong></span><ArrowRight size={16}/>
            <span><UploadCloud size={16}/><small>输出</small><strong>{outputTarget}</strong></span>
          </div>

          <div className="capture-config-grid">
          <div className="form-section">
            <div className="section-title"><span>01</span><div><h3>视频来源</h3><p>策略可被历史视频任务或工作流中的视频源调用</p></div></div>
            <div className="form-grid two">
              <label className="span-two">策略名称<input value={policyName} onChange={(event)=>setPolicyName(event.target.value)} maxLength={120}/></label>
              <label>策略范围<div className="select-control">{selected.scope} <ChevronRight size={14}/></div></label>
              <label>支持输入<div className="select-control">视频文件 / 工作流视频源</div></label>
              <label className="span-two">效果测试点位<select value={cameraId} onChange={(event)=>setCameraId(event.target.value)}><option value="">请选择已接入的视频点位</option>{camerasApi.data.items.map((camera)=><option key={camera.id} value={camera.id}>{camera.name} · {camera.id}</option>)}</select></label>
            </div>
            <div className="scope-summary"><Video size={16}/><span>当前范围包含 <strong>{selected.scope_count}</strong> 路视频</span><a href="#/video">查看视频资源</a></div>
          </div>

          <div className="form-section">
            <div className="section-title"><span>02</span><div><h3>什么时候截帧</h3><p>常规视频直接设置“每多少秒截多少张”；画面变化属于高级模式</p></div></div>
            <div className="trigger-mode-grid">
              {triggerOptions.map((option)=>{
                const Icon=option.icon
                return <button key={option.id} type="button" className={`trigger-mode-button${trigger===option.id?' active':''}`} disabled={!option.executable} aria-pressed={trigger===option.id} onClick={()=>setTrigger(option.id)}>
                  <Icon size={18}/><span><strong>{option.label}</strong><small>{option.description}</small></span>{option.executable?<Check className="trigger-check" size={15}/>:<em>待接入</em>}
                </button>
              })}
            </div>
            {triggerAvailable ? <div className="trigger-config">
              {trigger==='时间间隔'?<div className="capture-plain-frequency"><strong>截帧频率</strong><div><label>每<input aria-label="每多少秒" type="number" min="0.2" max="3600" step="0.2" value={intervalSeconds} onChange={(event)=>setIntervalSeconds(Math.max(0.2,Number(event.target.value)||0.2))}/><span>秒</span></label><label>截<input aria-label="截多少张" type="number" min="1" max="60" value={imagesPerInterval} onChange={(event)=>setImagesPerInterval(Math.max(1,Number(event.target.value)||1))}/><span>张</span></label></div><small>系统会在这段时间内均匀取图，不需要知道原视频有多少帧。</small></div>:null}
              {trigger==='场景变化'?<div className="form-grid two"><label>变化阈值<div className="slider-row"><input aria-label="场景变化阈值" type="range" min="0.03" max="0.5" step="0.01" value={sceneThreshold} onChange={(event)=>setSceneThreshold(Number(event.target.value))}/><b>{Math.round(sceneThreshold*100)}%</b></div><small>阈值越低，对画面变化越敏感。</small></label><label>最小截帧间隔<div className="number-with-unit"><input aria-label="最小截帧间隔秒数" type="number" min="0.2" max="3600" step="0.2" value={minimumInterval} onChange={(event)=>setMinimumInterval(Math.max(0.2,Number(event.target.value)||0.2))}/><span>秒</span></div><small>避免连续变化时短时间内产生大量相似帧。</small></label></div>:null}
            </div>:<div className="trigger-capability-warning"><AlertTriangle size={18}/><div><strong>当前方式还不能执行</strong><p>“{trigger}”需要先在模型管理或工作流中绑定推理/事件执行器。完成接入前不能保存、发布或上传视频执行。</p></div></div>}
          </div>

          <div className="form-section compact">
            <div className="section-title"><span>03</span><div><h3>如何处理候选帧</h3><p>根据数据用途决定是否过滤、去重或执行隐私处理</p></div></div>
            <div className="switch-list">
              <label><div><strong>视频质量过滤</strong><small>过滤模糊、黑屏和过曝帧</small></div><input aria-label="视频质量过滤" type="checkbox" checked={qualityFilter} onChange={(event)=>setQualityFilter(event.target.checked)} /></label>
              <label><div><strong>相似帧去重</strong><small>感知哈希相似度高于 92% 时只保留一帧</small></div><input aria-label="相似帧去重" type="checkbox" checked={dedup} onChange={(event)=>setDedup(event.target.checked)} /></label>
              <label><div><strong>隐私遮挡</strong><small>保存前自动遮挡人脸与车牌</small></div><input aria-label="隐私遮挡" type="checkbox" checked={privacyMask} onChange={(event)=>setPrivacyMask(event.target.checked)} /></label>
            </div>
          </div>
          <div className="form-section">
            <div className="section-title"><span>04</span><div><h3>保存到哪里</h3><p>真实截帧会记录来源、时间戳、策略版本和文件校验值</p></div></div>
            <div className="form-grid two">
              <label>输出目标<select value={outputTarget} onChange={(event)=>setOutputTarget(event.target.value)}><option>数据集候选池</option><option>难例候选池</option><option>事件证据</option><option>对象存储</option></select></label>
              <label>保留天数<input type="number" min="1" max="3650" value={retentionDays} onChange={(event)=>setRetentionDays(Math.max(1,Number(event.target.value)||1))}/></label>
              {outputTarget.includes('数据集')||outputTarget.includes('难例')?<label className="span-two">目标数据集<select value={datasetId} onChange={(event)=>setDatasetId(event.target.value)}><option value="">请选择数据集</option>{datasetsApi.data.items.map((dataset)=><option key={dataset.id} value={dataset.id}>{dataset.name} · v{dataset.version}</option>)}</select></label>:null}
            </div>
            <div className="publish-explanation"><History size={16}/><span><strong>发布版本不会自动开始持续监控。</strong>发布后请在视频处理任务或工作流中选择该策略，系统才会执行截帧。</span></div>
          </div>
          </div>
        </section>

        <aside className="panel capture-preview">
          <div className="preview-head"><div><h2>测试截帧查看器</h2><p>{selectedCamera ? `${selectedCamera.name} · ${selectedCamera.id}` : '先选择一个视频点位'}</p></div><Button disabled={!cameraId || !triggerAvailable || testingEffect} variant="primary" icon={<Play size={14}/>} onClick={() => void testCaptureEffect()}>{testingEffect ? '正在生成…' : '生成测试截帧'}</Button></div>
          <div className="capture-test-duration" aria-label="测试时长"><span>测试时长</span><div>{[5,10,30].map((seconds)=><button key={seconds} className={testSeconds===seconds?'active':''} onClick={()=>setTestSeconds(seconds)}>{seconds} 秒</button>)}</div></div>
          <div className="capture-preview-note"><Video size={16}/><span>真实请求所选点位并按当前未保存配置执行。测试只生成临时预览，不写数据集，不增加累计样本。</span></div>
          {run?.execution_mode==='capture_preview' && allPreviewFrames.length ? <div className="capture-frame-filter"><span>候选帧预览 <b>{allPreviewFrames.length}</b></span><div role="tablist" aria-label="候选帧筛选"><button role="tab" aria-selected={frameFilter==='all'} className={frameFilter==='all'?'active':''} onClick={()=>setFrameFilter('all')}>全部 {allPreviewFrames.length}</button><button role="tab" aria-selected={frameFilter==='kept'} className={frameFilter==='kept'?'active':''} onClick={()=>setFrameFilter('kept')}>已保留 {run.kept}</button><button role="tab" aria-selected={frameFilter==='filtered'} className={frameFilter==='filtered'?'active':''} onClick={()=>setFrameFilter('filtered')}>已过滤 {filteredPreviewCount}</button></div></div> : null}
          {activePreview ? <div className="capture-viewer">
            <div className="capture-viewer-toolbar"><span><Images size={14}/>第 {Math.min(selectedPreviewIndex + 1, previewFrames.length)} / {previewFrames.length} 帧 · {frameDisposition(activePreview).label}</span><a href={captureArtifactUrl(activePreview.uri)} target="_blank" rel="noreferrer"><ExternalLink size={13}/>打开原图</a></div>
            <button className="capture-video capture-video-open" onClick={()=>setViewerIndex(selectedPreviewIndex)} aria-label={`放大查看第 ${Math.min(selectedPreviewIndex + 1, previewFrames.length)} 帧`}><AuthenticatedImage src={captureArtifactUrl(activePreview.uri)} alt={`测试截帧 ${Math.min(selectedPreviewIndex + 1, previewFrames.length)}`}/><span className={`capture-video-label ${frameDisposition(activePreview).tone}`}>{frameDisposition(activePreview).label} · {((activePreview.captured_at_ms??0)/1000).toFixed(1)}s</span><span className="capture-video-action"><Images size={14}/>查看大图</span></button>
            {activePreview.rejection_reason ? <div className="capture-frame-reason"><AlertTriangle size={14}/><span>{activePreview.rejection_reason}</span></div> : null}
            {previewFrames.length>1?<div className="capture-frame-strip" aria-label="测试截帧列表">{previewFrames.map((frame,index)=><button key={frame.frame_id??frame.uri} className={`${index===selectedPreviewIndex?'active ':''}${frame.disposition && frame.disposition!=='kept'?'filtered':''}`} aria-label={`放大查看第 ${index+1} 帧，${frameDisposition(frame).label}，视频 ${((frame.captured_at_ms??0)/1000).toFixed(1)} 秒`} aria-pressed={index===selectedPreviewIndex} onClick={()=>{setSelectedPreviewIndex(index);setViewerIndex(index)}}><AuthenticatedImage src={captureArtifactUrl(frame.uri)} alt=""/><em>{frameDisposition(frame).label}</em><span>{((frame.captured_at_ms??0)/1000).toFixed(1)}s</span></button>)}</div>:null}
          </div> : null}
          {run ? <div className="test-result is-real">
            <div className="success-title"><span><Check size={15}/></span><div><strong>{run.execution_mode==='capture_preview'?'截帧效果测试完成':'真实视频处理完成'}</strong><small>{run.execution_mode==='capture_preview'?`读取 ${run.tested_seconds?.toFixed(1) ?? testSeconds} 秒，解码 ${run.decoded_frames ?? 0} 帧，最终保留 ${run.kept} 帧`:`实际命中 ${run.matched} 帧，保留 ${run.kept} 帧${run.dataset_result?`，已写入数据集 v${run.dataset_result.version}`:''}`}</small></div></div>
            {run.execution_mode==='capture_preview'?<div className="capture-fps-metrics"><div><span>当前配置</span><strong>{intervalSeconds} 秒 <small>{imagesPerInterval} 张</small></strong></div><div><span>测试时长</span><strong>{run.tested_seconds?.toFixed(1) ?? testSeconds} <small>秒</small></strong></div><div><span>实际保留</span><strong>{run.kept} <small>张</small></strong></div><div><span>平均间隔</span><strong>{run.average_interval_ms!=null?(run.average_interval_ms/1000).toFixed(2):'—'} <small>秒</small></strong></div></div>:null}
            {run.kept===0 && run.preview.length?<div className="capture-no-frame"><AlertTriangle size={16}/><span>所有候选帧都被过滤。图片已保留在上方“已过滤”中，可点击查看大图和具体原因。</span></div>:null}
            {!run.preview.length?<div className="capture-no-frame"><AlertTriangle size={16}/><span>当前片段没有命中任何采样时刻。可缩短采样间隔或延长测试时长后重试。</span></div>:null}
            <div className="filter-stats"><span>采样候选 <b>{run.matched}</b></span><span>质量过滤 <b>{run.quality_filtered}</b></span><span>相似去重 <b>{run.deduped}</b></span><span>实际保留 <b>{run.kept}</b></span></div>
          </div> : <div className="preview-empty"><Clock3 size={28}/><strong>查看真实截帧率和画面</strong><p>选择点位和测试时长，系统会读取实际视频并展示每一张保留帧的时间点。</p></div>}
          <div className="estimate-box"><div><Clock3 size={16}/><strong>当前规则估算</strong></div><dl><div><dt>每小时候选帧</dt><dd>约 {estimate.toLocaleString()} 帧</dd></div><div><dt>每日存储</dt><dd>约 {(run?.estimate_daily_gb ?? estimate * 0.00019 * 24).toFixed(1)} GB</dd></div><div><dt>截帧规则</dt><dd>{triggerOptions.find((item)=>item.id===trigger)?.label}</dd></div><div><dt>输出目标</dt><dd>{outputTarget}</dd></div></dl><button onClick={()=>void copyEstimate()}><Copy size={14}/>复制估算结果</button></div>
        </aside>
        </> : <section className="panel capture-empty-state"><Frame size={34}/><h2>尚未创建截帧策略</h2><p>先创建策略，再配置视频来源、采样触发、质量过滤、去重、隐私遮挡和输出目标。</p><Button variant="primary" onClick={()=>setShowCreate(true)}>创建第一个策略</Button></section>}
      </div>
      {showCreate ? <Modal title="创建截帧策略" description="创建后先处于草稿状态" onClose={() => setShowCreate(false)} footer={<><Button onClick={() => setShowCreate(false)}>取消</Button><Button variant="primary" onClick={() => void createPolicy()}>创建策略</Button></>}><div className="modal-form"><label>策略名称<input value={draftName} onChange={(event) => setDraftName(event.target.value)} /></label><label>默认范围<input value="全部点位" readOnly /></label><label>默认截帧规则<input value="每 5 秒截 1 张" readOnly /></label></div></Modal> : null}
      {showUpload ? <Modal title="上传历史视频并真实截帧" description={`按“${selected?.name ?? '当前策略'}”逐帧解码、过滤并生成可追溯数据`} onClose={() => setShowUpload(false)} footer={<><Button onClick={() => setShowUpload(false)}>取消</Button><Button disabled={!videoFile || !triggerAvailable || uploading} variant="primary" onClick={() => void extractUploadedVideo()}>{uploading ? '正在真实处理…' : '开始截帧'}</Button></>}><div className="modal-form"><label>选择视频文件<input type="file" accept="video/mp4,video/avi,video/quicktime,video/x-matroska,video/webm" onChange={(event) => setVideoFile(event.target.files?.[0] ?? null)} /></label><label>关联点位<select value={cameraId} onChange={(event)=>setCameraId(event.target.value)}><option value="">历史文件（无点位）</option>{camerasApi.data.items.map((camera)=><option key={camera.id} value={camera.id}>{camera.name} · {camera.id}</option>)}</select></label><label>实际执行规则<textarea value={triggerSummary} readOnly /></label><label>处理与输出<textarea value={`${filterSummary}；${outputSummary}`} readOnly /></label><div className="upload-execution-note"><Check size={17}/><span>系统将真实读取视频并执行上述规则，最多保存 500 帧。每帧记录视频时间、策略版本、触发原因、SHA256 和质量分。</span></div>{!triggerAvailable?<div className="trigger-capability-warning"><AlertTriangle size={18}/><div><strong>当前触发方式不可执行</strong><p>请关闭窗口并改选固定频率、定时采样或画面变化。</p></div></div>:null}</div></Modal> : null}
      {viewerFrame && viewerIndex!=null ? <Modal title={`截帧图片 ${viewerIndex+1} / ${previewFrames.length}`} description={`${selectedCamera?.name ?? run?.source_name ?? '历史视频'} · ${frameDisposition(viewerFrame).label} · 视频时间 ${((viewerFrame.captured_at_ms??0)/1000).toFixed(3)} 秒`} onClose={()=>setViewerIndex(null)} footer={<><a className="button secondary" href={captureArtifactUrl(viewerFrame.uri)} target="_blank" rel="noreferrer"><ExternalLink size={15}/>打开原始文件</a><Button onClick={()=>setViewerIndex(null)}>关闭</Button></>}><div className="capture-image-viewer"><div className="capture-image-stage"><AuthenticatedImage src={captureArtifactUrl(viewerFrame.uri)} alt={`截帧大图 ${viewerIndex+1}`}/>{previewFrames.length>1?<><button className="previous" aria-label="上一帧" onClick={()=>changeViewerFrame(-1)}><ChevronLeft size={24}/></button><button className="next" aria-label="下一帧" onClick={()=>changeViewerFrame(1)}><ChevronRight size={24}/></button></>:null}</div>{viewerFrame.rejection_reason?<div className="capture-frame-reason viewer"><AlertTriangle size={15}/><span><strong>{frameDisposition(viewerFrame).label}：</strong>{viewerFrame.rejection_reason}</span></div>:null}<dl><div><dt>帧序号</dt><dd>{viewerIndex+1} / {previewFrames.length}</dd></div><div><dt>视频时间</dt><dd>{((viewerFrame.captured_at_ms??0)/1000).toFixed(3)} 秒</dd></div><div><dt>清晰度</dt><dd>{viewerFrame.sharpness?.toFixed(1) ?? '—'}</dd></div><div><dt>亮度</dt><dd>{viewerFrame.brightness?.toFixed(1) ?? '—'}</dd></div><div><dt>触发分数</dt><dd>{viewerFrame.trigger_score!=null?`${(viewerFrame.trigger_score*100).toFixed(1)}%`:'—'}</dd></div><div><dt>运行任务</dt><dd>{run?.id ?? '—'}</dd></div><div><dt>帧 ID</dt><dd>{viewerFrame.frame_id ?? '临时预览帧'}</dd></div><div><dt>执行结果</dt><dd>{frameDisposition(viewerFrame).label}</dd></div></dl>{previewFrames.length>1?<div className="capture-viewer-strip">{previewFrames.map((frame,index)=><button key={frame.frame_id??frame.uri} className={`${index===viewerIndex?'active ':''}${frame.disposition && frame.disposition!=='kept'?'filtered':''}`} onClick={()=>setViewerIndex(index)} aria-label={`查看第 ${index+1} 帧，${frameDisposition(frame).label}`}><AuthenticatedImage src={captureArtifactUrl(frame.uri)} alt=""/><em>{frameDisposition(frame).label}</em><span>{((frame.captured_at_ms??0)/1000).toFixed(1)}s</span></button>)}</div>:null}</div></Modal> : null}
      {showVersions&&selected?<Modal title={`${selected.name} · 版本历史`} description="生产版本不可变；回滚会恢复历史快照并生成新的发布版本" onClose={()=>setShowVersions(false)} footer={<Button onClick={()=>setShowVersions(false)}>关闭</Button>}><div className="capture-version-list">{versionsApi.data.items.map((version)=><div key={version.version}><span>v{version.version}</span><p><strong>{version.source_version?`从 v${version.source_version} 回滚恢复`:'正式发布版本'}</strong><small>{version.created_by} · {new Date(version.published_at).toLocaleString('zh-CN')} · {version.config_hash.slice(0,10)}</small></p><Status tone={version.version===selected.version?'green':'gray'}>{version.version===selected.version?'当前版本':'历史版本'}</Status>{version.version!==selected.version?<Button variant="ghost" onClick={()=>void rollbackPolicy(version.version)}>回滚</Button>:null}</div>)}</div></Modal>:null}
    </div>
  )
}
