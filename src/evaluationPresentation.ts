export interface EvaluationSamplePageIdentity {
  evaluation_id:string
  model_role:string
  failure_only:boolean
  page:number
}

export interface EvaluationSampleQueryIdentity {
  evaluationId:string
  modelRole:string
  failureOnly:boolean
  page:number
}

export function isEvaluationSamplePageCurrent(
  response:EvaluationSamplePageIdentity,
  expected:EvaluationSampleQueryIdentity,
) {
  return response.evaluation_id === expected.evaluationId
    && response.model_role === expected.modelRole
    && response.failure_only === expected.failureOnly
    && response.page === expected.page
}

export function evaluationSampleNumber(
  sample:object,
  index:number,
  page:number,
  pageSize:number,
  persisted:boolean,
) {
  const sequence = Number('sequence' in sample ? sample.sequence : Number.NaN)
  if (persisted && Number.isInteger(sequence) && sequence >= 0) return sequence + 1
  return persisted ? (page - 1) * pageSize + index + 1 : index + 1
}
