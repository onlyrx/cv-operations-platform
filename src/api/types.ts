export interface ListResponse<T> {
  items: T[]
  total: number
}

export interface WorkspaceRecord {
  id: string
  name: string
  code: string
  description: string
  status: string
  project_count: number
}

export interface ProjectRecord {
  id: string
  workspace_id: string
  workspace_name: string
  name: string
  code: string
  description: string
  environment: string
  status: string
  owner_id: string
  member_count: number
}

export interface ProjectMemberRecord {
  project_id: string
  user_id: string
  name: string
  email: string
  org: string
  role: string
  status: string
  permissions: string[]
  camera_scope: string[]
}

export interface SessionData {
  user: { id: string; name: string; email: string; role: string; platform_role?: string; org: string; mfa: boolean; mfa_enrollment_required?: boolean; password_change_required?: boolean; auth_provider?: string }
  permissions: string[]
  project: ProjectRecord
  projects: ProjectRecord[]
}

export type AuthResult =
  | { status: 'authenticated'; expires_in: number; mfa_enrollment_required?: boolean; password_change_required?: boolean }
  | { status: 'mfa_required'; challenge_id: string; expires_in: number; user: { name: string; email: string } }

export interface OidcConfig {
  enabled: boolean
  issuer: string
  client_id: string
}

export interface SecretRecord {
  id: string
  project_id: string
  ref: string
  namespace: string
  name: string
  description: string
  version: number
  status: string
  expires_at?: string | null
  last_used_at?: string | null
  created_by: string
  created_at: string
  rotated_at: string
  usage_count?: number
}

export type NotificationProvider = 'wecom'|'dingtalk'|'feishu'|'webhook'
export type NotificationDeliveryStatus = 'pending'|'sending'|'retrying'|'delivered'|'failed'|'cancelled'

export interface NotificationDeliveryStats {
  window_hours: number
  delivered: number
  failed: number
  pending: number
  retrying: number
  delivery_rate: number|null
}

export interface NotificationChannelRecord {
  id: string
  project_id: string
  name: string
  provider: NotificationProvider
  provider_label: string
  endpoint_masked: string
  status: string
  enabled: boolean
  min_severity: '信息'|'低'|'中'|'高'
  notification_types: string[]
  max_attempts: number
  timeout_seconds: number
  has_webhook: boolean
  last_tested_at?: string|null
  last_test_status: NotificationDeliveryStatus|''
  last_error: string
  created_by: string
  created_at: string
  updated_at: string
  delivery_stats: NotificationDeliveryStats
}

export interface NotificationChannelListResponse extends ListResponse<NotificationChannelRecord> {
  summary: NotificationDeliveryStats & { enabled_channels: number }
}

export type WorkOrderSyncStatus = 'pending'|'sending'|'retrying'|'delivered'|'failed'|'cancelled'

export interface WorkOrderConnectorRecord {
  id:string
  project_id:string
  name:string
  provider:'generic_rest'
  provider_label:string
  endpoint:string
  auth_mode:'none'|'bearer'|'basic'|'header'
  username:string
  header_name:string
  create_method:'POST'|'PUT'
  update_method:'POST'|'PUT'|'PATCH'
  update_url_template:string
  ticket_id_field:string
  ticket_url_field:string
  status:string
  enabled:boolean
  has_credential:boolean
  max_attempts:number
  timeout_seconds:number
  last_tested_at?:string|null
  last_test_status:WorkOrderSyncStatus|''
  last_error:string
  created_at:string
  updated_at:string
  stats?:{pending:number;retrying:number;delivered:number;failed:number;cancelled:number}
}

export interface WorkOrderSyncRecord {
  id:string
  project_id:string
  event_id?:string|null
  connector_id:string
  connector_name:string
  provider:string
  provider_label:string
  internal_work_order_id:string
  operation:'test'|'create'|'accept'|'reassign'|'resolve'|'close'|'escalate'
  operation_label:string
  operation_key:string
  payload:Record<string,unknown>
  remote_ticket_id:string
  remote_ticket_url:string
  status:WorkOrderSyncStatus
  status_label:string
  attempt_count:number
  max_attempts:number
  next_attempt_at?:string|null
  last_attempt_at?:string|null
  http_status?:number|null
  response_excerpt:string
  error:string
  sent_at?:string|null
  created_at:string
  updated_at:string
  can_retry:boolean
}

export interface WorkOrderConnectorListResponse extends ListResponse<WorkOrderConnectorRecord> {
  summary:{enabled_connectors:number;pending:number;retrying:number;delivered:number;failed:number}
}

export interface NotificationDeliveryRecord {
  id: string
  project_id: string
  notification_id: string
  channel_id: string
  channel_name: string
  provider: NotificationProvider
  provider_label: string
  endpoint_masked: string
  recipient_user_id: string
  notification_type: string
  title: string
  message: string
  severity: string
  entity_type: string
  entity_id: string
  status: NotificationDeliveryStatus
  status_label: string
  attempt_count: number
  max_attempts: number
  next_attempt_at?: string|null
  last_attempt_at?: string|null
  http_status?: number|null
  response_excerpt: string
  error: string
  sent_at?: string|null
  created_at: string
  updated_at: string
  can_retry: boolean
}

export interface ExportRequestRecord {
  id: string
  project_id: string
  resource_key: string
  resource_label: string
  filename: string
  mime_type: string
  fields: string[]
  row_count: number
  byte_size: number
  content_sha256: string
  reason: string
  status: '待审批'|'已批准'|'已驳回'|'已下载'|'已过期'|'完整性异常'
  requested_by_id: string
  requested_by_name: string
  reviewer_id: string
  reviewer_name: string
  review_note: string
  requested_at: string
  reviewed_at?: string|null
  consumed_at?: string|null
  expires_at?: string|null
  updated_at: string
  download_ready: boolean
  approval_required?: boolean
  reused?: boolean
}

export interface ExportRequestListResponse extends ListResponse<ExportRequestRecord> {
  approval_required: boolean
  can_review: boolean
}

