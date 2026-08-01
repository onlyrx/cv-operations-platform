import type { ModelRecord } from './api/types'

export type ModelUsage = {
  label: string
  tone: 'green' | 'amber' | 'blue' | 'gray' | 'red'
  detail: string
}

export function hasEvaluationEvidence(model: ModelRecord): boolean {
  return Boolean(model.health?.evaluation)
}

export function modelScoreLabel(model: ModelRecord): string {
  return hasEvaluationEvidence(model) ? `${model.score.toFixed(1)}%` : '未评测'
}

export function modelLatencyLabel(model: ModelRecord): string {
  const latency = Number(model.latency_ms || model.health?.p95_latency_ms || 0)
  if (latency <= 0) return '未实测'
  return latency >= 1000 ? `${(latency / 1000).toFixed(1)} s` : `${latency} ms`
}

export function summarizeEvaluatedScores(models: ModelRecord[]): { count: number; average: number | null } {
  let count = 0
  let total = 0
  for (const model of models) {
    if (!hasEvaluationEvidence(model)) continue
    count += 1
    total += model.score
  }
  return { count, average: count ? total / count : null }
}

export function modelUsage(model: ModelRecord): ModelUsage {
  const health = model.health
  if (health?.production_ready || ['生产中', '已发布'].includes(model.status)) {
    return { label: '生产可用', tone: 'green', detail: '调用稳定性、返回契约、评测和审批均已闭合' }
  }
  if (health?.schema_state === 'invalid') {
    const reason = health.schema_errors.slice(0, 2).join('；') || '最近调用未通过输出契约校验'
    return { label: '契约失败', tone: 'red', detail: reason }
  }
  if (health?.callable_verified && health.inference_window > 0 && !health.reliability_ready) {
    return {
      label: '调用不稳定',
      tone: 'red',
      detail: `近${health.inference_window}次调用成功率${health.success_rate.toFixed(1)}%，未达到99%`,
    }
  }
  if (health?.evaluation_passed || ['评测通过', '已通过'].includes(model.status)) {
    return { label: '生产候选', tone: 'blue', detail: '已有真实评测结果，仍需完成生产审批' }
  }
  if (model.runtime?.training_ready === true && model.runtime?.runnable === false) {
    return { label: '训练验证', tone: 'amber', detail: '可训练，不可在线推理' }
  }
  if (model.runtime?.trainer && model.runtime?.runnable === true) {
    if (!health?.callable_verified) {
      return { label: '待真实验证', tone: 'gray', detail: '运行时已就绪，请先上传图片完成一次真实识别' }
    }
    if (health.schema_state === 'unknown') {
      return { label: '联调待补契约', tone: 'amber', detail: '调用成功，但尚无返回Schema校验证据' }
    }
    return { label: '联调可用', tone: 'amber', detail: '本地图片推理与返回契约已验证，模型精度仍需生产评测' }
  }
  if (model.runtime?.trainer || model.name.includes('训练基座') || (['PT', 'PYTORCH'].includes(model.format.toUpperCase()) && model.score === 0)) {
    return { label: '训练基座', tone: 'gray', detail: '用于微调，不代表识别效果' }
  }
  if (health?.callable_verified) {
    if (health.schema_state === 'unknown') {
      return { label: '联调待补契约', tone: 'amber', detail: '真实调用成功，但尚无返回Schema校验证据' }
    }
    return { label: '联调可用', tone: 'amber', detail: '真实调用与返回契约已验证，尚未通过生产门禁' }
  }
  if (model.runtime?.runnable === false || model.runtime?.deployment_required === true) {
    return { label: '未接入', tone: 'red', detail: '当前运行时不能在线调用' }
  }
  return { label: '待验证', tone: 'gray', detail: '需要真实调用和独立评测' }
}
