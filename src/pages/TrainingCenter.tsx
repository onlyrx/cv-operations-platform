import { useEffect, useMemo, useState } from 'react'
import { Box, CheckCircle2, ChevronLeft, ChevronRight, ClipboardCheck, Clock3, Code2, ExternalLink, Gauge, HardDrive, Images, RefreshCw, ScanSearch, SquareActivity, Trash2, TriangleAlert } from 'lucide-react'
import { apiRequest, useApi } from '../api/client'
import type { DatasetPreflightReport, DatasetRecord, DatasetSampleRecord, EvaluationRecord, ListResponse, ModelRecord, TrainingEnvironmentRecord, TrainingJob, TrainingServiceRecord } from '../api/types'
import { Button, InlineState, Modal, Notice, PageHeader, PrimaryCreate, Progress, Status, Toolbar } from '../components/Primitives'
import { useConfirmDialog } from '../components/ConfirmDialogProvider'
import { AuthenticatedImage } from '../components/AuthenticatedImage'

const emptyJobs: ListResponse<TrainingJob> = { items: [], total: 0 }
const emptyModels: ListResponse<ModelRecord> = { items: [], total: 0 }
const emptyDatasets: ListResponse<DatasetRecord> = { items: [], total: 0 }
const emptyServices: ListResponse<TrainingServiceRecord> = { items: [], total: 0 }
const emptyEnvironments: ListResponse<TrainingEnvironmentRecord> = { items: [], total: 0 }
type TrainingRecipe = 'quick'|'standard'|'custom'
type DatasetSamplesResponse = ListResponse<DatasetSampleRecord> & { split_counts?:Record<string,number> }
const emptySamples: DatasetSamplesResponse = { items: [], total: 0, split_counts: {} }
const emptyPreflight: DatasetPreflightReport = {
  dataset_id: '', version: 0, generated_at: '', detail_available: false, declared_samples: 0, analyzed_samples: 0,
  split_counts: {}, duplicate_count: 0, duplicate_group_count: 0, duplicate_rate: 0, leakage_count: 0,
  leakage_sample_count: 0, leakage_rate: 0, missing_hash_count: 0, missing_label_count: 0, missing_label_rate: 0,
  invalid_label_count: 0, labeled_count: 0, multimodal_contract_count: 0, low_quality_count: 0, low_quality_rate: 0,
  approved_review_count: 0, rejected_review_count: 0, pending_review_count: 0, review_rate: 0,
  production_evaluation_eligible_count: 0, corrupt_count: 0, image_quality_analyzed_samples: 0,
  blocking_issues: [], warnings: [], can_train: false, production_evaluation_blocking_issues: [], can_production_evaluate: false,
}

const initialDraft = {
  name: '', model_id: '', dataset_id: '', integration_id: '', environment_id: '', gpu: '本机 GPU x 1',
  image: 'cvops/training:latest', command: 'python train.py', epochs: 100, batch: 16,
  imgsz: 640, gpu_count: 1, cpu: '8', memory: '32Gi', output_uri: '', trainer: 'yolo' as 'yolo'|'multimodal',
  max_steps: 20, learning_rate: 0.0002, lora_rank: 4,
  recipe: 'quick' as TrainingRecipe,
  prompt: '判断图片中是否存在明火或烟雾，仅输出结构化结论。', response: '{"fire":true,"smoke":false,"risk_level":"high"}',
}

const recipeCopy: Record<TrainingRecipe, {name:string; description:string}> = {
  quick: { name: '快速试跑', description: '先验证数据、环境和命令能否完整跑通，不用于判断模型质量。' },
  standard: { name: '标准训练', description: '使用建议参数完整训练，结束后仍需独立测试集评测。' },
  custom: { name: '自定义', description: '开放全部参数，适合已经理解显存和收敛风险的使用者。' },
}

function applyRecipe<T extends typeof initialDraft>(draft: T, recipe: TrainingRecipe): T {
  if (recipe === 'quick') return { ...draft, recipe, epochs: 2, batch: 4, imgsz: 320, max_steps: 20, learning_rate: 0.0002, lora_rank: 4 }
  if (recipe === 'standard') return { ...draft, recipe, epochs: 100, batch: 16, imgsz: 640, max_steps: 200, learning_rate: 0.0001, lora_rank: 8 }
  return { ...draft, recipe }
}

function resourceEstimate(draft: typeof initialDraft, sampleCount: number, parameterCount = 0) {
  const gpuCount = Math.max(1, draft.gpu_count)
  if (draft.trainer === 'yolo') {
    const minutes = Math.max(2, Math.ceil(sampleCount * draft.epochs * (draft.imgsz / 640) ** 2 / Math.max(80, draft.batch * 6) / gpuCount))
    const vram = Math.max(2, Math.ceil(1.5 + draft.batch * (draft.imgsz / 640) ** 2 * 0.35))
    const disk = Math.max(.2, Math.round((.12 + sampleCount * draft.epochs * .00003) * 10) / 10)
    return { minutes, vram, disk }
  }
  const minutes = Math.max(3, Math.ceil(draft.max_steps * .22 / gpuCount))
  const parameterBillions = parameterCount > 0 ? parameterCount / 1_000_000_000 : 0
  const vram = parameterBillions > 0
    ? Math.max(4, Math.ceil(parameterBillions * 2.5 + 3 + Math.max(0, draft.lora_rank - 8) * .08))
    : draft.lora_rank <= 8 ? 12 : 16
  const disk = Math.max(.4, Math.round((.35 + draft.max_steps * .0008) * 10) / 10)
  return { minutes, vram, disk }
}

function tone(status: string): 'green' | 'blue' | 'amber' | 'red' | 'gray' {
  if (status === '已完成') return 'green'
  if (status === '训练中') return 'blue'
  if (status === '排队中' || status === '已暂停') return 'amber'
  if (status === '失败' || status === '已停止') return 'red'
  return 'gray'
}

function metricEntries(metrics: Record<string, unknown>) {
  const rows: Array<[string, number | string]> = []
  Object.entries(metrics).forEach(([name, value]) => {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      Object.entries(value as Record<string, unknown>).forEach(([child, childValue]) => {
        if (typeof childValue === 'number' || typeof childValue === 'string') rows.push([child, childValue])
      })
    } else if (typeof value === 'number' || typeof value === 'string') rows.push([name, value])
  })
  return rows.slice(0, 8)
}

function isNormalizedRate(name: string) {
  const normalized = name.toLowerCase()
  return ['accuracy', 'precision', 'recall', 'map', 'f1', 'success_rate'].some((key) => normalized.includes(key))
}

function metricDisplay(name: string, value: number | string) {
  if (typeof value !== 'number') return value
  if (name.toLowerCase().includes('percent')) return `${value.toFixed(4).replace(/\.?0+$/, '')}%`
  if (isNormalizedRate(name) && Math.abs(value) <= 1) return `${(value * 100).toFixed(2)}%`
  if (Number.isInteger(value)) return value.toLocaleString('zh-CN')
  return value.toFixed(3)
}