export interface OverviewData {
  cameras: { online: number; total: number; rate: number }
  workflows: { configured: number; active_runs: number; deployments: number; healthy_deployments: number }
  events: {
    total: number
    valid: number
    pending: number
    closed: number
    close_rate: number
    today_total: number
    today_valid: number
    today_pending: number
    today_closed: number
    today_close_rate: number
  }
  resources: { gpu_utilization: number; total: number; healthy: number; gpu_nodes: number }
  assets: { models: number; datasets: number; deployments: number }
  models: {
    total: number
    callable: number
    reliable: number
    contract_valid: number
    evaluated: number
    evaluation_passed: number
    approved: number
    production_ready: number
  }
  tasks: {
    total: number
    continuous: number
    enabled_continuous: number
    stability_qualified: number
    runs_24h: number
    successful_runs_24h: number
    failed_runs_24h: number
    success_rate_24h: number | null
    capacity_blocked: number
  }
  storage: { state: 'healthy'|'warning'|'severe'|'critical'; free_gb: number; free_percent: number; large_writes_allowed: boolean }
  resilience: {
    verified:boolean
    database_verified:boolean
    assets_verified:boolean
    backup_current:boolean
    restore_drill_current:boolean
    backup_age_hours:number|null
    drill_age_hours:number|null
    rpo_target_hours:number
    rto_target_seconds:number
    asset_backup_current:boolean
    asset_restore_drill_current:boolean
    asset_backup_age_hours:number|null
    asset_drill_age_hours:number|null
    asset_rpo_target_hours:number
    asset_rto_target_seconds:number
    asset_target_configured:boolean
    asset_target_separate_volume:boolean
  }
  notifications: {
    state:'unconfigured'|'disabled'|'healthy'|'degraded'|'critical'
    total_channels:number
    enabled_channels:number
    delivered_24h:number
    failed_24h:number
    pending:number
    retrying:number
    delivery_rate_24h:number|null
  }
  trend: Array<{hour:string;events:number;closed:number}>
  algorithms: Array<{id:string;name:string;version:string;score:number;references_count:number;status:string;evaluation_id:string}>
  pending_items: Array<{id:string;kind:'camera'|'model'|'task'|'storage'|'resilience'|'notification';module:'video'|'models'|'tasks'|'resources'|'system';target?:string;title:string;detail:string;action:string}>
  generated_at: string
}

export interface DisasterRecoveryRun {
  id: string
  project_id: string
  kind: 'backup'|'verification'|'restore_drill'
  backup_id: string
  status: '执行中'|'成功'|'失败'|'已删除'
  filename: string
  size_bytes: number
  sha256: string
  table_count: number
  row_count: number
  integrity_check: string
  duration_ms: number
  initiated_by: string
  started_at: string
  completed_at?: string|null
  error: string
  details: Record<string, unknown>
}

export interface DisasterRecoverySummary {
  status: 'verified'|'attention'
  database: { filename:string; size_bytes:number }
  policy: { rpo_target_hours:number; rto_target_seconds:number; drill_valid_days:number }
  backup: { current:boolean; age_hours:number|null; latest:DisasterRecoveryRun|null }
  restore_drill: { current:boolean; age_hours:number|null; latest:DisasterRecoveryRun|null }
  coverage: { database:boolean; artifacts:boolean; message:string }
  items: DisasterRecoveryRun[]
  total: number
}

export interface AssetRecoveryRun {
  id: string
  project_id: string
  kind: 'asset_backup'|'asset_verification'|'asset_restore_drill'
  backup_id: string
  status: '执行中'|'成功'|'失败'|'已删除'
  target_root: string
  manifest_path: string
  manifest_sha256: string
  file_count: number
  logical_bytes: number
  unique_objects: number
  stored_bytes: number
  new_objects: number
  new_bytes: number
  duration_ms: number
  initiated_by: string
  started_at: string
  completed_at?: string|null
  error: string
  details: Record<string, unknown>
}

export interface AssetRecoverySummary {
  status: 'verified'|'attention'
  policy: {
    target_root:string
    rpo_target_hours:number
    rto_target_seconds:number
    drill_valid_days:number
    categories:string[]
  }
  target: {
    configured:boolean
    path:string
    source_volume?:string
    target_volume?:string
    separate_volume:boolean
    exists:boolean
    free_bytes:number
    total_bytes:number
    error:string
  }
  backup: { current:boolean; age_hours:number|null; latest:AssetRecoveryRun|null }
  restore_drill: { current:boolean; age_hours:number|null; latest:AssetRecoveryRun|null }
  coverage: { assets:boolean; categories:string[]; message:string }
  items: AssetRecoveryRun[]
  total:number
}

export interface CameraRecord {
  id: string
  project_id?: string
  device_id: string
  gb_platform_id: string
  device_code: string
  channel_code: string
  name: string
  group_name: string
  status: string
  quality: string
  stream: string
  fps: number
  protocol: string
  stream_uri: string
  location: string
  owner: string
  sensitivity: string
  algorithms: string[]
  algorithm_running: boolean
  created_at: string
  updated_at: string
}

export interface CameraStreamState {
  camera_id: string
  project_id: string
  desired_state: 'running' | 'stopped'
  state: 'stopped' | 'connecting' | 'streaming' | 'reconnecting'
  source_uri?: string
  session_id: string
  playback_mode: 'stopped' | 'direct_stream' | 'local_recording' | 'gb28181_gateway'
  browser_playback_kind?: 'native_video' | 'fmp4' | 'mjpeg'
  browser_playback_url?: string
  browser_playback_media_type?: string
  gateway_stream_id: string
  requested_at?: string | null
  frames_read: number
  input_fps: number
  effective_fps: number
  width: number
  height: number
  reconnect_count: number
  stall_count: number
  last_frame_gap_ms: number
  first_frame_latency_ms: number
  last_stall_at?: string | null
  open_alerts: number
  latest_alert?: { id: number; level: string; message: string; state: string; first_seen_at: string; last_seen_at: string } | null
  last_frame_at?: string | null
  last_error: string
  started_at?: string | null
  updated_at: string
  gb_session?: GbPlaySession | null
}

export interface CapturePolicy {
  id: string
  name: string
  version: number
  status: string
  trigger_type: string
  scope: string
  scope_count: number
  fps: number
  confidence_min: number
  confidence_max: number
  representative_rule: string
  quality_filter: boolean
  dedup: boolean
  privacy_mask: boolean
  output_target: string
  total_saved: number
  config: Record<string, unknown>
}

