import { useEffect, useMemo, useState } from 'react'
import { AlertTriangle, CheckCircle2, ChevronLeft, ChevronRight, CircleStop, Cloud, Database, FileJson, FileText, Flame, Gauge, Image as ImageIcon, ListFilter, Play, RotateCcw, Timer, Trash2, Video, XCircle } from 'lucide-react'
import { apiRequest, useApi } from '../api/client'
import type {
  CameraRecord,
  DatasetPreflightReport,
  DatasetRecord,
  EvaluationGateCheck,
  EvaluationMetrics,
  EvaluationRecord,
  ListResponse,
  ModelRecord,
} from '../api/types'
import { Button, InlineState, Modal, Notice, PageHeader, PrimaryCreate, Progress, Status, Toolbar } from '../components/Primitives'
import { useConfirmDialog } from '../components/ConfirmDialogProvider'
import { AuthenticatedImage } from '../components/AuthenticatedImage'
import { evaluationSampleNumber, isEvaluationSamplePageCurrent } from '../evaluationPresentation'

const emptyEvaluations: ListResponse<EvaluationRecord> = { items: [], total: 0 }
const emptyModels: ListResponse<ModelRecord> = { items: [], total: 0 }
const emptyDatasets: ListResponse<DatasetRecord> = { items: [], total: 0 }
const emptyCameras: ListResponse<CameraRecord> = { items: [], total: 0 }
const emptyDatasetPreflight: DatasetPreflightReport = {
  dataset_id:'',version:0,generated_at:'',detail_available:false,declared_samples:0,analyzed_samples:0,split_counts:{},
  duplicate_count:0,duplicate_group_count:0,duplicate_rate:0,leakage_count:0,leakage_sample_count:0,leakage_rate:0,
  missing_hash_count:0,missing_label_count:0,missing_label_rate:0,invalid_label_count:0,labeled_count:0,multimodal_contract_count:0,
  approved_review_count:0,rejected_review_count:0,pending_review_count:0,review_rate:0,production_evaluation_eligible_count:0,
  low_quality_count:0,low_quality_rate:0,corrupt_count:0,image_quality_analyzed_samples:0,blocking_issues:[],warnings:[],can_train:false,
  production_evaluation_blocking_issues:[],can_production_evaluate:false,
}
interface EvaluationSampleRecord {
  id:string; input_id:string; sequence:number; status:string; timestamp_ms:number; latency_ms:number
  true_positives:number; false_positives:number; false_negatives:number; true_negatives:number
  detections:Array<Record<string,unknown>>; ground_truth:Array<Record<string,unknown>>
  semantic_ground_truth?:SemanticResult|null; semantic?:SemanticResult; result:Record<string,unknown>
  input_image_uri?:string; annotated_image_uri?:string; error:string
  input_image_state?:'available'|'missing'|'not_recorded'; annotated_image_state?:'available'|'missing'|'not_recorded'
  artifact_state?:'available'|'missing'|'not_recorded'
  truth_available?:boolean; feedback_available?:boolean
  failure_types:string[]; feedback_dataset_id:string; feedback_dataset_version:number
  feedback_sample_id:string; feedback_at?:string|null; feedback_by:string
}
interface EvaluationSamplePage extends ListResponse<EvaluationSampleRecord> {
  evaluation_id:string; model_role:'primary'|'baseline'; failure_only:boolean
  page:number; page_size:number; pages:number
  failure_total:number; feedback_total:number; artifact_available_total:number
  sample_source:'persisted'|'report_snapshot'
  summary:{true_positives:number;false_positives:number;false_negatives:number;true_negatives:number;mean_latency_ms:number}
}
interface EvaluationFeedbackResponse {
  dataset:DatasetRecord; dataset_version:number; created_count:number; duplicate_count:number
  already_feedback_count:number; created_sample_ids:string[]
}
const emptySamplePage:EvaluationSamplePage = {evaluation_id:'',model_role:'primary',failure_only:false,items:[],total:0,page:1,page_size:24,pages:0,failure_total:0,feedback_total:0,artifact_available_total:0,sample_source:'persisted',summary:{true_positives:0,false_positives:0,false_negatives:0,true_negatives:0,mean_latency_ms:0}}

type SourceKind = 'dataset' | 'camera'

const FIRE_MULTIMODAL_PROMPT = `判断图片中是否存在明火或烟雾。不要输出Markdown，仅输出以下JSON：
{"fire":boolean,"smoke":boolean,"risk_level":"none|low|medium|high","description":string,"evidence":string[]}`

function isMultimodalModel(model?: ModelRecord) {
  return Boolean(model && (model.type.includes('多模态') || model.type.includes('语言')))
}

type GateProfile = 'production' | 'exploratory'

function gateDefaults(model?: ModelRecord, profile: GateProfile = 'production') {
  const semantic = isMultimodalModel(model)
  if (profile === 'exploratory') return {
    min_samples: 1, min_success_rate: 50, max_p95_latency_ms: 30000, min_precision: 0, min_recall: 0,
  }
  return {
    min_samples: semantic ? 30 : 50,
    min_success_rate: 99,
    max_p95_latency_ms: semantic ? 5000 : 2000,
    min_precision: semantic ? 85 : 80,
    min_recall: semantic ? 90 : 85,
  }
}

type SemanticResult = { fire:boolean; smoke:boolean; risk_level:string; description:string; evidence:string[] }

function semanticPayload(result?: Record<string, unknown>): Record<string, unknown> | null {
  if (!result) return null
  const direct = typeof result.structured === 'object' && result.structured ? result.structured as Record<string, unknown> : result
  let candidate = direct
  if (!('fire' in candidate) && typeof result.text === 'string') {
    const text = result.text.trim().replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '')
    const start = text.indexOf('{'); const end = text.lastIndexOf('}')
    if (start >= 0 && end > start) {
      try { candidate = JSON.parse(text.slice(start, end + 1)) as Record<string, unknown> } catch { return null }
    }
  }
  return candidate
}

function parseSemanticResult(result?: Record<string, unknown>, semantic?: SemanticResult): SemanticResult | null {
  const candidate = semantic && (typeof semantic.fire === 'boolean' || typeof semantic.smoke === 'boolean')
    ? semantic as Record<string, unknown>
    : semanticPayload(result)
  if (!candidate || (!('fire' in candidate) && !('smoke' in candidate))) return null
  return {
    fire: candidate.fire === true,
    smoke: candidate.smoke === true,
    risk_level: String(candidate.risk_level ?? 'none'),
    description: String(candidate.description ?? ''),
    evidence: Array.isArray(candidate.evidence) ? candidate.evidence.map(String) : [],
  }
}

function semanticContractIssues(result?: Record<string, unknown>, semantic?: SemanticResult) {
  const candidate = semanticPayload(result) ?? semantic
  if (!candidate) return ['无法解析 JSON']
  const checks:Array<[keyof SemanticResult, string]> = [
    ['fire', 'boolean'], ['smoke', 'boolean'], ['risk_level', 'string'], ['description', 'string'], ['evidence', 'array'],
  ]
  return checks.flatMap(([field, expected]) => {
    const value = candidate[field]
    const valid = expected === 'array' ? Array.isArray(value) : typeof value === expected
    return valid ? [] : [`${field} 应为 ${expected}`]
  })
}

const initialDraft = {
  name: '',
  model_id: '',
  baseline_model_id: '',
  dataset_id: '',
  camera_id: '',
  type: '综合评测',
  max_samples: 100,
  max_video_frames: 30,
  prompt: '',
  gate_profile: 'production' as GateProfile,
  min_samples: 50,
  min_success_rate: 99,
  max_p95_latency_ms: 2000,
  min_precision: 80,
  min_recall: 85,
}

function percent(value: number | undefined) {
  return value === undefined ? '—' : `${(value * 100).toFixed(1)}%`
}

function delta(value: number | undefined, mode: 'percent' | 'latency' = 'percent') {
  if (value === undefined) return '无基线'
  if (mode === 'latency') return `${value > 0 ? '+' : ''}${value.toFixed(1)} ms`
  return `${value > 0 ? '+' : ''}${(value * 100).toFixed(1)}%`
}

function formatGateActual(gate: EvaluationGateCheck) {
  if (gate.actual === null || gate.actual === undefined) return '无标注数据'
  if (typeof gate.actual === 'boolean') return gate.actual ? '完整' : '不完整'
  if (typeof gate.actual !== 'number') return String(gate.actual)
  if (['推理成功率', '精确率', '召回率', 'JSON契约率', '明火召回率', '烟雾召回率'].includes(gate.name)) return `${(gate.actual * 100).toFixed(1)}%`
  if (gate.name === 'P95延迟') return `${gate.actual.toFixed(1)} ms`
  return gate.actual.toLocaleString('zh-CN')
}