function metricProgress(name: string, value: number | string) {
  if (typeof value !== 'number') return 0
  if (name.toLowerCase().includes('percent')) return Math.max(0, Math.min(100, value))
  return Math.max(0, Math.min(100, isNormalizedRate(name) && Math.abs(value) <= 1 ? value * 100 : value))
}

function supportsTrainingBase(model: ModelRecord, trainer: 'yolo'|'multimodal') {
  const format = String(model.format || '').toLowerCase()
  const artifact = String(model.artifact_uri || '').toLowerCase()
  if (trainer === 'yolo') return /(^|\W)(pt|pytorch)(\W|$)/i.test(format) || artifact.endsWith('.pt')
  return artifact.startsWith('hf://') || /huggingface|transformers/i.test(format) || Boolean(model.runtime?.base_model)
}

export default function TrainingCenter() {
  const confirm = useConfirmDialog()
  const jobsApi = useApi<ListResponse<TrainingJob>>('/api/training-jobs', emptyJobs)
  const modelsApi = useApi<ListResponse<ModelRecord>>('/api/models', emptyModels)
  const datasetsApi = useApi<ListResponse<DatasetRecord>>('/api/datasets', emptyDatasets)
  const servicesApi = useApi<ListResponse<TrainingServiceRecord>>('/api/training-services', emptyServices)
  const environmentsApi = useApi<ListResponse<TrainingEnvironmentRecord>>('/api/training-environments', emptyEnvironments)
  const [selectedId, setSelectedId] = useState('')
  const [showCreate, setShowCreate] = useState(false)
  const [showConfig, setShowConfig] = useState(false)
  const [showEvaluation, setShowEvaluation] = useState(false)
  const [evaluationDatasetId, setEvaluationDatasetId] = useState('')
  const [createStep, setCreateStep] = useState(1)
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')
  const [draft, setDraft] = useState(initialDraft)
  const samplesApi = useApi<DatasetSamplesResponse>(draft.dataset_id ? `/api/datasets/${draft.dataset_id}/samples?page=1&page_size=12` : null, emptySamples)
  const preflightApi = useApi<DatasetPreflightReport>(draft.dataset_id ? `/api/datasets/${draft.dataset_id}/preflight` : null, emptyPreflight)

  useEffect(() => {
    if (!selectedId && jobsApi.data.items.length) setSelectedId((jobsApi.data.items.find((item) => item.status === '训练中') ?? jobsApi.data.items[0]).id)
  }, [jobsApi.data.items, selectedId])

  useEffect(() => {
    if (!jobsApi.data.items.some((item) => item.status === '训练中')) return
    const timer = window.setInterval(() => void jobsApi.reload({ silent: true }), 1500)
    return () => window.clearInterval(timer)
  }, [jobsApi.data.items, jobsApi.reload])

  const selected = jobsApi.data.items.find((item) => item.id === selectedId) ?? jobsApi.data.items[0]
  const selectedTrainer = String(selected?.config?.trainer ?? '')
  const trainedModel = modelsApi.data.items.find((item) => String(item.lineage?.training_job_id ?? '') === selected?.id)
  const linkedEvaluation = trainedModel?.health?.evaluation
  const compatibleEnvironments = environmentsApi.data.items.filter((item) => item.kind === draft.trainer)
  const compatibleModels = modelsApi.data.items.filter((model) => supportsTrainingBase(model, draft.trainer))
  const compatibleDatasets = datasetsApi.data.items.filter((item) => draft.trainer === 'yolo'
    ? /检测|目标|YOLO|框/.test(`${item.task_type} ${item.description}`)
    : /多模态|图文|VLM|视觉语言/.test(`${item.task_type} ${item.description}`))
  const selectedDataset = datasetsApi.data.items.find((item) => item.id === draft.dataset_id)
  const selectedModel = modelsApi.data.items.find((item) => item.id === draft.model_id)
  const evaluationDatasets = datasetsApi.data.items.filter((item) => item.id !== selected?.dataset_id && item.sample_count > 0 && (selectedTrainer === 'yolo'
    ? /检测|目标|YOLO|框/.test(`${item.task_type} ${item.description}`)
    : /多模态|图文|VLM|视觉语言/.test(`${item.task_type} ${item.description}`)))
  const evaluationDataset = evaluationDatasets.find((item) => item.id === evaluationDatasetId)
  const evaluationPreflightApi = useApi<DatasetPreflightReport>(showEvaluation && evaluationDatasetId && selected?.dataset_id
    ? `/api/datasets/${evaluationDatasetId}/preflight?compare_dataset_id=${encodeURIComponent(selected.dataset_id)}`
    : null, emptyPreflight)
  const metrics = useMemo(() => metricEntries(selected?.metrics ?? {}), [selected?.metrics])
  const selectedEnvironment = compatibleEnvironments.find((item) => item.id === draft.environment_id)
  const preflight = preflightApi.data.dataset_id === selectedDataset?.id && preflightApi.data.version === selectedDataset?.version ? preflightApi.data : emptyPreflight
  const splitCounts = preflight.detail_available ? preflight.split_counts : samplesApi.data.split_counts ?? {}
  const evaluationPreflight = evaluationPreflightApi.data.dataset_id === evaluationDatasetId ? evaluationPreflightApi.data : emptyPreflight
  const evaluationBlocked = Boolean(
    evaluationDataset && (
      evaluationPreflightApi.loading
      || evaluationPreflightApi.error
      || !evaluationPreflight.detail_available
      || evaluationPreflight.blocking_issues.length
    )
  )
  const previewSamples = samplesApi.data.items.filter((item) => item.media_type === 'image').slice(0, 4)
  const previewContract = useMemo(() => {
    let labeled = 0
    let boxes = 0
    let multimodal = 0
    samplesApi.data.items.forEach((sample) => {
      const annotation = sample.annotation
      const sampleBoxes = annotation?.boxes?.length ?? 0
      boxes += sampleBoxes
      if (sampleBoxes > 0 || annotation?.text?.trim()) labeled += 1
      if (annotation?.prompt?.trim() && annotation?.response?.trim()) multimodal += 1
    })
    return { labeled, boxes, multimodal, scanned: samplesApi.data.items.length }
  }, [samplesApi.data.items])
  const dataChecks = useMemo(() => {
    if (!selectedDataset) return []
    const hasLabels = Object.keys(selectedDataset.labels ?? {}).length > 0
    const hasTrain = (splitCounts.train ?? 0) > 0
    const hasValidation = (splitCounts.val ?? splitCounts.validation ?? 0) > 0
    const preflightReady = !preflightApi.loading && !preflightApi.error && preflight.detail_available
    const detailMatches = preflightReady && preflight.declared_samples === preflight.analyzed_samples
    const labelCoverage = preflightReady && preflight.missing_label_count === 0 && preflight.invalid_label_count === 0
    const noLeakage = preflightReady && preflight.leakage_count === 0
    const noDuplicates = preflightReady && preflight.duplicate_count === 0
    return draft.trainer === 'yolo' ? [
      { label: '全部样本明细可追踪', passed: detailMatches, blocking: true, detail: preflightApi.loading ? '正在扫描全部样本…' : preflightApi.error || `${preflight.analyzed_samples}/${preflight.declared_samples} 条明细` },
      { label: '类别字典已建立', passed: hasLabels, blocking: true, detail: hasLabels ? Object.keys(selectedDataset.labels).join('、') : '缺少类别映射' },
      { label: '全部图片都有有效标注', passed: labelCoverage, blocking: true, detail: preflightReady ? `已标注 ${preflight.labeled_count}，缺失 ${preflight.missing_label_count}，无效 ${preflight.invalid_label_count}` : '等待完整扫描' },
      { label: '没有跨分组数据泄漏', passed: noLeakage, blocking: true, detail: preflightReady ? `${preflight.leakage_count} 组相同图片跨训练/验证/测试` : '等待完整扫描' },
      { label: '精确重复样本已清理', passed: noDuplicates, blocking: false, detail: preflightReady ? `${preflight.duplicate_count} 个重复样本；同组重复会降低有效样本量` : '等待完整扫描' },
      { label: '训练/验证划分可用', passed: hasTrain && hasValidation, blocking: draft.recipe !== 'quick', detail: hasValidation ? `训练 ${splitCounts.train ?? 0} / 验证 ${splitCounts.val ?? splitCounts.validation ?? 0}` : draft.recipe === 'quick' ? '快速试跑可继续，但不能据此判断质量' : '标准训练必须准备独立验证集' },
      { label: '样本画框可视抽检', passed: previewContract.boxes > 0, blocking: false, detail: `页面抽检 ${previewContract.scanned} 张，发现 ${previewContract.boxes} 个框` },
    ] : [
      { label: '全部样本明细可追踪', passed: detailMatches, blocking: true, detail: preflightApi.loading ? '正在扫描全部样本…' : preflightApi.error || `${preflight.analyzed_samples}/${preflight.declared_samples} 条明细` },
      { label: '全部图文契约完整', passed: labelCoverage, blocking: true, detail: preflightReady ? `${preflight.multimodal_contract_count}/${preflight.analyzed_samples} 条同时有问题和标准答案` : '等待完整扫描' },
      { label: '标准回答为结构化 JSON', passed: (() => { try { JSON.parse(draft.response); return true } catch { return false } })(), blocking: true, detail: '要求至少包含 fire、smoke、risk_level' },
      { label: '没有跨分组数据泄漏', passed: noLeakage, blocking: true, detail: preflightReady ? `${preflight.leakage_count} 组相同图片跨训练/验证/测试` : '等待完整扫描' },
      { label: '精确重复样本已清理', passed: noDuplicates, blocking: false, detail: preflightReady ? `${preflight.duplicate_count} 个重复样本` : '等待完整扫描' },
      { label: '训练/验证划分可用', passed: hasTrain && hasValidation, blocking: draft.recipe !== 'quick', detail: hasValidation ? `训练 ${splitCounts.train ?? 0} / 验证 ${splitCounts.val ?? splitCounts.validation ?? 0}` : draft.recipe === 'quick' ? '快速试跑可继续，但不能据此判断质量' : '标准训练必须准备独立验证集' },
      { label: '图文样本可视抽检', passed: previewContract.multimodal > 0, blocking: false, detail: `页面抽检 ${previewContract.scanned} 张，${previewContract.multimodal} 张同时有问题和标准答案` },
    ]
  }, [draft.recipe, draft.response, draft.trainer, preflight, preflightApi.error, preflightApi.loading, previewContract, selectedDataset, splitCounts])
  const blockingDataChecks = dataChecks.filter((item) => !item.passed && item.blocking)
  const estimate = resourceEstimate(draft, selectedDataset?.sample_count ?? 0, Number(selectedModel?.metadata?.parameters ?? 0))
  const flash = (message: string, notificationTone: 'success' | 'error' = 'success') => {
    setNotice(message); setNoticeTone(notificationTone); window.setTimeout(() => setNotice(''), 2600)
  }

  const openCreate = () => {
    const trainer: 'yolo'|'multimodal' = 'yolo'
    setDraft(applyRecipe({
      ...initialDraft,
      trainer,
      model_id: modelsApi.data.items.find((item) => supportsTrainingBase(item, trainer))?.id ?? '',
      dataset_id: datasetsApi.data.items.find((item) => /检测|目标|YOLO|框/.test(`${item.task_type} ${item.description}`))?.id ?? '',
      integration_id: '',
      environment_id: environmentsApi.data.items.find((item) => item.kind === trainer && item.ready)?.id ?? 'local-yolo',
    }, 'quick'))
    setCreateStep(1)
    setShowCreate(true)
  }

  const selectTrainer = (trainer: 'yolo'|'multimodal') => {
    const next = {
      ...draft,
      trainer,
      model_id: modelsApi.data.items.find((item) => supportsTrainingBase(item, trainer))?.id ?? '',
      dataset_id: datasetsApi.data.items.find((item) => trainer === 'yolo' ? /检测|目标|YOLO|框/.test(`${item.task_type} ${item.description}`) : /多模态|图文|VLM|视觉语言/.test(`${item.task_type} ${item.description}`))?.id ?? '',
      environment_id: environmentsApi.data.items.find((item) => item.kind === trainer && item.ready)?.id ?? (trainer === 'yolo' ? 'local-yolo' : 'local-vlm'),
    }
    setDraft(applyRecipe(next, draft.recipe))
  }

  const createJob = async () => {
    if (!draft.name.trim()) return flash('请输入训练任务名称', 'error')
    if (!draft.model_id || !draft.dataset_id) return flash('请选择基础模型和数据集', 'error')
    if (preflightApi.loading) return flash('完整数据体检尚未完成，请稍候', 'error')
    if (preflightApi.error) return flash(`完整数据体检失败：${preflightApi.error}`, 'error')
    if (blockingDataChecks.length) return flash(`数据体检未通过：${blockingDataChecks.map((item) => item.label).join('、')}`, 'error')
    if (!draft.integration_id && !selectedEnvironment?.ready) return flash('训练环境未就绪，不能启动真实训练', 'error')
    setBusy('create')
    try {
      const created = await apiRequest<TrainingJob>('/api/training-jobs', {
        method: 'POST',
        body: JSON.stringify({
          name: draft.name.trim(), model_id: draft.model_id, dataset_id: draft.dataset_id,
          integration_id: draft.integration_id, environment_id: draft.integration_id ? '' : draft.environment_id, gpu: draft.gpu,
          config: {
            image: draft.image,
            command: draft.command.split(' ').filter(Boolean),
            trainer: draft.trainer, recipe: draft.recipe, epochs: draft.epochs, batch: draft.batch, imgsz: draft.imgsz, gpu_count: draft.gpu_count,
            max_steps: draft.max_steps, learning_rate: draft.learning_rate, lora_rank: draft.lora_rank,
            base_model: selectedModel?.runtime?.base_model || selectedModel?.artifact_uri || selectedModel?.runtime?.model || '',
            prompt: draft.prompt, response: draft.response,
            class_names: Object.keys(selectedDataset?.labels ?? {}).length ? Object.keys(selectedDataset?.labels ?? {}) : ['fire', 'smoke'],
            cpu: draft.cpu, memory: draft.memory, output_uri: draft.output_uri,
            resource_estimate: { vram_gb: estimate.vram, duration_minutes: estimate.minutes, disk_gb: estimate.disk, estimated: true },
            data_preflight: { ...preflight, checks: dataChecks },
          },
        }),
      })
      let result = created
      result = await apiRequest<TrainingJob>(`/api/training-jobs/${created.id}/actions`, { method: 'POST', body: JSON.stringify({ action: 'start' }) })
      await jobsApi.reload()
      setSelectedId(result.id)
      setShowCreate(false)
      flash(`训练已启动：${result.executor} · ${result.external_id}`)
    } catch (reason) {
      await jobsApi.reload()
      flash(reason instanceof Error ? reason.message : '创建训练任务失败', 'error')
    } finally { setBusy('') }
  }

  const deleteJob = async (job: TrainingJob) => {
    if (!await confirm({ title: '删除训练任务', message: `将删除“${job.name}”及其本地产物和日志，此操作不可恢复。`, confirmLabel: '确认删除', tone: 'danger' })) return
    try {
      await apiRequest(`/api/training-jobs/${job.id}`, { method: 'DELETE' })
      if (selectedId === job.id) setSelectedId('')
      await jobsApi.reload()
      flash('训练任务已删除')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '删除训练任务失败', 'error') }
  }

  const action = async (name: 'start' | 'resume' | 'stop' | 'retry') => {
    if (!selected) return
    setBusy(name)
    try {
      let result = await apiRequest<TrainingJob>(`/api/training-jobs/${selected.id}/actions`, { method: 'POST', body: JSON.stringify({ action: name }) })
      if (name === 'retry') {
        result = await apiRequest<TrainingJob>(`/api/training-jobs/${selected.id}/actions`, { method: 'POST', body: JSON.stringify({ action: 'start' }) })
      }
      await jobsApi.reload()
      flash(name === 'stop' ? '已向训练编排器发送停止请求' : name === 'resume' ? `已从${result.checkpoint?.name ? `检查点 ${result.checkpoint.name}` : '最近检查点'}继续训练` : name === 'retry' ? '已清理旧输出并从头重新训练' : result.external_id ? `已提交运行 ${result.external_id}` : '训练任务已启动')
    } catch (reason) { flash(reason instanceof Error ? reason.message : '操作失败', 'error') }
    finally { setBusy('') }
  }

  const sync = async () => {
    if (!selected) return
    setBusy('sync')
    try {
      const result = await apiRequest<TrainingJob>(`/api/training-jobs/${selected.id}/sync`, { method: 'POST' })
      await jobsApi.reload()
      flash(`已同步 ${result.executor}：${result.status} · ${result.progress}%`)
    } catch (reason) { flash(reason instanceof Error ? reason.message : '同步失败', 'error') }
    finally { setBusy('') }
  }

  const registerTrainingArtifact = async () => {
    if (!selected) throw new Error('请先选择训练任务')
    if (trainedModel) return trainedModel
    const registered = await apiRequest<ModelRecord>(`/api/training-jobs/${selected.id}/register-model`, { method: 'POST' })
    await modelsApi.reload()
    return registered
  }

  const registerArtifact = async () => {
    setBusy('register')
    try {
      const model = await registerTrainingArtifact()
      flash(`训练产物已登记：${model.name} ${model.version}，质量状态为待评测`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '登记训练产物失败', 'error')
    } finally { setBusy('') }
  }

  const openEvaluation = () => {
    if (!selected || selected.status !== '已完成') return flash('训练尚未完成，不能创建独立评测', 'error')
    if (!evaluationDatasets.length) return flash('没有可用的独立测试集；训练数据集不能同时作为独立评测集', 'error')
    setEvaluationDatasetId(evaluationDatasets[0].id)
    setShowEvaluation(true)
  }

  const createEvaluation = async () => {
    if (!selected || !evaluationDataset) return flash('请选择独立测试数据集', 'error')
    if (evaluationPreflightApi.loading) return flash('正在核对训练集与测试集是否重合，请稍候', 'error')
    if (evaluationPreflightApi.error) return flash(`独立测试集体检失败：${evaluationPreflightApi.error}`, 'error')
    if (evaluationPreflight.blocking_issues.length) return flash(`独立评测已阻止：${evaluationPreflight.blocking_issues.join('；')}`, 'error')
    setBusy('evaluation')
    try {
      const model = await registerTrainingArtifact()
      const inputCount = Math.min(100, evaluationDataset.sample_count)
      const productionMinimum = selectedTrainer === 'multimodal' ? 30 : 50
      const productionProfile = inputCount >= productionMinimum
      const created = await apiRequest<EvaluationRecord>('/api/evaluations', {
        method: 'POST',
        body: JSON.stringify({
          name: `${selected.name} · 独立测试集评测`, model_id: model.id, dataset_id: evaluationDataset.id,
          type: selectedTrainer === 'multimodal' ? '多模态评测' : '综合评测', max_samples: inputCount,
          prompt: String(selected.config.prompt ?? ''), gate_profile: productionProfile ? 'production' : 'exploratory',
          gates: {
            min_samples: productionProfile ? productionMinimum : Math.min(productionMinimum, inputCount), min_success_rate: productionProfile ? .99 : .95,
            max_p95_latency_ms: selectedTrainer === 'multimodal' ? 5000 : 1000,
            min_precision: selectedTrainer === 'multimodal' ? .85 : .8,
            min_recall: .9,
          },
          task_mode: true,
        }),
      })
      await apiRequest<EvaluationRecord>(`/api/evaluations/${created.id}/actions`, { method: 'POST', body: JSON.stringify({ action: 'start' }) })
      setShowEvaluation(false)
      flash(`独立评测已启动：${created.id}`)
      window.setTimeout(() => { window.location.hash = '/evaluation' }, 500)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '创建独立评测失败', 'error')
    } finally { setBusy('') }
  }

  const primaryAction: 'start'|'resume'|'stop'|'retry' = selected?.status === '训练中' || (selected?.status === '排队中' && selected?.external_id)
    ? 'stop'
    : ['失败','已停止','已暂停'].includes(selected?.status ?? '')
      ? selected?.checkpoint?.resume_available ? 'resume' : 'retry'
      : 'start'
  const canAdvance = createStep === 1 || createStep === 2
    ? createStep === 1 || Boolean(draft.name.trim() && draft.model_id && draft.dataset_id && dataChecks.length && !preflightApi.loading && !preflightApi.error && !blockingDataChecks.length)
    : Boolean(draft.integration_id || selectedEnvironment?.ready)

  return <div className="page training-page">
    <Notice message={notice} tone={noticeTone}/>
    <PageHeader title="训练中心" description="先验证数据与环境，再执行训练；训练完成不等于模型质量通过" actions={<><Button title="重新检测本机训练依赖和GPU状态" icon={<RefreshCw size={15}/>} onClick={() => void environmentsApi.reload()}>检查环境</Button><PrimaryCreate onClick={openCreate}>创建训练任务</PrimaryCreate></>} />
    <section className="record-governance-note"><ClipboardCheck size={18}/><div><strong>训练记录是一次运行的只读证据</strong><span>参数、数据集和环境不会在完成后被改写；需要调整时创建新任务。未被模型版本引用且不在运行中的记录可删除。</span></div></section>
    <section className="training-environment-summary" aria-label="本机训练环境">
      {environmentsApi.loading && !environmentsApi.data.items.length ? <article className="loading"><div><strong>正在检测本机训练环境</strong><span>读取现有 Python、CUDA 与依赖版本</span></div><InlineState loading/></article> : null}
      {environmentsApi.data.items.map((environment)=><article key={environment.id}>
        <div><strong>{environment.name}</strong><span>{environment.description}</span></div>
        <dl>
          <div><dt>Python</dt><dd>{environment.python ?? '未检测'}</dd></div>
          <div><dt>PyTorch</dt><dd>{environment.versions?.torch ?? '未安装'}</dd></div>
          <div><dt>{environment.kind==='yolo'?'Ultralytics':'Transformers / PEFT'}</dt><dd>{environment.kind==='yolo'?(environment.versions?.ultralytics??'未安装'):`${environment.versions?.transformers??'未安装'} / ${environment.versions?.peft??'未安装'}`}</dd></div>
          <div><dt>计算设备</dt><dd>{environment.gpu_name || '未检测到 CUDA GPU'}</dd></div>
        </dl>
        <Status tone={environment.ready?'green':environment.missing?.length?'red':'amber'}>{environment.status}</Status>
      </article>)}
      {environmentsApi.error && !environmentsApi.data.items.length ? <article className="error"><div><strong>训练环境检测失败</strong><span>{environmentsApi.error}</span></div><Button variant="ghost" icon={<RefreshCw size={14}/>} onClick={() => void environmentsApi.reload()}>重试</Button></article> : null}
    </section>
    {jobsApi.error ? <InlineState error={jobsApi.error} problem={jobsApi.problem} onRetry={() => void jobsApi.reload()}/> : null}

    <section className="training-paths"><article><span><ScanSearch size={19}/></span><div><strong>火焰目标检测</strong><p>让模型学习火焰、烟雾的位置，输出可直接画框的检测权重。</p></div></article><article><span><Images size={19}/></span><div><strong>火焰图文理解</strong><p>让多模态模型按固定 JSON 回答是否有火、风险等级和判断依据。</p></div></article></section>
    <section className="training-environments">{environmentsApi.data.items.map((environment) => <article className="panel" key={environment.id}><span className={environment.ready ? 'ready' : 'blocked'}>{environment.ready ? <CheckCircle2 size={18}/> : <TriangleAlert size={18}/>}</span><div><strong>{environment.name}</strong><p>{environment.description}</p><small>{environment.gpu_name || '未识别GPU'} · Python {environment.python || '—'} · CUDA {environment.torch_cuda || '—'}</small></div><div><Status tone={environment.ready ? 'green' : 'red'}>{environment.status}</Status><small>{environment.ready ? `${environment.versions.torch || ''} · ${environment.recommended_model}` : environment.message}</small></div></article>)}</section>

    <section className="training-hero panel">
      <div><span className="train-icon"><SquareActivity size={22}/></span><div><Status tone={tone(selected?.status ?? '')}>{selected?.status ?? '无任务'}</Status><h2>{selected?.name ?? '请选择训练任务'}</h2><p>{selected?.id ?? '—'} · {selected?.executor ?? '—'} · 数据集「{selected?.dataset ?? '—'}」· {selected?.model ?? '—'}</p></div></div>
      <div className="epoch-value"><span>当前进度</span><strong>{selected?.progress ?? 0}<small>/100</small></strong></div>
      <div className="training-progress"><Progress value={selected?.progress ?? 0} tone={selected?.status === '失败' ? 'red' : 'blue'}/><span>{selected?.phase || (selected?.external_id ? `运行 ${selected.external_id}` : '尚未启动运行')}</span></div>
      <div className="training-hero-actions">{selected?.external_id ? <Button icon={<RefreshCw size={14}/>} disabled={!!busy} onClick={() => void sync()}>{busy === 'sync' ? '同步中…' : '同步状态'}</Button> : null}<Button variant={primaryAction === 'stop' ? 'danger' : 'primary'} disabled={!selected || !!busy || selected.status === '已完成'} onClick={() => void action(primaryAction)}>{busy && busy !== 'sync' ? '处理中…' : primaryAction === 'stop' ? '停止训练' : primaryAction === 'resume' ? '从检查点继续' : primaryAction === 'retry' ? '从头重新训练' : '启动训练'}</Button></div>
    </section>

    <section className="training-quality-chain panel">
      <div className={selected ? 'done' : ''}><b>1</b><span><strong>训练任务</strong><small>{selected ? selected.status : '尚未创建'}</small></span></div>
      <i/>
      <div className={selected?.status === '已完成' ? 'done' : ''}><b>2</b><span><strong>训练产物</strong><small>{trainedModel ? `已登记为 ${trainedModel.version}` : selected?.status === '已完成' ? `${selected.artifacts.length} 个产物待登记` : '等待训练完成'}</small></span></div>
      <i/>
      <div className={linkedEvaluation ? 'done' : ''}><b>3</b><span><strong>独立评测</strong><small>{linkedEvaluation ? `${linkedEvaluation.id} · ${linkedEvaluation.status}` : '必须使用不同于训练集的独立测试集'}</small></span></div>
      <i/>
      <div className={trainedModel?.health?.production_approved ? 'done' : ''}><b>4</b><span><strong>审批与部署</strong><small>{trainedModel?.health?.production_approved ? '已获生产批准' : '评测通过后才能提交生产审批'}</small></span></div>
    </section>

    <div className="training-grid">
      <section className="panel training-chart real-training-metrics"><div className="panel-header"><div><h2>训练指标</h2><p>后台运行持续写入的真实训练指标</p></div>{selected?.run_url ? <a className="button secondary" href={selected.run_url} target="_blank" rel="noreferrer"><ExternalLink size={14}/>{selected.run_url.includes('/logs') ? '查看日志' : '打开编排器'}</a> : null}</div>{metrics.length ? <div className="training-metric-grid">{metrics.map(([name, value]) => <div key={name}><span>{name}</span><strong>{metricDisplay(name, value)}</strong><Progress value={metricProgress(name, value)} tone="green"/></div>)}</div> : <div className="training-metric-empty"><SquareActivity size={24}/><strong>等待训练指标</strong><span>本地任务会自动刷新；集群任务可点击“同步状态”获取指标</span></div>}{selected?.error ? <div className="training-error">{selected.error}</div> : null}</section>
      <aside className="panel train-config"><div className="panel-header"><div><h2>运行与产物</h2><p>编排配置和输出快照</p></div></div><dl><div><dt>执行器</dt><dd>{selected?.executor ?? '—'}</dd></div><div><dt>训练设备</dt><dd>{selected?.gpu ?? '—'}</dd></div><div><dt>运行时长</dt><dd>{selected?.duration ?? '—'}</dd></div><div><dt>外部运行</dt><dd>{selected?.external_id || '—'}</dd></div><div><dt>模型产物</dt><dd>{selected?.artifacts.length ?? 0} 个</dd></div><div><dt>最后更新</dt><dd>{selected ? new Date(selected.updated_at).toLocaleString('zh-CN', { hour12: false }) : '—'}</dd></div></dl>{selected?.checkpoint?.available ? <div className="training-checkpoint"><RefreshCw size={15}/><div><strong>最近检查点 · {selected.checkpoint.name}</strong><span>{selected.checkpoint.completed_units || 0}/{selected.checkpoint.total_units || '—'} · {selected.checkpoint.updated_at ? new Date(selected.checkpoint.updated_at).toLocaleString('zh-CN',{hour12:false}) : '时间未知'}</span></div><Status tone={selected.checkpoint.resume_available?'green':'blue'}>{selected.checkpoint.resume_available?'可继续':'已保存'}</Status></div> : null}{selected?.artifacts.length ? <div className="training-artifacts">{selected.artifacts.slice(0, 3).map((artifact, index) => <div key={`${String(artifact.name ?? 'artifact')}-${index}`}><Box size={14}/><span>{String(artifact.name ?? artifact.uri ?? `产物 ${index + 1}`)}</span></div>)}</div> : null}<Button className="full-width" icon={<Code2 size={15}/>} disabled={!selected} onClick={() => setShowConfig(true)}>查看完整配置</Button></aside>
    </div>

    <section className="panel training-live-preview">
      <div className="panel-header"><div><h2>训练中样本预测</h2><p>固定样本在不同检查点的真实输出，用来判断模型是否逐步改善</p></div><Status tone={selected?.sample_predictions?.length?'green':'gray'}>{selected?.sample_predictions?.length ?? 0} 个快照</Status></div>
      {selected?.sample_predictions?.length ? <div className="training-live-preview-grid">{selected.sample_predictions.map((preview)=><article key={preview.id}><figure>{preview.annotated_uri || preview.source_uri ? <AuthenticatedImage src={preview.annotated_uri || preview.source_uri} alt={`${preview.stage} 样本预测`}/> : <Images size={24}/>}<figcaption>{preview.stage}</figcaption></figure><div><strong>{preview.detections ? `${preview.detections.length} 个识别框` : preview.prediction || '暂无输出'}</strong>{preview.prompt?<span>问题：{preview.prompt}</span>:null}{preview.expected?<span>标准答案：{preview.expected}</span>:null}{preview.detections?.slice(0,3).map((detection,index)=><span key={index}>{String(detection.label??'目标')} · {(Number(detection.confidence??0)*100).toFixed(1)}%</span>)}{preview.error?<small>{preview.error}</small>:null}</div></article>)}</div> : <div className="training-live-preview-empty"><Images size={23}/><strong>等待第一个检查点</strong><span>训练开始后会固定使用同一张样本，在关键轮次保存预测图片或多模态回答。</span></div>}
    </section>

    {selected?.status === '已完成' ? <section className="panel training-next-action"><div><ClipboardCheck size={20}/><span><strong>{linkedEvaluation ? '训练后质量闭环已建立' : trainedModel ? '模型版本已登记，下一步做独立评测' : '训练产物已生成，下一步登记模型版本'}</strong><small>{linkedEvaluation ? `${linkedEvaluation.id} · ${linkedEvaluation.status}` : evaluationDatasets.length ? `可选择 ${evaluationDatasets.length} 个非训练数据集作为独立测试集` : '当前没有兼容的独立测试集，请先在数据中心准备测试集'}</small></span></div><div>{trainedModel ? <Status tone={linkedEvaluation?.status === '通过' ? 'green' : 'amber'}>{linkedEvaluation?.status ?? '待独立评测'}</Status> : <Button disabled={!!busy} onClick={() => void registerArtifact()}>{busy==='register'?'登记中…':'登记训练产物'}</Button>}<Button variant="primary" disabled={!!busy || !!linkedEvaluation || !evaluationDatasets.length} onClick={openEvaluation}>{linkedEvaluation ? '已创建评测' : '创建独立评测'}</Button></div></section> : null}

    <section className="panel jobs-table"><Toolbar><strong>训练任务</strong><Status tone="blue">运行中 {jobsApi.data.items.filter((item)=>item.status==='训练中').length}</Status><Status tone="gray">排队 {jobsApi.data.items.filter((item)=>item.status==='排队中').length}</Status></Toolbar>{jobsApi.loading ? <InlineState loading/> : <div className="table-scroll"><table><thead><tr><th>任务名称</th><th>模型/数据集</th><th>执行器</th><th>进度</th><th>GPU</th><th>运行时长</th><th>状态</th><th>操作</th></tr></thead><tbody>{jobsApi.data.items.map((row)=><tr key={row.id} onClick={() => setSelectedId(row.id)} className={`clickable-row ${row.id===selected?.id?'selected-row':''}`}><td><strong>{row.name}</strong><small className="block">{row.id}{row.external_id?` · ${row.external_id}`:''}</small></td><td>{row.model} · {row.dataset}</td><td>{row.executor}</td><td><div className="table-progress"><Progress value={row.progress} tone={row.status==='已完成'?'green':row.status==='失败'?'red':'blue'}/><span>{row.progress}%</span></div></td><td>{row.gpu}</td><td>{row.duration}</td><td><Status tone={tone(row.status)}>{row.status}</Status></td><td><div className="row-actions"><Button variant="ghost" onClick={(event)=>{event.stopPropagation();setSelectedId(row.id);setShowConfig(true)}}>查看</Button><Button variant="ghost" icon={<Trash2 size={14}/>} aria-label={`删除 ${row.name}`} disabled={['训练中','排队中'].includes(row.status)||modelsApi.data.items.some((model)=>String(model.lineage?.training_job_id??'')===row.id)} onClick={(event)=>{event.stopPropagation();void deleteJob(row)}}/></div></td></tr>)}</tbody></table></div>}</section>

    {showCreate ? <Modal
      title="创建训练任务"
      description="按业务目标完成数据体检和资源预估，再启动真实训练"
      onClose={() => !busy && setShowCreate(false)}
      footer={<>
        <Button disabled={!!busy} icon={createStep > 1 ? <ChevronLeft size={15}/> : undefined} onClick={() => createStep === 1 ? setShowCreate(false) : setCreateStep(createStep - 1)}>{createStep === 1 ? '取消' : '上一步'}</Button>
        {createStep < 4
          ? <Button variant="primary" icon={<ChevronRight size={15}/>} disabled={!canAdvance || samplesApi.loading} onClick={() => setCreateStep(createStep + 1)}>{samplesApi.loading && createStep === 2 ? '正在体检…' : '下一步'}</Button>
          : <Button variant="primary" disabled={!!busy || !!blockingDataChecks.length || (!draft.integration_id && !selectedEnvironment?.ready)} onClick={() => void createJob()}>{busy === 'create' ? '正在创建并启动…' : '创建并启动训练'}</Button>}
      </>}
    >
      <div className="training-create-steps">{['训练目标','数据体检','配方与资源','启动确认'].map((label,index)=><div key={label} className={createStep===index+1?'active':createStep>index+1?'done':''}><b>{createStep>index+1?'✓':index+1}</b><span>{label}</span></div>)}</div>
      <div className="modal-form two training-create-form">
        {createStep === 1 ? <div className="training-kind-options span-two">
          <button type="button" className={draft.trainer === 'yolo' ? 'active' : ''} onClick={() => selectTrainer('yolo')}><ScanSearch size={24}/><strong>训练火焰检测模型</strong><span>输入图片和矩形框，输出火焰/烟雾位置与置信度。适合视频持续检测和告警画框。</span><small>实际执行：YOLO / Ultralytics</small></button>
          <button type="button" className={draft.trainer === 'multimodal' ? 'active' : ''} onClick={() => selectTrainer('multimodal')}><Images size={24}/><strong>训练火焰图文理解</strong><span>输入图片、问题和标准回答，输出火情判断、风险等级和文字依据。</span><small>实际执行：Transformers + PEFT LoRA</small></button>
        </div> : null}

        {createStep === 2 ? <>
          <label className="span-two">任务名称<input value={draft.name} onChange={(event)=>setDraft({...draft,name:event.target.value})} placeholder={draft.trainer==='yolo'?'例如：火焰检测难例增强':'例如：火焰图文判断微调'}/></label>
          <label>从哪个模型继续训练<select value={draft.model_id} onChange={(event)=>setDraft({...draft,model_id:event.target.value})}><option value="">请选择可训练的基础模型</option>{compatibleModels.map((model)=><option value={model.id} key={model.id}>{model.name} {model.version} · {model.format}</option>)}</select><small>{compatibleModels.length?'只显示带真实 PT 或 Hugging Face 基座地址的模型':'没有可训练基座，请先在模型中心上传 PT 或登记 hf:// 模型地址'}</small></label>
          <label>使用哪个数据集<select value={draft.dataset_id} onChange={(event)=>setDraft({...draft,dataset_id:event.target.value})}><option value="">请选择兼容数据集</option>{compatibleDatasets.map((dataset)=><option value={dataset.id} key={dataset.id}>{dataset.name} v{dataset.version} · {dataset.sample_count} 样本</option>)}</select><small>{compatibleDatasets.length?'已按训练目标过滤':'没有兼容数据集，请先在数据中心准备并标注'}</small></label>
          {selectedDataset ? <div className="training-data-audit span-two">
            <header><div><strong>{selectedDataset.name} v{selectedDataset.version}</strong><span>{selectedDataset.sample_count} 个样本 · 全量哈希与标注检查</span></div><div className="training-data-audit-actions"><Button variant="ghost" icon={<RefreshCw size={13}/>} disabled={preflightApi.loading} onClick={() => void preflightApi.reload()}>{preflightApi.loading?'扫描中':'重新扫描'}</Button><Status tone={preflightApi.error || blockingDataChecks.length ? 'red' : preflightApi.loading ? 'amber' : 'green'}>{preflightApi.error?'扫描失败':preflightApi.loading?'正在体检':blockingDataChecks.length?'存在阻断项':'可进入训练'}</Status></div></header>
            <div className="training-data-checks">{dataChecks.map((check)=><div className={check.passed?'passed':'failed'} key={check.label}>{check.passed?<CheckCircle2 size={15}/>:<TriangleAlert size={15}/>}<p><strong>{check.label}</strong><small>{check.detail}</small></p></div>)}</div>
            {preflight.warnings.length ? <div className="training-data-warnings">{preflight.warnings.map((warning)=><span key={warning}>{warning}</span>)}</div> : null}
            {previewSamples.length ? <div className="training-sample-preview">{previewSamples.map((sample)=><figure key={sample.id}><div><AuthenticatedImage src={sample.content_uri} alt={sample.uri}/>{sample.annotation?.boxes?.filter((box)=>box.normalized).slice(0,4).map((box,index)=><i key={index} style={{left:`${box.bbox[0]*100}%`,top:`${box.bbox[1]*100}%`,width:`${box.bbox[2]*100}%`,height:`${box.bbox[3]*100}%`}}><span>{box.label}</span></i>)}</div><figcaption>{sample.uri.split('/').pop()} · {sample.split}</figcaption></figure>)}</div> : null}
          </div> : <div className="training-input-contract span-two"><strong>先选择数据集</strong><span>选择后会检查样本、类别、标注契约和训练/验证划分，并展示真实样本。</span></div>}
        </> : null}

        {createStep === 3 ? <>
          <div className="training-recipe-options span-two">{(['quick','standard','custom'] as TrainingRecipe[]).map((recipe)=><button type="button" key={recipe} className={draft.recipe===recipe?'active':''} onClick={()=>setDraft(applyRecipe(draft,recipe))}><strong>{recipeCopy[recipe].name}</strong><span>{recipeCopy[recipe].description}</span></button>)}</div>
          <label>执行位置<select value={draft.integration_id ? 'cluster' : 'local'} onChange={(event)=>setDraft({...draft,integration_id:event.target.value==='cluster'?(servicesApi.data.items[0]?.id??''):''})}><option value="local">本机 GPU</option><option value="cluster" disabled={!servicesApi.data.items.length}>训练集群</option></select></label>
          {draft.integration_id ? <label>训练编排服务<select value={draft.integration_id} onChange={(event)=>setDraft({...draft,integration_id:event.target.value})}>{servicesApi.data.items.map((service)=><option value={service.id} key={service.id}>{service.name} · {service.provider} · {service.status}</option>)}</select></label> : <label>依赖环境<select value={draft.environment_id} onChange={(event)=>setDraft({...draft,environment_id:event.target.value})}>{compatibleEnvironments.map((environment)=><option value={environment.id} key={environment.id} disabled={!environment.ready}>{environment.name} · {environment.status}</option>)}</select><small>{selectedEnvironment?.message ?? '没有匹配的训练环境'}</small></label>}
          <label>GPU 数量<input type="number" min="1" max="64" value={draft.gpu_count} onChange={(event)=>setDraft({...draft,gpu_count:Number(event.target.value),gpu:`GPU x ${Number(event.target.value)}`})}/></label>
          <div className="training-environment-check"><Status tone={draft.integration_id || selectedEnvironment?.ready ? 'green' : 'red'}>{draft.integration_id ? '集群执行' : selectedEnvironment?.status ?? '未选择'}</Status><span>{draft.integration_id ? servicesApi.data.items.find((item)=>item.id===draft.integration_id)?.name : selectedEnvironment?.gpu_name || '未检测到可用 GPU'}</span></div>
          <div className="training-resource-estimate span-two"><div><Gauge size={17}/><span>预计显存<strong>至少 {estimate.vram} GB</strong></span></div><div><Clock3 size={17}/><span>预计时长<strong>约 {estimate.minutes} 分钟</strong></span></div><div><HardDrive size={17}/><span>磁盘增量<strong>约 {estimate.disk} GB</strong></span></div><small>以上按当前样本量、参数和单卡经验值估算；实际取决于显卡、模型大小和数据读取速度。</small></div>
        </> : null}

        {createStep === 4 ? <>
          <div className="training-parameter-summary span-two">
            <header><div><strong>{recipeCopy[draft.recipe].name}</strong><span>{draft.trainer==='yolo'?'火焰目标检测':'火焰图文理解'} · {selectedEnvironment?.name ?? servicesApi.data.items.find((item)=>item.id===draft.integration_id)?.name ?? '未选环境'}</span></div>{draft.recipe==='custom'?<Status tone="amber">参数自定义</Status>:<Status tone="blue">平台配方</Status>}</header>
            {draft.trainer === 'yolo' ? <div className="training-parameter-grid"><label>完整看完数据多少次<input type="number" min="1" disabled={draft.recipe!=='custom'} value={draft.epochs} onChange={(event)=>setDraft({...draft,epochs:Number(event.target.value)})}/><small>技术参数：Epochs</small></label><label>每批处理多少张<input type="number" min="1" disabled={draft.recipe!=='custom'} value={draft.batch} onChange={(event)=>setDraft({...draft,batch:Number(event.target.value)})}/><small>技术参数：Batch size</small></label><label>训练图片边长<input type="number" min="64" disabled={draft.recipe!=='custom'} value={draft.imgsz} onChange={(event)=>setDraft({...draft,imgsz:Number(event.target.value)})}/><small>技术参数：imgsz</small></label></div> : <div className="training-parameter-grid"><label>最大训练步数<input type="number" min="1" max="1000" disabled={draft.recipe!=='custom'} value={draft.max_steps} onChange={(event)=>setDraft({...draft,max_steps:Number(event.target.value)})}/></label><label>学习率<input type="number" min="0.0000001" max="1" step="0.00001" disabled={draft.recipe!=='custom'} value={draft.learning_rate} onChange={(event)=>setDraft({...draft,learning_rate:Number(event.target.value)})}/></label><label>LoRA Rank<input type="number" min="1" max="256" disabled={draft.recipe!=='custom'} value={draft.lora_rank} onChange={(event)=>setDraft({...draft,lora_rank:Number(event.target.value)})}/><small>越大可训练参数越多，显存占用也越高</small></label></div>}
          </div>
          {draft.trainer === 'multimodal' ? <><label className="span-two">每张图的训练问题<input value={draft.prompt} onChange={(event)=>setDraft({...draft,prompt:event.target.value})}/></label><label className="span-two">标准回答 JSON<textarea value={draft.response} onChange={(event)=>setDraft({...draft,response:event.target.value})}/></label></> : null}
          <div className="training-review span-two"><strong>{selectedModel?.name??'未选模型'} + {selectedDataset?.name??'未选数据集'}</strong><span>{selectedDataset?.sample_count??0} 个样本 · 预计显存 ≥ {estimate.vram} GB · 约 {estimate.minutes} 分钟 · 增量约 {estimate.disk} GB</span><span>训练结束只代表产物生成；平台不会自动标为评测通过或生产可用。</span></div>
        </> : null}
      </div>
    </Modal> : null}
    {showEvaluation && selected ? <Modal
      title="创建独立评测"
      description="训练集已被排除，并按图片哈希检查两个数据集是否存在重合"
      onClose={() => !busy && setShowEvaluation(false)}
      footer={<><Button disabled={!!busy} onClick={() => setShowEvaluation(false)}>取消</Button><Button variant="primary" disabled={!!busy || !evaluationDataset || evaluationBlocked} onClick={() => void createEvaluation()}>{busy==='evaluation'?'正在登记并启动…':evaluationPreflightApi.loading?'正在核对数据…':'登记模型并启动评测'}</Button></>}
    >
      <div className="training-evaluation-form">
        <div className="training-evaluation-source"><ClipboardCheck size={20}/><div><strong>{selected.name}</strong><span>{trainedModel ? `已登记模型 ${trainedModel.version}` : '将先从训练主产物登记新的待评测模型版本'}</span></div></div>
        <label>独立测试数据集<select value={evaluationDatasetId} onChange={(event)=>setEvaluationDatasetId(event.target.value)}><option value="">请选择未参与训练的数据集</option>{evaluationDatasets.map((dataset)=><option value={dataset.id} key={dataset.id}>{dataset.name} v{dataset.version} · {dataset.sample_count} 样本</option>)}</select></label>
        {evaluationDataset ? <div className={`training-evaluation-summary ${evaluationBlocked?'blocked':''}`}>
          <div><span>本次最多评测</span><strong>{Math.min(100,evaluationDataset.sample_count)} 张</strong></div>
          <div><span>门禁级别</span><strong>{evaluationDataset.sample_count>=(selectedTrainer==='multimodal'?30:50)?'生产门禁':'探索评测'}</strong></div>
          <div><span>测试集完整性</span><strong>{evaluationPreflightApi.loading?'扫描中':evaluationPreflight.detail_available?`${evaluationPreflight.analyzed_samples}/${evaluationPreflight.declared_samples} 条`:'无可追踪明细'}</strong></div>
          <div><span>与训练集重合</span><strong>{evaluationPreflightApi.loading?'核对中':`${evaluationPreflight.comparison?.overlap_count??0} 张`}</strong></div>
          <p>{evaluationPreflightApi.error
            ? `数据核对失败：${evaluationPreflightApi.error}`
            : evaluationPreflight.blocking_issues.length
              ? `已阻止启动：${evaluationPreflight.blocking_issues.join('；')}`
              : evaluationDataset.sample_count>=(selectedTrainer==='multimodal'?30:50)
                ? '训练集与测试集无重复，将使用组织级生产门禁。'
                : `样本不足 ${selectedTrainer==='multimodal'?30:50} 张，只能生成探索报告，不具备生产发布资格。`}</p>
        </div> : null}
        <div className="training-input-contract"><strong>为什么要检查图片重合</strong><span>即使数据集名称和 ID 不同，只要包含训练时见过的相同图片，评测分数仍会虚高；平台会在创建任务前直接阻止。</span></div>
      </div>
    </Modal> : null}
    {showConfig && selected ? <Modal title={`${selected.name} · 运行快照`} description={`${selected.executor} · ${selected.external_id || '本地记录'}`} onClose={() => setShowConfig(false)} footer={<Button onClick={() => setShowConfig(false)}>关闭</Button>}><div className="training-config-detail"><section><h3>训练配置</h3><pre>{JSON.stringify(selected.config, null, 2)}</pre></section><section><h3>指标</h3><pre>{JSON.stringify(selected.metrics, null, 2)}</pre></section><section><h3>产物</h3><pre>{JSON.stringify(selected.artifacts, null, 2)}</pre></section></div></Modal> : null}
  </div>
}