export interface CaptureRun {
  id: string
  policy_id: string
  status: string
  source_id: string
  matched: number
  quality_filtered: number
  deduped: number
  kept: number
  estimate_hourly: number
  estimate_daily_gb: number
  preview: Array<{
    frame_id?: string
    uri: string
    confidence?: number|null
    trigger_score?: number|null
    captured_at_ms?: number
    disposition?:'kept'|'quality_filtered'|'deduped'
    rejection_reason?:string
    quality_score?:number
    sharpness?:number
    brightness?:number
  }>
  source_name?: string
  playback_mode?: string
  source_fps?: number
  target_fps?: number
  actual_fps?: number
  tested_seconds?: number
  decoded_frames?: number
  average_interval_ms?: number|null
  gateway_stop_error?: string
  metadata_uri?: string
  execution_mode?:'estimate'|'historical_video'|'live_stream'|'capture_preview'
  dataset_result?:{dataset_id:string;version:number;added_samples:number}|null
}

export interface CapturePolicyVersionRecord {
  policy_id:string
  project_id:string
  version:number
  status:string
  snapshot:Record<string,unknown>
  config_hash:string
  source_version?:number
  created_by:string
  published_at:string
}

export interface DatasetRecord {
  id: string
  name: string
  version: number
  sample_count: number
  task_type: string
  quality_score: number
  status: string
  description: string
  labels: Record<string, number>
  lineage: Record<string, unknown>
  updated_at: string
}

export interface DatasetVersionRecord {
  dataset_id:string
  project_id:string
  version:number
  status:string
  sample_count:number
  quality_score:number
  artifact_uri:string
  manifest:Record<string,unknown>
  lineage:Record<string,unknown>
  quality_report:Record<string,unknown>
  locked:boolean
  created_by:string
  created_at:string
}

export interface DatasetSampleRecord {
  id:string
  dataset_id:string
  version:number
  media_type:'image'|'video'
  uri:string
  content_uri:string
  content_state?:'available'|'missing'|'not_recorded'
  sha256:string
  label_uri:string
  label_state?:'available'|'missing'|'not_recorded'
  split:string
  source:string
  metadata:Record<string,unknown>
  review?:{
    status:'pending'|'approved'|'rejected'
    label:string
    reviewer_id:string
    reviewer_name:string
    reviewed_at?:string|null
    note:string
  }
  label_content_uri?:string
  annotation?:{
    format:string
    boxes:Array<{class_id:number;label:string;bbox:number[];normalized:boolean}>
    text:string
    prompt:string
    response:string
  }
}

export interface DatasetPreflightReport {
  dataset_id:string
  version:number
  generated_at:string
  detail_available:boolean
  declared_samples:number
  analyzed_samples:number
  split_counts:Record<string,number>
  duplicate_count:number
  duplicate_group_count:number
  duplicate_rate:number
  leakage_count:number
  leakage_sample_count:number
  leakage_rate:number
  missing_hash_count:number
  missing_label_count:number
  missing_label_rate:number
  invalid_label_count:number
  labeled_count:number
  multimodal_contract_count:number
  approved_review_count:number
  rejected_review_count:number
  pending_review_count:number
  review_rate:number
  production_evaluation_eligible_count:number
  low_quality_count:number
  low_quality_rate:number
  corrupt_count:number
  image_quality_analyzed_samples:number
  comparison?:{
    dataset_id:string
    dataset_name:string
    dataset_version:number
    detail_available:boolean
    compared_samples:number
    overlap_hash_count:number
    overlap_count:number
    overlap_rate:number
  }
  blocking_issues:string[]
  warnings:string[]
  can_train:boolean
  production_evaluation_blocking_issues:string[]
  can_production_evaluate:boolean
}

export interface VideoDeviceRecord {
  id: string
  project_id: string
  gb_platform_id: string
  device_code: string
  name: string
  device_type: string
  manufacturer: string
  model: string
  firmware: string
  ip_address: string
  port: number
  transport: string
  status: string
  registered_at?: string | null
  last_heartbeat_at?: string | null
  channel_count: number
  config: Record<string, unknown>
  created_at: string
  updated_at: string
}

export interface GbPlaySession {
  id: string
  project_id: string
  camera_id: string
  gb_platform_id: string
  device_code: string
  channel_code: string
  gateway_stream_id: string
  source_uri: string
  state: 'invite_requested'|'waiting_media'|'streaming'|'reconnecting'|'invite_failed'|'failed'|'stopped'|'expired'
  invite_requested_at: string
  invite_succeeded_at?: string|null
  rtp_first_packet_at?: string|null
  decode_first_frame_at?: string|null
  last_activity_at?: string|null
  expires_at: string
  stopped_at?: string|null
  stop_reason: string
  error: string
  rtp_port: number
  port_released: boolean
  gateway_result: Record<string,unknown>
}

export interface GbAcceptanceStep {
  key: 'gateway'|'register'|'heartbeat'|'catalog'|'invite'|'media'|'stop'|string
  label: string
  status: 'passed'|'failed'|'skipped'
  detail: string
  duration_ms: number
  evidence: Record<string,unknown>
}

export interface GbAcceptanceRun {
  id: string
  project_id: string
  gb_platform_id: string
  camera_id?: string|null
  status: string
  technical_passed: boolean
  production_accepted: boolean
  steps: GbAcceptanceStep[]
  evidence: {
    platform?: Record<string,unknown>
    camera?: {id?:string;device_code?:string;channel_code?:string}
    play_session?: Partial<GbPlaySession>
    timeout_seconds?: number
  }
  external_operator: string
  external_ticket: string
  external_catalog_confirmed: boolean
  external_playback_confirmed: boolean
  external_note: string
  error: string
  created_by: string
  started_at: string
  completed_at?: string|null
  confirmed_at?: string|null
  confirmed_by: string
  created_at: string
  updated_at: string
}

