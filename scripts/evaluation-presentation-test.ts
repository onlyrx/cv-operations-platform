import assert from 'node:assert/strict'

import {
  evaluationSampleNumber,
  isEvaluationSamplePageCurrent,
} from '../src/evaluationPresentation.ts'

const expected = { evaluationId:'EVAL-B', modelRole:'primary', failureOnly:true, page:2 }

assert.equal(isEvaluationSamplePageCurrent({evaluation_id:'EVAL-A',model_role:'primary',failure_only:true,page:2},expected),false)
assert.equal(isEvaluationSamplePageCurrent({evaluation_id:'EVAL-B',model_role:'primary',failure_only:false,page:2},expected),false)
assert.equal(isEvaluationSamplePageCurrent({evaluation_id:'EVAL-B',model_role:'primary',failure_only:true,page:1},expected),false)
assert.equal(isEvaluationSamplePageCurrent({evaluation_id:'EVAL-B',model_role:'primary',failure_only:true,page:2},expected),true)

assert.equal(evaluationSampleNumber({sequence:7},0,1,24,true),8)
assert.equal(evaluationSampleNumber({},2,2,24,true),27)
assert.equal(evaluationSampleNumber({},2,1,24,false),3)

console.log('Evaluation presentation regression passed')
