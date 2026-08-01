import assert from 'node:assert/strict'

import {
  apiDataForPath,
  apiErrorForPath,
  apiProblemForPath,
  apiLoadingAfterRequest,
  apiLoadingForPath,
  createLatestRequestGate,
  isCurrentApiRequest,
} from '../src/api/requestState.ts'

const initial = {items:[],total:0}
const oldResult = {path:'/api/models/MODEL-A/runs',data:{items:[{id:'RUN-A'}],total:1}}

assert.deepEqual(apiDataForPath('/api/models/MODEL-A/runs',oldResult,initial),oldResult.data)
assert.deepEqual(apiDataForPath('/api/models/MODEL-B/runs',oldResult,initial),initial)
assert.deepEqual(apiDataForPath(null,oldResult,initial),initial)
const loadedEmptyResult = {path:'/api/datasets',data:{items:[],total:0}}
assert.deepEqual(apiDataForPath('/api/datasets',loadedEmptyResult,initial),loadedEmptyResult.data)
assert.equal(apiProblemForPath('/api/datasets',{path:'/api/datasets',message:'',problem:null}),null)

assert.equal(apiLoadingForPath('/api/models/MODEL-B/runs',oldResult.path,false),true)
assert.equal(apiLoadingForPath('/api/models/MODEL-A/runs',oldResult.path,false),false)
assert.equal(apiLoadingForPath(null,oldResult.path,true),false)

const requestProblem = {status:500,kind:'server' as const,title:'平台服务异常',message:'失败',action:'重试',retryable:true}
assert.equal(apiErrorForPath('/api/models/MODEL-A/runs',{path:'/api/models/MODEL-A/runs',message:'失败',problem:requestProblem}),'失败')
assert.equal(apiErrorForPath('/api/models/MODEL-B/runs',{path:'/api/models/MODEL-A/runs',message:'失败',problem:requestProblem}),'')
assert.equal(apiProblemForPath('/api/models/MODEL-A/runs',{path:'/api/models/MODEL-A/runs',message:'失败',problem:requestProblem}),requestProblem)
assert.equal(apiProblemForPath('/api/models/MODEL-B/runs',{path:'/api/models/MODEL-A/runs',message:'失败',problem:requestProblem}),null)
assert.equal(isCurrentApiRequest(4,4),true)
assert.equal(isCurrentApiRequest(3,4),false)
assert.equal(apiLoadingAfterRequest(4,4,true),false)
assert.equal(apiLoadingAfterRequest(3,4,true),true)
assert.equal(apiLoadingAfterRequest(3,4,false),false)

const detailRequests = createLatestRequestGate()
const firstDetailRequest = detailRequests.begin()
const secondDetailRequest = detailRequests.begin()
assert.equal(detailRequests.isCurrent(firstDetailRequest),false)
assert.equal(detailRequests.isCurrent(secondDetailRequest),true)
detailRequests.invalidate()
assert.equal(detailRequests.isCurrent(secondDetailRequest),false)

console.log('API client path isolation regression passed')