export interface GbPlatformRecord {
  id: string
  project_id: string
  name: string
  direction: 'upstream' | 'downstream'
  local_sip_id: string
  local_domain: string
  local_ip: string
  local_port: number
  remote_sip_id: string
  remote_domain: string
  remote_host: string
  remote_port: number
  transport: 'UDP' | 'TCP' | 'TLS'
  username: string
  secret_ref: string
  has_sip_password: boolean
  register_expires: number
  heartbeat_interval: number
  catalog_subscribe: boolean
  media_gateway_type: string
  gateway_base_url: string
  gateway_secret_ref: string
  gateway_auth_mode: 'none'|'bearer'|'basic'|'query'|string
  gateway_auth_username: string
  gateway_auth_param: string
  has_gateway_credential: boolean
  media_ip: string
  rtp_port_min: number
  rtp_port_max: number
  status: string
  gateway_state: 'unknown'|'reachable'|'unreachable'|string
  gateway_checked_at?: string | null
  registration_state: 'unregistered'|'registering'|'registered'|'failed'|string
  registered_at?: string | null
  heartbeat_state: 'unknown'|'waiting'|'healthy'|'failed'|'timeout'|string
  last_heartbeat_at?: string | null
  heartbeat_deadline_at?: string | null
  catalog_state: 'never_synced'|'synced'|'failed'|string
  catalog_synced_at?: string | null
  catalog_error: string
  channel_count: number
  last_error: string
  config: Record<string, unknown>
  health: {
    gateway: {state:string;checked_at?:string|null}
    registration: {state:string;registered_at?:string|null}
    heartbeat: {state:string;last_at?:string|null;deadline_at?:string|null;threshold_cycles:number}
    catalog: {state:string;synced_at?:string|null;channel_count:number;error:string}
  }
  created_at: string
  updated_at: string
  probe?: { connected: boolean; latency_ms?: number | null; note?: string; error?: string }
  latest_acceptance?: GbAcceptanceRun|null
}

export interface AnnotationServiceRecord {
  id:string
  project_id:string
  name:string
  provider:'Label Studio'|'CVAT'|string
  endpoint:string
  status:string
  config:Record<string,unknown>
  last_tested_at?:string|null
  latency_ms?:number|null
  last_error:string
  updated_at:string
}

export interface AnnotationTaskRecord {
  id:string
  project_id:string
  dataset_id:string
  dataset_name?:string
  integration_id:string
  integration_name?:string
  provider:string
  external_id:string
  name:string
  status:string
  progress:number
  item_count:number
  annotated_count:number
  remote_url:string
  config:{sample_ids?:string[];labels?:string[];instructions?:string;dataset_version?:number;cancelled_remote_url?:string}
  error:string
  created_by:string
  last_synced_at?:string|null
  created_at:string
  updated_at:string
  imported_annotations?:number
  dataset_version?:number|null
}

export interface ModelRecord {
  id: string
  family_id: string
  name: string
  type: string
  version: string
  format: string
  score: number
  latency_ms: number
  references_count: number
  status: string
  artifact_uri: string
  owner: string
  metadata: Record<string, unknown>
  model_card: Record<string, unknown>
  input_schema: Record<string, unknown>
  output_schema: Record<string, unknown>
  runtime: Record<string, unknown>
  lineage: Record<string, unknown>
  health?: {
    registered:boolean
    configured_callable:boolean
    callable_verified:boolean
    reliability_ready:boolean
    evaluation_passed:boolean
    production_approved:boolean
    production_ready:boolean
    inference_window:number
    success_rate:number
    p95_latency_ms:number
    last_success_at?:string|null
    schema_state:'valid'|'invalid'|'unknown'
    schema_errors:string[]
    evaluation?:{id:string;status:string;completed_at?:string|null;release_eligible:boolean;required_passed:boolean}|null
    approval?:{id:string;status:string;reviewed_at?:string|null;reviewer_name:string}|null
  }
  deleted_at?:string
}

export interface ModelOperationsInferenceSummary {
  total_calls:number
  terminal_calls:number
  completed_calls:number
  failed_calls:number
  in_progress_calls:number
  success_rate:number|null
  schema_checked_calls:number
  schema_invalid_calls:number
  schema_invalid_rate:number|null
  p95_latency_ms:number|null
}

export interface ModelOperationsOutcomeSummary {
  occurrences:number
  labeled_occurrences:number
  confirmed_occurrences:number
  rejected_occurrences:number
  pending_occurrences:number
  suppressed_occurrences:number
  average_confidence:number|null
  confirmation_rate:number|null
  false_positive_rate:number|null
}

export interface ModelOperationsRecord {
  model_id:string
  generated_at:string
  windows:{
    recent:{start:string;end:string;hours:number}
    baseline:{start:string;end:string;days:number}
  }
  minimum_samples:{
    service:{recent_terminal_calls:number;baseline_terminal_calls:number}
    schema:{recent_checked_calls:number;baseline_checked_calls:number}
    outcome:{recent_labeled_occurrences:number;baseline_labeled_occurrences:number}
  }
  data_sufficiency:{
    service:{sufficient:boolean;recent:number;baseline:number}
    schema:{sufficient:boolean;recent:number;baseline:number}
    outcome:{sufficient:boolean;recent:number;baseline:number}
    overall:boolean
  }
  current:{inference:ModelOperationsInferenceSummary;outcomes:ModelOperationsOutcomeSummary}
  baseline:{inference:ModelOperationsInferenceSummary;outcomes:ModelOperationsOutcomeSummary}
  comparison:{
    success_rate_delta_pp:number|null
    schema_invalid_rate_delta_pp:number|null
    p95_latency_ratio:number|null
    confirmation_rate_delta_pp:number|null
    false_positive_rate_delta_pp:number|null
  }
  status:{
    state:'stable'|'warning'|'critical'|'insufficient_data'
    label:string
    summary:string
    issues:Array<{signal:string;severity:'warning'|'critical';summary:string;current:number;baseline:number}>
  }
  lineage:{
    attributed_occurrences_in_window:number
    legacy_unattributed_project_occurrences:number
    backfill_policy:string
  }
  evidence:{
    inference_runs:Array<{id:string;status:string;executor:string;latency_ms:number;schema_state:'valid'|'invalid'|'unknown';error:string;created_at:string}>
    event_occurrences:Array<{occurrence_id:string;event_id:string;state:string;type:string;place:string;camera_id:string;confidence:number;suppression_state:string;evidence_uri:string;detected_at:string}>
  }
}

export interface ModelFamilyRecord {
  id:string
  project_id:string
  name:string
  type:string
  owner:string
  description:string
  tags:string[]
  status:string
  version_count:number
  latest_version_at:string
}

