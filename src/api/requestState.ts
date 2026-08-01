import type { ApiProblem } from './problem'

export interface ApiPathResult<T> {
  path:string|null
  data:T
}

export interface ApiPathError {
  path:string|null
  message:string
  problem:ApiProblem|null
}

export function apiDataForPath<T>(path:string|null,result:ApiPathResult<T>,initialValue:T) {
  return path && result.path === path ? result.data : initialValue
}

export function apiErrorForPath(path:string|null,error:ApiPathError) {
  return path && error.path === path ? error.message : ''
}

export function apiProblemForPath(path:string|null,error:ApiPathError) {
  return path && error.path === path ? error.problem : null
}

export function apiLoadingForPath(path:string|null,resultPath:string|null,loading:boolean) {
  return Boolean(path) && (loading || resultPath !== path)
}

export function isCurrentApiRequest(requestId:number,currentRequestId:number) {
  return requestId === currentRequestId
}

export function apiLoadingAfterRequest(requestId:number,currentRequestId:number,loading:boolean) {
  return isCurrentApiRequest(requestId,currentRequestId) ? false : loading
}

export interface LatestRequestGate {
  begin: () => number
  isCurrent: (requestId:number) => boolean
  invalidate: () => void
}

export function createLatestRequestGate():LatestRequestGate {
  let currentRequestId = 0
  return {
    begin: () => ++currentRequestId,
    isCurrent: (requestId) => isCurrentApiRequest(requestId,currentRequestId),
    invalidate: () => { currentRequestId += 1 },
  }
}
