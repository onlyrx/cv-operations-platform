export type ApiProblemKind =
  | 'authentication'
  | 'authorization'
  | 'dependency'
  | 'server'
  | 'network'
  | 'invalid-response'
  | 'request'

export interface ApiProblem {
  status: number | null
  kind: ApiProblemKind
  title: string
  message: string
  action: string
  code?: string
  requestId?: string
  permission?: string
  retryable: boolean
}

type JsonRecord = Record<string, unknown>

function isRecord(value: unknown): value is JsonRecord {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function firstText(...values: unknown[]) {
  return values.find((value): value is string => typeof value === 'string' && Boolean(value.trim()))?.trim()
}

function nestedValue(payload: unknown, ...keys: string[]) {
  if (!isRecord(payload)) return undefined
  const detail = isRecord(payload.detail) ? payload.detail : undefined
  for (const key of keys) {
    if (detail?.[key] != null) return detail[key]
    if (payload[key] != null) return payload[key]
  }
  return undefined
}

function messageFromPayload(payload: unknown, status: number) {
  if (typeof payload === 'string' && payload.trim()) return payload.trim()
  if (!isRecord(payload)) return `请求失败（${status}）`
  if (typeof payload.detail === 'string' && payload.detail.trim()) return payload.detail.trim()
  const detail = isRecord(payload.detail) ? payload.detail : undefined
  return firstText(
    detail?.message,
    detail?.detail,
    detail?.error,
    payload.message,
    payload.error,
    payload.reason,
  ) ?? `请求失败（${status}）`
}

function permissionFromPayload(payload: unknown, message: string) {
  const explicit = nestedValue(payload, 'permission', 'missing_permission')
  if (typeof explicit === 'string' && explicit.trim()) return explicit.trim()
  return message.match(/(?:没有|缺少)\s*([a-z][a-z0-9_.:-]+)\s*权限/i)?.[1]
}

function classification(status: number): Pick<ApiProblem, 'kind' | 'title' | 'action' | 'retryable'> {
  if (status === 401) return {
    kind: 'authentication',
    title: '登录状态已失效',
    action: '请重新登录后继续操作，未提交的表单内容可能需要重新确认。',
    retryable: false,
  }
  if (status === 403) return {
    kind: 'authorization',
    title: '当前角色权限不足',
    action: '请联系平台管理员补充对应权限；授权完成后可重新检查。',
    retryable: true,
  }
  if (status === 502 || status === 504) return {
    kind: 'dependency',
    title: '依赖服务暂不可用',
    action: '请检查模型服务、视频网关或外部集成是否在线，然后重试。',
    retryable: true,
  }
  if (status >= 500) return {
    kind: 'server',
    title: '平台服务异常',
    action: '请稍后重试；若持续失败，请将请求ID交给运维人员定位。',
    retryable: true,
  }
  return {
    kind: 'request',
    title: status === 404 ? '请求的资源不存在' : status === 429 ? '请求过于频繁' : '请求未能完成',
    action: status === 429 ? '请稍候再试。' : '请检查输入和当前数据状态后重试。',
    retryable: status === 408 || status === 409 || status === 429,
  }
}

export function parseApiProblem(
  response: Pick<Response, 'status' | 'headers'>,
  payload: unknown,
  options: { invalidResponse?: boolean } = {},
): ApiProblem {
  const status = response.status
  const base = classification(status)
  const message = options.invalidResponse
    ? '服务返回了无法解析的响应，API代理或后端响应格式可能异常。'
    : messageFromPayload(payload, status)
  const codeValue = nestedValue(payload, 'code', 'error_code')
  const requestIdValue = nestedValue(payload, 'request_id', 'requestId')
  const requestId = response.headers.get('x-request-id')
    ?? (typeof requestIdValue === 'string' ? requestIdValue : undefined)
  return {
    status,
    kind: options.invalidResponse ? 'invalid-response' : base.kind,
    title: options.invalidResponse ? '响应格式异常' : base.title,
    message,
    action: options.invalidResponse ? '请检查API代理和后端服务，并将请求ID交给运维人员。' : base.action,
    retryable: options.invalidResponse ? true : base.retryable,
    code: typeof codeValue === 'string' || typeof codeValue === 'number' ? String(codeValue) : undefined,
    requestId,
    permission: permissionFromPayload(payload, message),
  }
}

export function problemFromReason(reason: unknown): ApiProblem {
  if (reason instanceof ApiError) return reason.problem
  if (reason instanceof TypeError) return {
    status: null,
    kind: 'network',
    title: '无法连接平台服务',
    message: '浏览器未能连接API服务，请检查网络或确认后端服务正在运行。',
    action: '网络恢复或服务启动后重试。',
    retryable: true,
  }
  const message = reason instanceof Error && reason.message ? reason.message : '请求未能完成'
  return {
    status: null,
    kind: 'request',
    title: '请求未能完成',
    message,
    action: '请检查当前操作后重试。',
    retryable: true,
  }
}

export function formatApiErrorMessage(problem: ApiProblem) {
  const evidence = [
    problem.code ? `错误码：${problem.code}` : '',
    problem.requestId ? `请求ID：${problem.requestId}` : '',
  ].filter(Boolean)
  return evidence.length ? `${problem.message}（${evidence.join('；')}）` : problem.message
}

export class ApiError extends Error {
  readonly status: number
  readonly problem: ApiProblem
  readonly code?: string
  readonly requestId?: string

  constructor(problem: ApiProblem) {
    super(formatApiErrorMessage(problem))
    this.name = 'ApiError'
    this.problem = problem
    this.status = problem.status ?? 0
    this.code = problem.code
    this.requestId = problem.requestId
  }
}