export interface TrainingJob {
  id: string
  project_id:string
  name: string
  model: string
  dataset: string
  model_id:string
  dataset_id:string
  integration_id:string
  progress: number
  gpu: string
  duration: string
  status: string
  config: Record<string, unknown>
  executor:string
  external_id:string
  run_url:string
  metrics:Record<string,unknown>
  artifacts:Array<Record<string,unknown>>
  phase:string
  checkpoint:{
    available:boolean
    resume_available:boolean
    name?:string
    trainer?:string
    completed_units?:number
    total_units?:number
    size_bytes?:number
    updated_at?:string
  }
  sample_predictions:Array<{
    id:string
    stage:string
    completed_units:number
    total_units:number
    source_uri?:string
    annotated_uri?:string
    prompt?:string
    prediction?:string
    expected?:string
    detections?:Array<Record<string,unknown>>
    error?:string
  }>
  error:string
  created_by:string
  started_at?:string|null
  completed_at?:string|null
  created_at:string
  updated_at:string
}

export interface ReleaseApprovalRecord {
  id:string
  project_id:string
  entity_type:string
  entity_id:string
  entity_name:string
  entity_version:string
  entity_status:string
  evaluation_id:string
  status:string
  requested_by_id:string
  requested_by_name:string
  reviewer_id:string
  reviewer_name:string
  request_note:string
  review_note:string
  requested_at:string
  reviewed_at?:string|null
  updated_at:string
}

export interface TrainingServiceRecord {
  id:string
  project_id:string
  name:string
  provider:string
  endpoint:string
  status:string
  config:Record<string,unknown>
  last_tested_at?:string|null
  latency_ms?:number|null
  last_error:string
  updated_at:string
}

export interface TrainingEnvironmentRecord {
  id:string
  name:string
  kind:'yolo'|'multimodal'
  description:string
  python_path:string
  required_modules:string[]
  recommended_model:string
  status:string
  ready:boolean
  cuda_available:boolean
  gpu_name:string
  compute_capability?:number[]
  torch_cuda?:string
  python?:string
  versions:Record<string,string>
  missing:string[]
  message:string
}

export interface WorkflowRecord {
  id: string
  name: string
  draft_version: number
  published_version: number
  status: string
  definition: { nodes?: unknown[]; edges?: unknown[] }
  validation?: WorkflowValidation
  created_at?: string
  updated_at?: string
}

export interface WorkflowValidationIssue { code:string; message:string; node_id?:string }
export interface WorkflowValidation {
  valid:boolean
  errors:WorkflowValidationIssue[]
  warnings:WorkflowValidationIssue[]
  node_count:number
  edge_count:number
  topological_order:string[]
  branch_coverage?:{
    condition_nodes:number
    fully_connected:number
    required_branches:number
    connected_branches:number
    coverage_rate:number
  }
}
export interface WorkflowVersionRecord {
  workflow_id:string
  project_id:string
  version:number
  status:string
  source_version?:number
  created_by:string
  published_at:string
  definition:{nodes?:unknown[];edges?:unknown[]}
  validation:WorkflowValidation
}
export interface WorkflowRunRecord {
  id:string
  workflow_id:string
  task_id?:string
  idempotency_key?:string
  task_trigger?:string
  retry_group_key?:string
  attempt_number?:number
  attempt_limit?:number
  is_final_attempt?:boolean
  version:number
  status:string
  execution_mode:string
  processed_frames:number
  candidate_events:number
  duration_ms?:number
  error:string
  definition_snapshot?:Record<string,unknown>
  summary:Record<string,unknown>
  started_at:string
  completed_at?:string
}
export interface WorkflowRunNodeRecord {
  run_id:string
  node_id:string
  node_title:string
  status:string
  input_summary:Record<string,unknown>
  output_summary:Record<string,unknown>
  duration_ms:number
  error:string
}
export interface AlarmTaskAcceptanceCheck {
  key:string
  label:string
  status:'passed'|'failed'|'warning'
  detail:string
  evidence:Record<string,unknown>
}
export interface AlarmTaskAcceptancePreflight {
  mode:'functional'|'production'
  can_execute:boolean
  checks:AlarmTaskAcceptanceCheck[]
  failed_count:number
  warning_count:number
  models:Array<Record<string,unknown>>
  platform:Record<string,unknown>
  task:{id:string;name:string;workflow_id:string;workflow_version:number;camera_id:string}
  camera:{id:string;name:string;device_code:string;channel_code:string;protocol:string}
}
export interface AlarmTaskAcceptanceReport {
  id:string
  mode:'functional'|'production'
  expected_alarm:boolean
  idempotency_key:string
  verdict:'通过'|'未通过'
  passed_count:number
  failed_count:number
  warning_count:number
  checks:AlarmTaskAcceptanceCheck[]
  timeline:Array<{stage:string;at?:string|null;state:string}>
  nodes:Array<{node_id:string;node_title:string;status:string;input_records:number;output_records:number;artifact_count:number;duration_ms:number;error:string}>
  run_id:string
  session_id:string
  started_at:string
  completed_at?:string
}
export interface AlarmTaskAcceptanceResponse {
  task_id:string
  run:WorkflowRunRecord
  report:AlarmTaskAcceptanceReport
  reused:boolean
}
export interface AlarmTaskCapacityModel {
  node_id:string
  node_title:string
  model_id:string
  model_name:string
  model_version:string
  production_ready:boolean
  production_approved:boolean
  evaluation_passed:boolean
  callable_verified:boolean
  p95_latency_ms:number
  latency_source:string
  inference_window:number
}
export interface AlarmTaskCapacityPlan {
  can_enable:boolean
  state:'safe'|'warning'|'blocked'
  workflow_id:string
  workflow_version:number
  schedule_mode:string
  observation_seconds:number
  capture_interval_seconds:number
  images_per_interval:number
  expected_images:number
  model_count:number
  model_p95_per_image_ms:number
  estimated_inference_seconds:number
  estimated_total_seconds:number
  min_interval_seconds:number
  schedule_utilization_percent:number
  headroom_seconds:number
  max_sustainable_images:number|null
  models:AlarmTaskCapacityModel[]
  blocking_reasons:string[]
  warnings:string[]
  calculated_at:string
}
export interface WorkflowTestCaseRecord {
  id:string
  project_id:string
  workflow_id:string
  name:string
  mode:'replay'|'dry_run'
  input:Record<string,unknown>
  expected:{require_success?:boolean;min_candidate_events?:number;[key:string]:unknown}
  created_by:string
  created_at:string
  updated_at:string
}

