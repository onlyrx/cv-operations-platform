import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const source = readFileSync(new URL('../src/pages/DeploymentCenter.tsx', import.meta.url), 'utf8')
const createStart = source.indexOf('const createDeployment = async')
const actionStart = source.indexOf("const action = async", createStart)
const createBlock = source.slice(createStart, actionStart)

assert.ok(createStart >= 0 && actionStart > createStart, 'deployment create flow must remain inspectable')
assert.match(source, /launch_mode: 'plan'/, 'new deployment flow must default to a non-executing plan')
assert.match(source, /保存并进入发布确认/, 'managed deployment must require a second explicit start step')
assert.match(source, /已有 HTTP、Triton 或 OpenAI 兼容服务/, 'external service registration boundary must remain visible')
assert.match(source, /去模型中心登记/, 'external services must be routed to model registration')
assert.doesNotMatch(createBlock, /\/actions/, 'saving a deployment plan must never start cluster resources')
assert.match(createBlock, /launch_mode === 'managed' \? draft\.integration_id : ''/, 'only managed plans may retain an orchestrator binding')

console.log('Deployment presentation regression passed')
