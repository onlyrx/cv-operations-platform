import json
import hashlib
import os
import secrets
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

from .security import hash_password


SERVER_ROOT = Path(__file__).resolve().parent
DEFAULT_DB_PATH = SERVER_ROOT / "data" / "cvops.db"
DEFAULT_WORKSPACE_ID = "WKS-CITY"
DEFAULT_PROJECT_ID = "PRJ-CVOPS"
DEFAULT_BOOTSTRAP_ADMIN_EMAIL = "admin@cvops.local"
CURRENT_ACTOR: ContextVar[str] = ContextVar("cvops_actor", default="系统")
CURRENT_PROJECT: ContextVar[str] = ContextVar("cvops_project", default=DEFAULT_PROJECT_ID)
CURRENT_AUDIT_CONTEXT: ContextVar[Optional[Dict[str, str]]] = ContextVar("cvops_audit_context", default=None)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def database_path() -> Path:
    configured = os.environ.get("CVOPS_DB_PATH", "").strip()
    return Path(configured) if configured else DEFAULT_DB_PATH


@contextmanager
def connection(path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    db_path = Path(path or database_path())
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def rows_to_dict(rows: Iterable[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(row) for row in rows]


def parse_json_fields(row: Dict[str, Any], fields: Sequence[str]) -> Dict[str, Any]:
    for field in fields:
        value = row.get(field)
        if isinstance(value, str):
            try:
                row[field] = json.loads(value)
            except json.JSONDecodeError:
                row[field] = None
    return row


def fetch_all(sql: str, params: Sequence[Any] = (), path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with connection(path) as conn:
        return rows_to_dict(conn.execute(sql, params).fetchall())


def fetch_one(sql: str, params: Sequence[Any] = (), path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    with connection(path) as conn:
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None


def execute(sql: str, params: Sequence[Any] = (), path: Optional[Path] = None) -> int:
    with connection(path) as conn:
        cursor = conn.execute(sql, params)
        return int(cursor.lastrowid or cursor.rowcount)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    code TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '启用',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id),
    name TEXT NOT NULL,
    code TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    environment TEXT NOT NULL DEFAULT '生产',
    status TEXT NOT NULL DEFAULT '启用',
    owner_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(workspace_id, code)
);

CREATE TABLE IF NOT EXISTS project_members (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    permissions_json TEXT NOT NULL DEFAULT '[]',
    camera_scope_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, user_id)
);

CREATE TABLE IF NOT EXISTS video_devices (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id) ON DELETE CASCADE,
    gb_platform_id TEXT NOT NULL DEFAULT '',
    device_code TEXT NOT NULL,
    name TEXT NOT NULL,
    device_type TEXT NOT NULL DEFAULT 'IPC',
    manufacturer TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    firmware TEXT NOT NULL DEFAULT '',
    ip_address TEXT NOT NULL DEFAULT '',
    port INTEGER NOT NULL DEFAULT 0,
    transport TEXT NOT NULL DEFAULT 'TCP',
    status TEXT NOT NULL DEFAULT '未注册',
    registered_at TEXT,
    last_heartbeat_at TEXT,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cameras (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    device_id TEXT NOT NULL DEFAULT '',
    gb_platform_id TEXT NOT NULL DEFAULT '',
    device_code TEXT NOT NULL DEFAULT '',
    channel_code TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    group_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '在线',
    quality TEXT NOT NULL DEFAULT '良好',
    stream TEXT NOT NULL DEFAULT '1080P · H.265',
    fps REAL NOT NULL DEFAULT 25,
    protocol TEXT NOT NULL DEFAULT 'GB28181',
    stream_uri TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    sensitivity TEXT NOT NULL DEFAULT '内部',
    algorithms_json TEXT NOT NULL DEFAULT '[]',
    algorithm_running INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gb_platforms (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    direction TEXT NOT NULL DEFAULT 'downstream',
    local_sip_id TEXT NOT NULL,
    local_domain TEXT NOT NULL,
    local_ip TEXT NOT NULL DEFAULT '',
    local_port INTEGER NOT NULL DEFAULT 5060,
    remote_sip_id TEXT NOT NULL,
    remote_domain TEXT NOT NULL,
    remote_host TEXT NOT NULL,
    remote_port INTEGER NOT NULL DEFAULT 5060,
    transport TEXT NOT NULL DEFAULT 'UDP',
    username TEXT NOT NULL DEFAULT '',
    secret_ref TEXT NOT NULL DEFAULT '',
    register_expires INTEGER NOT NULL DEFAULT 3600,
    heartbeat_interval INTEGER NOT NULL DEFAULT 60,
    catalog_subscribe INTEGER NOT NULL DEFAULT 1,
    media_gateway_type TEXT NOT NULL DEFAULT 'WVP-GB28181',
    gateway_base_url TEXT NOT NULL DEFAULT '',
    gateway_secret_ref TEXT NOT NULL DEFAULT '',
    media_ip TEXT NOT NULL DEFAULT '',
    rtp_port_min INTEGER NOT NULL DEFAULT 30000,
    rtp_port_max INTEGER NOT NULL DEFAULT 30500,
    status TEXT NOT NULL DEFAULT '未配置',
    gateway_state TEXT NOT NULL DEFAULT 'unknown',
    gateway_checked_at TEXT,
    registration_state TEXT NOT NULL DEFAULT 'unregistered',
    registered_at TEXT,
    heartbeat_state TEXT NOT NULL DEFAULT 'unknown',
    last_heartbeat_at TEXT,
    heartbeat_deadline_at TEXT,
    catalog_state TEXT NOT NULL DEFAULT 'never_synced',
    catalog_synced_at TEXT,
    catalog_error TEXT NOT NULL DEFAULT '',
    channel_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS camera_stream_states (
    camera_id TEXT PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    desired_state TEXT NOT NULL DEFAULT 'stopped',
    state TEXT NOT NULL DEFAULT 'stopped',
    source_uri TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    playback_mode TEXT NOT NULL DEFAULT 'stopped',
    gateway_stream_id TEXT NOT NULL DEFAULT '',
    requested_at TEXT,
    frames_read INTEGER NOT NULL DEFAULT 0,
    input_fps REAL NOT NULL DEFAULT 0,
    effective_fps REAL NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    reconnect_count INTEGER NOT NULL DEFAULT 0,
    stall_count INTEGER NOT NULL DEFAULT 0,
    last_frame_gap_ms REAL NOT NULL DEFAULT 0,
    first_frame_latency_ms REAL NOT NULL DEFAULT 0,
    last_stall_at TEXT,
    last_frame_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gb_play_sessions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    camera_id TEXT NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    gb_platform_id TEXT NOT NULL REFERENCES gb_platforms(id) ON DELETE CASCADE,
    device_code TEXT NOT NULL DEFAULT '',
    channel_code TEXT NOT NULL DEFAULT '',
    gateway_stream_id TEXT NOT NULL DEFAULT '',
    source_uri TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'invite_requested',
    invite_requested_at TEXT NOT NULL,
    invite_succeeded_at TEXT,
    rtp_first_packet_at TEXT,
    decode_first_frame_at TEXT,
    last_activity_at TEXT,
    session_ttl_seconds INTEGER NOT NULL DEFAULT 120,
    expires_at TEXT NOT NULL,
    stopped_at TEXT,
    stop_reason TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    rtp_port INTEGER NOT NULL DEFAULT 0,
    port_released INTEGER NOT NULL DEFAULT 0,
    gateway_result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gb_acceptance_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    gb_platform_id TEXT NOT NULL REFERENCES gb_platforms(id),
    camera_id TEXT REFERENCES cameras(id),
    status TEXT NOT NULL DEFAULT '执行中',
    technical_passed INTEGER NOT NULL DEFAULT 0,
    production_accepted INTEGER NOT NULL DEFAULT 0,
    steps_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    external_operator TEXT NOT NULL DEFAULT '',
    external_ticket TEXT NOT NULL DEFAULT '',
    external_catalog_confirmed INTEGER NOT NULL DEFAULT 0,
    external_playback_confirmed INTEGER NOT NULL DEFAULT 0,
    external_note TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    completed_at TEXT,
    confirmed_at TEXT,
    confirmed_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gb_acceptance_platform ON gb_acceptance_runs(project_id, gb_platform_id, created_at);
CREATE INDEX IF NOT EXISTS idx_gb_acceptance_status ON gb_acceptance_runs(project_id, production_accepted, technical_passed, created_at);

CREATE TABLE IF NOT EXISTS camera_stream_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id TEXT NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    level TEXT NOT NULL DEFAULT '高',
    message TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS capture_policies (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT '草稿',
    trigger_type TEXT NOT NULL,
    scope TEXT NOT NULL,
    scope_count INTEGER NOT NULL DEFAULT 0,
    fps REAL NOT NULL DEFAULT 1,
    confidence_min REAL NOT NULL DEFAULT 0.35,
    confidence_max REAL NOT NULL DEFAULT 0.65,
    representative_rule TEXT NOT NULL DEFAULT '置信度最高的1帧',
    quality_filter INTEGER NOT NULL DEFAULT 1,
    dedup INTEGER NOT NULL DEFAULT 1,
    privacy_mask INTEGER NOT NULL DEFAULT 0,
    output_target TEXT NOT NULL DEFAULT '难例候选池',
    total_saved INTEGER NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capture_runs (
    id TEXT PRIMARY KEY,
    policy_id TEXT NOT NULL REFERENCES capture_policies(id),
    status TEXT NOT NULL,
    source_id TEXT NOT NULL,
    execution_mode TEXT NOT NULL DEFAULT 'estimate',
    config_hash TEXT NOT NULL DEFAULT '',
    matched INTEGER NOT NULL DEFAULT 0,
    quality_filtered INTEGER NOT NULL DEFAULT 0,
    deduped INTEGER NOT NULL DEFAULT 0,
    kept INTEGER NOT NULL DEFAULT 0,
    estimate_hourly INTEGER NOT NULL DEFAULT 0,
    estimate_daily_gb REAL NOT NULL DEFAULT 0,
    preview_json TEXT NOT NULL DEFAULT '[]',
    started_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS capture_policy_versions (
    policy_id TEXT NOT NULL REFERENCES capture_policies(id),
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT '已发布',
    snapshot_json TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    source_version INTEGER,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    published_at TEXT NOT NULL,
    PRIMARY KEY (policy_id, version)
);

CREATE TABLE IF NOT EXISTS datasets (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    sample_count INTEGER NOT NULL DEFAULT 0,
    task_type TEXT NOT NULL,
    quality_score REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '空数据集',
    description TEXT NOT NULL DEFAULT '',
    labels_json TEXT NOT NULL DEFAULT '{}',
    lineage_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dataset_versions (
    dataset_id TEXT NOT NULL REFERENCES datasets(id),
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    quality_score REAL NOT NULL DEFAULT 0,
    artifact_uri TEXT NOT NULL DEFAULT '',
    manifest_json TEXT NOT NULL DEFAULT '{}',
    lineage_json TEXT NOT NULL DEFAULT '{}',
    quality_report_json TEXT NOT NULL DEFAULT '{}',
    locked INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (dataset_id, version)
);

CREATE TABLE IF NOT EXISTS dataset_samples (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    dataset_id TEXT NOT NULL REFERENCES datasets(id),
    version INTEGER NOT NULL,
    media_type TEXT NOT NULL,
    uri TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    label_uri TEXT NOT NULL DEFAULT '',
    split TEXT NOT NULL DEFAULT 'unassigned',
    source TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dataset_sample_annotations (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    dataset_id TEXT NOT NULL REFERENCES datasets(id),
    sample_id TEXT NOT NULL REFERENCES dataset_samples(id),
    version INTEGER NOT NULL,
    label_uri TEXT NOT NULL,
    format TEXT NOT NULL DEFAULT 'json',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (dataset_id, sample_id, version)
);

CREATE TABLE IF NOT EXISTS annotation_tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    dataset_id TEXT NOT NULL REFERENCES datasets(id),
    integration_id TEXT NOT NULL REFERENCES integrations(id),
    provider TEXT NOT NULL,
    external_id TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '创建中',
    progress REAL NOT NULL DEFAULT 0,
    item_count INTEGER NOT NULL DEFAULT 0,
    annotated_count INTEGER NOT NULL DEFAULT 0,
    remote_url TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    last_synced_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_families (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT '启用',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, name)
);

CREATE TABLE IF NOT EXISTS models (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    family_id TEXT NOT NULL DEFAULT '' REFERENCES model_families(id),
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    version TEXT NOT NULL,
    format TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0,
    references_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '已注册',
    artifact_uri TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '城市治理事业部',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    model_card_json TEXT NOT NULL DEFAULT '{}',
    input_schema_json TEXT NOT NULL DEFAULT '{}',
    output_schema_json TEXT NOT NULL DEFAULT '{}',
    runtime_json TEXT NOT NULL DEFAULT '{}',
    lineage_json TEXT NOT NULL DEFAULT '{}',
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_inference_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    model_id TEXT NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    executor TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '',
    output_json TEXT NOT NULL DEFAULT '{}',
    latency_ms REAL NOT NULL DEFAULT 0,
    schema_valid INTEGER NOT NULL DEFAULT -1,
    schema_errors_json TEXT NOT NULL DEFAULT '[]',
    error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS release_approvals (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    entity_type TEXT NOT NULL DEFAULT 'model',
    entity_id TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    entity_version TEXT NOT NULL,
    evaluation_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '待审批',
    requested_by_id TEXT NOT NULL,
    requested_by_name TEXT NOT NULL,
    reviewer_id TEXT NOT NULL DEFAULT '',
    reviewer_name TEXT NOT NULL DEFAULT '',
    request_note TEXT NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '',
    requested_at TEXT NOT NULL,
    reviewed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_release_approvals_project ON release_approvals(project_id, requested_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_release_approvals_pending ON release_approvals(project_id, entity_type, entity_id) WHERE status = '待审批';

CREATE TABLE IF NOT EXISTS export_requests (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    resource_key TEXT NOT NULL,
    resource_label TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'text/csv;charset=utf-8',
    fields_json TEXT NOT NULL DEFAULT '[]',
    row_count INTEGER NOT NULL DEFAULT 0,
    byte_size INTEGER NOT NULL DEFAULT 0,
    content_sha256 TEXT NOT NULL,
    content_blob BLOB NOT NULL DEFAULT X'',
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '待审批',
    requested_by_id TEXT NOT NULL REFERENCES users(id),
    requested_by_name TEXT NOT NULL,
    reviewer_id TEXT NOT NULL DEFAULT '',
    reviewer_name TEXT NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '',
    download_token_hash TEXT NOT NULL DEFAULT '',
    download_token_expires_at TEXT,
    requested_at TEXT NOT NULL,
    reviewed_at TEXT,
    consumed_at TEXT,
    expires_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_export_requests_project ON export_requests(project_id, requested_at DESC);
CREATE INDEX IF NOT EXISTS idx_export_requests_requester ON export_requests(project_id, requested_by_id, requested_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_export_requests_pending_content
    ON export_requests(project_id, requested_by_id, resource_key, content_sha256) WHERE status = '待审批';

CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    user_id TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT '信息',
    entity_type TEXT NOT NULL DEFAULT '',
    entity_id TEXT NOT NULL DEFAULT '',
    read_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notifications_project_user ON notifications(project_id, user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS notification_channels (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    provider TEXT NOT NULL,
    secret_ref TEXT NOT NULL DEFAULT '',
    endpoint_masked TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '启用',
    min_severity TEXT NOT NULL DEFAULT '信息',
    notification_types_json TEXT NOT NULL DEFAULT '[]',
    max_attempts INTEGER NOT NULL DEFAULT 3,
    timeout_seconds REAL NOT NULL DEFAULT 5,
    config_json TEXT NOT NULL DEFAULT '{}',
    last_tested_at TEXT,
    last_test_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_notification_channels_project ON notification_channels(project_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    notification_id TEXT NOT NULL DEFAULT '',
    channel_id TEXT NOT NULL REFERENCES notification_channels(id),
    recipient_user_id TEXT NOT NULL DEFAULT '',
    notification_type TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT '信息',
    entity_type TEXT NOT NULL DEFAULT '',
    entity_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_attempt_at TEXT,
    last_attempt_at TEXT,
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at TEXT,
    http_status INTEGER,
    response_excerpt TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    sent_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_notification_deliveries_idempotent
    ON notification_deliveries(notification_id, channel_id) WHERE notification_id != '';
CREATE INDEX IF NOT EXISTS idx_notification_deliveries_due ON notification_deliveries(status, next_attempt_at, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_notification_deliveries_project ON notification_deliveries(project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notification_deliveries_channel ON notification_deliveries(project_id, channel_id, created_at DESC);

CREATE TABLE IF NOT EXISTS work_order_connectors (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'generic_rest',
    endpoint TEXT NOT NULL,
    secret_ref TEXT NOT NULL DEFAULT '',
    auth_mode TEXT NOT NULL DEFAULT 'none',
    username TEXT NOT NULL DEFAULT '',
    header_name TEXT NOT NULL DEFAULT 'X-API-Key',
    create_method TEXT NOT NULL DEFAULT 'POST',
    update_method TEXT NOT NULL DEFAULT 'PATCH',
    update_url_template TEXT NOT NULL DEFAULT '',
    ticket_id_field TEXT NOT NULL DEFAULT 'ticket_id',
    ticket_url_field TEXT NOT NULL DEFAULT 'ticket_url',
    status TEXT NOT NULL DEFAULT '启用',
    max_attempts INTEGER NOT NULL DEFAULT 3,
    timeout_seconds REAL NOT NULL DEFAULT 5,
    last_tested_at TEXT,
    last_test_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_work_order_connectors_project ON work_order_connectors(project_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS work_order_syncs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    event_id TEXT REFERENCES events(id),
    connector_id TEXT NOT NULL REFERENCES work_order_connectors(id),
    internal_work_order_id TEXT NOT NULL DEFAULT '',
    operation TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    remote_ticket_id TEXT NOT NULL DEFAULT '',
    remote_ticket_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_attempt_at TEXT,
    last_attempt_at TEXT,
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at TEXT,
    http_status INTEGER,
    response_excerpt TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    sent_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_work_order_syncs_idempotent ON work_order_syncs(project_id, connector_id, operation_key);
CREATE INDEX IF NOT EXISTS idx_work_order_syncs_due ON work_order_syncs(status, next_attempt_at, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_work_order_syncs_event ON work_order_syncs(project_id, event_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_work_order_syncs_connector ON work_order_syncs(project_id, connector_id, created_at DESC);

CREATE TABLE IF NOT EXISTS on_call_shifts (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id) ON DELETE CASCADE,
    team_name TEXT NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(id),
    backup_user_id TEXT NOT NULL DEFAULT '',
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '已排班',
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_on_call_shifts_window ON on_call_shifts(project_id, status, starts_at, ends_at);
CREATE INDEX IF NOT EXISTS idx_on_call_shifts_user ON on_call_shifts(project_id, user_id, starts_at, ends_at);

CREATE TABLE IF NOT EXISTS training_jobs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    model TEXT NOT NULL,
    dataset TEXT NOT NULL,
    progress INTEGER NOT NULL DEFAULT 0,
    gpu TEXT NOT NULL DEFAULT '',
    duration TEXT NOT NULL DEFAULT '—',
    status TEXT NOT NULL DEFAULT '排队中',
    config_json TEXT NOT NULL DEFAULT '{}',
    model_id TEXT NOT NULL DEFAULT '',
    dataset_id TEXT NOT NULL DEFAULT '',
    integration_id TEXT NOT NULL DEFAULT '',
    executor TEXT NOT NULL DEFAULT '本地记录',
    external_id TEXT NOT NULL DEFAULT '',
    run_url TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflows (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    draft_version INTEGER NOT NULL DEFAULT 1,
    published_version INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '草稿',
    definition_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    workflow_id TEXT NOT NULL REFERENCES workflows(id),
    task_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    task_trigger TEXT NOT NULL DEFAULT '',
    retry_group_key TEXT NOT NULL DEFAULT '',
    attempt_number INTEGER NOT NULL DEFAULT 1,
    attempt_limit INTEGER NOT NULL DEFAULT 1,
    is_final_attempt INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    execution_mode TEXT NOT NULL DEFAULT 'dry_run',
    processed_frames INTEGER NOT NULL DEFAULT 0,
    candidate_events INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    definition_snapshot_json TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS workflow_versions (
    workflow_id TEXT NOT NULL REFERENCES workflows(id),
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT '已发布',
    definition_json TEXT NOT NULL,
    validation_json TEXT NOT NULL DEFAULT '{}',
    source_version INTEGER,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    published_at TEXT NOT NULL,
    PRIMARY KEY (workflow_id, version)
);

CREATE TABLE IF NOT EXISTS workflow_test_cases (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'replay',
    input_json TEXT NOT NULL DEFAULT '{}',
    expected_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (workflow_id, name)
);

CREATE TABLE IF NOT EXISTS workflow_run_nodes (
    run_id TEXT NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    node_title TEXT NOT NULL,
    status TEXT NOT NULL,
    input_summary_json TEXT NOT NULL DEFAULT '{}',
    output_summary_json TEXT NOT NULL DEFAULT '{}',
    duration_ms REAL NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY (run_id, node_id)
);

CREATE TABLE IF NOT EXISTS alarm_tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    camera_id TEXT NOT NULL REFERENCES cameras(id),
    workflow_id TEXT NOT NULL REFERENCES workflows(id),
    workflow_version INTEGER NOT NULL DEFAULT 0,
    severity TEXT NOT NULL DEFAULT '中',
    status TEXT NOT NULL DEFAULT '已停用',
    schedule_mode TEXT NOT NULL DEFAULT 'continuous',
    min_interval_seconds INTEGER NOT NULL DEFAULT 60,
    config_json TEXT NOT NULL DEFAULT '{}',
    last_run_id TEXT NOT NULL DEFAULT '',
    last_run_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    next_run_at TEXT,
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at TEXT,
    last_run_status TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_duration_ms INTEGER NOT NULL DEFAULT 0,
    circuit_state TEXT NOT NULL DEFAULT 'closed',
    circuit_open_until TEXT,
    circuit_reason TEXT NOT NULL DEFAULT '',
    total_runs INTEGER NOT NULL DEFAULT 0,
    successful_runs INTEGER NOT NULL DEFAULT 0,
    failed_runs INTEGER NOT NULL DEFAULT 0,
    last_success_at TEXT,
    last_failure_at TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deployments (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    target TEXT NOT NULL,
    scale TEXT NOT NULL,
    latency TEXT NOT NULL,
    status TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '工作流',
    previous_version TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    workflow_id TEXT NOT NULL DEFAULT '',
    integration_id TEXT NOT NULL DEFAULT '',
    runtime TEXT NOT NULL DEFAULT '历史记录',
    external_name TEXT NOT NULL DEFAULT '',
    service_name TEXT NOT NULL DEFAULT '',
    canary_name TEXT NOT NULL DEFAULT '',
    namespace TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    desired_replicas INTEGER NOT NULL DEFAULT 0,
    ready_replicas INTEGER NOT NULL DEFAULT 0,
    available_replicas INTEGER NOT NULL DEFAULT 0,
    canary_percent INTEGER NOT NULL DEFAULT 0,
    p95_latency_ms REAL NOT NULL DEFAULT 0,
    backlog INTEGER NOT NULL DEFAULT 0,
    health_json TEXT NOT NULL DEFAULT '{}',
    alerts_json TEXT NOT NULL DEFAULT '[]',
    config_json TEXT NOT NULL DEFAULT '{}',
    previous_snapshot_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    type TEXT NOT NULL,
    place TEXT NOT NULL,
    camera_id TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    confidence REAL NOT NULL,
    level TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT '待研判',
    model_id TEXT NOT NULL DEFAULT '',
    model_version TEXT NOT NULL,
    workflow_version TEXT NOT NULL,
    vlm_result TEXT NOT NULL DEFAULT '',
    work_order_id TEXT NOT NULL DEFAULT '',
    assignee TEXT NOT NULL DEFAULT '',
    assignee_user_id TEXT NOT NULL DEFAULT '',
    assignee_team TEXT NOT NULL DEFAULT '',
    on_call_shift_id TEXT NOT NULL DEFAULT '',
    dispatch_note TEXT NOT NULL DEFAULT '',
    acceptance_note TEXT NOT NULL DEFAULT '',
    arrival_note TEXT NOT NULL DEFAULT '',
    resolution_note TEXT NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '',
    dispatched_at TEXT,
    dispatch_deadline_at TEXT,
    accepted_at TEXT,
    acceptance_deadline_at TEXT,
    arrived_at TEXT,
    resolved_at TEXT,
    resolution_deadline_at TEXT,
    review_deadline_at TEXT,
    reviewed_at TEXT,
    reviewer_id TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    escalation_level INTEGER NOT NULL DEFAULT 0,
    escalated_at TEXT,
    closed_at TEXT,
    feedback_dataset_id TEXT NOT NULL DEFAULT '',
    evidence_uri TEXT NOT NULL DEFAULT '',
    incident_key TEXT NOT NULL DEFAULT '',
    occurrence_count INTEGER NOT NULL DEFAULT 1,
    first_detected_at TEXT,
    last_detected_at TEXT,
    last_run_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    signal_state TEXT NOT NULL DEFAULT 'active',
    suppression_state TEXT NOT NULL DEFAULT 'normal',
    suppression_reason TEXT NOT NULL DEFAULT '',
    suppressed_at TEXT,
    sla_deadline_at TEXT,
    acknowledged_at TEXT,
    recovered_at TEXT,
    merged_into_event_id TEXT REFERENCES events(id),
    migration_run_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_attachments (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id) ON DELETE CASCADE,
    event_id TEXT NOT NULL REFERENCES events(id),
    kind TEXT NOT NULL DEFAULT '现场照片',
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    uri TEXT NOT NULL,
    caption TEXT NOT NULL DEFAULT '',
    uploaded_by_id TEXT NOT NULL DEFAULT '',
    uploaded_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(event_id, sha256)
);

CREATE TABLE IF NOT EXISTS event_occurrences (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    event_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    detected_at TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0,
    model_id TEXT NOT NULL DEFAULT '',
    model_version TEXT NOT NULL DEFAULT '',
    workflow_version TEXT NOT NULL DEFAULT '',
    evidence_uri TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    suppression_state TEXT NOT NULL DEFAULT 'normal',
    suppression_reason TEXT NOT NULL DEFAULT '',
    source_event_id TEXT NOT NULL DEFAULT '',
    source_event_state TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    model_version TEXT NOT NULL,
    type TEXT NOT NULL,
    data_size TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT '排队中',
    data_origin TEXT NOT NULL DEFAULT 'real',
    report_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluation_samples (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    evaluation_id TEXT NOT NULL REFERENCES evaluations(id) ON DELETE CASCADE,
    model_role TEXT NOT NULL DEFAULT 'primary',
    sequence INTEGER NOT NULL,
    input_id TEXT NOT NULL,
    timestamp_ms REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'completed',
    latency_ms REAL NOT NULL DEFAULT 0,
    true_positives INTEGER NOT NULL DEFAULT 0,
    false_positives INTEGER NOT NULL DEFAULT 0,
    false_negatives INTEGER NOT NULL DEFAULT 0,
    true_negatives INTEGER NOT NULL DEFAULT 0,
    detections_json TEXT NOT NULL DEFAULT '[]',
    ground_truth_json TEXT NOT NULL DEFAULT '[]',
    semantic_ground_truth_json TEXT NOT NULL DEFAULT '{}',
    semantic_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    input_image_uri TEXT NOT NULL DEFAULT '',
    annotated_image_uri TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    feedback_dataset_id TEXT NOT NULL DEFAULT '',
    feedback_dataset_version INTEGER NOT NULL DEFAULT 0,
    feedback_sample_id TEXT NOT NULL DEFAULT '',
    feedback_at TEXT,
    feedback_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(evaluation_id, model_role, sequence)
);

CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    region TEXT NOT NULL,
    gpu TEXT NOT NULL,
    utilization REAL NOT NULL DEFAULT 0,
    memory TEXT NOT NULL,
    workload TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    org TEXT NOT NULL,
    role TEXT NOT NULL,
    last_login TEXT NOT NULL DEFAULT '从未登录',
    status TEXT NOT NULL DEFAULT '启用',
    mfa INTEGER NOT NULL DEFAULT 0,
    password_hash TEXT NOT NULL DEFAULT '',
    auth_provider TEXT NOT NULL DEFAULT 'local',
    mfa_secret_enc TEXT NOT NULL DEFAULT '',
    mfa_pending_secret_enc TEXT NOT NULL DEFAULT '',
    failed_login_count INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    password_changed_at TEXT,
    password_change_required INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS storage_cleanup_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    status TEXT NOT NULL DEFAULT '已预演',
    policy_json TEXT NOT NULL DEFAULT '{}',
    plan_json TEXT NOT NULL DEFAULT '{}',
    plan_hash TEXT NOT NULL,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    candidate_bytes INTEGER NOT NULL DEFAULT 0,
    protected_count INTEGER NOT NULL DEFAULT 0,
    result_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    executed_at TEXT
);

CREATE TABLE IF NOT EXISTS resource_telemetry_snapshots (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'nvidia-smi',
    status TEXT NOT NULL DEFAULT 'unavailable',
    gpus_json TEXT NOT NULL DEFAULT '[]',
    summary_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    sampled_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS storage_dedup_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    status TEXT NOT NULL DEFAULT '已预演',
    policy_json TEXT NOT NULL DEFAULT '{}',
    plan_json TEXT NOT NULL DEFAULT '{}',
    plan_hash TEXT NOT NULL,
    scanned_file_count INTEGER NOT NULL DEFAULT 0,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    candidate_file_count INTEGER NOT NULL DEFAULT 0,
    candidate_bytes INTEGER NOT NULL DEFAULT 0,
    result_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    executed_at TEXT
);

CREATE TABLE IF NOT EXISTS event_migration_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    status TEXT NOT NULL DEFAULT '已预演',
    policy_json TEXT NOT NULL DEFAULT '{}',
    plan_json TEXT NOT NULL DEFAULT '{}',
    plan_hash TEXT NOT NULL,
    eligible_count INTEGER NOT NULL DEFAULT 0,
    canonical_count INTEGER NOT NULL DEFAULT 0,
    alias_count INTEGER NOT NULL DEFAULT 0,
    occurrence_count INTEGER NOT NULL DEFAULT 0,
    result_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    executed_at TEXT
);

CREATE TABLE IF NOT EXISTS integrations (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS' REFERENCES projects(id),
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    provider TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '未测试',
    secret_ref TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    last_tested_at TEXT,
    latency_ms REAL,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    access_token_hash TEXT NOT NULL UNIQUE,
    refresh_token_hash TEXT NOT NULL UNIQUE,
    access_expires_at TEXT NOT NULL,
    refresh_expires_at TEXT NOT NULL,
    mfa_verified INTEGER NOT NULL DEFAULT 0,
    client_ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS auth_challenges (
    id TEXT PRIMARY KEY,
    user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    consumed_at TEXT
);

CREATE TABLE IF NOT EXISTS secrets (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    ref TEXT NOT NULL,
    namespace TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    encrypted_value TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT '启用',
    expires_at TEXT,
    last_used_at TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    rotated_at TEXT NOT NULL,
    UNIQUE(project_id, ref)
);

CREATE TABLE IF NOT EXISTS secret_versions (
    secret_id TEXT NOT NULL REFERENCES secrets(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    encrypted_value TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (secret_id, version)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    before_json TEXT NOT NULL DEFAULT '{}',
    after_json TEXT NOT NULL DEFAULT '{}',
    request_id TEXT NOT NULL DEFAULT '',
    client_ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    request_method TEXT NOT NULL DEFAULT '',
    request_path TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT 'success',
    error_code TEXT NOT NULL DEFAULT '',
    previous_hash TEXT NOT NULL DEFAULT '',
    entry_hash TEXT NOT NULL DEFAULT '',
    chain_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_chain_heads (
    project_id TEXT PRIMARY KEY,
    last_audit_id INTEGER NOT NULL DEFAULT 0,
    last_hash TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS disaster_recovery_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    kind TEXT NOT NULL,
    backup_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    table_count INTEGER NOT NULL DEFAULT 0,
    row_count INTEGER NOT NULL DEFAULT 0,
    integrity_check TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    initiated_by TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    completed_at TEXT,
    error TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS asset_recovery_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'PRJ-CVOPS',
    kind TEXT NOT NULL,
    backup_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    target_root TEXT NOT NULL DEFAULT '',
    manifest_path TEXT NOT NULL DEFAULT '',
    manifest_sha256 TEXT NOT NULL DEFAULT '',
    file_count INTEGER NOT NULL DEFAULT 0,
    logical_bytes INTEGER NOT NULL DEFAULT 0,
    unique_objects INTEGER NOT NULL DEFAULT 0,
    stored_bytes INTEGER NOT NULL DEFAULT 0,
    new_objects INTEGER NOT NULL DEFAULT 0,
    new_bytes INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    initiated_by TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    completed_at TEXT,
    error TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_events_state ON events(state);
CREATE INDEX IF NOT EXISTS idx_events_detected_at ON events(detected_at);
CREATE INDEX IF NOT EXISTS idx_audit_created_at ON audit_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_disaster_recovery_project ON disaster_recovery_runs(project_id, started_at);
CREATE INDEX IF NOT EXISTS idx_asset_recovery_project ON asset_recovery_runs(project_id, started_at);
CREATE INDEX IF NOT EXISTS idx_capture_runs_policy ON capture_runs(policy_id);
CREATE INDEX IF NOT EXISTS idx_capture_policy_versions_project ON capture_policy_versions(project_id, policy_id);
CREATE INDEX IF NOT EXISTS idx_workflow_versions_project ON workflow_versions(project_id, workflow_id);
CREATE INDEX IF NOT EXISTS idx_workflow_run_nodes_run ON workflow_run_nodes(run_id);
CREATE INDEX IF NOT EXISTS idx_alarm_tasks_project ON alarm_tasks(project_id, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_alarm_tasks_camera ON alarm_tasks(project_id, camera_id);
CREATE INDEX IF NOT EXISTS idx_event_occurrences_event ON event_occurrences(project_id, event_id, detected_at);
CREATE INDEX IF NOT EXISTS idx_event_attachments_event ON event_attachments(project_id, event_id, created_at);
CREATE INDEX IF NOT EXISTS idx_model_families_project ON model_families(project_id, name);
CREATE INDEX IF NOT EXISTS idx_model_inference_runs_model ON model_inference_runs(project_id, model_id, created_at);
CREATE INDEX IF NOT EXISTS idx_evaluation_samples_page ON evaluation_samples(project_id, evaluation_id, model_role, sequence);
CREATE INDEX IF NOT EXISTS idx_evaluation_samples_failure ON evaluation_samples(project_id, evaluation_id, model_role, false_positives, false_negatives, status);
CREATE INDEX IF NOT EXISTS idx_dataset_versions_project ON dataset_versions(project_id, dataset_id);
CREATE INDEX IF NOT EXISTS idx_dataset_samples_version ON dataset_samples(project_id, dataset_id, version);
CREATE INDEX IF NOT EXISTS idx_dataset_samples_hash ON dataset_samples(project_id, sha256);
CREATE INDEX IF NOT EXISTS idx_dataset_sample_annotations_version ON dataset_sample_annotations(project_id, dataset_id, sample_id, version);
CREATE INDEX IF NOT EXISTS idx_annotation_tasks_dataset ON annotation_tasks(project_id, dataset_id, created_at);
CREATE INDEX IF NOT EXISTS idx_projects_workspace ON projects(workspace_id);
CREATE INDEX IF NOT EXISTS idx_members_user ON project_members(user_id);
CREATE INDEX IF NOT EXISTS idx_camera_stream_states_project ON camera_stream_states(project_id, state);
CREATE INDEX IF NOT EXISTS idx_gb_play_sessions_active ON gb_play_sessions(project_id, state, expires_at);
CREATE INDEX IF NOT EXISTS idx_gb_play_sessions_camera ON gb_play_sessions(project_id, camera_id, created_at);
CREATE INDEX IF NOT EXISTS idx_camera_stream_alerts_open ON camera_stream_alerts(project_id, state, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_gb_platforms_project ON gb_platforms(project_id, direction, updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_video_devices_code ON video_devices(project_id, device_code);
CREATE INDEX IF NOT EXISTS idx_video_devices_platform ON video_devices(project_id, gb_platform_id, status);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id, revoked_at);
CREATE INDEX IF NOT EXISTS idx_auth_challenges_user ON auth_challenges(user_id, kind, consumed_at);
CREATE INDEX IF NOT EXISTS idx_secrets_project ON secrets(project_id, namespace, name);
CREATE INDEX IF NOT EXISTS idx_storage_cleanup_project ON storage_cleanup_runs(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_storage_dedup_project ON storage_dedup_runs(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_event_migration_project ON event_migration_runs(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_resource_telemetry_project ON resource_telemetry_snapshots(project_id, sampled_at);
"""


def _insert_many(conn: sqlite3.Connection, table: str, columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    placeholders = ",".join(["?"] * len(columns))
    sql = "INSERT OR IGNORE INTO {} ({}) VALUES ({})".format(table, ",".join(columns), placeholders)
    conn.executemany(sql, rows)


def init_database(path: Optional[Path] = None) -> Path:
    db_path = Path(path or database_path())
    timestamp = now_iso()
    with connection(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        _migrate_project_scope(conn)
        _migrate_video_devices(conn)
        _migrate_gb_runtime(conn)
        _migrate_gb_acceptance_runs(conn)
        _migrate_model_health(conn)
        _migrate_security(conn)
        seed_mode = os.environ.get("CVOPS_SEED_DEMO", "").strip()
        is_explicit_test_database = path is not None and db_path.resolve() != database_path().resolve()
        demo_seed = seed_mode == "1" or (seed_mode == "" and is_explicit_test_database)
        if demo_seed:
            _seed(conn, timestamp)
        else:
            _seed_core(conn, timestamp)
            _migrate_optional_mfa_default(conn, timestamp)
        _seed_auth_credentials(conn, timestamp)
        merged_projects = conn.execute(
            "SELECT 1 FROM projects WHERE id != ? LIMIT 1", (DEFAULT_PROJECT_ID,)
        ).fetchone() is not None
        _migrate_single_project(conn)
        # Seeded test/demo cameras also need the same device/channel normalization as legacy rows.
        _migrate_video_devices(conn)
        _migrate_gb_runtime(conn)
        _migrate_model_health(conn)
        _migrate_audit_integrity(conn, force_rebuild=merged_projects)
    return db_path


def _migrate_single_project(conn: sqlite3.Connection) -> None:
    """Consolidate historical project-scoped records into the platform scope."""
    old_projects = rows_to_dict(conn.execute(
        "SELECT id FROM projects WHERE id != ? ORDER BY id", (DEFAULT_PROJECT_ID,)
    ).fetchall())
    if not old_projects:
        return

    for project in old_projects:
        old_id = str(project["id"])
        suffix = old_id[-6:]

        # Preserve duplicate business keys by making the imported key explicit.
        for family in rows_to_dict(conn.execute(
            "SELECT id,name FROM model_families WHERE project_id = ?", (old_id,)
        ).fetchall()):
            duplicate = conn.execute(
                "SELECT 1 FROM model_families WHERE project_id = ? AND name = ?",
                (DEFAULT_PROJECT_ID, family["name"]),
            ).fetchone()
            if duplicate:
                conn.execute(
                    "UPDATE model_families SET name = ? WHERE id = ?",
                    ("{}（合并-{}）".format(family["name"], suffix), family["id"]),
                )

        for device in rows_to_dict(conn.execute(
            "SELECT id,device_code FROM video_devices WHERE project_id = ?", (old_id,)
        ).fetchall()):
            duplicate = conn.execute(
                "SELECT 1 FROM video_devices WHERE project_id = ? AND device_code = ?",
                (DEFAULT_PROJECT_ID, device["device_code"]),
            ).fetchone()
            if duplicate:
                merged_code = "{}-{}".format(device["device_code"], suffix)
                conn.execute("UPDATE video_devices SET device_code = ? WHERE id = ?", (merged_code, device["id"]))
                conn.execute("UPDATE cameras SET device_code = ? WHERE device_id = ?", (merged_code, device["id"]))

        for camera in rows_to_dict(conn.execute(
            "SELECT id,channel_code FROM cameras WHERE project_id = ? AND channel_code != ''", (old_id,)
        ).fetchall()):
            duplicate = conn.execute(
                "SELECT 1 FROM cameras WHERE project_id = ? AND channel_code = ?",
                (DEFAULT_PROJECT_ID, camera["channel_code"]),
            ).fetchone()
            if duplicate:
                conn.execute(
                    "UPDATE cameras SET channel_code = ? WHERE id = ?",
                    ("{}-{}".format(camera["channel_code"], suffix), camera["id"]),
                )

        for secret in rows_to_dict(conn.execute(
            "SELECT id,ref FROM secrets WHERE project_id = ?", (old_id,)
        ).fetchall()):
            duplicate = conn.execute(
                "SELECT 1 FROM secrets WHERE project_id = ? AND ref = ?",
                (DEFAULT_PROJECT_ID, secret["ref"]),
            ).fetchone()
            if duplicate:
                merged_ref = "{}-merged-{}".format(secret["ref"], suffix.lower())
                conn.execute("UPDATE secrets SET ref = ? WHERE id = ?", (merged_ref, secret["id"]))
                conn.execute("UPDATE integrations SET secret_ref = ? WHERE project_id = ? AND secret_ref = ?", (merged_ref, old_id, secret["ref"]))
                conn.execute("UPDATE gb_platforms SET secret_ref = ? WHERE project_id = ? AND secret_ref = ?", (merged_ref, old_id, secret["ref"]))
                conn.execute("UPDATE gb_platforms SET gateway_secret_ref = ? WHERE project_id = ? AND gateway_secret_ref = ?", (merged_ref, old_id, secret["ref"]))

        members = rows_to_dict(conn.execute(
            "SELECT * FROM project_members WHERE project_id = ?", (old_id,)
        ).fetchall())
        for member in members:
            current = conn.execute(
                "SELECT * FROM project_members WHERE project_id = ? AND user_id = ?",
                (DEFAULT_PROJECT_ID, member["user_id"]),
            ).fetchone()
            if current:
                permissions = sorted(set(json.loads(current["permissions_json"] or "[]")) | set(json.loads(member["permissions_json"] or "[]")))
                camera_scope = sorted(set(json.loads(current["camera_scope_json"] or "[]")) | set(json.loads(member["camera_scope_json"] or "[]")))
                conn.execute(
                    "UPDATE project_members SET permissions_json = ?, camera_scope_json = ?, updated_at = ? WHERE project_id = ? AND user_id = ?",
                    (json.dumps(permissions, ensure_ascii=False), json.dumps(camera_scope, ensure_ascii=False), now_iso(), DEFAULT_PROJECT_ID, member["user_id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO project_members (project_id,user_id,role,permissions_json,camera_scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                    (DEFAULT_PROJECT_ID, member["user_id"], member["role"], member["permissions_json"], member["camera_scope_json"], member["created_at"], now_iso()),
                )

        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()]
        for table in tables:
            if table in {"projects", "project_members"}:
                continue
            columns = {row[1] for row in conn.execute("PRAGMA table_info({})".format(table)).fetchall()}
            if "project_id" in columns:
                conn.execute(
                    "UPDATE {} SET project_id = ? WHERE project_id = ?".format(table),
                    (DEFAULT_PROJECT_ID, old_id),
                )
        conn.execute("DELETE FROM project_members WHERE project_id = ?", (old_id,))
        conn.execute("DELETE FROM projects WHERE id = ?", (old_id,))

    conn.execute(
        "UPDATE projects SET name = 'CV运营管理平台', code = 'CVOPS', description = '统一管理视频、数据、模型、工作流、任务与告警', updated_at = ? WHERE id = ?",
        (now_iso(), DEFAULT_PROJECT_ID),
    )
    conn.execute(
        "DELETE FROM workspaces WHERE id != ? AND NOT EXISTS (SELECT 1 FROM projects WHERE workspace_id = workspaces.id)",
        (DEFAULT_WORKSPACE_ID,),
    )


def _migrate_security(conn: sqlite3.Connection) -> None:
    user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    additions = {
        "password_hash": "TEXT NOT NULL DEFAULT ''",
        "auth_provider": "TEXT NOT NULL DEFAULT 'local'",
        "mfa_secret_enc": "TEXT NOT NULL DEFAULT ''",
        "mfa_pending_secret_enc": "TEXT NOT NULL DEFAULT ''",
        "failed_login_count": "INTEGER NOT NULL DEFAULT 0",
        "locked_until": "TEXT",
        "password_changed_at": "TEXT",
        "password_change_required": "INTEGER NOT NULL DEFAULT 0",
    }
    for column, definition in additions.items():
        if column not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN {} {}".format(column, definition))


def _migrate_optional_mfa_default(conn: sqlite3.Connection, timestamp: str) -> None:
    """Move untouched legacy installations to password-only login by default."""
    version = "2026.07.28.optional-mfa-default"
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,)).fetchone():
        return

    security_row = conn.execute(
        "SELECT value_json, updated_at FROM settings WHERE key = 'security'"
    ).fetchone()
    platform_row = conn.execute(
        "SELECT updated_at FROM settings WHERE key = 'platform'"
    ).fetchone()
    migrated_legacy_default = False
    if security_row and platform_row:
        try:
            policy = json.loads(security_row["value_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            policy = {}
        untouched_seed = security_row["updated_at"] == platform_row["updated_at"]
        legacy_default = (
            isinstance(policy, dict)
            and policy.get("mfa_required") is True
            and policy.get("export_approval") is True
            and policy.get("external_model_policy") == "审批后允许"
        )
        if untouched_seed and legacy_default:
            policy["mfa_required"] = False
            conn.execute(
                "UPDATE settings SET value_json = ?, updated_at = ? WHERE key = 'security'",
                (json.dumps(policy, ensure_ascii=False), timestamp),
            )
            conn.execute(
                "UPDATE users SET mfa_pending_secret_enc = '', updated_at = ? WHERE id = 'USR-001' AND mfa = 0",
                (timestamp,),
            )
            migrated_legacy_default = True

    conn.execute(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
        (version, timestamp),
    )
    if migrated_legacy_default:
        conn.execute(
            "INSERT INTO audit_logs (project_id, actor, action, entity_type, entity_id, details_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (
                DEFAULT_PROJECT_ID,
                "系统升级",
                "migrate_optional_mfa_default",
                "settings",
                "security",
                json.dumps({"mfa_required": False, "reason": "本地部署默认使用账号密码登录"}, ensure_ascii=False),
                timestamp,
            ),
        )


def _seed_auth_credentials(
    conn: sqlite3.Connection,
    timestamp: str,
) -> None:
    admin = conn.execute("SELECT email, password_hash, mfa_secret_enc FROM users WHERE id = 'USR-001'").fetchone()
    if admin and not admin["password_hash"]:
        password = os.environ.get("CVOPS_BOOTSTRAP_ADMIN_PASSWORD", "").strip()
        if not password:
            raise RuntimeError(
                "首次启动必须设置 CVOPS_BOOTSTRAP_ADMIN_PASSWORD，平台不会创建通用默认密码"
            )
        insecure_local_demo = os.environ.get("CVOPS_INSECURE_LOCAL_BOOTSTRAP", "").lower() in {"1", "true", "yes"}
        if insecure_local_demo and (str(admin["email"]).lower() != "admin" or password != "123"):
            raise RuntimeError("本机体验模式只允许临时凭据 admin / 123")
        conn.execute(
            """UPDATE users SET password_hash = ?, auth_provider = 'local', password_changed_at = ?,
                      password_change_required = ?, updated_at = ? WHERE id = 'USR-001'""",
            (hash_password(password, allow_insecure_local_demo=insecure_local_demo), timestamp, int(insecure_local_demo), timestamp),
        )
    conn.execute("UPDATE users SET mfa = 0 WHERE mfa = 1 AND COALESCE(mfa_secret_enc, '') = ''")


def _seed_core(conn: sqlite3.Connection, timestamp: str) -> None:
    """Create only the minimum tenant and login records required by production."""
    bootstrap_email = os.environ.get(
        "CVOPS_BOOTSTRAP_ADMIN_EMAIL", DEFAULT_BOOTSTRAP_ADMIN_EMAIL
    ).strip() or DEFAULT_BOOTSTRAP_ADMIN_EMAIL
    _insert_many(conn, "workspaces", ["id", "name", "code", "description", "status", "created_at", "updated_at"], [
        (DEFAULT_WORKSPACE_ID, "CV运营管理空间", "CV-OPERATIONS", "计算机视觉与多模态模型运营", "启用", timestamp, timestamp),
    ])
    _insert_many(conn, "projects", ["id", "workspace_id", "name", "code", "description", "environment", "status", "owner_id", "created_at", "updated_at"], [
        (DEFAULT_PROJECT_ID, DEFAULT_WORKSPACE_ID, "CV运营管理平台", "CVOPS", "生产项目", "生产", "启用", "USR-001", timestamp, timestamp),
    ])
    _insert_many(conn, "users", ["id", "name", "email", "org", "role", "last_login", "status", "mfa", "password_hash", "auth_provider", "password_changed_at", "created_at", "updated_at"], [
        ("USR-001", "平台管理员", bootstrap_email, "平台运营中心", "平台管理员", "", "启用", 0, "", "local", timestamp, timestamp, timestamp),
    ])
    _insert_many(conn, "project_members", ["project_id", "user_id", "role", "permissions_json", "camera_scope_json", "created_at", "updated_at"], [
        (DEFAULT_PROJECT_ID, "USR-001", "平台管理员", "[]", "[]", timestamp, timestamp),
    ])
    _insert_many(conn, "settings", ["key", "value_json", "updated_at"], [
        ("platform", json.dumps({"name": "CV运营管理平台", "timezone": "Asia/Shanghai", "retention_days": 30}, ensure_ascii=False), timestamp),
        ("security", json.dumps({"mfa_required": False, "export_approval": True, "external_model_policy": "审批后允许"}, ensure_ascii=False), timestamp),
        ("oidc", json.dumps({"enabled": False, "issuer": "", "client_id": "", "client_secret_ref": "", "scopes": ["openid", "profile", "email"]}, ensure_ascii=False), timestamp),
        ("storage", json.dumps({"warning_free_percent": 10, "warning_free_gb": 20, "severe_free_percent": 5, "severe_free_gb": 10, "critical_free_percent": 2, "critical_free_gb": 5, "retention_days": 30, "orphan_grace_hours": 24, "enforce_write_guard": True}, ensure_ascii=False), timestamp),
    ])


def _seed(conn: sqlite3.Connection, timestamp: str) -> None:
    _insert_many(conn, "workspaces", ["id", "name", "code", "description", "status", "created_at", "updated_at"], [
        (DEFAULT_WORKSPACE_ID, "城市视觉运营空间", "CITY-VISION", "城市视频智能运营与算法闭环", "启用", timestamp, timestamp),
    ])
    _insert_many(conn, "projects", ["id", "workspace_id", "name", "code", "description", "environment", "status", "owner_id", "created_at", "updated_at"], [
        (DEFAULT_PROJECT_ID, DEFAULT_WORKSPACE_ID, "城市治理视觉项目", "CVOPS", "烟火、占道、人员聚集等城市治理场景", "生产", "启用", "USR-001", timestamp, timestamp),
    ])
    cameras = [
        ("CAM-10023", "滨江大道东向", "滨江片区", "在线", "优秀", "1080P · H.265", 25, "GB28181", "", "滨江大道238号", "城管一大队", "内部", json.dumps(["占道经营", "烟火"], ensure_ascii=False), 1, timestamp, timestamp),
        ("CAM-10041", "科技园北门", "高新园区", "在线", "良好", "1080P · H.264", 25, "RTSP", "", "科技园北门", "园区运营中心", "内部", json.dumps(["人员聚集"], ensure_ascii=False), 1, timestamp, timestamp),
        ("CAM-10076", "中心广场西南角", "中心城区", "在线", "优秀", "4K · H.265", 30, "GB28181", "", "中心广场", "城运中心", "内部", json.dumps(["摔倒", "徘徊"], ensure_ascii=False), 1, timestamp, timestamp),
        ("CAM-10109", "仓储区3号通道", "物流园区", "离线", "—", "1080P · H.264", 0, "RTSP", "", "物流园3号仓", "物流园区", "敏感", json.dumps(["烟火", "安全帽"], ensure_ascii=False), 0, timestamp, timestamp),
        ("CAM-10127", "学校东门人行道", "教育片区", "在线", "一般", "720P · H.264", 20, "GB28181", "", "第二实验学校东门", "教育局", "敏感", json.dumps(["拥堵", "逆行"], ensure_ascii=False), 1, timestamp, timestamp),
    ]
    _insert_many(conn, "cameras", ["id", "name", "group_name", "status", "quality", "stream", "fps", "protocol", "stream_uri", "location", "owner", "sensitivity", "algorithms_json", "algorithm_running", "created_at", "updated_at"], cameras)
    _insert_many(conn, "camera_stream_states", ["camera_id", "project_id", "desired_state", "state", "source_uri", "updated_at"], [
        (camera[0], DEFAULT_PROJECT_ID, "stopped", "stopped", camera[8], timestamp) for camera in cameras
    ])

    policies = [
        ("FCP-0001", "城区难例采集", 3, "已发布", "低置信度", "滨江片区 / 全部点位", 312, 1.0, 0.35, 0.65, "置信度最高的1帧", 1, 1, 0, "难例候选池", 8426, "{}", timestamp, timestamp),
        ("FCP-0002", "烟火事件证据", 5, "已发布", "算法事件", "烟火算法点位", 186, 5.0, 0.45, 1.0, "事件首帧和最高置信度帧", 1, 1, 0, "事件证据", 1208, "{}", timestamp, timestamp),
        ("FCP-0003", "夜间质量巡检", 2, "已停用", "固定时间间隔", "全部点位", 1316, 0.2, 0, 1, "固定间隔", 1, 1, 1, "质量检查集", 24891, "{}", timestamp, timestamp),
    ]
    _insert_many(conn, "capture_policies", ["id", "name", "version", "status", "trigger_type", "scope", "scope_count", "fps", "confidence_min", "confidence_max", "representative_rule", "quality_filter", "dedup", "privacy_mask", "output_target", "total_saved", "config_json", "created_at", "updated_at"], policies)
    for policy in policies:
        snapshot = {
            "name": policy[1], "trigger_type": policy[4], "scope": policy[5], "scope_count": policy[6],
            "fps": policy[7], "confidence_min": policy[8], "confidence_max": policy[9],
            "representative_rule": policy[10], "quality_filter": bool(policy[11]), "dedup": bool(policy[12]),
            "privacy_mask": bool(policy[13]), "output_target": policy[14], "config": json.loads(policy[16]),
        }
        snapshot_text = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        conn.execute(
            """INSERT OR IGNORE INTO capture_policy_versions (policy_id,project_id,version,status,snapshot_json,config_hash,source_version,created_by,created_at,published_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (policy[0], DEFAULT_PROJECT_ID, policy[2], policy[3], snapshot_text, hashlib.sha256(snapshot_text.encode("utf-8")).hexdigest(), None, "系统初始化", timestamp, timestamp),
        )

    datasets = [
        ("DS-0241", "城区烟火难例集", 8, 18426, "目标检测", 98.4, "可训练", "线上烟火难例闭环数据", json.dumps({"smoke": 8426, "fire": 5108, "fog": 2314, "steam": 1822}, ensure_ascii=False), "{}", timestamp, timestamp),
        ("DS-0198", "道路占用经营数据集", 12, 42085, "目标检测", 96.8, "可训练", "城区道路占用经营场景", "{}", "{}", timestamp, timestamp),
        ("DS-0207", "人员聚集时序样本", 5, 8921, "视频事件", 93.6, "质检中", "人员密度和时序事件", "{}", "{}", timestamp, timestamp),
        ("DS-0264", "城市事件VLM指令集", 3, 12670, "多模态", 91.2, "标注中", "城市治理图文指令数据", "{}", "{}", timestamp, timestamp),
        ("DS-0172", "夜间视频质量基准集", 4, 5428, "图像分类", 99.1, "可训练", "夜间视频质量基准", "{}", "{}", timestamp, timestamp),
    ]
    _insert_many(conn, "datasets", ["id", "name", "version", "sample_count", "task_type", "quality_score", "status", "description", "labels_json", "lineage_json", "created_at", "updated_at"], datasets)
    _insert_many(conn, "dataset_versions", ["dataset_id", "project_id", "version", "status", "sample_count", "quality_score", "artifact_uri", "manifest_json", "lineage_json", "quality_report_json", "locked", "created_by", "created_at"], [
        (row[0], DEFAULT_PROJECT_ID, row[2], row[6], row[3], row[5], "", json.dumps({"migrated_seed": True}, ensure_ascii=False), row[9], "{}", 1, "系统初始化", timestamp) for row in datasets
    ])

    model_families = [
        ("MF-0248", DEFAULT_PROJECT_ID, "FireSmoke-YOLO11", "目标检测", "城市治理事业部", "城市烟火目标检测模型", json.dumps(["烟火", "视频CV"], ensure_ascii=False), "启用", timestamp, timestamp),
        ("MF-0247", DEFAULT_PROJECT_ID, "Urban-VLM-7B", "多模态理解", "城市治理事业部", "城市事件图像与视频理解模型", json.dumps(["VLM", "多模态"], ensure_ascii=False), "启用", timestamp, timestamp),
        ("MF-0246", DEFAULT_PROJECT_ID, "CrowdDensity-Lite", "密度估计", "城市治理事业部", "人员密度估计模型", json.dumps(["人群", "边缘"], ensure_ascii=False), "启用", timestamp, timestamp),
        ("MF-0245", DEFAULT_PROJECT_ID, "Event-Struct-14B", "语言模型", "城市治理事业部", "事件结构化语言模型", json.dumps(["LLM", "结构化"], ensure_ascii=False), "启用", timestamp, timestamp),
        ("MF-0244", DEFAULT_PROJECT_ID, "Helmet-Edge-N", "目标检测", "城市治理事业部", "边缘安全帽检测模型", json.dumps(["安全生产", "边缘"], ensure_ascii=False), "启用", timestamp, timestamp),
    ]
    _insert_many(conn, "model_families", ["id", "project_id", "name", "type", "owner", "description", "tags_json", "status", "created_at", "updated_at"], model_families)

    default_card = json.dumps({"intended_use": "城市视频智能分析", "limitations": "需按点位场景完成回放评测", "license": "企业内部使用", "risk_level": "中"}, ensure_ascii=False)
    models = [
        ("MODEL-0248", "MF-0248", "FireSmoke-YOLO11", "目标检测", "v3.4.1", "TensorRT", 92.8, 18, 12, "生产中", "models://firesmoke/v3.4.1", "城市治理事业部", "{}", default_card, timestamp, timestamp),
        ("MODEL-0247", "MF-0247", "Urban-VLM-7B", "多模态理解", "v1.8.0", "vLLM", 89.4, 1800, 4, "灰度中", "models://urban-vlm/v1.8.0", "城市治理事业部", "{}", default_card, timestamp, timestamp),
        ("MODEL-0246", "MF-0246", "CrowdDensity-Lite", "密度估计", "v2.1.3", "ONNX", 91.2, 26, 7, "生产中", "models://crowd-density/v2.1.3", "城市治理事业部", "{}", default_card, timestamp, timestamp),
        ("MODEL-0245", "MF-0245", "Event-Struct-14B", "语言模型", "v1.2.0", "OpenAI API", 96.1, 920, 5, "已通过", "api://event-struct/v1.2.0", "城市治理事业部", "{}", default_card, timestamp, timestamp),
        ("MODEL-0244", "MF-0244", "Helmet-Edge-N", "目标检测", "v5.0.2", "OpenVINO", 88.7, 31, 16, "生产中", "models://helmet-edge/v5.0.2", "城市治理事业部", "{}", default_card, timestamp, timestamp),
    ]
    _insert_many(conn, "models", ["id", "family_id", "name", "type", "version", "format", "score", "latency_ms", "references_count", "status", "artifact_uri", "owner", "metadata_json", "model_card_json", "created_at", "updated_at"], models)
    conn.execute(
        "UPDATE models SET model_card_json = ? WHERE id IN ('MODEL-0248','MODEL-0247','MODEL-0246','MODEL-0245','MODEL-0244') AND model_card_json = '{}'",
        (default_card,),
    )
    _insert_many(conn, "release_approvals", ["id", "project_id", "entity_type", "entity_id", "entity_name", "entity_version", "evaluation_id", "status", "requested_by_id", "requested_by_name", "reviewer_id", "reviewer_name", "request_note", "review_note", "requested_at", "reviewed_at", "updated_at"], [
        ("APR-0001", DEFAULT_PROJECT_ID, "model", "MODEL-0245", "Event-Struct-14B", "v1.2.0", "EVAL-0041", "演示记录", "USR-002", "周明远", "", "", "演示评测样例，不可用于生产发布", "演示评测不可用于生产审批", timestamp, None, timestamp),
    ])

    training_jobs = [
        ("EXP-260718-0042", "FireSmoke 难例增强", "YOLO11s", "DS-0241 v8", 72, "A800 × 1", "1h 46m", "训练中", "{}", timestamp, timestamp),
        ("EXP-260718-0039", "CrowdDensity 城区微调", "RTMDet", "DS-0207 v5", 38, "L40S × 2", "42m", "训练中", "{}", timestamp, timestamp),
        ("EXP-260717-0028", "Helmet Edge INT8", "YOLO11n", "DS-0186 v9", 100, "A10 × 1", "3h 12m", "已完成", "{}", timestamp, timestamp),
        ("EXP-260718-0044", "Urban-VLM 指令微调", "Qwen-VL", "DS-0264 v3", 0, "A800 × 4", "—", "排队中", "{}", timestamp, timestamp),
    ]
    _insert_many(conn, "training_jobs", ["id", "name", "model", "dataset", "progress", "gpu", "duration", "status", "config_json", "created_at", "updated_at"], training_jobs)

    definition = {
        "nodes": ["source", "sample", "detect", "track", "window", "vlm", "event"],
        "edges": [["source", "sample"], ["sample", "detect"], ["detect", "track"], ["track", "window"], ["window", "vlm"], ["vlm", "event"]],
    }
    workflows = [("WF-0001", "烟火事件检测与复核", 14, 13, "已发布", json.dumps(definition, ensure_ascii=False), timestamp, timestamp)]
    _insert_many(conn, "workflows", ["id", "name", "draft_version", "published_version", "status", "definition_json", "created_at", "updated_at"], workflows)
    _insert_many(conn, "workflow_versions", ["workflow_id", "project_id", "version", "status", "definition_json", "validation_json", "source_version", "created_by", "created_at", "published_at"], [
        ("WF-0001", DEFAULT_PROJECT_ID, 13, "已发布", json.dumps(definition, ensure_ascii=False), json.dumps({"valid": True, "errors": [], "warnings": []}, ensure_ascii=False), None, "系统初始化", timestamp, timestamp),
    ])

    deployments = [
        ("DEP-0013", "烟火事件检测与复核", "v13", "中心 + 边缘", "186 路", "146ms", "健康", "工作流", "v12", timestamp, timestamp),
        ("DEP-0018", "Urban-VLM Service", "v1.8.0", "中心GPU集群", "12 实例", "1.9s", "灰度", "模型服务", "v1.7.2", timestamp, timestamp),
        ("DEP-0021", "道路占用识别", "v21", "边缘节点", "312 路", "92ms", "健康", "工作流", "v20", timestamp, timestamp),
        ("DEP-0009", "人员聚集预警", "v9", "中心集群", "64 路", "128ms", "健康", "工作流", "v8", timestamp, timestamp),
        ("DEP-0017", "物流园安全帽检测", "v18", "物流边缘组", "174 路", "—", "降级", "工作流", "v17", timestamp, timestamp),
    ]
    _insert_many(conn, "deployments", ["id", "name", "version", "target", "scale", "latency", "status", "kind", "previous_version", "created_at", "updated_at"], deployments)

    events = [
        ("EV-260718-1038", "疑似烟雾", "仓储区3号通道", "CAM-10109", "2026-07-18T10:38:24+08:00", 0.94, "高", "待研判", "FireSmoke v3.4.1", "烟火事件检测 v13", "疑似白色烟雾，建议确认", "", "", "/assets/camera-preview.jpg", timestamp, timestamp),
        ("EV-260718-1021", "占道经营", "滨江大道东向", "CAM-10023", "2026-07-18T10:21:06+08:00", 0.89, "中", "处置中", "StreetOps v2.8.0", "道路占用识别 v21", "", "WO-20260718-2281", "", "/assets/camera-preview.jpg", timestamp, timestamp),
        ("EV-260718-0954", "人员聚集", "科技园北门", "CAM-10041", "2026-07-18T09:54:47+08:00", 0.86, "中", "待派单", "CrowdDensity v2.1.3", "人员聚集预警 v9", "", "", "", "/assets/camera-preview.jpg", timestamp, timestamp),
        ("EV-260718-0912", "未佩戴安全帽", "物流园区A5", "CAM-10109", "2026-07-18T09:12:31+08:00", 0.97, "高", "已闭环", "Helmet-Edge v5.0.2", "安全帽检测 v18", "", "WO-20260718-2212", "", "/assets/camera-preview.jpg", timestamp, timestamp),
        ("EV-260718-0846", "车辆逆行", "学校东门人行道", "CAM-10127", "2026-07-18T08:46:12+08:00", 0.82, "低", "已驳回", "TrafficLite v1.7", "道路秩序 v6", "", "", "DS-0241", "/assets/camera-preview.jpg", timestamp, timestamp),
    ]
    _insert_many(conn, "events", ["id", "type", "place", "camera_id", "detected_at", "confidence", "level", "state", "model_version", "workflow_version", "vlm_result", "work_order_id", "feedback_dataset_id", "evidence_uri", "created_at", "updated_at"], events)

    demo_evaluation_report = json.dumps({"schema_version": 1, "execution_mode": "demo", "data_origin": "demo", "gate_summary": {"release_eligible": False, "required_passed": False}, "notice": "演示样例，未执行真实推理"}, ensure_ascii=False)
    evaluations = [
        ("EVAL-0042", "烟火模型生产门禁", "FireSmoke v3.4.1", "综合评测", "18,426", 92.8, "演示结果", "demo", demo_evaluation_report, 100, "演示数据（非真实执行）", timestamp, timestamp),
        ("EVAL-0041", "VLM结构化输出", "Urban-VLM v1.8", "多模态", "2,800", 89.4, "演示结果", "demo", demo_evaluation_report, 100, "演示数据（非真实执行）", timestamp, timestamp),
        ("EVAL-0039", "安全帽边缘性能", "Helmet-Edge v5.0", "性能评测", "50,000", 88.7, "演示结果", "demo", demo_evaluation_report, 100, "演示数据（非真实执行）", timestamp, timestamp),
        ("EVAL-0038", "人群密度场景回放", "CrowdDensity v2.1", "视频回放", "120h", 76.2, "演示结果", "demo", demo_evaluation_report, 100, "演示数据（非真实执行）", timestamp, timestamp),
    ]
    _insert_many(conn, "evaluations", ["id", "name", "model_version", "type", "data_size", "score", "status", "data_origin", "report_json", "progress", "phase", "created_at", "updated_at"], evaluations)

    resources = [
        ("RES-001", "gpu-prod-01", "GPU节点", "中心生产集群", "A800 × 8", 86, "284 / 320 GB", "36 实例", "健康", timestamp, timestamp),
        ("RES-002", "gpu-prod-02", "GPU节点", "中心生产集群", "L40S × 8", 74, "182 / 384 GB", "28 实例", "健康", timestamp, timestamp),
        ("RES-003", "gpu-train-01", "GPU节点", "训练资源池", "A800 × 4", 42, "112 / 160 GB", "2 任务", "健康", timestamp, timestamp),
        ("RES-004", "edge-binjiang-03", "边缘节点", "滨江边缘节点", "A10 × 1", 68, "16 / 24 GB", "42 路视频", "健康", timestamp, timestamp),
        ("RES-005", "edge-logistics-02", "边缘节点", "物流园边缘组", "T4 × 1", 0, "0 / 16 GB", "0 路视频", "离线", timestamp, timestamp),
    ]
    _insert_many(conn, "resources", ["id", "name", "type", "region", "gpu", "utilization", "memory", "workload", "status", "created_at", "updated_at"], resources)

    users = [
        ("USR-001", "平台管理员", DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "平台运营中心", "平台管理员", "刚刚", "启用", 1, timestamp, timestamp),
        ("USR-002", "周明远", "zhou.my@cvops.cn", "算法研发部", "算法工程师", "12分钟前", "启用", 1, timestamp, timestamp),
        ("USR-003", "陈子安", "chen.za@cvops.cn", "城市运营部", "运营研判员", "26分钟前", "启用", 1, timestamp, timestamp),
        ("USR-004", "赵欣怡", "zhao.xy@cvops.cn", "数据服务部", "数据管理员", "今天09:48", "启用", 1, timestamp, timestamp),
        ("USR-005", "王少卿", "wang.sq@cvops.cn", "物流园区", "业务访客", "7月16日", "已停用", 0, timestamp, timestamp),
    ]
    _insert_many(conn, "users", ["id", "name", "email", "org", "role", "last_login", "status", "mfa", "created_at", "updated_at"], users)

    _insert_many(conn, "notifications", ["id", "project_id", "user_id", "type", "title", "message", "severity", "entity_type", "entity_id", "read_at", "created_at"], [
        ("NTF-0001", DEFAULT_PROJECT_ID, "USR-001", "事件", "高等级视频事件待研判", "仓储区3号通道检测到疑似烟雾", "高", "event", "EV-260718-1038", None, timestamp),
        ("NTF-0002", DEFAULT_PROJECT_ID, "USR-001", "部署", "边缘部署出现降级", "物流园安全帽检测当前无可用推理实例", "中", "deployment", "DEP-0017", None, timestamp),
        ("NTF-0003", DEFAULT_PROJECT_ID, "USR-001", "安全", "MFA 安全策略已启用", "当前账号已启用多因素认证", "信息", "user", "USR-001", timestamp, timestamp),
        ("NTF-0004", DEFAULT_PROJECT_ID, "USR-001", "审批", "生产发布审批待处理", "Event-Struct-14B v1.2.0 由周明远提交生产发布审批", "中", "release_approval", "APR-0001", None, timestamp),
    ])

    _insert_many(conn, "project_members", ["project_id", "user_id", "role", "permissions_json", "camera_scope_json", "created_at", "updated_at"], [
        (DEFAULT_PROJECT_ID, user[0], user[4], "[]", "[]", timestamp, timestamp) for user in users
    ])

    _insert_many(conn, "settings", ["key", "value_json", "updated_at"], [
        ("platform", json.dumps({"name": "CV运营管理平台", "timezone": "Asia/Shanghai", "retention_days": 30}, ensure_ascii=False), timestamp),
        ("security", json.dumps({"mfa_required": True, "export_approval": True, "external_model_policy": "审批后允许"}, ensure_ascii=False), timestamp),
        ("oidc", json.dumps({"enabled": False, "issuer": "", "client_id": "", "client_secret_ref": "", "scopes": ["openid", "profile", "email"]}, ensure_ascii=False), timestamp),
        ("storage", json.dumps({"warning_free_percent": 10, "warning_free_gb": 20, "severe_free_percent": 5, "severe_free_gb": 10, "critical_free_percent": 2, "critical_free_gb": 5, "retention_days": 30, "orphan_grace_hours": 24, "enforce_write_guard": True}, ensure_ascii=False), timestamp),
    ])

    integrations = [
        ("INT-VIDEO-01", "城市视频联网平台", "视频平台", "GB28181", "gb28181://platform-01", "未测试", "secret://video/gb28181-main", json.dumps({"realm": "3402000000", "transport": "TCP"}, ensure_ascii=False), None, timestamp, timestamp),
        ("INT-INFER-01", "中心Triton推理集群", "推理服务", "Triton", "http://triton.service:8000", "未测试", "", json.dumps({"protocol": "HTTP/gRPC"}, ensure_ascii=False), None, timestamp, timestamp),
        ("INT-LLM-01", "私有vLLM服务", "大模型", "OpenAI Compatible", "http://vllm.service:8000/v1", "未测试", "secret://llm/vllm-main", json.dumps({"model": "Urban-VLM-7B"}, ensure_ascii=False), None, timestamp, timestamp),
        ("INT-LABEL-01", "标注平台", "标注服务", "Label Studio", "http://label-studio.service:8080", "未测试", "secret://label-studio/main", "{}", None, timestamp, timestamp),
    ]
    _insert_many(conn, "integrations", ["id", "name", "kind", "provider", "endpoint", "status", "secret_ref", "config_json", "last_tested_at", "created_at", "updated_at"], integrations)


def set_current_actor(actor: str) -> Token:
    return CURRENT_ACTOR.set(actor)


def reset_current_actor(token: Token) -> None:
    CURRENT_ACTOR.reset(token)


def set_current_project(project_id: str) -> Token:
    return CURRENT_PROJECT.set(project_id)


def reset_current_project(token: Token) -> None:
    CURRENT_PROJECT.reset(token)


def set_current_audit_context(context: Dict[str, str]) -> Token:
    return CURRENT_AUDIT_CONTEXT.set(dict(context))


def reset_current_audit_context(token: Token) -> None:
    CURRENT_AUDIT_CONTEXT.reset(token)


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _audit_change_summaries(details: Dict[str, Any], before: Any = None, after: Any = None) -> Sequence[str]:
    before_value = before if before is not None else details.get("before")
    after_value = after if after is not None else details.get("after")
    if before_value is None and "from" in details:
        before_value = {"value": details.get("from")}
    if after_value is None and "to" in details:
        after_value = {"value": details.get("to")}
    return _stable_json(before_value if before_value is not None else {}), _stable_json(after_value if after_value is not None else {})


def _audit_entry_hash(record: Dict[str, Any]) -> str:
    payload = {
        "id": int(record.get("id") or 0),
        "project_id": str(record.get("project_id") or ""),
        "actor": str(record.get("actor") or ""),
        "action": str(record.get("action") or ""),
        "entity_type": str(record.get("entity_type") or ""),
        "entity_id": str(record.get("entity_id") or ""),
        "details_json": str(record.get("details_json") or "{}"),
        "before_json": str(record.get("before_json") or "{}"),
        "after_json": str(record.get("after_json") or "{}"),
        "request_id": str(record.get("request_id") or ""),
        "client_ip": str(record.get("client_ip") or ""),
        "user_agent": str(record.get("user_agent") or ""),
        "request_method": str(record.get("request_method") or ""),
        "request_path": str(record.get("request_path") or ""),
        "result": str(record.get("result") or "success"),
        "error_code": str(record.get("error_code") or ""),
        "created_at": str(record.get("created_at") or ""),
        "previous_hash": str(record.get("previous_hash") or ""),
        "chain_version": int(record.get("chain_version") or 1),
    }
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()


def _migrate_audit_integrity(conn: sqlite3.Connection, force_rebuild: bool = False) -> None:
    additions = {
        "before_json": "TEXT NOT NULL DEFAULT '{}'",
        "after_json": "TEXT NOT NULL DEFAULT '{}'",
        "request_id": "TEXT NOT NULL DEFAULT ''",
        "client_ip": "TEXT NOT NULL DEFAULT ''",
        "user_agent": "TEXT NOT NULL DEFAULT ''",
        "request_method": "TEXT NOT NULL DEFAULT ''",
        "request_path": "TEXT NOT NULL DEFAULT ''",
        "result": "TEXT NOT NULL DEFAULT 'success'",
        "error_code": "TEXT NOT NULL DEFAULT ''",
        "previous_hash": "TEXT NOT NULL DEFAULT ''",
        "entry_hash": "TEXT NOT NULL DEFAULT ''",
        "chain_version": "INTEGER NOT NULL DEFAULT 1",
    }
    columns = {row[1] for row in conn.execute("PRAGMA table_info(audit_logs)").fetchall()}
    for column, declaration in additions.items():
        if column not in columns:
            conn.execute("ALTER TABLE audit_logs ADD COLUMN {} {}".format(column, declaration))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS audit_chain_heads (
               project_id TEXT PRIMARY KEY,
               last_audit_id INTEGER NOT NULL DEFAULT 0,
               last_hash TEXT NOT NULL DEFAULT '',
               updated_at TEXT NOT NULL
           )"""
    )
    version = "2026.08.01.audit-integrity-v1"
    migrated = conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,)).fetchone() is not None
    if migrated and not force_rebuild:
        return

    conn.execute("DELETE FROM audit_chain_heads")
    projects = conn.execute("SELECT DISTINCT project_id FROM audit_logs ORDER BY project_id").fetchall()
    for project_row in projects:
        selected_project_id = str(project_row[0])
        previous_hash = ""
        last_audit_id = 0
        records = rows_to_dict(conn.execute(
            "SELECT * FROM audit_logs WHERE project_id = ? ORDER BY id", (selected_project_id,)
        ).fetchall())
        for record in records:
            try:
                details = json.loads(record.get("details_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                details = {"legacy_raw": str(record.get("details_json") or "")}
            if not isinstance(details, dict):
                details = {"value": details}
            details_json = _stable_json(details)
            before_json, after_json = _audit_change_summaries(details)
            record.update({
                "details_json": details_json,
                "before_json": before_json,
                "after_json": after_json,
                "previous_hash": previous_hash,
                "chain_version": 1,
            })
            entry_hash = _audit_entry_hash(record)
            conn.execute(
                """UPDATE audit_logs
                   SET details_json = ?, before_json = ?, after_json = ?, previous_hash = ?, entry_hash = ?, chain_version = 1
                   WHERE id = ?""",
                (details_json, before_json, after_json, previous_hash, entry_hash, record["id"]),
            )
            previous_hash = entry_hash
            last_audit_id = int(record["id"])
        conn.execute(
            "INSERT INTO audit_chain_heads (project_id,last_audit_id,last_hash,updated_at) VALUES (?,?,?,?)",
            (selected_project_id, last_audit_id, previous_hash, now_iso()),
        )
    if not migrated:
        conn.execute("INSERT INTO schema_migrations (version,applied_at) VALUES (?,?)", (version, now_iso()))


def verify_audit_integrity(conn: sqlite3.Connection, project_id: str) -> Dict[str, Any]:
    records = rows_to_dict(conn.execute(
        "SELECT * FROM audit_logs WHERE project_id = ? ORDER BY id", (project_id,)
    ).fetchall())
    verified_at = now_iso()
    if not records:
        return {
            "status": "empty", "checked_entries": 0, "first_id": None, "last_id": None,
            "head_hash": "", "broken_at": None, "reason": "no_entries", "verified_at": verified_at,
        }
    previous_hash = ""
    for index, record in enumerate(records):
        if str(record.get("previous_hash") or "") != previous_hash:
            return {
                "status": "broken", "checked_entries": index, "first_id": records[0]["id"],
                "last_id": records[-1]["id"], "head_hash": previous_hash, "broken_at": record["id"],
                "reason": "previous_hash_mismatch", "verified_at": verified_at,
            }
        expected_hash = _audit_entry_hash(record)
        if str(record.get("entry_hash") or "") != expected_hash:
            return {
                "status": "broken", "checked_entries": index, "first_id": records[0]["id"],
                "last_id": records[-1]["id"], "head_hash": previous_hash, "broken_at": record["id"],
                "reason": "entry_hash_mismatch", "verified_at": verified_at,
            }
        previous_hash = expected_hash
    head = conn.execute(
        "SELECT last_audit_id,last_hash FROM audit_chain_heads WHERE project_id = ?", (project_id,)
    ).fetchone()
    if not head or int(head["last_audit_id"] or 0) != int(records[-1]["id"]) or str(head["last_hash"] or "") != previous_hash:
        return {
            "status": "broken", "checked_entries": len(records), "first_id": records[0]["id"],
            "last_id": records[-1]["id"], "head_hash": previous_hash, "broken_at": records[-1]["id"],
            "reason": "head_mismatch", "verified_at": verified_at,
        }
    return {
        "status": "verified", "checked_entries": len(records), "first_id": records[0]["id"],
        "last_id": records[-1]["id"], "head_hash": previous_hash, "broken_at": None,
        "reason": "", "verified_at": verified_at,
    }


def audit(
    conn: sqlite3.Connection,
    action: str,
    entity_type: str,
    entity_id: str,
    details: Optional[Dict[str, Any]] = None,
    actor: Optional[str] = None,
    *,
    result: Optional[str] = None,
    error_code: str = "",
    before: Any = None,
    after: Any = None,
) -> None:
    project_id = CURRENT_PROJECT.get()
    context = CURRENT_AUDIT_CONTEXT.get() or {}
    details_value = details or {}
    details_json = _stable_json(details_value)
    before_json, after_json = _audit_change_summaries(details_value, before, after)
    normalized_result = result or ("failure" if action.endswith(("_failed", "_blocked")) else "success")
    normalized_error_code = error_code or str(details_value.get("error_code") or details_value.get("code") or "")
    if normalized_result == "failure" and not normalized_error_code:
        normalized_error_code = "operation_failed"
    request_id = str(context.get("request_id") or "AUD-{}".format(secrets.token_hex(12).upper()))
    created_at = now_iso()

    # This write acquires SQLite's transaction write lock before the chain head is read.
    conn.execute(
        """INSERT INTO audit_chain_heads (project_id,last_audit_id,last_hash,updated_at)
           VALUES (?,0,'',?) ON CONFLICT(project_id) DO NOTHING""",
        (project_id, created_at),
    )
    head = conn.execute(
        "SELECT last_hash FROM audit_chain_heads WHERE project_id = ?", (project_id,)
    ).fetchone()
    previous_hash = str(head["last_hash"] or "") if head else ""
    cursor = conn.execute(
        """INSERT INTO audit_logs
           (project_id,actor,action,entity_type,entity_id,details_json,before_json,after_json,
            request_id,client_ip,user_agent,request_method,request_path,result,error_code,
            previous_hash,entry_hash,chain_version,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
        (
            project_id, actor or CURRENT_ACTOR.get(), action, entity_type, entity_id,
            details_json, before_json, after_json, request_id, str(context.get("client_ip") or ""),
            str(context.get("user_agent") or "")[:500], str(context.get("request_method") or ""),
            str(context.get("request_path") or "")[:1000], normalized_result, normalized_error_code,
            previous_hash, "", created_at,
        ),
    )
    audit_id = int(cursor.lastrowid)
    record = {
        "id": audit_id, "project_id": project_id, "actor": actor or CURRENT_ACTOR.get(),
        "action": action, "entity_type": entity_type, "entity_id": entity_id,
        "details_json": details_json, "before_json": before_json, "after_json": after_json,
        "request_id": request_id, "client_ip": str(context.get("client_ip") or ""),
        "user_agent": str(context.get("user_agent") or "")[:500],
        "request_method": str(context.get("request_method") or ""),
        "request_path": str(context.get("request_path") or "")[:1000],
        "result": normalized_result, "error_code": normalized_error_code,
        "previous_hash": previous_hash, "chain_version": 1, "created_at": created_at,
    }
    entry_hash = _audit_entry_hash(record)
    conn.execute("UPDATE audit_logs SET entry_hash = ? WHERE id = ?", (entry_hash, audit_id))
    conn.execute(
        "UPDATE audit_chain_heads SET last_audit_id = ?, last_hash = ?, updated_at = ? WHERE project_id = ?",
        (audit_id, entry_hash, created_at, project_id),
    )


def _migrate_project_scope(conn: sqlite3.Connection) -> None:
    """Add project scoping to databases created before v0.3 without dropping user data."""
    scoped_tables = [
        "video_devices", "cameras", "gb_play_sessions", "gb_acceptance_runs", "capture_policies", "datasets", "models", "training_jobs",
        "workflows", "alarm_tasks", "deployments", "events", "event_attachments", "event_occurrences", "evaluations", "evaluation_samples", "resources", "integrations", "gb_platforms", "release_approvals", "export_requests", "notifications", "notification_channels", "notification_deliveries", "work_order_connectors", "work_order_syncs", "on_call_shifts",
        "audit_logs", "resource_telemetry_snapshots",
    ]
    for table in scoped_tables:
        columns = {row[1] for row in conn.execute("PRAGMA table_info({})".format(table)).fetchall()}
        if "project_id" not in columns:
            conn.execute(
                "ALTER TABLE {} ADD COLUMN project_id TEXT NOT NULL DEFAULT '{}'".format(table, DEFAULT_PROJECT_ID)
            )
    for table in scoped_tables:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_{}_project ON {}(project_id)".format(table, table))
    workflow_run_columns = {row[1] for row in conn.execute("PRAGMA table_info(workflow_runs)").fetchall()}
    workflow_run_additions = {
        "project_id": "TEXT NOT NULL DEFAULT 'PRJ-CVOPS'",
        "task_id": "TEXT NOT NULL DEFAULT ''",
        "idempotency_key": "TEXT NOT NULL DEFAULT ''",
        "task_trigger": "TEXT NOT NULL DEFAULT ''",
        "retry_group_key": "TEXT NOT NULL DEFAULT ''",
        "attempt_number": "INTEGER NOT NULL DEFAULT 1",
        "attempt_limit": "INTEGER NOT NULL DEFAULT 1",
        "is_final_attempt": "INTEGER NOT NULL DEFAULT 1",
        "execution_mode": "TEXT NOT NULL DEFAULT 'dry_run'",
        "duration_ms": "INTEGER NOT NULL DEFAULT 0",
        "definition_snapshot_json": "TEXT NOT NULL DEFAULT '{}'",
        "summary_json": "TEXT NOT NULL DEFAULT '{}'",
        "error": "TEXT NOT NULL DEFAULT ''",
    }
    for column, declaration in workflow_run_additions.items():
        if column not in workflow_run_columns:
            conn.execute("ALTER TABLE workflow_runs ADD COLUMN {} {}".format(column, declaration))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_workflow_runs_project ON workflow_runs(project_id, workflow_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_workflow_runs_task ON workflow_runs(project_id, task_id, started_at)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_workflow_runs_task_idempotency ON workflow_runs(project_id, task_id, idempotency_key) WHERE task_id != '' AND idempotency_key != ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_workflow_runs_retry_group ON workflow_runs(project_id, task_id, retry_group_key, attempt_number)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_workflow_runs_retry_final ON workflow_runs(project_id, task_id, retry_group_key) WHERE task_id != '' AND retry_group_key != '' AND is_final_attempt = 1")
    alarm_task_columns = {row[1] for row in conn.execute("PRAGMA table_info(alarm_tasks)").fetchall()}
    alarm_task_additions = {
        "next_run_at": "TEXT",
        "lease_owner": "TEXT NOT NULL DEFAULT ''",
        "lease_expires_at": "TEXT",
        "last_run_status": "TEXT NOT NULL DEFAULT ''",
        "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
        "last_duration_ms": "INTEGER NOT NULL DEFAULT 0",
        "circuit_state": "TEXT NOT NULL DEFAULT 'closed'",
        "circuit_open_until": "TEXT",
        "circuit_reason": "TEXT NOT NULL DEFAULT ''",
        "total_runs": "INTEGER NOT NULL DEFAULT 0",
        "successful_runs": "INTEGER NOT NULL DEFAULT 0",
        "failed_runs": "INTEGER NOT NULL DEFAULT 0",
        "last_success_at": "TEXT",
        "last_failure_at": "TEXT",
    }
    for column, declaration in alarm_task_additions.items():
        if column not in alarm_task_columns:
            try:
                conn.execute("ALTER TABLE alarm_tasks ADD COLUMN {} {}".format(column, declaration))
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
    model_columns = {row[1] for row in conn.execute("PRAGMA table_info(models)").fetchall()}
    model_additions = {
        "family_id": "TEXT NOT NULL DEFAULT ''",
        "model_card_json": "TEXT NOT NULL DEFAULT '{}'",
        "input_schema_json": "TEXT NOT NULL DEFAULT '{}'",
        "output_schema_json": "TEXT NOT NULL DEFAULT '{}'",
        "runtime_json": "TEXT NOT NULL DEFAULT '{}'",
        "lineage_json": "TEXT NOT NULL DEFAULT '{}'",
        "deleted_at": "TEXT",
    }
    for column, declaration in model_additions.items():
        if column not in model_columns:
            conn.execute("ALTER TABLE models ADD COLUMN {} {}".format(column, declaration))
    _backfill_model_families(conn)
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_models_family_version ON models(family_id, version) WHERE deleted_at IS NULL")
    integration_columns = {row[1] for row in conn.execute("PRAGMA table_info(integrations)").fetchall()}
    if "latency_ms" not in integration_columns:
        conn.execute("ALTER TABLE integrations ADD COLUMN latency_ms REAL")
    if "last_error" not in integration_columns:
        conn.execute("ALTER TABLE integrations ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
    conn.execute("UPDATE integrations SET status = '未测试', last_tested_at = NULL WHERE status = '已连接' AND latency_ms IS NULL AND last_error = ''")
    training_columns = {row[1] for row in conn.execute("PRAGMA table_info(training_jobs)").fetchall()}
    training_additions = {
        "model_id": "TEXT NOT NULL DEFAULT ''",
        "dataset_id": "TEXT NOT NULL DEFAULT ''",
        "integration_id": "TEXT NOT NULL DEFAULT ''",
        "executor": "TEXT NOT NULL DEFAULT '本地记录'",
        "external_id": "TEXT NOT NULL DEFAULT ''",
        "run_url": "TEXT NOT NULL DEFAULT ''",
        "metrics_json": "TEXT NOT NULL DEFAULT '{}'",
        "artifacts_json": "TEXT NOT NULL DEFAULT '[]'",
        "error": "TEXT NOT NULL DEFAULT ''",
        "created_by": "TEXT NOT NULL DEFAULT ''",
        "started_at": "TEXT",
        "completed_at": "TEXT",
    }
    for column, declaration in training_additions.items():
        if column not in training_columns:
            conn.execute("ALTER TABLE training_jobs ADD COLUMN {} {}".format(column, declaration))
    evaluation_columns = {row[1] for row in conn.execute("PRAGMA table_info(evaluations)").fetchall()}
    evaluation_additions = {
        "progress": "INTEGER NOT NULL DEFAULT 0",
        "phase": "TEXT NOT NULL DEFAULT '等待启动'",
        "error": "TEXT NOT NULL DEFAULT ''",
        "config_json": "TEXT NOT NULL DEFAULT '{}'",
        "created_by": "TEXT NOT NULL DEFAULT ''",
        "started_at": "TEXT",
        "completed_at": "TEXT",
        "data_origin": "TEXT NOT NULL DEFAULT 'real'",
    }
    for column, declaration in evaluation_additions.items():
        if column not in evaluation_columns:
            conn.execute("ALTER TABLE evaluations ADD COLUMN {} {}".format(column, declaration))
    evaluation_sample_columns = {row[1] for row in conn.execute("PRAGMA table_info(evaluation_samples)").fetchall()}
    evaluation_sample_additions = {
        "feedback_dataset_id": "TEXT NOT NULL DEFAULT ''",
        "feedback_dataset_version": "INTEGER NOT NULL DEFAULT 0",
        "feedback_sample_id": "TEXT NOT NULL DEFAULT ''",
        "feedback_at": "TEXT",
        "feedback_by": "TEXT NOT NULL DEFAULT ''",
    }
    for column, declaration in evaluation_sample_additions.items():
        if column not in evaluation_sample_columns:
            conn.execute("ALTER TABLE evaluation_samples ADD COLUMN {} {}".format(column, declaration))
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_evaluation_samples_failure ON evaluation_samples(project_id, evaluation_id, model_role, false_positives, false_negatives, status)"
    )
    conn.execute("DROP INDEX IF EXISTS idx_evaluation_samples_feedback")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_evaluation_samples_feedback ON evaluation_samples(project_id, evaluation_id, feedback_sample_id) WHERE feedback_sample_id != ''"
    )
    demo_report = json.dumps({
        "schema_version": 1,
        "execution_mode": "demo",
        "data_origin": "demo",
        "gate_summary": {"release_eligible": False, "required_passed": False},
        "notice": "演示样例，未执行真实推理",
    }, ensure_ascii=False)
    conn.execute(
        """UPDATE evaluations SET data_origin = 'demo', status = '演示结果', progress = 100,
                  phase = '演示数据（非真实执行）', report_json = ?, error = ''
           WHERE id IN ('EVAL-0042','EVAL-0041','EVAL-0039','EVAL-0038')
             AND (data_origin = 'real' OR data_origin = 'demo')""",
        (demo_report,),
    )
    conn.execute("UPDATE release_approvals SET status = '演示记录', review_note = '演示评测不可用于生产审批', updated_at = ? WHERE id = 'APR-0001' AND evaluation_id = 'EVAL-0041' AND status = '待审批'", (now_iso(),))
    conn.execute("UPDATE models SET status = '已注册', updated_at = ? WHERE id = 'MODEL-0245' AND status = '待审批'", (now_iso(),))
    deployment_columns = {row[1] for row in conn.execute("PRAGMA table_info(deployments)").fetchall()}
    deployment_additions = {
        "model_id": "TEXT NOT NULL DEFAULT ''",
        "workflow_id": "TEXT NOT NULL DEFAULT ''",
        "integration_id": "TEXT NOT NULL DEFAULT ''",
        "runtime": "TEXT NOT NULL DEFAULT '历史记录'",
        "external_name": "TEXT NOT NULL DEFAULT ''",
        "service_name": "TEXT NOT NULL DEFAULT ''",
        "canary_name": "TEXT NOT NULL DEFAULT ''",
        "namespace": "TEXT NOT NULL DEFAULT ''",
        "endpoint": "TEXT NOT NULL DEFAULT ''",
        "desired_replicas": "INTEGER NOT NULL DEFAULT 0",
        "ready_replicas": "INTEGER NOT NULL DEFAULT 0",
        "available_replicas": "INTEGER NOT NULL DEFAULT 0",
        "canary_percent": "INTEGER NOT NULL DEFAULT 0",
        "p95_latency_ms": "REAL NOT NULL DEFAULT 0",
        "backlog": "INTEGER NOT NULL DEFAULT 0",
        "health_json": "TEXT NOT NULL DEFAULT '{}'",
        "alerts_json": "TEXT NOT NULL DEFAULT '[]'",
        "config_json": "TEXT NOT NULL DEFAULT '{}'",
        "previous_snapshot_json": "TEXT NOT NULL DEFAULT '{}'",
        "error": "TEXT NOT NULL DEFAULT ''",
        "created_by": "TEXT NOT NULL DEFAULT ''",
    }
    for column, declaration in deployment_additions.items():
        if column not in deployment_columns:
            conn.execute("ALTER TABLE deployments ADD COLUMN {} {}".format(column, declaration))
    event_columns = {row[1] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
    event_additions = {
        "model_id": "TEXT NOT NULL DEFAULT ''",
        "assignee": "TEXT NOT NULL DEFAULT ''",
        "assignee_user_id": "TEXT NOT NULL DEFAULT ''",
        "assignee_team": "TEXT NOT NULL DEFAULT ''",
        "on_call_shift_id": "TEXT NOT NULL DEFAULT ''",
        "dispatch_note": "TEXT NOT NULL DEFAULT ''",
        "resolution_note": "TEXT NOT NULL DEFAULT ''",
        "review_note": "TEXT NOT NULL DEFAULT ''",
        "dispatched_at": "TEXT",
        "dispatch_deadline_at": "TEXT",
        "acceptance_note": "TEXT NOT NULL DEFAULT ''",
        "accepted_at": "TEXT",
        "acceptance_deadline_at": "TEXT",
        "arrival_note": "TEXT NOT NULL DEFAULT ''",
        "arrived_at": "TEXT",
        "resolved_at": "TEXT",
        "resolution_deadline_at": "TEXT",
        "review_deadline_at": "TEXT",
        "reviewed_at": "TEXT",
        "reviewer_id": "TEXT NOT NULL DEFAULT ''",
        "reviewer": "TEXT NOT NULL DEFAULT ''",
        "escalation_level": "INTEGER NOT NULL DEFAULT 0",
        "escalated_at": "TEXT",
        "closed_at": "TEXT",
        "incident_key": "TEXT NOT NULL DEFAULT ''",
        "occurrence_count": "INTEGER NOT NULL DEFAULT 1",
        "first_detected_at": "TEXT",
        "last_detected_at": "TEXT",
        "last_run_id": "TEXT NOT NULL DEFAULT ''",
        "task_id": "TEXT NOT NULL DEFAULT ''",
        "signal_state": "TEXT NOT NULL DEFAULT 'active'",
        "suppression_state": "TEXT NOT NULL DEFAULT 'normal'",
        "suppression_reason": "TEXT NOT NULL DEFAULT ''",
        "suppressed_at": "TEXT",
        "sla_deadline_at": "TEXT",
        "acknowledged_at": "TEXT",
        "recovered_at": "TEXT",
        "merged_into_event_id": "TEXT REFERENCES events(id)",
        "migration_run_id": "TEXT NOT NULL DEFAULT ''",
    }
    for column, declaration in event_additions.items():
        if column not in event_columns:
            try:
                conn.execute("ALTER TABLE events ADD COLUMN {} {}".format(column, declaration))
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
    conn.execute(
        "UPDATE events SET first_detected_at = COALESCE(first_detected_at, detected_at), last_detected_at = COALESCE(last_detected_at, detected_at)"
    )
    occurrence_columns = {row[1] for row in conn.execute("PRAGMA table_info(event_occurrences)").fetchall()}
    occurrence_additions = {
        "model_id": "TEXT NOT NULL DEFAULT ''",
        "task_id": "TEXT NOT NULL DEFAULT ''",
        "suppression_state": "TEXT NOT NULL DEFAULT 'normal'",
        "suppression_reason": "TEXT NOT NULL DEFAULT ''",
        "source_event_id": "TEXT NOT NULL DEFAULT ''",
        "source_event_state": "TEXT NOT NULL DEFAULT ''",
    }
    for column, declaration in occurrence_additions.items():
        if column not in occurrence_columns:
            conn.execute("ALTER TABLE event_occurrences ADD COLUMN {} {}".format(column, declaration))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alarm_tasks_due ON alarm_tasks(project_id, status, next_run_at, lease_expires_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alarm_tasks_circuit ON alarm_tasks(project_id, circuit_state, circuit_open_until)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_incident ON events(project_id, incident_key, state, last_detected_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_model ON events(project_id, model_id, detected_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_runtime ON events(project_id, task_id, signal_state, suppression_state, sla_deadline_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_operation_sla ON events(project_id, state, dispatch_deadline_at, resolution_deadline_at, review_deadline_at, escalation_level)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_canonical ON events(project_id, merged_into_event_id, detected_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_event_occurrences_rules ON event_occurrences(project_id, task_id, detected_at, suppression_state)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_event_occurrences_model ON event_occurrences(project_id, model_id, detected_at)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_event_occurrences_source_event ON event_occurrences(source_event_id) WHERE source_event_id != ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_event_attachments_event ON event_attachments(project_id, event_id, created_at)")
    _backfill_dataset_versions(conn)
    capture_run_columns = {row[1] for row in conn.execute("PRAGMA table_info(capture_runs)").fetchall()}
    if "execution_mode" not in capture_run_columns:
        conn.execute("ALTER TABLE capture_runs ADD COLUMN execution_mode TEXT NOT NULL DEFAULT 'estimate'")
    if "config_hash" not in capture_run_columns:
        conn.execute("ALTER TABLE capture_runs ADD COLUMN config_hash TEXT NOT NULL DEFAULT ''")
    _backfill_capture_policy_versions(conn)


def _migrate_video_devices(conn: sqlite3.Connection) -> None:
    camera_columns = {row[1] for row in conn.execute("PRAGMA table_info(cameras)").fetchall()}
    camera_additions = {
        "device_id": "TEXT NOT NULL DEFAULT ''",
        "gb_platform_id": "TEXT NOT NULL DEFAULT ''",
        "device_code": "TEXT NOT NULL DEFAULT ''",
        "channel_code": "TEXT NOT NULL DEFAULT ''",
    }
    for column, declaration in camera_additions.items():
        if column not in camera_columns:
            conn.execute("ALTER TABLE cameras ADD COLUMN {} {}".format(column, declaration))
    stream_columns = {row[1] for row in conn.execute("PRAGMA table_info(camera_stream_states)").fetchall()}
    stream_additions = {
        "session_id": "TEXT NOT NULL DEFAULT ''",
        "playback_mode": "TEXT NOT NULL DEFAULT 'stopped'",
        "gateway_stream_id": "TEXT NOT NULL DEFAULT ''",
        "requested_at": "TEXT",
        "stall_count": "INTEGER NOT NULL DEFAULT 0",
        "last_frame_gap_ms": "REAL NOT NULL DEFAULT 0",
        "first_frame_latency_ms": "REAL NOT NULL DEFAULT 0",
        "last_stall_at": "TEXT",
    }
    for column, declaration in stream_additions.items():
        if column not in stream_columns:
            conn.execute("ALTER TABLE camera_stream_states ADD COLUMN {} {}".format(column, declaration))
    timestamp = now_iso()
    cameras = conn.execute("SELECT * FROM cameras WHERE device_id = '' OR device_code = '' OR channel_code = ''").fetchall()
    for camera in cameras:
        device_id = "DEV-{}".format(str(camera["id"]).replace("CAM-", "")[:16])
        device_code = str(camera["device_code"] or camera["id"])
        channel_code = str(camera["channel_code"] or camera["id"])
        conn.execute(
            """INSERT OR IGNORE INTO video_devices
               (id,project_id,gb_platform_id,device_code,name,device_type,status,config_json,created_at,updated_at)
               VALUES (?,?,?,?,?,'单通道设备',?,'{"auto_created":true}',?,?)""",
            (device_id, camera["project_id"], camera["gb_platform_id"] or "", device_code, camera["name"], camera["status"], timestamp, timestamp),
        )
        conn.execute(
            "UPDATE cameras SET device_id = ?, device_code = ?, channel_code = ? WHERE id = ?",
            (device_id, device_code, channel_code, camera["id"]),
        )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_video_devices_code ON video_devices(project_id, device_code)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_video_devices_platform ON video_devices(project_id, gb_platform_id, status)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_camera_channel_code ON cameras(project_id, channel_code) WHERE channel_code != ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cameras_device ON cameras(project_id, device_id, device_code)")


def _migrate_gb_runtime(conn: sqlite3.Connection) -> None:
    platform_columns = {row[1] for row in conn.execute("PRAGMA table_info(gb_platforms)").fetchall()}
    platform_additions = {
        "gateway_state": "TEXT NOT NULL DEFAULT 'unknown'",
        "gateway_checked_at": "TEXT",
        "registration_state": "TEXT NOT NULL DEFAULT 'unregistered'",
        "heartbeat_state": "TEXT NOT NULL DEFAULT 'unknown'",
        "heartbeat_deadline_at": "TEXT",
        "catalog_state": "TEXT NOT NULL DEFAULT 'never_synced'",
        "catalog_synced_at": "TEXT",
        "catalog_error": "TEXT NOT NULL DEFAULT ''",
    }
    for column, declaration in platform_additions.items():
        if column not in platform_columns:
            conn.execute("ALTER TABLE gb_platforms ADD COLUMN {} {}".format(column, declaration))
    legacy_platforms = conn.execute(
        """SELECT id,registered_at,last_heartbeat_at,heartbeat_interval,registration_state,
                  heartbeat_state,heartbeat_deadline_at FROM gb_platforms"""
    ).fetchall()
    for row in legacy_platforms:
        registration_state = row["registration_state"]
        heartbeat_state = row["heartbeat_state"]
        heartbeat_deadline = row["heartbeat_deadline_at"]
        if row["registered_at"] and registration_state == "unregistered":
            registration_state = "registered"
        if row["last_heartbeat_at"] and heartbeat_state == "unknown":
            heartbeat_state = "healthy"
        if row["last_heartbeat_at"] and not heartbeat_deadline:
            try:
                heartbeat_deadline = (
                    datetime.fromisoformat(str(row["last_heartbeat_at"]).replace("Z", "+00:00"))
                    + timedelta(seconds=max(15, int(row["heartbeat_interval"] or 60) * 3))
                ).isoformat(timespec="seconds")
            except ValueError:
                heartbeat_deadline = None
        conn.execute(
            "UPDATE gb_platforms SET registration_state = ?, heartbeat_state = ?, heartbeat_deadline_at = ? WHERE id = ?",
            (registration_state, heartbeat_state, heartbeat_deadline, row["id"]),
        )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS gb_play_sessions (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            camera_id TEXT NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
            gb_platform_id TEXT NOT NULL REFERENCES gb_platforms(id) ON DELETE CASCADE,
            device_code TEXT NOT NULL DEFAULT '',
            channel_code TEXT NOT NULL DEFAULT '',
            gateway_stream_id TEXT NOT NULL DEFAULT '',
            source_uri TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'invite_requested',
            invite_requested_at TEXT NOT NULL,
            invite_succeeded_at TEXT,
            rtp_first_packet_at TEXT,
            decode_first_frame_at TEXT,
            last_activity_at TEXT,
            session_ttl_seconds INTEGER NOT NULL DEFAULT 120,
            expires_at TEXT NOT NULL,
            stopped_at TEXT,
            stop_reason TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            rtp_port INTEGER NOT NULL DEFAULT 0,
            port_released INTEGER NOT NULL DEFAULT 0,
            gateway_result_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_gb_play_sessions_active ON gb_play_sessions(project_id, state, expires_at);
        CREATE INDEX IF NOT EXISTS idx_gb_play_sessions_camera ON gb_play_sessions(project_id, camera_id, created_at);
        """
    )


def _migrate_gb_acceptance_runs(conn: sqlite3.Connection) -> None:
    """Allow gateway-level failures to retain evidence before a camera is selected."""
    columns = {
        str(row[1]): row
        for row in conn.execute("PRAGMA table_info(gb_acceptance_runs)").fetchall()
    }
    camera_column = columns.get("camera_id")
    if not camera_column or not int(camera_column[3]):
        return
    conn.executescript(
        """
        BEGIN IMMEDIATE;
        DROP TABLE IF EXISTS gb_acceptance_runs_migrated;
        CREATE TABLE gb_acceptance_runs_migrated (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            gb_platform_id TEXT NOT NULL REFERENCES gb_platforms(id),
            camera_id TEXT REFERENCES cameras(id),
            status TEXT NOT NULL DEFAULT '执行中',
            technical_passed INTEGER NOT NULL DEFAULT 0,
            production_accepted INTEGER NOT NULL DEFAULT 0,
            steps_json TEXT NOT NULL DEFAULT '[]',
            evidence_json TEXT NOT NULL DEFAULT '{}',
            external_operator TEXT NOT NULL DEFAULT '',
            external_ticket TEXT NOT NULL DEFAULT '',
            external_catalog_confirmed INTEGER NOT NULL DEFAULT 0,
            external_playback_confirmed INTEGER NOT NULL DEFAULT 0,
            external_note TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL,
            completed_at TEXT,
            confirmed_at TEXT,
            confirmed_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO gb_acceptance_runs_migrated (
            id,project_id,gb_platform_id,camera_id,status,technical_passed,production_accepted,
            steps_json,evidence_json,external_operator,external_ticket,external_catalog_confirmed,
            external_playback_confirmed,external_note,error,created_by,started_at,completed_at,
            confirmed_at,confirmed_by,created_at,updated_at
        )
        SELECT
            id,project_id,gb_platform_id,NULLIF(camera_id,''),status,technical_passed,production_accepted,
            steps_json,evidence_json,external_operator,external_ticket,external_catalog_confirmed,
            external_playback_confirmed,external_note,error,created_by,started_at,completed_at,
            confirmed_at,confirmed_by,created_at,updated_at
        FROM gb_acceptance_runs;
        DROP TABLE gb_acceptance_runs;
        ALTER TABLE gb_acceptance_runs_migrated RENAME TO gb_acceptance_runs;
        CREATE INDEX idx_gb_acceptance_platform ON gb_acceptance_runs(project_id, gb_platform_id, created_at);
        CREATE INDEX idx_gb_acceptance_status ON gb_acceptance_runs(project_id, production_accepted, technical_passed, created_at);
        CREATE INDEX idx_gb_acceptance_runs_project ON gb_acceptance_runs(project_id);
        COMMIT;
        """
    )


def _migrate_model_health(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(model_inference_runs)").fetchall()}
    additions = {
        "schema_valid": "INTEGER NOT NULL DEFAULT -1",
        "schema_errors_json": "TEXT NOT NULL DEFAULT '[]'",
    }
    for column, declaration in additions.items():
        if column not in columns:
            conn.execute("ALTER TABLE model_inference_runs ADD COLUMN {} {}".format(column, declaration))


def _backfill_model_families(conn: sqlite3.Connection) -> None:
    timestamp = now_iso()
    rows = conn.execute("SELECT * FROM models WHERE family_id = '' OR family_id IS NULL ORDER BY created_at").fetchall()
    for row in rows:
        existing = conn.execute(
            "SELECT id FROM model_families WHERE project_id = ? AND name = ?",
            (row["project_id"], row["name"]),
        ).fetchone()
        family_id = str(existing["id"]) if existing else "MF-{}".format(str(row["id"]).replace("MODEL-", "")[:12])
        if not existing:
            conn.execute(
                """INSERT OR IGNORE INTO model_families (id,project_id,name,type,owner,description,tags_json,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (family_id, row["project_id"], row["name"], row["type"], row["owner"], "从历史模型版本迁移", "[]", "启用", timestamp, timestamp),
            )
        conn.execute("UPDATE models SET family_id = ? WHERE id = ?", (family_id, row["id"]))


def _backfill_dataset_versions(conn: sqlite3.Connection) -> None:
    timestamp = now_iso()
    rows = conn.execute("SELECT * FROM datasets").fetchall()
    for row in rows:
        exists = conn.execute("SELECT 1 FROM dataset_versions WHERE dataset_id = ? AND version = ?", (row["id"], row["version"])).fetchone()
        if exists:
            continue
        conn.execute(
            """INSERT INTO dataset_versions (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (row["id"], row["project_id"], row["version"], row["status"], row["sample_count"], row["quality_score"], "", json.dumps({"migrated": True}, ensure_ascii=False), row["lineage_json"], "{}", 1, "历史数据迁移", timestamp),
        )


def _backfill_capture_policy_versions(conn: sqlite3.Connection) -> None:
    timestamp = now_iso()
    rows = conn.execute("SELECT * FROM capture_policies WHERE status IN ('已发布','已停用')").fetchall()
    for row in rows:
        exists = conn.execute("SELECT 1 FROM capture_policy_versions WHERE policy_id = ? AND version = ?", (row["id"], row["version"])).fetchone()
        if exists:
            continue
        snapshot = {
            "name": row["name"], "trigger_type": row["trigger_type"], "scope": row["scope"], "scope_count": row["scope_count"],
            "fps": row["fps"], "confidence_min": row["confidence_min"], "confidence_max": row["confidence_max"],
            "representative_rule": row["representative_rule"], "quality_filter": bool(row["quality_filter"]),
            "dedup": bool(row["dedup"]), "privacy_mask": bool(row["privacy_mask"]), "output_target": row["output_target"],
            "config": json.loads(row["config_json"] or "{}"),
        }
        snapshot_text = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        conn.execute(
            """INSERT INTO capture_policy_versions (policy_id,project_id,version,status,snapshot_json,config_hash,source_version,created_by,created_at,published_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (row["id"], row["project_id"], row["version"], row["status"], snapshot_text, hashlib.sha256(snapshot_text.encode("utf-8")).hexdigest(), None, "历史数据迁移", timestamp, timestamp),
        )
