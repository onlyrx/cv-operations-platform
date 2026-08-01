import { useCallback, useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react'
import { apiDataForPath, apiErrorForPath, apiLoadingAfterRequest, apiLoadingForPath, apiProblemForPath, isCurrentApiRequest } from './requestState'
import { ApiError, parseApiProblem, problemFromReason } from './problem'

export { ApiError, parseApiProblem, problemFromReason } from './problem'
export type { ApiProblem, ApiProblemKind } from './problem'

const DEFAULT_PROJECT_ID = 'PRJ-CVOPS'
if (typeof window !== 'undefined') window.localStorage.removeItem('cvops.session.v1.projectId')
let refreshPromise: Promise<boolean> | null = null

export function getActiveProjectId() {
  return DEFAULT_PROJECT_ID
}

export function setActiveProjectId(_projectId: string) {
  if (typeof window !== 'undefined') window.localStorage.removeItem('cvops.session.v1.projectId')
}

async function refreshSession(): Promise<boolean> {
  if (!refreshPromise) {
    refreshPromise = fetch('/api/auth/refresh', { method: 'POST', credentials: 'same-origin' })
      .then((response) => response.ok)
      .catch(() => false)
      .finally(() => { refreshPromise = null })
  }
  return refreshPromise
}

export async function authenticatedFetch(
  path: string,
  options: RequestInit = {},
  retryAuth = true,
): Promise<Response> {
  const response = await fetch(path, {
    ...options,
    credentials: options.credentials ?? 'same-origin',
  })
  if (response.status === 401 && retryAuth && !path.startsWith('/api/auth/')) {
    if (await refreshSession()) return authenticatedFetch(path, options, false)
    if (typeof window !== 'undefined') window.dispatchEvent(new Event('cvops:auth-expired'))
  }
  return response
}

export async function apiRequest<T>(path: string, options: RequestInit = {}, retryAuth = true): Promise<T> {
  const headers = new Headers(options.headers)
  if (options.body && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json')
  let response: Response
  try {
    response = await authenticatedFetch(path, { ...options, headers }, retryAuth)
  } catch (reason) {
    throw new ApiError(problemFromReason(reason))
  }
  if (response.status === 204) return undefined as T
  const contentType = response.headers.get('content-type') ?? ''
  if (!contentType.includes('application/json')) {
    throw new ApiError(parseApiProblem(response, null, { invalidResponse: true }))
  }
  let payload: unknown
  try {
    payload = await response.json()
  } catch {
    throw new ApiError(parseApiProblem(response, null, { invalidResponse: true }))
  }
  if (!response.ok) {
    throw new ApiError(parseApiProblem(response, payload))
  }
  return payload as T
}

interface ReloadOptions { silent?: boolean }

export function useApi<T>(path: string | null, initialValue: T) {
  const [result, setResult] = useState<{path:string|null;data:T}>({path:null,data:initialValue})
  const [loading, setLoading] = useState(true)
  const [requestError, setRequestError] = useState<{path:string|null;message:string;problem:ReturnType<typeof problemFromReason>|null}>({path:null,message:'',problem:null})
  const requestSequence = useRef(0)

  const reload = useCallback(async (options: ReloadOptions = {}) => {
    const requestId = ++requestSequence.current
    const silent = Boolean(options.silent)
    if (!path) {
      if (!silent) {
        setLoading(false)
        setRequestError({path:null,message:'',problem:null})
      }
      return undefined
    }
    if (!silent) {
      setLoading(true)
      setRequestError({path,message:'',problem:null})
    }
    try {
      const next = await apiRequest<T>(path)
      if (isCurrentApiRequest(requestId, requestSequence.current)) {
        setResult({path,data:next})
        if (silent) setRequestError({path,message:'',problem:null})
      }
      return next
    } catch (reason) {
      if (!silent && isCurrentApiRequest(requestId, requestSequence.current)) {
        const problem = problemFromReason(reason)
        setRequestError({path,message:problem.message,problem})
      }
      return undefined
    } finally {
      setLoading((current) => apiLoadingAfterRequest(requestId, requestSequence.current, current))
    }
  }, [path])

  const setData = useCallback<Dispatch<SetStateAction<T>>>((next) => {
    setResult((current) => {
      const currentData = current.path === path ? current.data : initialValue
      const data = typeof next === 'function' ? (next as (value:T)=>T)(currentData) : next
      return {path,data}
    })
  }, [initialValue, path])

  useEffect(() => {
    void reload()
  }, [reload])

  return {
    data:apiDataForPath(path,result,initialValue),
    setData,
    loading:apiLoadingForPath(path,result.path,loading),
    error:apiErrorForPath(path,requestError),
    problem:apiProblemForPath(path,requestError),
    reload,
  }
}
