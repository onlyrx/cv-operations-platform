import assert from 'node:assert/strict'

import { ApiError, parseApiProblem, problemFromReason } from '../src/api/problem.ts'

const response = (status:number, requestId = '') => ({
  status,
  headers:new Headers(requestId ? {'X-Request-Id':requestId} : {}),
})

const unauthorized = parseApiProblem(response(401,'REQ-401'),{detail:'登录凭据已失效',error_code:'AUTH_EXPIRED'})
assert.equal(unauthorized.kind,'authentication')
assert.equal(unauthorized.requestId,'REQ-401')
assert.equal(unauthorized.code,'AUTH_EXPIRED')
assert.equal(unauthorized.retryable,false)

const forbidden = parseApiProblem(response(403,'REQ-403'),{detail:{message:'角色“业务访客”没有video.manage权限',code:'RBAC_DENIED'}})
assert.equal(forbidden.kind,'authorization')
assert.equal(forbidden.permission,'video.manage')
assert.equal(forbidden.code,'RBAC_DENIED')
assert.match(forbidden.message,/业务访客/)

const server = parseApiProblem(response(500,'REQ-500'),{detail:'数据库读取失败'})
assert.equal(server.kind,'server')
assert.equal(server.requestId,'REQ-500')
assert.equal(server.retryable,true)
assert.match(new ApiError(server).message,/请求ID：REQ-500/)

const dependency = parseApiProblem(response(502,'REQ-502'),{detail:'模型服务离线'})
assert.equal(dependency.kind,'dependency')

const invalidResponse = parseApiProblem(response(200,'REQ-HTML'),null,{invalidResponse:true})
assert.equal(invalidResponse.kind,'invalid-response')
assert.equal(invalidResponse.requestId,'REQ-HTML')

const network = problemFromReason(new TypeError('fetch failed'))
assert.equal(network.kind,'network')
assert.equal(network.status,null)

console.log('API error evidence contract regression passed')