export interface DeploymentRecord {
  id: string
  project_id: string
  name: string
  version: string
  target: string
  scale: string
  latency: string
  status: string
  kind: string
  previous_version: string
  model_id: string
  workflow_id: string
  integration_id: string
  runtime: string
  external_name: string
  service_name: string
  canary_name: string
  namespace: string
  endpoint: string
  desired_replicas: number
  ready_replicas: number
  available_replicas: number
  canary_percent: number
  p95_latency_ms: number
  backlog: number
  health: Record<string, unknown>
  alerts: Array<{level:string;message:string}>
  config: Record<string, unknown>
  previous_snapshot: Record<string, unknown>
  error: string
  created_by: string
  created_at: string
  updated_at: string
}

export interface DeploymentPreflightCheck {
  key:string
  label:string
  passed:boolean
  detail:string
  required:boolean
}

export interface DeploymentPreflight {
  mode:'managed'|'plan'
  can_deploy:boolean
  can_save_plan:boolean
  checks:DeploymentPreflightCheck[]
  blocking_reasons:string[]
  source_blocking_reasons:string[]
  model_id:string
  workflow_id:string
  integration_id:string
  checked_at:string
}

export interface AlarmTaskRecord {
  id:string
  project_id:string
  name:string
  camera_id:string
  camera_name?:string
  device_code?:string
  channel_code?:string
  camera_status?:string
  workflow_id:string
  workflow_name?:string
  workflow_version:number
  workflow_status?:string
  published_version?:number
  severity:string
  status:string
  schedule_mode:string
  min_interval_seconds:number
  config:Record<string,unknown>
  rule:{
    incident_merge_window_seconds:number
    alert_window_seconds:number
    max_alerts_per_window:number
    alert_sla_minutes:number
    recovery_after_seconds:number
    silenced_until:string
    silence_reason:string
    is_silenced:boolean
    silence_remaining_seconds:number
  }
  effect_24h?:{
    raw_occurrences:number
    delivered:number
    suppressed:number
    silenced:number
    rate_limited:number
    new_incidents:number
    open_events:number
    recovered_events:number
    breached_sla:number
    suppression_rate:number
  }
  last_run_id:string
  last_run_at?:string|null
  last_error:string
  next_run_at?:string|null
  last_run_status:string
  consecutive_failures:number
  last_duration_ms:number
  circuit_state:'closed'|'open'|'half_open'
  circuit_open_until?:string|null
  circuit_reason:string
  total_runs:number
  successful_runs:number
  failed_runs:number
  last_success_at?:string|null
  last_failure_at?:string|null
  slo:{
    window_hours:number
    runs:number
    successful_runs:number
    failed_runs:number
    success_rate:number|null
    p95_duration_ms:number|null
    candidate_events:number
    retried_runs:number
    retry_attempts:number
    recovered_runs:number
    retry_rate:number|null
    last_success_at?:string|null
    last_failure_at?:string|null
    stability:{
      status:'not_applicable'|'paused'|'collecting'|'failed'|'passed'
      label:string
      qualified:boolean
      required_hours:number
      coverage_hours:number
      progress_percent:number
      window_start:string
      window_end:string
      first_run_at?:string|null
      last_run_at?:string|null
      expected_runs:number
      required_runs:number
      actual_runs:number
      run_coverage_rate:number
      allowed_gap_seconds:number
      max_gap_seconds:number|null
      latest_gap_seconds:number|null
      checks:Array<{key:string;label:string;passed:boolean;detail:string}>
      blocking_reasons:string[]
      evaluated_at:string
    }
  }
  created_by:string
  created_at:string
  updated_at:string
}

export interface AlarmRecord extends EventRecord {
  camera_name?:string
  device_code?:string
  channel_code?:string
  task_name?:string
  task_status?:string
  task_rule?:AlarmTaskRecord['rule']|null
}

export interface DeploymentServiceRecord {
  id:string
  project_id:string
  name:string
  provider:string
  endpoint:string
  status:string
  config:Record<string,unknown>
  last_tested_at?:string|null
  latency_ms?:number|null
  last_error:string
  updated_at:string
}

export interface EventRecord {
  id: string
  type: string
  place: string
  camera_id: string
  detected_at: string
  confidence: number
  level: string
  state: string
  model_version: string
  workflow_version: string
  vlm_result: string
  work_order_id: string
  assignee: string
  assignee_user_id: string
  assignee_team: string
  on_call_shift_id: string
  dispatch_note: string
  acceptance_note: string
  arrival_note: string
  resolution_note: string
  review_note: string
  dispatched_at?: string | null
  dispatch_deadline_at?: string | null
  accepted_at?: string | null
  acceptance_deadline_at?: string | null
  arrived_at?: string | null
  resolved_at?: string | null
  resolution_deadline_at?: string | null
  review_deadline_at?: string | null
  reviewed_at?: string | null
  reviewer_id?: string
  reviewer?: string
  escalation_level?: number
  escalated_at?: string | null
  closed_at?: string | null
  timeline?: Array<{action:string;actor:string;created_at:string;details:Record<string,unknown>}>
  external_work_orders?: WorkOrderSyncRecord[]
  attachments?: EventAttachment[]
  attachment_count?: number
  valid_attachment_count?: number
  disposition_evidence_ready?: boolean
  feedback_dataset_id: string
  evidence_uri: string
  evidence_available?: boolean
  incident_key?: string
  occurrence_count?: number
  first_detected_at?: string | null
  last_detected_at?: string | null
  last_run_id?: string
  task_id?: string
  signal_state?: 'active' | 'recovered'
  suppression_state?: 'normal' | 'silenced' | 'rate_limited'
  suppression_reason?: string
  suppressed_at?: string | null
  sla_deadline_at?: string | null
  acknowledged_at?: string | null
  recovered_at?: string | null
  sla_status?: 'pending' | 'met' | 'breached' | 'not_applicable' | 'unknown'
  sla_remaining_seconds?: number | null
  needs_attention?: boolean
  operation_sla?: {
    stage: 'triage' | 'dispatch' | 'acceptance' | 'resolution' | 'review' | 'complete'
    label: string
    deadline_at: string | null
    remaining_seconds: number | null
    status: 'pending' | 'breached' | 'escalated' | 'unknown' | 'complete'
    escalation_level: number
  }
  merged_into_event_id?: string | null
  migration_run_id?: string
  requested_event_id?: string
  canonical_event_id?: string
  migrated_alias?: boolean
  migration_notice?: string
}