function statusTone(status: string): 'green' | 'amber' | 'red' | 'blue' | 'gray' {
  if (status === '通过') return 'green'
  if (status === '失败') return 'red'
  if (status === '运行中') return 'blue'
  if (status === '排队中') return 'amber'
  if (status === '已取消') return 'gray'
  return status === '未通过' ? 'amber' : 'gray'
}

function evaluationFailureLabel(sample: EvaluationSampleRecord) {
  const labels = sample.failure_types.map((kind) => kind === 'false_positive' ? '误报' : kind === 'false_negative' ? '漏报' : '推理错误')
  return labels.join(' + ') || '通过'
}

function radarPoints(metrics?: EvaluationMetrics) {
  const values = metrics
    ? [metrics.precision, metrics.recall, Math.max(0, 1 - metrics.p95_latency_ms / 5000), metrics.success_rate, metrics.f1]
    : [0, 0, 0, 0, 0]
  return values.map((value, index) => {
    const angle = -Math.PI / 2 + index * Math.PI * 2 / 5
    const radius = 95 * Math.max(0, Math.min(1, value))
    return `${(Math.cos(angle) * radius).toFixed(1)},${(Math.sin(angle) * radius).toFixed(1)}`
  }).join(' ')
}

export default function EvaluationCenter() {
  const confirm = useConfirmDialog()
  const evaluationsApi = useApi<ListResponse<EvaluationRecord>>('/api/evaluations', emptyEvaluations)
  const modelsApi = useApi<ListResponse<ModelRecord>>('/api/models', emptyModels)
  const datasetsApi = useApi<ListResponse<DatasetRecord>>('/api/datasets', emptyDatasets)
  const camerasApi = useApi<ListResponse<CameraRecord>>('/api/cameras', emptyCameras)
  const [selectedId, setSelectedId] = useState('')
  const [showCreate, setShowCreate] = useState(false)
  const [showReport, setShowReport] = useState(false)
  const [showBenchmarks, setShowBenchmarks] = useState(false)
  const [createStep, setCreateStep] = useState(1)
  const [sourceKind, setSourceKind] = useState<SourceKind>('dataset')
  const [draft, setDraft] = useState(initialDraft)
  const [submitting, setSubmitting] = useState(false)
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')
  const [previewIndex, setPreviewIndex] = useState(0)
  const [samplePage, setSamplePage] = useState(1)
  const [failedOnly, setFailedOnly] = useState(false)
  const [selectedFeedbackSamples, setSelectedFeedbackSamples] = useState<string[]>([])
  const [feedbackDatasetId, setFeedbackDatasetId] = useState('')
  const [feedbackNote, setFeedbackNote] = useState('测评失败样本回流，进入人工质检')
  const [feedbackResult, setFeedbackResult] = useState<EvaluationFeedbackResponse|null>(null)
  const [previewImageSize, setPreviewImageSize] = useState({width:0,height:0})

  const sorted = useMemo(() => [...evaluationsApi.data.items].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at)), [evaluationsApi.data.items])
  const active = sorted.find((item) => item.id === selectedId) ?? sorted[0]
  const report = active?.report
  const metrics = report?.primary?.metrics
  const deltas = report?.comparison?.deltas
  const gates = report?.gate_checks ?? []
  const gateSummary = report?.gate_summary
  const boundModel = modelsApi.data.items.find((item) => item.id === report?.bindings?.model_id)
  const samplesApi = useApi<EvaluationSamplePage>(active?.id ? `/api/evaluations/${active.id}/samples?page=${samplePage}&page_size=24${failedOnly ? '&failure_only=true' : ''}` : null, emptySamplePage)
  const samplesReady = Boolean(active?.id) && isEvaluationSamplePageCurrent(samplesApi.data, {evaluationId:active?.id??'',modelRole:'primary',failureOnly:failedOnly,page:samplePage})
  const samplePageData = samplesReady ? samplesApi.data : emptySamplePage
  const samplesLoading = samplesApi.loading || !samplesReady
  const previews = samplesReady ? samplePageData.items.length ? samplePageData.items : report?.primary?.previews ?? [] : []
  const activePreview = previews[Math.min(previewIndex, Math.max(0, previews.length - 1))]
  const activePersistedSample = samplePageData.items[Math.min(previewIndex, Math.max(0, samplePageData.items.length - 1))]
  const activeGroundTruth = activePersistedSample?.ground_truth ?? []
  const activeSemantic = parseSemanticResult(activePreview?.result, activePreview?.semantic)
  const activePreviewImageUri = activePreview?.input_image_uri ?? activePreview?.annotated_image_uri
  const activePredictions = activeSemantic ? [] : activePreview?.detections ?? []
  const activeOverlayCount = activePredictions.length + activeGroundTruth.length
  const semanticResults = previews.map((preview) => parseSemanticResult(preview.result, preview.semantic)).filter(Boolean) as SemanticResult[]
  const fireHits = metrics?.fire_positive_inputs ?? semanticResults.filter((item) => item.fire).length
  const smokeHits = metrics?.smoke_positive_inputs ?? semanticResults.filter((item) => item.smoke).length
  const selectedDataset = datasetsApi.data.items.find((item) => item.id === draft.dataset_id)
  const datasetPreflightApi = useApi<DatasetPreflightReport>(
    sourceKind === 'dataset' && selectedDataset ? `/api/datasets/${selectedDataset.id}/preflight` : null,
    emptyDatasetPreflight,
  )
  const datasetPreflight = datasetPreflightApi.data.dataset_id === selectedDataset?.id && datasetPreflightApi.data.version === selectedDataset?.version
    ? datasetPreflightApi.data
    : emptyDatasetPreflight
  const selectedCamera = camerasApi.data.items.find((item) => item.id === draft.camera_id)
  const selectedModel = modelsApi.data.items.find((item) => item.id === draft.model_id)
  const onlinePlayableCameras = useMemo(
    () => camerasApi.data.items.filter((camera) => camera.status === '在线' && Boolean(camera.stream_uri || camera.protocol === 'GB28181')),
    [camerasApi.data.items],
  )
  const sourceEvaluationDatasetId = report?.bindings?.dataset_id ?? ''
  const feedbackDatasets = useMemo(
    () => datasetsApi.data.items.filter((dataset) => dataset.id !== sourceEvaluationDatasetId),
    [datasetsApi.data.items, sourceEvaluationDatasetId],
  )
  const selectablePageFailures = samplePageData.items.filter((sample) => sample.feedback_available !== false && sample.failure_types.length > 0 && !sample.feedback_sample_id)
  const datasetInputCount = draft.gate_profile === 'production'
    ? datasetPreflight.production_evaluation_eligible_count
    : datasetPreflight.analyzed_samples
  const datasetBlockingIssues = draft.gate_profile === 'production'
    ? datasetPreflight.production_evaluation_blocking_issues
    : datasetPreflight.blocking_issues
  const datasetBlocked = sourceKind === 'dataset' && Boolean(selectedDataset) && !datasetPreflightApi.loading && (
    Boolean(datasetPreflightApi.error) || datasetBlockingIssues.length > 0
  )
  const expectedInputs = sourceKind === 'dataset'
    ? Math.min(draft.max_samples, datasetInputCount)
    : draft.max_video_frames
  const expectedCalls = expectedInputs * (draft.baseline_model_id ? 2 : 1)
  const estimatedSeconds = expectedCalls * Math.max(0, selectedModel?.health?.p95_latency_ms ?? selectedModel?.latency_ms ?? 0) / 1000
  const cannotAdvance = createStep === 1
    ? !draft.name.trim()
    : createStep === 2
      ? !draft.model_id || draft.baseline_model_id === draft.model_id
      : createStep === 3
      ? sourceKind === 'dataset'
        ? !selectedDataset || datasetPreflightApi.loading || datasetBlocked || expectedInputs < 1
        : !selectedCamera || !onlinePlayableCameras.some((camera) => camera.id === selectedCamera.id)
      : createStep === 4
        ? draft.min_samples < 1 || draft.min_samples > expectedInputs || (isMultimodalModel(selectedModel) && !draft.prompt.trim())
        : false
  useEffect(() => {
    setPreviewIndex(0)
    setSamplePage(1)
    setFailedOnly(false)
    setSelectedFeedbackSamples([])
    setFeedbackResult(null)
  }, [active?.id])
  useEffect(() => setPreviewIndex(0), [samplePage])
  useEffect(() => {
    if (!feedbackDatasets.some((dataset) => dataset.id === feedbackDatasetId)) {
      setFeedbackDatasetId(feedbackDatasets[0]?.id ?? '')
    }
  }, [feedbackDatasetId, feedbackDatasets])

  useEffect(() => {
    if (!evaluationsApi.data.items.some((item) => item.status === '运行中')) return
    const timer = window.setInterval(() => void evaluationsApi.reload({ silent: true }), 1200)
    return () => window.clearInterval(timer)
  }, [evaluationsApi.data.items, evaluationsApi.reload])
  useEffect(() => {
    if (active && ['通过','未通过','失败'].includes(active.status)) void samplesApi.reload({silent:true})
  }, [active?.id, active?.status, samplesApi.reload])

  const flash = (message: string, tone: 'success' | 'error' = 'success') => {
    setNotice(message)
    setNoticeTone(tone)
    window.setTimeout(() => setNotice(''), 2600)
  }

  const openCreate = () => {
    const firstModel = modelsApi.data.items.find((item) => !item.deleted_at)
    setDraft({
      ...initialDraft,
      model_id: firstModel?.id ?? '',
      prompt: isMultimodalModel(firstModel) ? FIRE_MULTIMODAL_PROMPT : '',
      ...gateDefaults(firstModel),
    })
    setSourceKind('dataset')
    setCreateStep(1)
    setShowCreate(true)
  }

  const changeSourceKind = (kind: SourceKind) => {
    setSourceKind(kind)
    setDraft((current) => {
      if (kind === 'camera') {
        return {
          ...current,
          dataset_id: '',
          camera_id: onlinePlayableCameras.some((camera) => camera.id === current.camera_id) ? current.camera_id : '',
          type: '性能评测',
          gate_profile: 'exploratory',
          ...gateDefaults(selectedModel, 'exploratory'),
        }
      }
      return { ...current, camera_id: '' }
    })
  }

  const createEvaluation = async () => {
    if (!draft.name.trim()) return flash('请输入评测名称', 'error')
    if (!draft.model_id) return flash('请选择主评测模型', 'error')
    if (draft.baseline_model_id === draft.model_id) return flash('A/B 基线不能与主模型相同', 'error')
    if (sourceKind === 'dataset' && !draft.dataset_id) return flash('请选择评测数据集', 'error')
    if (sourceKind === 'camera' && !draft.camera_id) return flash('请选择视频回放点位', 'error')
    if (sourceKind === 'camera' && !onlinePlayableCameras.some((camera) => camera.id === draft.camera_id)) return flash('所选视频点位当前不在线或不可播放', 'error')
    if (datasetBlocked) return flash(`数据集不能用于本次评测：${datasetBlockingIssues[0] ?? datasetPreflightApi.error}`, 'error')
    if (draft.min_samples > expectedInputs) return flash(`当前只有 ${expectedInputs} 个可执行输入，不满足成功输入下限 ${draft.min_samples}`, 'error')
    if (sourceKind === 'camera' && !draft.type.includes('性能')) return flash('视频点位没有真值标注，只能用于性能评测；准确率评测请选择数据集', 'error')
    if (isMultimodalModel(selectedModel) && !draft.prompt.trim()) return flash('多模态评测必须填写返回提示词和 JSON 契约', 'error')
    setSubmitting(true)
    try {
      if (sourceKind === 'camera') {
        await apiRequest(`/api/cameras/${draft.camera_id}/stream/start`, { method: 'POST' })
      }
      const created = await apiRequest<EvaluationRecord>('/api/evaluations', {
        method: 'POST',
        body: JSON.stringify({
          name: draft.name.trim(),
          model_id: draft.model_id,
          baseline_model_id: draft.baseline_model_id,
          dataset_id: sourceKind === 'dataset' ? draft.dataset_id : '',
          camera_id: sourceKind === 'camera' ? draft.camera_id : '',
          type: draft.type,
          max_samples: draft.max_samples,
          max_video_frames: draft.max_video_frames,
          prompt: draft.prompt,
          gate_profile: draft.gate_profile,
          gates: {
            min_samples: draft.min_samples,
            min_success_rate: draft.min_success_rate / 100,
            max_p95_latency_ms: draft.max_p95_latency_ms,
            min_precision: draft.min_precision / 100,
            min_recall: draft.min_recall / 100,
          },
          task_mode: true,
        }),
      })
      const started = await apiRequest<EvaluationRecord>(`/api/evaluations/${created.id}/actions`, {
        method: 'POST', body: JSON.stringify({ action: 'start' }),
      })
      setSelectedId(created.id)
      await Promise.all([evaluationsApi.reload(), modelsApi.reload()])
      setShowCreate(false)
      flash(`评测任务已启动：${started.phase}`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '创建评测失败', 'error')
    } finally {
      setSubmitting(false)
    }
  }

  const deleteEvaluation = async (item: EvaluationRecord) => {
    if (!await confirm({ title: '删除评测任务', message: `将删除“${item.name}”及其报告图片，此操作不可恢复。`, confirmLabel: '确认删除', tone: 'danger' })) return
    try {
      await apiRequest(`/api/evaluations/${item.id}`, { method: 'DELETE' })
      if (selectedId === item.id) setSelectedId('')
      await evaluationsApi.reload()
      flash('评测任务已删除')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '删除评测任务失败', 'error')
    }
  }

  const taskAction = async (action: 'start' | 'cancel' | 'retry') => {
    if (!active) return
    setSubmitting(true)
    try {
      const result = await apiRequest<EvaluationRecord>(`/api/evaluations/${active.id}/actions`, {
        method: 'POST', body: JSON.stringify({ action }),
      })
      await evaluationsApi.reload()
      flash(action === 'cancel' ? '已请求取消评测任务' : action === 'retry' ? '任务已重置为排队中' : `任务已启动：${result.phase}`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '任务操作失败', 'error')
    } finally { setSubmitting(false) }
  }

  const submitApproval = async () => {
    const modelId = report?.bindings?.model_id
    if (!modelId || !gateSummary?.release_eligible) return flash('只有生产门禁全部通过后才能提交审批，探索评测不能用于发布', 'error')
    if (!boundModel || !['评测通过', '已通过', '灰度中'].includes(boundModel.status)) return flash(`当前模型状态为“${boundModel?.status ?? '未知'}”，不能重复提交审批`, 'error')
    try {
      await apiRequest(`/api/models/${modelId}/actions`, {
        method: 'POST',
        body: JSON.stringify({ action: 'submit_approval', evaluation_id: active?.id ?? '', note: `评测报告 ${active?.id ?? ''} 门禁通过` }),
      })
      await modelsApi.reload()
      flash('已提交生产发布审批')
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '提交审批失败', 'error')
    }
  }

  const toggleFeedbackSample = (sampleId: string) => {
    setSelectedFeedbackSamples((current) => current.includes(sampleId) ? current.filter((id) => id !== sampleId) : [...current, sampleId])
  }

  const togglePageFailures = () => {
    const pageIds = selectablePageFailures.map((sample) => sample.id)
    const allSelected = pageIds.length > 0 && pageIds.every((id) => selectedFeedbackSamples.includes(id))
    setSelectedFeedbackSamples((current) => allSelected
      ? current.filter((id) => !pageIds.includes(id))
      : Array.from(new Set([...current, ...pageIds])))
  }

  const feedbackSelectedSamples = async () => {
    if (!active || !selectedFeedbackSamples.length) return flash('请先勾选误报、漏报或推理错误样本', 'error')
    if (!feedbackDatasetId) return flash('请先创建或选择独立的难例数据集', 'error')
    setSubmitting(true)
    try {
      const result = await apiRequest<EvaluationFeedbackResponse>(`/api/evaluations/${active.id}/samples/feedback`, {
        method: 'POST',
        body: JSON.stringify({ sample_ids: selectedFeedbackSamples, dataset_id: feedbackDatasetId, note: feedbackNote.trim() }),
      })
      setFeedbackResult(result)
      setSelectedFeedbackSamples([])
      await Promise.all([samplesApi.reload(), datasetsApi.reload()])
      flash(`已回流 ${result.created_count} 张原图到 ${result.dataset.name} v${result.dataset_version}`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '失败样本回流失败', 'error')
    } finally { setSubmitting(false) }
  }

  const metricRows = [
    { label: '推理成功率', value: percent(metrics?.success_rate), compare: delta(deltas?.success_rate), progress: (metrics?.success_rate ?? 0) * 100 },
    { label: 'Precision', value: metrics?.accuracy_available ? percent(metrics.precision) : '无标注', compare: delta(deltas?.precision), progress: (metrics?.precision ?? 0) * 100 },
    { label: 'Recall', value: metrics?.accuracy_available ? percent(metrics.recall) : '无标注', compare: delta(deltas?.recall), progress: (metrics?.recall ?? 0) * 100 },
    { label: 'F1', value: metrics?.accuracy_available ? percent(metrics.f1) : '无标注', compare: delta(deltas?.f1), progress: (metrics?.f1 ?? 0) * 100 },
    { label: 'P95 延迟', value: metrics ? `${metrics.p95_latency_ms.toFixed(1)} ms` : '—', compare: delta(deltas?.p95_latency_ms, 'latency'), progress: metrics ? Math.max(0, 100 - metrics.p95_latency_ms / 50) : 0 },
  ]
  const activeSemanticTruth = activePersistedSample?.semantic_ground_truth ?? activePreview?.semantic_ground_truth ?? null
  const activeContractIssues = semanticContractIssues(activePreview?.result, activePreview?.semantic)
  const semanticComparisons = activeSemantic && activeSemanticTruth ? [
    { field: 'fire', label: '明火', predicted: activeSemantic.fire ? '是' : '否', expected: activeSemanticTruth.fire ? '是' : '否', matched: activeSemantic.fire === activeSemanticTruth.fire },
    { field: 'smoke', label: '烟雾', predicted: activeSemantic.smoke ? '是' : '否', expected: activeSemanticTruth.smoke ? '是' : '否', matched: activeSemantic.smoke === activeSemanticTruth.smoke },
    { field: 'risk_level', label: '风险等级', predicted: activeSemantic.risk_level, expected: activeSemanticTruth.risk_level, matched: activeSemantic.risk_level === activeSemanticTruth.risk_level },
  ] : []
  const reportSource = report?.bindings?.dataset_id
    ? `数据集 ${report.bindings.dataset_id}`
    : report?.bindings?.camera_id
      ? `视频点位 ${report.bindings.camera_id}`
      : '未记录输入来源'
  const reportPrompt = String(active?.config?.prompt ?? '')

  return (
    <div className="page evaluation-page">
      <Notice message={notice} tone={noticeTone} />
      <PageHeader
        title="评测中心"
        description="以任务方式执行真实推理、阶段追踪、A/B 对比和发布门禁"
        actions={<><Button icon={<Database size={15} />} onClick={() => setShowBenchmarks(true)}>评测基准集</Button><PrimaryCreate onClick={openCreate}>创建评测</PrimaryCreate></>}
      />
      <section className="record-governance-note"><FileJson size={18}/><div><strong>评测报告是不可编辑的执行快照</strong><span>模型版本、样本输入、原始 JSON、指标和门禁结论保持一致；改变提示词、阈值或数据后请新建或重试任务。</span></div></section>
      {evaluationsApi.error ? <InlineState error={evaluationsApi.error} problem={evaluationsApi.problem} onRetry={() => void evaluationsApi.reload()} /> : null}

      <div className="evaluation-highlight panel">
        <div>
          <Status tone={active ? statusTone(active.status) : 'gray'}>{active?.status ?? '暂无结果'}</Status>
          <h2>{active?.name ?? '等待创建真实评测任务'}</h2>
          <p>{active ? `${active.model_version} · ${active.type} · ${active.phase || active.data_size}` : '选择模型与数据集或视频点位开始评测'}</p>
          {active?.data_origin==='demo'?<div className="evaluation-demo-notice"><AlertTriangle size={15}/><span>演示样例，不包含真实推理证据，不计入生产门禁和发布审批。</span></div>:null}
          {active ? <div className="evaluation-task-progress"><Progress value={active.progress ?? 0} tone={active.status === '失败' ? 'red' : 'blue'} /><span>{active.progress ?? 0}% · {active.error || active.phase}</span></div> : null}
        </div>
        <div className="compare-score"><span>综合得分</span><strong>{active ? active.score.toFixed(1) : '—'}<small>/100</small></strong></div>
        <div className="evaluation-task-actions">{active?.status === '排队中' ? <Button icon={<Play size={14}/>} disabled={submitting} onClick={() => void taskAction('start')}>启动</Button> : null}{active?.status === '运行中' ? <Button variant="danger" icon={<CircleStop size={14}/>} disabled={submitting} onClick={() => void taskAction('cancel')}>取消</Button> : null}{active && ['失败','已取消','未通过'].includes(active.status) ? <Button icon={<RotateCcw size={14}/>} disabled={submitting} onClick={() => void taskAction('retry')}>重试</Button> : null}<Button variant="primary" icon={<FileText size={15} />} disabled={!active || ['排队中','运行中'].includes(active.status)} onClick={() => setShowReport(true)}>查看完整报告</Button></div>
      </div>

      <div className="evaluation-grid">
        <section className="panel radar-panel">
          <div className="panel-header"><div><h2>能力画像</h2><p>{report?.primary ? `${report.primary.model_name} ${report.primary.model_version}` : '尚无报告数据'}</p></div></div>
          <div className="radar-wrap">
            <svg viewBox="0 0 260 240" aria-label="评测能力雷达图">
              <g transform="translate(130 120)">
                {[1, .75, .5, .25].map((scale) => <polygon key={scale} points={`0,${-95 * scale} ${90 * scale},${-29 * scale} ${56 * scale},${77 * scale} ${-56 * scale},${77 * scale} ${-90 * scale},${-29 * scale}`} fill="none" stroke="#dde4ee" />)}
                {report?.baseline ? <polygon points={radarPoints(report.baseline.metrics)} fill="none" stroke="#8c98aa" strokeDasharray="4 3" /> : null}
                <polygon points={radarPoints(metrics)} fill="#315ef529" stroke="#315ef5" strokeWidth="2" />
              </g>
              <text x="130" y="14">精确率</text><text x="231" y="91">召回率</text><text x="194" y="224">低延迟</text><text x="24" y="224">成功率</text><text x="2" y="91">F1</text>
            </svg>
          </div>
          <div className="radar-legend"><span><i />主模型</span>{report?.baseline ? <span className="baseline"><i />A/B 基线</span> : null}</div>
        </section>

        <section className="panel score-list">
          <div className="panel-header"><div><h2>关键指标</h2><p>{report?.comparison ? `对比 ${report.baseline?.model_name} ${report.baseline?.model_version}` : '当前真实推理结果'}</p></div></div>
          {metricRows.map((row) => <div className="score-row" key={row.label}><div><span>{row.label}</span><strong>{row.value}</strong><em>{row.compare}</em></div><Progress value={Math.max(0, Math.min(100, row.progress))} tone="green" /></div>)}
        </section>

        <aside className="panel release-gate">
          <div className="panel-header"><div><h2>发布门禁</h2><p>{gateSummary ? `${gateSummary.passed} / ${gateSummary.total} 项检查通过` : '等待评测执行'}</p></div><Status tone={gateSummary?.required_passed ? 'green' : gateSummary ? 'amber' : 'gray'}>{gateSummary?.required_passed ? '通过' : gateSummary ? '未通过' : '未执行'}</Status></div>
          <div className="gate-list">{gates.map((gate) => <div key={gate.name} className={gate.passed ? 'passed' : 'failed'}>{gate.passed ? <CheckCircle2 size={15} /> : <XCircle size={15} />}<p><strong>{gate.name}{gate.required ? '' : '（可选）'}</strong><small>{formatGateActual(gate)} · 阈值 {gate.threshold}</small></p></div>)}{!gates.length ? <div className="gate-empty"><Gauge size={18} />创建评测后显示真实门禁</div> : null}</div>
          <Button className="full-width" variant="primary" disabled={active?.data_origin==='demo'||!gateSummary?.release_eligible || boundModel?.status === '待审批'} onClick={() => void submitApproval()}>{active?.data_origin==='demo'?'演示样例不可发布':boundModel?.status === '待审批' ? '已提交发布审批' : gateSummary?.required_passed && !gateSummary?.release_eligible ? '缺少准确率真值证据' : '提交发布审批'}</Button>
        </aside>
      </div>

      <section className="panel eval-table">
        <Toolbar onRefresh={evaluationsApi.reload}><strong>最近评测</strong><Status tone="gray">{evaluationsApi.data.total} 个任务</Status></Toolbar>
        {evaluationsApi.loading ? <InlineState loading /> : !sorted.length ? <div className="evaluation-empty"><Gauge size={24} /><strong>还没有评测记录</strong><span>创建任务后将保存阶段、指标、门禁、Trace 和 A/B 结果</span></div> : <div className="table-scroll"><table><thead><tr><th>评测任务</th><th>模型版本</th><th>评测类型</th><th>任务进度</th><th>得分</th><th>状态</th><th>更新时间</th><th>操作</th></tr></thead><tbody>{sorted.map((row) => <tr key={row.id} onClick={() => setSelectedId(row.id)} className={`clickable-row ${row.id === active?.id ? 'selected-row' : ''}`}><td><strong>{row.name}</strong><small className="block">{row.id}{row.data_origin==='demo'?' · 演示样例':''}</small></td><td>{row.model_version}</td><td>{row.type}</td><td><strong>{row.progress ?? 0}%</strong><small className="block">{row.phase}</small></td><td><strong>{row.score.toFixed(1)}</strong></td><td><Status tone={row.data_origin==='demo'?'gray':statusTone(row.status)}>{row.status}</Status></td><td>{new Date(row.updated_at).toLocaleString('zh-CN', { hour12: false })}</td><td><div className="row-actions"><Button variant="ghost" disabled={['排队中','运行中'].includes(row.status)} onClick={(event) => { event.stopPropagation(); setSelectedId(row.id); setShowReport(true) }}>查看</Button><Button variant="ghost" icon={<Trash2 size={14}/>} disabled={['排队中','运行中'].includes(row.status)} onClick={(event) => { event.stopPropagation(); void deleteEvaluation(row) }} aria-label={`删除 ${row.name}`}/></div></td></tr>)}</tbody></table></div>}
      </section>

      {showCreate ? <Modal title="创建真实模型评测任务" description="按目标、模型、输入、指标和确认五步配置，创建后在后台执行" onClose={() => !submitting && setShowCreate(false)} footer={<><Button disabled={submitting} onClick={() => createStep === 1 ? setShowCreate(false) : setCreateStep(createStep - 1)} icon={createStep > 1 ? <ChevronLeft size={15}/> : undefined}>{createStep === 1 ? '取消' : '上一步'}</Button>{createStep < 5 ? <Button variant="primary" disabled={cannotAdvance} onClick={() => setCreateStep(createStep + 1)} icon={<ChevronRight size={15}/>}>下一步</Button> : <Button variant="primary" disabled={submitting || expectedInputs < draft.min_samples} onClick={() => void createEvaluation()}>{submitting ? '正在提交…' : '创建并启动'}</Button>}</>}>
        <div className="evaluation-create-steps">{['评测目标','选择模型','选择输入','指标门槛','确认执行'].map((label,index)=><div key={label} className={createStep===index+1?'active':createStep>index+1?'done':''}><b>{createStep>index+1?'✓':index+1}</b><span>{label}</span></div>)}</div>
        <div className="modal-form two evaluation-create-form">
          {createStep === 1 ? <>
            <label className="span-two">评测任务名称<input value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} placeholder="例如：烟火多模态模型黄金集回归" /><small>名称写清模型、数据范围或业务目的，方便后续比较和追溯。</small></label>
            <label>这次要验证什么<select value={draft.type} disabled={sourceKind === 'camera'} onChange={(event) => { const type=event.target.value; setDraft({ ...draft, type, prompt: type==='多模态评测' && !draft.prompt ? FIRE_MULTIMODAL_PROMPT : draft.prompt }) }}><option>综合评测</option><option>性能评测</option><option>多模态评测</option></select><small>{draft.type === '性能评测' ? '验证响应成功率、延迟和接口契约，不判断识别准不准。' : '使用人工真值计算识别准确性与漏报。'}</small></label>
            <label>评测用途<select value={draft.gate_profile} disabled={sourceKind === 'camera'} onChange={(event) => { const gateProfile=event.target.value as GateProfile; setDraft({ ...draft, gate_profile:gateProfile, ...gateDefaults(selectedModel,gateProfile) }) }}><option value="production">生产发布门禁</option><option value="exploratory">探索试跑</option></select><small>{draft.gate_profile==='production'?'只读取已人工复核且带真值的样本，可作为发布证据。':'用于先验接口和小样本效果，报告不能批准生产发布。'}</small></label>
            <div className="evaluation-step-note span-two"><strong>先确定业务结论</strong><span>要判断“识别准不准”必须选择已复核真值数据集；视频点位只能验证真实播放、推理稳定性、耗时和返回格式。</span></div>
          </> : null}
          {createStep === 2 ? <>
            <label>主评测模型<select value={draft.model_id} onChange={(event) => { const modelId = event.target.value; const model = modelsApi.data.items.find((item) => item.id === modelId); setDraft({ ...draft, model_id: modelId, prompt: isMultimodalModel(model) && !draft.prompt ? FIRE_MULTIMODAL_PROMPT : draft.prompt, ...gateDefaults(model, draft.gate_profile) }) }}><option value="">请选择模型版本</option>{modelsApi.data.items.filter((item) => !item.deleted_at).map((model) => <option value={model.id} key={model.id}>{model.name} {model.version} · {model.type} · {model.status}</option>)}</select><small>任务会固定这个模型版本，后续模型升级不会改写历史结果。</small></label>
            <label>A/B 基线模型（可选）<select value={draft.baseline_model_id} onChange={(event) => setDraft({ ...draft, baseline_model_id: event.target.value })}><option value="">不进行 A/B 对比</option>{modelsApi.data.items.filter((item) => !item.deleted_at && item.id !== draft.model_id).map((model) => <option value={model.id} key={model.id}>{model.name} {model.version}</option>)}</select><small>选择后会让两个模型处理完全相同的输入，并显示指标差值。</small></label>
            <div className="evaluation-model-readiness span-two">
              <div><span>模型类型</span><strong>{selectedModel?.type ?? '未选择'}</strong></div>
              <div><span>服务状态</span><strong>{selectedModel?.health?.callable_verified ? '已验证可调用' : selectedModel ? '尚无成功调用证据' : '—'}</strong></div>
              <div><span>最近 P95</span><strong>{selectedModel?.health?.p95_latency_ms ? `${selectedModel.health.p95_latency_ms.toFixed(1)} ms` : '无实测'}</strong></div>
              <div><span>返回契约</span><strong>{selectedModel?.health?.schema_state === 'valid' ? '有效' : selectedModel?.health?.schema_state === 'invalid' ? '异常' : '待验证'}</strong></div>
            </div>
            <div className="evaluation-step-note span-two"><strong>执行方式</strong><span>每个输入先调用主模型；选择基线后再调用一次。任何图片、原始返回、解析 JSON、错误和耗时都会按样本保存。</span></div>
          </> : null}
          {createStep === 3 ? <>
            <label>输入来源<select value={sourceKind} onChange={(event) => changeSourceKind(event.target.value as SourceKind)}><option value="dataset">数据集图片/视频</option><option value="camera">在线视频点位</option></select><small>准确率评测选数据集；视频点位只做性能与接口契约评测。</small></label>
            {sourceKind === 'dataset' ? <label>评测数据集<select value={draft.dataset_id} onChange={(event) => setDraft({ ...draft, dataset_id: event.target.value })}><option value="">请选择含真实样本的数据集</option>{datasetsApi.data.items.map((dataset) => <option value={dataset.id} key={dataset.id}>{dataset.name} · v{dataset.version} · 登记 {dataset.sample_count.toLocaleString()} 条</option>)}</select></label> : <label>在线可播放点位<select value={draft.camera_id} onChange={(event) => setDraft({ ...draft, camera_id: event.target.value })}><option value="">请选择视频点位</option>{onlinePlayableCameras.map((camera) => <option value={camera.id} key={camera.id}>{camera.name} · {camera.device_code}/{camera.channel_code} · {camera.protocol}</option>)}</select><small>仅列出状态“在线”且已配置流地址或支持国标点播的通道。</small></label>}
            {sourceKind === 'dataset' ? <label>本次最多评测多少张<input type="number" min="1" max="500" value={draft.max_samples} onChange={(event) => setDraft({ ...draft, max_samples: Number(event.target.value) })} /><small>这是本次读取上限，用于控制耗时；不会删减或修改数据集。</small></label> : <label>从视频最多识别多少张<input type="number" min="1" max="300" value={draft.max_video_frames} onChange={(event) => setDraft({ ...draft, max_video_frames: Number(event.target.value) })} /><small>平台先请求真实播放，再顺序解码图片；达到数量后停止本次评测。</small></label>}
            {sourceKind === 'camera' && !onlinePlayableCameras.length ? <div className="evaluation-source-empty span-two"><Video size={18}/><div><strong>没有在线且可播放的视频点位</strong><span>先到视频资源确认设备在线并请求播放，再回来创建性能评测。</span></div><Button onClick={() => { setShowCreate(false); window.location.hash='/video' }}>前往视频资源</Button></div> : null}
            {sourceKind === 'dataset' && selectedDataset ? <div className={`evaluation-dataset-readiness span-two ${datasetBlocked ? 'blocked' : 'ready'}`}>
              <header><div>{datasetBlocked?<AlertTriangle size={18}/>:<CheckCircle2 size={18}/>}<span><strong>{datasetPreflightApi.loading?'正在核对数据明细…':datasetBlocked?'当前数据集不能启动本次评测':'数据集输入已核对'}</strong><small>{selectedDataset.name} · v{selectedDataset.version} · 以可追踪明细为准</small></span></div><Button disabled={datasetPreflightApi.loading} onClick={() => { window.sessionStorage.setItem('cvops.data.openDataset', selectedDataset.id); window.location.hash='/data' }}>查看并复核图片</Button></header>
              {datasetPreflightApi.loading?<InlineState loading/>:datasetPreflightApi.error?<p className="evaluation-dataset-error">{datasetPreflightApi.error}</p>:<><dl><div><dt>登记数量</dt><dd>{datasetPreflight.declared_samples}</dd></div><div><dt>可追踪图片</dt><dd>{datasetPreflight.analyzed_samples}</dd></div><div><dt>已人工复核</dt><dd>{datasetPreflight.approved_review_count}</dd></div><div><dt>本次可用真值</dt><dd>{datasetInputCount}</dd></div></dl>{datasetBlockingIssues.length?<ul>{datasetBlockingIssues.map((issue)=><li key={issue}>{issue}</li>)}</ul>:datasetPreflight.warnings.length?<p>{datasetPreflight.warnings[0]}</p>:<p>生产评测只读取已复核且有真值的数据，待复核和退回样本自动排除。</p>}</>}
            </div>:null}
            <div className="evaluation-volume span-two"><Video size={18}/><div><strong>预计处理 {expectedInputs} 个输入</strong><span>{sourceKind==='camera' ? `${selectedCamera?.name ?? '未选点位'}，创建时自动请求播放；结果不作为准确率证据` : `${draft.gate_profile==='production'?'已复核真值':'可追踪样本'} ${datasetInputCount} 张，本次上限 ${draft.max_samples}`}{draft.baseline_model_id ? '；A/B 将产生两倍推理调用' : ''}</span></div></div>
          </> : null}
          {createStep === 4 ? <>
            <label className="span-two">多模态返回提示词{!isMultimodalModel(selectedModel) ? '（检测模型可留空）' : ''}<textarea value={draft.prompt} onChange={(event) => setDraft({ ...draft, prompt: event.target.value })} placeholder="要求模型只返回可解析 JSON" /><small>提示词会随任务快照保存，报告同时保留原始文本、解析 JSON 和字段校验结果。</small></label>
            <div className="evaluation-contract span-two"><div><FileJson size={18}/><strong>内置返回契约</strong><span>多模态模型必须返回 5 个字段；检测模型同时保存预测框、真值框、TP/FP/FN 和带框图片。</span></div><pre>{`{"fire":true,"smoke":false,"risk_level":"high","description":"画面左侧存在明火","evidence":["可见橙红色火焰"]}`}</pre></div>
            <div className="span-two evaluation-gate-title"><strong>{draft.gate_profile==='production'?'生产发布门禁':'探索试跑门槛'}</strong><span>“成功输入至少”是必须完成并返回有效结果的数量；“最多评测”只是成本上限。</span></div>
            <label>至少成功识别多少张<input type="number" min="1" max="500" value={draft.min_samples} onChange={(event) => setDraft({ ...draft, min_samples: Number(event.target.value) })} /><small>当前预计 {expectedInputs} 张，不能高于这个数量。</small></label>
            <label>最低成功率（%）<input type="number" min="0" max="100" step="0.1" value={draft.min_success_rate} onChange={(event) => setDraft({ ...draft, min_success_rate: Number(event.target.value) })} /><small>成功返回且能解析的输入数 / 实际执行输入数。</small></label>
            <label>P95 延迟上限（ms）<input type="number" min="1" value={draft.max_p95_latency_ms} onChange={(event) => setDraft({ ...draft, max_p95_latency_ms: Number(event.target.value) })} /><small>95% 的图片应在该时间内完成识别。</small></label>
            <label>最低 Precision（%）<input type="number" min="0" max="100" step="0.1" value={draft.min_precision} onChange={(event) => setDraft({ ...draft, min_precision: Number(event.target.value) })} /><small>预测为火情的结果里有多少是真的。</small></label>
            <label>最低 Recall（%）<input type="number" min="0" max="100" step="0.1" value={draft.min_recall} onChange={(event) => setDraft({ ...draft, min_recall: Number(event.target.value) })} /><small>真实火情里有多少被识别出来，安全场景优先看这一项。</small></label>
          </> : null}
          {createStep === 5 ? <>
            <div className="evaluation-review-summary span-two">
              <div><span>任务</span><strong>{draft.name}</strong><small>{draft.type} · {draft.gate_profile === 'production' ? '生产门禁' : '探索试跑'}</small></div>
              <div><span>模型</span><strong>{selectedModel?.name ?? '未选'} {selectedModel?.version ?? ''}</strong><small>{draft.baseline_model_id ? '主模型 + A/B 基线' : '单模型执行'}</small></div>
              <div><span>输入</span><strong>{expectedInputs} 张</strong><small>{sourceKind === 'dataset' ? `${selectedDataset?.name ?? '未选数据集'} v${selectedDataset?.version ?? '—'}` : selectedCamera?.name ?? '未选点位'}</small></div>
              <div><span>调用预算</span><strong>{expectedCalls} 次</strong><small>{estimatedSeconds > 0 ? `按最近 P95 约 ${estimatedSeconds.toFixed(1)} 秒` : '模型暂无延迟实测，无法估时'}</small></div>
            </div>
            <div className={`evaluation-review-warning span-two ${sourceKind === 'camera' ? 'warning' : 'ready'}`}>{sourceKind === 'camera' ? <AlertTriangle size={18}/> : <CheckCircle2 size={18}/>}<div><strong>{sourceKind === 'camera' ? '本任务只验证性能与返回契约' : draft.gate_profile === 'production' ? '本任务可生成生产门禁证据' : '本任务用于探索，不改变生产准入'}</strong><span>{sourceKind === 'camera' ? '没有人工真值，不计算准确率，也不能凭本报告批准模型发布。' : `将固定 ${selectedDataset?.id ?? '数据集'} v${selectedDataset?.version ?? '—'}、模型版本、提示词和门槛。`}</span></div></div>
            <div className="evaluation-review-card span-two"><strong>至少成功 {draft.min_samples} 张 · 成功率 ≥ {draft.min_success_rate}% · P95 ≤ {draft.max_p95_latency_ms} ms</strong><span>{sourceKind === 'dataset' ? `Precision ≥ ${draft.min_precision}% · Recall ≥ ${draft.min_recall}%` : '不计算 Precision / Recall'}</span></div>
          </> : null}
        </div>
      </Modal> : null}

      {showReport && active ? <Modal title={`${active.name} · 完整报告`} description={`${active.id} · ${report?.executed_at ? new Date(report.executed_at).toLocaleString('zh-CN') : '执行时间未知'}`} onClose={() => setShowReport(false)} footer={<Button onClick={() => setShowReport(false)}>关闭</Button>}>
        <div className="evaluation-report">
          {report?.error ? <div className="report-error"><XCircle size={17} /><span>{report.error}</span></div> : null}
          {active.data_origin==='demo'?<div className="evaluation-demo-notice"><AlertTriangle size={15}/><span>以下为界面演示数据，未保存真实逐样本图片、调用返回或门禁证据。</span></div>:null}
          <div className="report-summary">
            <div><Gauge size={17}/><span>计划输入<strong>{metrics?.total_inputs ?? report?.input?.decoded_frames ?? 0} 张</strong></span></div>
            <div><CheckCircle2 size={17}/><span>成功推理<strong>{metrics?.successful_inputs ?? 0} 张</strong></span></div>
            <div className="danger"><XCircle size={17}/><span>失败<strong>{metrics?.failed_inputs ?? 0} 张</strong></span></div>
            <div><FileJson size={17}/><span>有人工真值<strong>{metrics?.labeled_inputs ?? report?.input?.labeled_frames ?? 0} 张</strong></span></div>
            <div><ImageIcon size={17}/><span>可查看图片<strong>{samplesLoading ? '加载中' : `${samplePageData.artifact_available_total} 张`}</strong></span></div>
          </div>
          <section className="evaluation-report-context">
            <h3>本次评测设置</h3>
            <dl><div><dt>输入来源</dt><dd>{reportSource}</dd></div><div><dt>模型版本</dt><dd>{report?.primary ? `${report.primary.model_name} ${report.primary.model_version}` : active.model_version}</dd></div><div><dt>评测用途</dt><dd>{gateSummary?.profile === 'production' ? '生产门禁' : '探索试跑'}</dd></div><div><dt>发布证据</dt><dd>{gateSummary?.release_eligible ? '满足提交条件' : '不可用于批准发布'}</dd></div></dl>
            {reportPrompt ? <details className="evaluation-result-json"><summary>查看本次固定的多模态提示词</summary><pre>{reportPrompt}</pre></details> : null}
          </section>
          {active.data_origin === 'real' ? <section className="evaluation-feedback-panel">
            <header>
              <div><span><Database size={16}/></span><p><strong>失败样本回流</strong><small>把有真值的误报、漏报和推理错误原图沉淀为独立数据集新版本</small></p></div>
              <Button disabled={samplesLoading} variant={failedOnly ? 'primary' : 'secondary'} icon={<ListFilter size={14}/>} onClick={() => { setFailedOnly((value) => !value); setSamplePage(1); setPreviewIndex(0) }}>{failedOnly ? '显示全部样本' : `只看失败 ${samplePageData.failure_total}`}</Button>
            </header>
            {samplesLoading ? <InlineState loading/> : samplePageData.sample_source === 'report_snapshot' ? <div className="evaluation-feedback-readonly"><FileText size={16}/><div><strong>历史报告样本为只读证据</strong><span>图片、人工真值、模型返回和单样本指标可查看；该旧任务没有可审计的回流索引，重试任务后才能回流难例。</span></div></div> : <><div className="evaluation-feedback-controls">
              <label><span>目标难例数据集</span><select value={feedbackDatasetId} onChange={(event) => setFeedbackDatasetId(event.target.value)}><option value="">请选择独立数据集</option>{feedbackDatasets.map((dataset) => <option value={dataset.id} key={dataset.id}>{dataset.name} · v{dataset.version} · {dataset.sample_count} 张</option>)}</select><small>{sourceEvaluationDatasetId ? '评测基准集已自动排除，避免污染固定测评结果。' : '回流版本默认待质检，不会直接进入训练。'}</small></label>
              <label><span>回流说明</span><input value={feedbackNote} onChange={(event) => setFeedbackNote(event.target.value)} maxLength={500}/><small>原始预测、真值、FP/FN、模型和任务关系会自动写入标注 JSON。</small></label>
              <div className="evaluation-feedback-actions"><Button disabled={!selectablePageFailures.length} onClick={togglePageFailures}>勾选本页失败项</Button><Button variant="primary" disabled={submitting || !selectedFeedbackSamples.length || !feedbackDatasetId} onClick={() => void feedbackSelectedSamples()}>回流已选 {selectedFeedbackSamples.length} 项</Button></div>
            </div>
            <div className="evaluation-feedback-samples">
              {samplePageData.items.filter((sample) => sample.failure_types.length > 0).map((sample) => <label key={sample.id} className={sample.feedback_sample_id ? 'returned' : ''}>
                <input type="checkbox" checked={selectedFeedbackSamples.includes(sample.id)} disabled={Boolean(sample.feedback_sample_id)} onChange={() => toggleFeedbackSample(sample.id)}/>
                {sample.annotated_image_uri ? <AuthenticatedImage src={sample.annotated_image_uri} alt=""/> : <span className="evaluation-feedback-no-image"><ImageIcon size={16}/></span>}
                <p><strong>{sample.input_id}</strong><small>{evaluationFailureLabel(sample)} · FP {sample.false_positives} / FN {sample.false_negatives}</small></p>
                {sample.feedback_sample_id ? <Status tone="green">已进入 {sample.feedback_dataset_id} v{sample.feedback_dataset_version}</Status> : <Status tone="amber">待回流</Status>}
              </label>)}
              {!samplesLoading && !samplePageData.items.some((sample) => sample.failure_types.length > 0) ? <div className="evaluation-feedback-empty"><CheckCircle2 size={18}/><span>{failedOnly ? '当前任务没有未展示的失败样本' : '本页没有误报、漏报或推理错误'}</span></div> : null}
            </div>
            {feedbackResult ? <div className="evaluation-feedback-result"><CheckCircle2 size={16}/><span><strong>{feedbackResult.dataset.name} v{feedbackResult.dataset_version}</strong>新增 {feedbackResult.created_count} 张，跳过重复 {feedbackResult.duplicate_count} 张，已回流 {feedbackResult.already_feedback_count} 张。</span></div> : null}
            </>}
          </section> : null}
          <section className="evaluation-sample-results">
            <div className="evaluation-sample-head">
              <h3>逐样本识别结果</h3>
              {samplePageData.total ? <div><Button disabled={samplePage<=1} icon={<ChevronLeft size={14}/>} aria-label="上一页" onClick={()=>setSamplePage(page=>page-1)}/><span>{samplePage} / {samplePageData.pages} · 共 {samplePageData.total} 条</span><Button disabled={samplePage>=samplePageData.pages} icon={<ChevronRight size={14}/>} aria-label="下一页" onClick={()=>setSamplePage(page=>page+1)}/></div> : null}
            </div>
            {samplesLoading ? <InlineState loading/> : previews.length ? <div className="evaluation-preview-layout">
              <div className="evaluation-preview-strip">{previews.map((preview,index)=>{
                const semantic=parseSemanticResult(preview.result,preview.semantic)
                const previewImageUri=preview.annotated_image_uri??preview.input_image_uri
                return <button className={index===previewIndex?'active':''} key={`${preview.input_id}-${index}`} onClick={()=>{setPreviewIndex(index);setPreviewImageSize({width:0,height:0})}}>{previewImageUri?<AuthenticatedImage src={previewImageUri} alt=""/>:<span><ImageIcon size={17}/></span>}<small>#{evaluationSampleNumber(preview,index,samplePage,samplePageData.page_size,Boolean(samplePageData.items.length))} · {semantic ? semantic.fire || semantic.smoke ? '命中火情' : '未见火情' : `${preview.detections.length} 框`}</small></button>
              })}</div>
              <div className="evaluation-preview-main">
                {activePreviewImageUri ? <div className="evaluation-preview-canvas"><AuthenticatedImage src={activePreviewImageUri} alt={`${activePreview?.input_id} 原图与识别框对比`} onLoad={(event)=>setPreviewImageSize({width:event.currentTarget.naturalWidth,height:event.currentTarget.naturalHeight})}/>{previewImageSize.width > 0 && previewImageSize.height > 0 && activeOverlayCount ? <svg className="evaluation-truth-overlay" viewBox={`0 0 ${previewImageSize.width} ${previewImageSize.height}`} preserveAspectRatio="xMidYMid meet" role="img" aria-label={`模型预测 ${activePredictions.length} 个框，人工真值 ${activeGroundTruth.length} 个框`}>
                  {activePredictions.map((prediction,index)=>{const bbox=Array.isArray(prediction.bbox)?prediction.bbox.map(Number):[];if(bbox.length<4||bbox.some(value=>!Number.isFinite(value)))return null;const [x,y,width,height]=bbox;return <g className="prediction" key={`prediction-${index}`}><rect x={x} y={y} width={width} height={height}/><text x={x+4} y={Math.max(18,y+18)}>预测 {String(prediction.label??prediction.class_id??'目标')} {(Number(prediction.confidence??0)*100).toFixed(1)}%</text></g>})}
                  {activeGroundTruth.map((truth,index)=>{const bbox=Array.isArray(truth.bbox)?truth.bbox.map(Number):[];if(bbox.length<4||bbox.some(value=>!Number.isFinite(value)))return null;const [x,y,width,height]=bbox;return <g className="truth" key={`truth-${index}`}><rect x={x} y={y} width={width} height={height}/><text x={x+4} y={Math.min(previewImageSize.height-4,Math.max(18,y+height-4))}>真值 {String(truth.label??truth.class_id??'目标')}</text></g>})}
                </svg>:null}{!activeSemantic && activeOverlayCount ? <div className="evaluation-preview-legend"><span className="prediction">模型预测</span><span className="truth">人工真值</span></div>:null}</div> : <div className="evaluation-preview-missing"><ImageIcon size={26}/><strong>{activePreview?.input_image_state === 'missing' || activePreview?.annotated_image_state === 'missing' ? '历史图片文件已被清理' : '该历史报告没有保存图片'}</strong><span>{activePreview?.input_image_state === 'missing' || activePreview?.annotated_image_state === 'missing' ? '识别数据仍然保留；重新运行此评测可重新生成图片。' : '重新运行此评测后会保存输入图和带框识别图。'}</span></div>}
                <div className="evaluation-preview-meta"><strong>{activePreview?.input_id}</strong><span>{activeSemantic ? `多模态语义结果 · ${activePreview?.latency_ms.toFixed(1)??'—'} ms` : `${activePreview?.detections.length??0} 个识别框 · ${activePreview?.latency_ms.toFixed(1)??'—'} ms`}</span>{activePersistedSample?<span>TP {activePersistedSample.true_positives} / FP {activePersistedSample.false_positives} / FN {activePersistedSample.false_negatives}</span>:null}{activePreview?.input_image_uri?<a href={activePreview.input_image_uri} target="_blank" rel="noreferrer">查看原图</a>:null}</div>
                {activeSemantic ? <>
                  <div className={`evaluation-semantic-result ${activeSemantic.fire||activeSemantic.smoke?'positive':'negative'}`}><span>{activeSemantic.fire?<Flame size={19}/>:activeSemantic.smoke?<Cloud size={19}/>:<CheckCircle2 size={19}/>}</span><div><strong>{activeSemantic.fire?'识别到明火':activeSemantic.smoke?'识别到烟雾':'未识别到火情'}</strong><small>风险等级 {activeSemantic.risk_level} · 火焰 {activeSemantic.fire?'是':'否'} · 烟雾 {activeSemantic.smoke?'是':'否'}</small><p>{activeSemantic.description||'模型未返回描述'}</p>{activeSemantic.evidence.length?<ul>{activeSemantic.evidence.map((item,index)=><li key={index}>{item}</li>)}</ul>:null}</div></div>
                  <div className={`evaluation-contract-state ${activeContractIssues.length ? 'invalid' : 'valid'}`}>{activeContractIssues.length ? <XCircle size={16}/> : <CheckCircle2 size={16}/>}<div><strong>{activeContractIssues.length ? 'JSON 返回契约不完整' : 'JSON 返回契约有效'}</strong><span>{activeContractIssues.length ? activeContractIssues.join('；') : 'fire、smoke、risk_level、description、evidence 五个字段类型正确'}</span></div></div>
                  {activeSemanticTruth ? <div className="evaluation-semantic-compare"><header><strong>与人工真值逐字段比对</strong><span>{semanticComparisons.filter((item)=>item.matched).length} / {semanticComparisons.length} 项一致</span></header>{semanticComparisons.map((item)=><div key={item.field} className={item.matched?'matched':'mismatched'}>{item.matched?<CheckCircle2 size={14}/>:<XCircle size={14}/>}<b>{item.label}</b><span>模型：{item.predicted}</span><span>真值：{item.expected}</span></div>)}</div> : <div className="evaluation-truth-missing"><AlertTriangle size={15}/><span>该输入没有人工语义真值，只能查看模型回答，不能判断识别是否正确。</span></div>}
                </> : <>
                  <div className="evaluation-detection-list">{activePreview?.detections.length ? activePreview.detections.map((detection,index)=><div key={index}><b>{String(detection.label??detection.class_id??'目标')}</b><span>置信度 {(Number(detection.confidence??0)*100).toFixed(1)}%</span><code>{Array.isArray(detection.bbox)?`[${detection.bbox.join(', ')}]`:'无框坐标'}</code></div>) : <p>当前图片没有检测到目标。</p>}</div>
                  {activeGroundTruth.length ? <div className="evaluation-ground-truth"><header><strong>人工真值标注</strong><span>{activeGroundTruth.length} 个框</span></header>{activeGroundTruth.map((truth,index)=><div key={index}><b>{String(truth.label??truth.class_id??'目标')}</b><code>{Array.isArray(truth.bbox)?`[${truth.bbox.join(', ')}]`:'无框坐标'}</code></div>)}</div> : activePersistedSample?.truth_available ? <div className="evaluation-ground-truth empty"><header><strong>人工真值标注</strong><span>0 个框 · 负样本</span></header><p>{activePersistedSample.false_positives > 0 ? `模型产生 ${activePersistedSample.false_positives} 个误报框，本样本计入 FP。` : '人工确认画面无目标，模型也未产生误报框。'}</p></div> : <div className="evaluation-truth-missing"><AlertTriangle size={15}/><span>该输入没有人工框标注，只能查看预测框，不能计算准确率。</span></div>}
                </>}
                {activePreview?.result ? <details className="evaluation-result-json"><summary>查看模型原始 JSON 返回</summary><pre>{JSON.stringify(activePreview.result,null,2)}</pre></details> : null}
              </div>
            </div> : <div className="evaluation-preview-missing"><ImageIcon size={24}/><strong>报告没有逐样本结果</strong><span>重新运行评测任务即可生成图片、检测框、置信度和延迟明细。</span></div>}
          </section>
          <section><h3>主模型指标</h3><dl>{metrics ? <><div><dt>执行器</dt><dd>{report?.primary?.executor}</dd></div><div><dt>推理成功</dt><dd>{metrics.successful_inputs} / {metrics.total_inputs}</dd></div><div><dt>检测框</dt><dd>{metrics.detections}</dd></div><div><dt>TP / FP / FN</dt><dd>{metrics.true_positives} / {metrics.false_positives} / {metrics.false_negatives}</dd></div><div><dt>Precision / Recall / F1</dt><dd>{percent(metrics.precision)} / {percent(metrics.recall)} / {percent(metrics.f1)}</dd></div><div><dt>Mean / P50 / P95</dt><dd>{metrics.mean_latency_ms} / {metrics.p50_latency_ms} / {metrics.p95_latency_ms} ms</dd></div></> : <div><dt>结果</dt><dd>无可用指标</dd></div>}</dl></section>
          {report?.baseline?.metrics ? <section><h3>A/B 基线对比</h3><dl><div><dt>基线模型</dt><dd>{report.baseline.model_name} {report.baseline.model_version}</dd></div><div><dt>F1 差值</dt><dd>{delta(deltas?.f1)}</dd></div><div><dt>成功率差值</dt><dd>{delta(deltas?.success_rate)}</dd></div><div><dt>P95 延迟差值</dt><dd>{delta(deltas?.p95_latency_ms, 'latency')}</dd></div></dl></section> : null}
          <section><h3>发布门禁</h3><div className="report-gates">{gates.map((gate) => <div key={gate.name} className={gate.passed ? 'passed' : 'failed'}>{gate.passed ? <CheckCircle2 size={14} /> : <XCircle size={14} />}<span>{gate.name}<small>{formatGateActual(gate)} / {gate.threshold}</small></span></div>)}</div></section>
          {report?.primary?.errors?.length ? <section><h3>推理错误</h3><div className="report-errors">{report.primary.errors.map((item) => <p key={item.input_id}><strong>{item.input_id}</strong>{item.error}</p>)}</div></section> : null}
        </div>
      </Modal> : null}

      {showBenchmarks ? <Modal title="评测基准集" description="当前平台可用于真实评测的数据集资产" onClose={() => setShowBenchmarks(false)} footer={<><Button onClick={() => void datasetsApi.reload()}>刷新</Button><Button variant="primary" onClick={() => { setShowBenchmarks(false); openCreate() }}>创建评测</Button></>}><div className="benchmark-list">{datasetsApi.data.items.map((dataset) => <div key={dataset.id}><span className="benchmark-icon"><Database size={16} /></span><p><strong>{dataset.name}</strong><small>{dataset.id} · {dataset.task_type} · v{dataset.version}</small></p><div><b>{dataset.sample_count.toLocaleString()}</b><small>样本 · 质量 {dataset.quality_score.toFixed(1)}</small></div><Status tone={dataset.status === '可训练' ? 'green' : 'amber'}>{dataset.status}</Status></div>)}{!datasetsApi.data.items.length ? <div className="benchmark-empty"><Video size={20} />当前平台暂无数据集</div> : null}</div></Modal> : null}
    </div>
  )
}
