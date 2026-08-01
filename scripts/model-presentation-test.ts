import assert from 'node:assert/strict'

import type { ModelRecord } from '../src/api/types.ts'
import {
  modelLatencyLabel,
  modelScoreLabel,
  modelUsage,
  summarizeEvaluatedScores,
} from '../src/modelPresentation.ts'

const baseModel = {
  id: 'MODEL-TEST', family_id: 'MF-TEST', name: '测试模型', type: '多模态理解', version: 'v1', format: 'HuggingFace',
  score: 0, latency_ms: 0, references_count: 0, status: '待评测', artifact_uri: 'C:/model', owner: 'test',
  metadata: {}, model_card: {}, input_schema: {}, output_schema: {}, runtime: { trainer: 'multimodal', runnable: true }, lineage: {},
} satisfies ModelRecord

const unstable = {
  ...baseModel,
  health: {
    registered: true, configured_callable: true, callable_verified: true, reliability_ready: false,
    evaluation_passed: false, production_approved: false, production_ready: false,
    inference_window: 3, success_rate: 66.67, p95_latency_ms: 12281.95,
    schema_state: 'invalid' as const, schema_errors: ['缺少约定字段 fire'], evaluation: null, approval: null,
  },
} satisfies ModelRecord

assert.equal(modelUsage(unstable).label, '契约失败')
assert.match(modelUsage(unstable).detail, /fire/)
assert.equal(modelScoreLabel(unstable), '未评测')
assert.equal(modelLatencyLabel(unstable), '12.3 s')

const evaluated = {
  ...baseModel, id: 'MODEL-EVALUATED', score: 63.3, latency_ms: 105.81, status: '评测通过',
  health: {
    ...unstable.health, callable_verified: true, reliability_ready: true, evaluation_passed: true,
    success_rate: 100, schema_state: 'valid' as const, schema_errors: [],
    evaluation: { id: 'EVAL-1', status: '通过', release_eligible: true, required_passed: true },
  },
} satisfies ModelRecord

assert.equal(modelUsage(evaluated).label, '生产候选')
assert.equal(modelScoreLabel(evaluated), '63.3%')
assert.deepEqual(summarizeEvaluatedScores([unstable, evaluated]), { count: 1, average: 63.3 })

console.log('Model presentation regression passed')