export interface EventAttachment {
  id: string
  event_id: string
  kind: string
  filename: string
  content_type: string
  size_bytes: number
  sha256: string
  uri: string
  download_uri: string
  caption: string
  uploaded_by_id: string
  uploaded_by_name: string
  created_at: string
  available: boolean
}

export interface OnCallUserRecord {
  id: string
  name: string
  org: string
  role: string
}

export interface OnCallShiftRecord {
  id: string
  project_id: string
  team_name: string
  user_id: string
  user_name: string
  user_email: string
  user_org: string
  backup_user_id: string
  backup_user_name?: string
  backup_user_email?: string
  backup_user_org?: string
  starts_at: string
  ends_at: string
  status: '已排班' | '已取消'
  state: 'scheduled' | 'on_duty' | 'ended' | 'cancelled' | 'invalid'
  is_active: boolean
  remaining_seconds: number
  note: string
  created_by: string
  created_at: string
  updated_at: string
}

export interface OnCallShiftListResponse extends ListResponse<OnCallShiftRecord> {
  active: OnCallShiftRecord[]
  next: OnCallShiftRecord | null
  available_users: OnCallUserRecord[]
  server_time: string
}

export interface OnCallHandoverEvent {
  id: string
  type: string
  place: string
  camera_id: string
  state: string
  level: string
  confidence: number
  detected_at: string
  updated_at: string
  work_order_id: string
  assignee: string
  assignee_team: string
  on_call_shift_id: string
  stage_label: string
  deadline_at: string | null
  remaining_seconds: number | null
  overdue: boolean
  escalation_level: number
}

export interface OnCallHandoverShift {
  id: string
  team_name: string
  user_id: string
  user_name: string
  backup_user_id: string
  backup_user_name?: string
  starts_at: string
  ends_at: string
  state: OnCallShiftRecord['state']
  is_active: boolean
  note: string
  linked_events: number
  open_events: number
  closed_events: number
  overdue_events: number
  escalated_events: number
  average_resolution_minutes: number | null
}

export interface OnCallHandoverReport {
  generated_at: string
  window_start: string
  window_end: string
  window_hours: number
  summary: {
    shift_count: number
    active_shift_count: number
    events_touched: number
    open_events: number
    overdue_events: number
    escalated_events: number
    closed_events: number
    unassigned_events: number
    average_resolution_minutes: number | null
  }
  shifts: OnCallHandoverShift[]
  handover_items: OnCallHandoverEvent[]
  handover_total: number
}

export interface EventMigrationMember {
  id: string
  state: string
  detected_at: string
  confidence: number
  level: string
  model_version: string
  workflow_version: string
  evidence_uri: string
}

export interface EventMigrationGroup {
  canonical_event_id: string
  camera_id: string
  event_type: string
  workflow_version: string
  incident_key: string
  first_detected_at: string
  last_detected_at: string
  best_evidence_event_id: string
  members: EventMigrationMember[]
}

export interface EventMigrationPlan {
  id: string
  status: string
  plan_hash: string
  eligible_count: number
  canonical_count: number
  alias_count: number
  occurrence_count: number
  invalid_timestamp_count: number
  policy: {
    window_seconds: number
    group_by: string[]
    eligible_state: string
    camera_scope: string[] | null
    physical_delete: boolean
  }
  groups: EventMigrationGroup[]
}

export interface EventMigrationRun {
  id: string
  status: string
  plan_hash: string
  eligible_count: number
  canonical_count: number
  alias_count: number
  occurrence_count: number
  created_by: string
  created_at: string
  executed_at?: string | null
  result: Record<string, unknown>
}

export interface EvaluationMetrics {
  total_inputs: number
  successful_inputs: number
  failed_inputs: number
  success_rate: number
  detections: number
  detections_per_input: number
  semantic_outputs?: number
  semantic_positive_inputs?: number
  semantic_positive_rate?: number
  fire_positive_inputs?: number
  smoke_positive_inputs?: number
  metric_mode?: 'detection' | 'semantic'
  detection_labeled_inputs?: number
  semantic_labeled_inputs?: number
  semantic_contract_rate?: number
  detection_precision?: number
  detection_recall?: number
  semantic_precision?: number
  semantic_recall?: number
  fire_recall?: number | null
  smoke_recall?: number | null
  mean_latency_ms: number
  p50_latency_ms: number
  p95_latency_ms: number
  labeled_inputs: number
  accuracy_available: boolean
  true_positives: number
  false_positives: number
  false_negatives: number
  precision: number
  recall: number
  f1: number
}

export interface EvaluationModelResult {
  model_id: string
  model_name: string
  model_version: string
  executor: string
  metrics: EvaluationMetrics
  errors: Array<{ input_id: string; error: string }>
  previews: Array<{
    input_id: string
    timestamp_ms: number
    detections: Array<Record<string, unknown>>
    latency_ms: number
    ground_truth?: Array<Record<string, unknown>>
    ground_truth_available?: boolean
    detection_outcome?: { true_positives:number; false_positives:number; false_negatives:number; true_negatives?:number }
    semantic_outcome?: { true_positives:number; false_positives:number; false_negatives:number; true_negatives:number }
    semantic_ground_truth?: {
      fire:boolean
      smoke:boolean
      risk_level:string
      description:string
      evidence:string[]
    } | null
    result?: Record<string, unknown>
    semantic?: {
      fire:boolean
      smoke:boolean
      risk_level:string
      description:string
      evidence:string[]
    }
    input_image_uri?: string
    annotated_image_uri?: string
    input_image_state?: 'available' | 'missing' | 'not_recorded'
    annotated_image_state?: 'available' | 'missing' | 'not_recorded'
    artifact_state?: 'available' | 'missing' | 'not_recorded'
  }>
}

export interface EvaluationGateCheck {
  name: string
  passed: boolean
  actual: unknown
  threshold: string
  required: boolean
}

export interface EvaluationReport {
  schema_version?: number
  execution_mode?: string
  evaluation_type?: string
  input?: {
    media_assets: number
    decoded_frames: number
    labeled_frames: number
    split_distribution?: Record<string, number>
    max_video_frames: number
  }
  bindings?: {
    model_id: string
    baseline_model_id: string
    dataset_id: string
    camera_id: string
  }
  primary?: EvaluationModelResult
  baseline?: EvaluationModelResult | null
  comparison?: {
    primary_model_id: string
    baseline_model_id: string
    deltas: Partial<Record<keyof EvaluationMetrics, number>>
  } | null
  gate_checks?: EvaluationGateCheck[]
  gate_summary?: { passed: number; total: number; required_passed: boolean; profile?: 'production'|'exploratory'; release_eligible?: boolean }
  executed_at?: string
  error?: string
}

export interface EvaluationRecord {
  id: string
  project_id: string
  name: string
  model_version: string
  type: string
  data_size: string
  score: number
  status: string
  progress: number
  data_origin:'real'|'demo'
  phase: string
  error: string
  config: Record<string, unknown>
  report: EvaluationReport
  created_by:string
  started_at?:string|null
  completed_at?:string|null
  created_at: string
  updated_at: string
}

export interface ResourceRecord {
  id: string
  name: string
  type: string
  region: string
  gpu: string
  utilization: number
  memory: string
  workload: string
  status: string
  created_at?: string
  updated_at?: string
}

export type ResourceTelemetryStatus = 'ready' | 'stale' | 'unavailable'
export type ResourceCapacityState = 'healthy' | 'warning' | 'critical' | 'stale' | 'unavailable'

export interface ResourceTelemetryProcess {
  pid: number
  name: string
  memory_used_mb: number | null
}

export interface ResourceTelemetryGpu {
  index: number
  uuid: string
  name: string
  driver_version: string
  memory_total_mb: number
  memory_used_mb: number
  memory_percent: number
  utilization_percent: number
  temperature_c: number
  power_draw_w: number
  power_limit_w: number
  processes: ResourceTelemetryProcess[]
}

export interface ResourceTelemetryQueue {
  training_running: number
  training_queued: number
  workflow_running: number
  alarm_running: number
  platform_active: number
  platform_queued: number
}

export interface ResourceTelemetrySummary {
  gpu_count: number
  average_utilization_percent?: number
  memory_total_mb?: number
  memory_used_mb?: number
  memory_available_mb?: number
  memory_percent?: number
  maximum_temperature_c?: number
  power_draw_w?: number
  power_limit_w?: number
  process_count: number
  estimated_4gb_job_slots: number
  capacity_state: ResourceCapacityState
  capacity_message: string
  queue: ResourceTelemetryQueue
}

export interface ResourceTelemetryHistoryItem {
  id: string
  sampled_at: string
  status: 'ready' | 'unavailable'
  summary: Partial<ResourceTelemetrySummary>
}

export interface ResourceTelemetryOverview {
  status: ResourceTelemetryStatus
  source: string
  sampled_at: string | null
  error: string
  gpus: ResourceTelemetryGpu[]
  summary: ResourceTelemetrySummary
  history: ResourceTelemetryHistoryItem[]
  history_hours: number
  retention_hours: number
  collection_interval_seconds: number
  stale_after_seconds: number
  age_seconds: number | null
  is_stale: boolean
}

export type StorageState = 'healthy' | 'warning' | 'severe' | 'critical'

export interface StoragePolicy {
  warning_free_percent: number
  warning_free_gb: number
  severe_free_percent: number
  severe_free_gb: number
  critical_free_percent: number
  critical_free_gb: number
  retention_days: number
  orphan_grace_hours: number
  enforce_write_guard: boolean
}

export interface StorageCategory {
  category: string
  path: string
  bytes: number
  size_gb: number
  file_count: number
  managed_cleanup: boolean
}

export interface StorageCleanupItem {
  category: string
  relative_path: string
  reference_key: string
  referenced: boolean
  deletable: boolean
  reason: string
  bytes: number
  file_count: number
  last_modified: string
  age_hours: number
}

export interface StorageCleanupResult {
  deleted_count: number
  released_bytes: number
  deleted: string[]
  skipped: Array<{path: string; reason: string}>
  completed_at: string
}

export interface StorageCleanupRun {
  id: string
  status: string
  plan_hash: string
  candidate_count: number
  candidate_bytes: number
  protected_count: number
  protected_preview_count: number
  created_by: string
  created_at: string
  executed_at?: string | null
  result: Partial<StorageCleanupResult>
}

export interface StorageDedupItem {
  canonical_path: string
  duplicate_paths: string[]
  bytes: number
  logical_file_count: number
  sha256: string
  last_modified: string
}

export interface StorageDedupResult {
  deduplicated_objects: number
  deduplicated_files: number
  released_bytes: number
  skipped: Array<{path: string; reason: string}>
  completed_at: string
}

export interface StorageDedupRun {
  id: string
  status: string
  plan_hash: string
  scanned_file_count: number
  candidate_count: number
  candidate_file_count: number
  candidate_bytes: number
  created_by: string
  created_at: string
  executed_at?: string | null
  result: Partial<StorageDedupResult>
}

export interface StorageOverview {
  state: StorageState
  total_bytes: number
  used_bytes: number
  free_bytes: number
  total_gb: number
  used_gb: number
  free_gb: number
  free_percent: number
  write_guard_enabled: boolean
  large_writes_allowed: boolean
  nonessential_writes_allowed: boolean
  policy: StoragePolicy
  categories: StorageCategory[]
  managed_bytes: number
  scanned_at: string
  scan_status: 'pending' | 'scanning' | 'ready' | 'failed'
  scan_error: string
  cleanup_runs: StorageCleanupRun[]
  dedup_runs: StorageDedupRun[]
}

export interface StorageCleanupPlan {
  id: string
  status: string
  policy: StoragePolicy & {categories: string[]; minimum_age_hours: number}
  items: StorageCleanupItem[]
  candidate_count: number
  candidate_bytes: number
  protected_count: number
  plan_hash: string
  generated_at: string
}

export interface StorageDedupPlan {
  id: string
  status: string
  policy: {category: 'workflow_artifacts'; minimum_size_bytes: number; algorithm: string; max_links_per_inode: number}
  items: StorageDedupItem[]
  candidate_count: number
  candidate_file_count: number
  candidate_bytes: number
  duplicate_group_count: number
  already_linked_files: number
  scanned_file_count: number
  scanned_bytes: number
  hashed_file_count: number
  hashed_bytes: number
  item_preview_count: number
  items_truncated: boolean
  plan_hash: string
  generated_at: string
}

export interface UserRecord {
  id: string
  name: string
  email: string
  org: string
  role: string
  last_login: string
  status: string
  mfa: boolean
  auth_provider?: string
  created_at?: string
  updated_at?: string
}
