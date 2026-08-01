import base64
import csv
import io
import json
import hashlib
import hmac
import math
import os
import secrets
import shutil
import socket
import sqlite3
import threading
import time
import urllib.error as urlerror
import urllib.request as urlrequest
import uuid
import zipfile
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, unquote, urlencode, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .db import (
    DEFAULT_PROJECT_ID,
    audit,
    connection,
    init_database,
    now_iso,
    parse_json_fields,
    reset_current_actor,
    reset_current_audit_context,
    reset_current_project,
    rows_to_dict,
    set_current_actor,
    set_current_audit_context,
    set_current_project,
    verify_audit_integrity,
)
from .disaster_recovery import (
    cleanup_sqlite_sidecars,
    create_database_backup,
    restore_database_drill,
    verify_database_backup,
)
from .asset_recovery import (
    MANAGED_ASSET_CATEGORIES,
    create_asset_backup,
    delete_asset_snapshot,
    restore_asset_backup_drill,
    validate_repository_target,
    verify_asset_backup,
)
from .resource_telemetry import ResourceTelemetryMonitor
from .schemas import (
    AlarmTaskAction,
    AlarmTaskAcceptanceRequest,
    AlarmTaskCapacityRequest,
    AlarmTaskCreate,
    AlarmTaskUpdate,
    AlgorithmState,
    ApprovalDecision,
    AssetRecoveryPolicyUpdate,
    AnnotationTaskCreate,
    AnnotationTaskSync,
    AnnotationTaskUpdate,
    CameraCreate,
    CameraUpdate,
    VideoDeviceCreate,
    VideoDeviceUpdate,
    GbPlatformCreate,
    GbPlatformUpdate,
    GbAcceptanceRunRequest,
    GbAcceptanceConfirmation,
    CapturePolicyCreate,
    CapturePreviewRequest,
    CapturePolicyRollback,
    CapturePolicyUpdate,
    CaptureRunRequest,
    DatasetArchiveImportConfirm,
    DatasetCountReconcileRequest,
    DatasetCreate,
    DatasetSampleAnnotationUpdate,
    DatasetSampleReviewRequest,
    DatasetUpdate,
    DatasetVersionRequest,
    DeploymentAction,
    DeploymentCreate,
    DeploymentUpdate,
    EvaluationCreate,
    EvaluationSampleFeedbackRequest,
    ExportDownloadRequest,
    ExportRequestCreate,
    ExportReviewDecision,
    EventBatchTransition,
    EventMigrationExecuteRequest,
    EventMigrationPreviewRequest,
    EventTransition,
    OnCallShiftCreate,
    OnCallShiftUpdate,
    JobAction,
    IntegrationCreate,
    IntegrationUpdate,
    LoginRequest,
    PasswordChangeRequest,
    MfaConfirmRequest,
    MfaDisableRequest,
    MfaVerifyRequest,
    ModelCreate,
    ModelAction,
    ModelConversionRequest,
    ModelFamilyCreate,
    ModelUpdate,
    ModelVersionCreate,
    NotificationChannelCreate,
    NotificationChannelUpdate,
    WorkOrderConnectorCreate,
    WorkOrderConnectorUpdate,
    ResourceCreate,
    ResourceUpdate,
    SettingUpdate,
    StorageCleanupExecuteRequest,
    StorageCleanupPreviewRequest,
    StorageDedupPreviewRequest,
    SecretCreate,
    SecretRotate,
    OidcCallbackRequest,
    OidcStartRequest,
    ProjectCreate,
    ProjectMemberUpsert,
    ProjectUpdate,
    TrainingJobCreate,
    UserCreate,
    UserUpdate,
    WorkflowSave,
    WorkflowCreate,
    WorkflowRollback,
    WorkflowRunRequest,
    WorkflowTestCasePayload,
    WorkspaceCreate,
)
from .security import (
    SecretCipher,
    generate_token,
    generate_totp_secret,
    hash_password,
    hash_token,
    is_expired,
    utc_iso_after,
    verify_password,
    verify_totp,
)
from .video_runtime import VideoRuntimeManager, is_local_file_source
from .gb_runtime import GbRuntimeMonitor, future_timestamp
from .inference import InferenceExecutionError, InferenceExecutor
from .workflow_runtime import WorkflowExecutionError, WorkflowExecutor
from .evaluation_runtime import EvaluationExecutionError, EvaluationExecutor, match_detection_outcome
from .annotation_runtime import AnnotationExecutionError, AnnotationExecutor
from .training_runtime import TrainingExecutionError, TrainingExecutor
from .local_training import LocalTrainingError, LocalTrainingManager, TrainingEnvironmentService, local_artifact_path
from .deployment_runtime import DeploymentExecutionError, DeploymentExecutor
from .dataset_import_routes import register_dataset_import_routes

from .storage_governance import (
    StorageGuardError,
    StorageMonitor,
    assert_write_allowed,
    build_cleanup_plan,
    build_workflow_dedup_plan,
    execute_cleanup_plan,
    execute_workflow_dedup_plan,
    storage_snapshot,
)
from .event_governance import (
    EventMigrationConflict,
    build_event_migration_plan,
    execute_event_migration_plan,
)


def make_id(prefix: str) -> str:
    return "{}-{}".format(prefix, uuid.uuid4().hex[:8].upper())


def canonical_export_csv(content: str) -> Tuple[bytes, List[str], int]:
    if "\x00" in content:
        raise HTTPException(status_code=422, detail="导出内容包含非法空字符")
    try:
        parsed_rows = list(csv.reader(io.StringIO(content.lstrip("\ufeff"), newline=""), strict=True))
    except csv.Error as reason:
        raise HTTPException(status_code=422, detail="导出内容不是有效CSV：{}".format(reason)) from reason
    rows = [row for row in parsed_rows if any(str(cell).strip() for cell in row)]
    if len(rows) < 2:
        raise HTTPException(status_code=422, detail="导出表格至少需要表头和一行数据")
    fields = [str(field).strip() for field in rows[0]]
    if not fields or any(not field for field in fields):
        raise HTTPException(status_code=422, detail="导出表头不能为空")
    if len(fields) > 80 or len(set(fields)) != len(fields):
        raise HTTPException(status_code=422, detail="导出字段不能超过80个且名称不能重复")
    if any(len(field) > 120 for field in fields):
        raise HTTPException(status_code=422, detail="导出字段名称过长")
    data_rows = rows[1:]
    if len(data_rows) > 10_000:
        raise HTTPException(status_code=422, detail="单次导出不能超过10000行")
    if any(len(row) != len(fields) for row in data_rows):
        raise HTTPException(status_code=422, detail="导出数据列数与表头不一致")

    def spreadsheet_safe(value: Any) -> str:
        text = str(value)
        return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text

    output = io.StringIO(newline="")
    writer = csv.writer(output, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(fields)
    writer.writerows([[spreadsheet_safe(cell) for cell in row] for row in data_rows])
    payload = ("\ufeff" + output.getvalue()).encode("utf-8")
    if len(payload) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="单次导出内容不能超过2MB")
    return payload, fields, len(data_rows)


def serialize_export_request(item: Dict[str, Any]) -> Dict[str, Any]:
    result = {key: value for key, value in item.items() if key not in {"content_blob", "download_token_hash"}}
    try:
        result["fields"] = json.loads(str(result.pop("fields_json", "[]")) or "[]")
    except (TypeError, json.JSONDecodeError):
        result["fields"] = []
    result["download_ready"] = result.get("status") == "已批准" and bool(result.get("expires_at")) and not is_expired(str(result.get("expires_at")))
    return result


def insert_user_notification(
    conn: sqlite3.Connection,
    selected_project_id: str,
    user_id: str,
    notification_type: str,
    title: str,
    message: str,
    severity: str,
    entity_type: str,
    entity_id: str,
    timestamp: Optional[str] = None,
) -> None:
    if not user_id:
        return
    notification_id = make_id("NTF")
    created_at = timestamp or now_iso()
    conn.execute(
        """INSERT INTO notifications
           (id,project_id,user_id,type,title,message,severity,entity_type,entity_id,read_at,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,NULL,?)""",
        (notification_id, selected_project_id, user_id, notification_type, title, message, severity, entity_type, entity_id, created_at),
    )
    enqueue_notification_deliveries(
        conn,
        selected_project_id,
        notification_id,
        user_id,
        notification_type,
        title,
        message,
        severity,
        entity_type,
        entity_id,
        created_at,
    )


NOTIFICATION_SEVERITY_RANK = {"信息": 0, "低": 1, "中": 2, "高": 3}
NOTIFICATION_PROVIDER_LABELS = {
    "wecom": "企业微信",
    "dingtalk": "钉钉",
    "feishu": "飞书",
    "webhook": "通用 Webhook",
}
NOTIFICATION_DELIVERY_LABELS = {
    "pending": "待投递",
    "sending": "投递中",
    "retrying": "等待重试",
    "delivered": "已送达",
    "failed": "投递失败",
    "cancelled": "已取消",
}


def normalize_notification_types(values: Any) -> List[str]:
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(str(value).strip()[:80] for value in values if str(value).strip()))[:30]


def parse_notification_channel(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    try:
        item["notification_types"] = normalize_notification_types(json.loads(item.pop("notification_types_json", "[]") or "[]"))
    except (TypeError, json.JSONDecodeError):
        item["notification_types"] = []
    try:
        item["config"] = json.loads(item.pop("config_json", "{}") or "{}")
    except (TypeError, json.JSONDecodeError):
        item["config"] = {}
    item["enabled"] = item.get("status") == "启用"
    item["provider_label"] = NOTIFICATION_PROVIDER_LABELS.get(str(item.get("provider", "")), str(item.get("provider", "")))
    item["has_webhook"] = bool(item.pop("secret_ref", ""))
    item.pop("deleted_at", None)
    return item


def parse_notification_delivery(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    item["status_label"] = NOTIFICATION_DELIVERY_LABELS.get(str(item.get("status", "")), str(item.get("status", "")))
    item["provider_label"] = NOTIFICATION_PROVIDER_LABELS.get(str(item.get("provider", "")), str(item.get("provider", "")))
    item["can_retry"] = item.get("status") in {"failed", "cancelled"}
    return item


def notification_channel_accepts(channel: Dict[str, Any], notification_type: str, severity: str) -> bool:
    if channel.get("status") != "启用" or channel.get("deleted_at"):
        return False
    if NOTIFICATION_SEVERITY_RANK.get(severity, 0) < NOTIFICATION_SEVERITY_RANK.get(str(channel.get("min_severity", "信息")), 0):
        return False
    try:
        accepted_types = normalize_notification_types(json.loads(channel.get("notification_types_json") or "[]"))
    except (TypeError, json.JSONDecodeError):
        accepted_types = []
    return not accepted_types or notification_type in accepted_types


def enqueue_notification_deliveries(
    conn: sqlite3.Connection,
    selected_project_id: str,
    notification_id: str,
    user_id: str,
    notification_type: str,
    title: str,
    message: str,
    severity: str,
    entity_type: str,
    entity_id: str,
    created_at: str,
) -> int:
    channels = rows_to_dict(conn.execute(
        "SELECT * FROM notification_channels WHERE project_id = ? AND status = '启用' AND deleted_at IS NULL",
        (selected_project_id,),
    ).fetchall())
    queued = 0
    for channel in channels:
        if not notification_channel_accepts(channel, notification_type, severity):
            continue
        conn.execute(
            """INSERT OR IGNORE INTO notification_deliveries
               (id,project_id,notification_id,channel_id,recipient_user_id,notification_type,title,message,severity,
                entity_type,entity_id,status,attempt_count,max_attempts,next_attempt_at,last_attempt_at,lease_owner,
                lease_expires_at,http_status,response_excerpt,error,sent_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',0,?,?,NULL,'',NULL,NULL,'','',NULL,?,?)""",
            (
                make_id("NTFD"), selected_project_id, notification_id, channel["id"], user_id,
                notification_type, title, message, severity, entity_type, entity_id,
                int(channel.get("max_attempts") or 3), created_at, created_at, created_at,
            ),
        )
        queued += 1
    return queued


def notification_webhook_payload(provider: str, delivery: Dict[str, Any]) -> Dict[str, Any]:
    severity = str(delivery.get("severity") or "信息")
    title = str(delivery.get("title") or "CV运营管理平台通知")
    message = str(delivery.get("message") or "")
    entity = "{} {}".format(delivery.get("entity_type") or "", delivery.get("entity_id") or "").strip()
    content = "【{}】{}\n{}".format(severity, title, message)
    if entity:
        content += "\n业务对象：{}".format(entity)
    if provider == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": content}}
    if provider == "dingtalk":
        return {"msgtype": "markdown", "markdown": {"title": title, "text": content}, "at": {"isAtAll": False}}
    if provider == "feishu":
        return {"msg_type": "text", "content": {"text": content}}
    return {
        "source": "cv-operations-platform",
        "delivery_id": delivery.get("id", ""),
        "notification": {
            "type": delivery.get("notification_type", ""), "title": title, "message": message,
            "severity": severity, "entity_type": delivery.get("entity_type", ""),
            "entity_id": delivery.get("entity_id", ""), "created_at": delivery.get("created_at", ""),
        },
    }


def notification_provider_response_ok(provider: str, payload: bytes) -> Tuple[bool, str]:
    excerpt = payload.decode("utf-8", errors="replace")[:1000]
    if not excerpt.strip() or provider == "webhook":
        return True, excerpt
    try:
        body = json.loads(excerpt)
    except json.JSONDecodeError:
        return True, excerpt
    if not isinstance(body, dict):
        return True, excerpt
    if provider in {"wecom", "dingtalk"} and "errcode" in body:
        return int(body.get("errcode") or 0) == 0, excerpt
    if provider == "feishu":
        code = body.get("code", body.get("StatusCode", 0))
        return int(code or 0) == 0, excerpt
    return True, excerpt


def deliver_notification_once(
    db_path: Path,
    cipher: SecretCipher,
    delivery_id: str,
    owner: str,
) -> Dict[str, Any]:
    timestamp = now_iso()
    lease_expires_at = (datetime.now().astimezone() + timedelta(seconds=30)).isoformat(timespec="seconds")
    with connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            """UPDATE notification_deliveries SET status = 'sending', lease_owner = ?, lease_expires_at = ?, updated_at = ?
               WHERE id = ? AND (
                 (status IN ('pending','retrying') AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                 OR (status = 'sending' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
               )""",
            (owner, lease_expires_at, timestamp, delivery_id, timestamp, timestamp),
        ).rowcount
        if claimed != 1:
            row = conn.execute(
                """SELECT d.*,c.name AS channel_name,c.provider,c.endpoint_masked,c.timeout_seconds
                   FROM notification_deliveries d JOIN notification_channels c ON c.id = d.channel_id WHERE d.id = ?""",
                (delivery_id,),
            ).fetchone()
            return parse_notification_delivery(dict(row)) if row else {"id": delivery_id, "status": "missing", "status_label": "不存在"}
        row = conn.execute(
            """SELECT d.*,c.name AS channel_name,c.provider,c.endpoint_masked,c.timeout_seconds,c.secret_ref,c.status AS channel_status,c.deleted_at
               FROM notification_deliveries d JOIN notification_channels c ON c.id = d.channel_id WHERE d.id = ?""",
            (delivery_id,),
        ).fetchone()
        delivery = dict(row) if row else {}
        secret = conn.execute(
            "SELECT encrypted_value,status,expires_at FROM secrets WHERE project_id = ? AND ref = ?",
            (delivery.get("project_id", ""), delivery.get("secret_ref", "")),
        ).fetchone()

    error = ""
    response_excerpt = ""
    http_status: Optional[int] = None
    if not delivery:
        return {"id": delivery_id, "status": "missing", "status_label": "不存在"}
    if delivery.get("channel_status") != "启用" or delivery.get("deleted_at"):
        error = "通知渠道已停用或删除"
    elif not secret or secret["status"] != "启用" or (secret["expires_at"] and is_expired(str(secret["expires_at"]))):
        error = "通知渠道凭据不存在、已停用或已过期"
    else:
        endpoint = cipher.decrypt(str(secret["encrypted_value"]))
        payload = json.dumps(notification_webhook_payload(str(delivery["provider"]), delivery), ensure_ascii=False).encode("utf-8")
        request = urlrequest.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "cvops-notification-delivery/1.0"},
            method="POST",
        )
        try:
            with urlrequest.urlopen(request, timeout=float(delivery.get("timeout_seconds") or 5)) as response:
                http_status = int(response.status)
                response_payload = response.read(4096)
                provider_ok, response_excerpt = notification_provider_response_ok(str(delivery["provider"]), response_payload)
                if not 200 <= http_status < 300:
                    error = "Webhook 返回 HTTP {}".format(http_status)
                elif not provider_ok:
                    error = "{}返回业务失败".format(NOTIFICATION_PROVIDER_LABELS.get(str(delivery["provider"]), "Webhook"))
        except urlerror.HTTPError as exc:
            http_status = int(exc.code)
            response_excerpt = exc.read(4096).decode("utf-8", errors="replace")[:1000]
            error = "Webhook 返回 HTTP {}".format(exc.code)
        except Exception as exc:
            error = str(exc)[:500]

    attempted_at = now_iso()
    attempt_count = int(delivery.get("attempt_count") or 0) + 1
    max_attempts = max(1, int(delivery.get("max_attempts") or 3))
    delivered = not error
    retrying = bool(error) and attempt_count < max_attempts and delivery.get("channel_status") == "启用" and not delivery.get("deleted_at")
    delays = [10, 30, 120, 300]
    next_attempt_at = (
        (datetime.now().astimezone() + timedelta(seconds=delays[min(attempt_count - 1, len(delays) - 1)])).isoformat(timespec="seconds")
        if retrying else None
    )
    final_status = "delivered" if delivered else "retrying" if retrying else "failed"
    with connection(db_path) as conn:
        project_token = set_current_project(str(delivery.get("project_id") or DEFAULT_PROJECT_ID))
        try:
            conn.execute(
                """UPDATE notification_deliveries SET status = ?,attempt_count = ?,next_attempt_at = ?,last_attempt_at = ?,
                   lease_owner = '',lease_expires_at = NULL,http_status = ?,response_excerpt = ?,error = ?,sent_at = ?,updated_at = ? WHERE id = ?""",
                (
                    final_status, attempt_count, next_attempt_at, attempted_at, http_status, response_excerpt,
                    error, attempted_at if delivered else None, attempted_at, delivery_id,
                ),
            )
            if delivery.get("notification_type") == "通道测试":
                conn.execute(
                    "UPDATE notification_channels SET last_tested_at = ?,last_test_status = ?,last_error = ?,updated_at = ? WHERE id = ?",
                    (attempted_at, final_status, error, attempted_at, delivery["channel_id"]),
                )
            audit(conn, "delivery_succeeded" if delivered else "delivery_retry_scheduled" if retrying else "delivery_failed", "notification_delivery", delivery_id, {
                "channel_id": delivery.get("channel_id"), "provider": delivery.get("provider"),
                "attempt_count": attempt_count, "max_attempts": max_attempts, "http_status": http_status,
                "next_attempt_at": next_attempt_at, "error": error,
            }, actor="通知投递器", result="success" if delivered else "failure", error_code="" if delivered else "notification_delivery_failed")
        finally:
            reset_current_project(project_token)
        row = conn.execute(
            """SELECT d.*,c.name AS channel_name,c.provider,c.endpoint_masked
               FROM notification_deliveries d JOIN notification_channels c ON c.id = d.channel_id WHERE d.id = ?""",
            (delivery_id,),
        ).fetchone()
    return parse_notification_delivery(dict(row))


WORK_ORDER_PROVIDER_LABELS = {"generic_rest": "通用 REST 工单"}
WORK_ORDER_OPERATION_LABELS = {
    "test": "连接测试",
    "create": "创建外部工单",
    "accept": "同步接单确认",
    "arrive": "同步到场反馈",
    "reassign": "同步重新派单",
    "resolve": "同步处置结果",
    "close": "同步复核闭环",
    "escalate": "同步 SLA 升级",
}
WORK_ORDER_SYNC_LABELS = {
    "pending": "待同步",
    "sending": "同步中",
    "retrying": "等待重试",
    "delivered": "已同步",
    "failed": "同步失败",
    "cancelled": "已取消",
}


def parse_work_order_connector(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    item["provider_label"] = WORK_ORDER_PROVIDER_LABELS.get(str(item.get("provider", "")), str(item.get("provider", "")))
    item["enabled"] = item.get("status") == "启用"
    item["has_credential"] = bool(item.pop("secret_ref", ""))
    item.pop("deleted_at", None)
    return item


def parse_work_order_sync(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    try:
        item["payload"] = json.loads(item.pop("payload_json", "{}") or "{}")
    except (TypeError, json.JSONDecodeError):
        item["payload"] = {}
    item["provider_label"] = WORK_ORDER_PROVIDER_LABELS.get(str(item.get("provider", "")), str(item.get("provider", "")))
    item["operation_label"] = WORK_ORDER_OPERATION_LABELS.get(str(item.get("operation", "")), str(item.get("operation", "")))
    item["status_label"] = WORK_ORDER_SYNC_LABELS.get(str(item.get("status", "")), str(item.get("status", "")))
    item["can_retry"] = item.get("status") in {"failed", "cancelled"}
    return item


def extract_json_field(value: Any, field_path: str) -> Any:
    current = value
    for part in [segment for segment in field_path.split(".") if segment]:
        if isinstance(current, dict):
            if part not in current:
                return None
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            if index >= len(current):
                return None
            current = current[index]
        else:
            return None
    return current


def work_order_payload(event: Dict[str, Any], operation: str, detail: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "source": "cv-operations-platform",
        "operation": operation,
        "operation_label": WORK_ORDER_OPERATION_LABELS.get(operation, operation),
        "internal_work_order_id": str(event.get("work_order_id") or ""),
        "event": {
            "id": str(event.get("id") or ""),
            "type": str(event.get("type") or ""),
            "level": str(event.get("level") or ""),
            "state": str(event.get("state") or ""),
            "place": str(event.get("place") or ""),
            "camera_id": str(event.get("camera_id") or ""),
            "confidence": event.get("confidence"),
            "detected_at": event.get("detected_at"),
            "evidence_uri": str(event.get("evidence_uri") or ""),
            "vlm_result": str(event.get("vlm_result") or ""),
        },
        "assignment": {
            "team": str(event.get("assignee_team") or ""),
            "assignee_id": str(event.get("assignee_user_id") or ""),
            "assignee": str(event.get("assignee") or ""),
            "dispatch_note": str(event.get("dispatch_note") or ""),
            "dispatched_at": event.get("dispatched_at"),
            "acceptance_note": str(event.get("acceptance_note") or ""),
            "accepted_at": event.get("accepted_at"),
            "arrival_note": str(event.get("arrival_note") or ""),
            "arrived_at": event.get("arrived_at"),
        },
        "resolution": {
            "note": str(event.get("resolution_note") or ""),
            "resolved_at": event.get("resolved_at"),
            "review_note": str(event.get("review_note") or ""),
            "reviewer_id": str(event.get("reviewer_id") or ""),
            "reviewer": str(event.get("reviewer") or ""),
            "reviewed_at": event.get("reviewed_at"),
            "closed_at": event.get("closed_at"),
        },
        "sla": {
            "dispatch_deadline_at": event.get("dispatch_deadline_at"),
            "acceptance_deadline_at": event.get("acceptance_deadline_at"),
            "resolution_deadline_at": event.get("resolution_deadline_at"),
            "review_deadline_at": event.get("review_deadline_at"),
            "escalation_level": int(event.get("escalation_level") or 0),
            "escalated_at": event.get("escalated_at"),
        },
        "detail": detail or {},
        "snapshot_at": now_iso(),
    }


def enqueue_work_order_syncs(
    conn: sqlite3.Connection,
    selected_project_id: str,
    event: Dict[str, Any],
    operation: str,
    operation_key_suffix: str = "",
    detail: Optional[Dict[str, Any]] = None,
    timestamp: Optional[str] = None,
) -> int:
    created_at = timestamp or now_iso()
    event_id = str(event.get("id") or "")
    internal_work_order_id = str(event.get("work_order_id") or "")
    suffix = operation_key_suffix or internal_work_order_id or created_at
    payload_json = json.dumps(work_order_payload(event, operation, detail), ensure_ascii=False)
    connectors = rows_to_dict(conn.execute(
        "SELECT * FROM work_order_connectors WHERE project_id = ? AND status = '启用' AND deleted_at IS NULL",
        (selected_project_id,),
    ).fetchall())
    queued = 0
    for connector in connectors:
        operation_key = "{}:{}:{}".format(event_id, operation, suffix)
        cursor = conn.execute(
            """INSERT OR IGNORE INTO work_order_syncs
               (id,project_id,event_id,connector_id,internal_work_order_id,operation,operation_key,payload_json,
                remote_ticket_id,remote_ticket_url,status,attempt_count,max_attempts,next_attempt_at,last_attempt_at,
                lease_owner,lease_expires_at,http_status,response_excerpt,error,sent_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,'','','pending',0,?,?,NULL,'',NULL,NULL,'','',NULL,?,?)""",
            (
                make_id("WOS"), selected_project_id, event_id, connector["id"], internal_work_order_id,
                operation, operation_key, payload_json, int(connector.get("max_attempts") or 3),
                created_at, created_at, created_at,
            ),
        )
        if cursor.rowcount == 1:
            queued += 1
    if queued:
        audit(conn, "enqueue", "work_order_sync", event_id, {
            "operation": operation, "connector_count": queued, "internal_work_order_id": internal_work_order_id,
        })
    return queued


def deliver_work_order_sync_once(
    db_path: Path,
    cipher: SecretCipher,
    sync_id: str,
    owner: str,
) -> Dict[str, Any]:
    timestamp = now_iso()
    lease_expires_at = (datetime.now().astimezone() + timedelta(seconds=30)).isoformat(timespec="seconds")
    with connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            """UPDATE work_order_syncs SET status = 'sending',lease_owner = ?,lease_expires_at = ?,updated_at = ?
               WHERE id = ? AND (
                 (status IN ('pending','retrying') AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                 OR (status = 'sending' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
               )""",
            (owner, lease_expires_at, timestamp, sync_id, timestamp, timestamp),
        ).rowcount
        if claimed != 1:
            row = conn.execute(
                """SELECT s.*,c.name AS connector_name,c.provider FROM work_order_syncs s
                   JOIN work_order_connectors c ON c.id = s.connector_id WHERE s.id = ?""",
                (sync_id,),
            ).fetchone()
            return parse_work_order_sync(dict(row)) if row else {"id": sync_id, "status": "missing", "status_label": "不存在"}
        row = conn.execute(
            """SELECT s.*,c.name AS connector_name,c.provider,c.endpoint,c.secret_ref,c.auth_mode,c.username,c.header_name,
                      c.create_method,c.update_method,c.update_url_template,c.ticket_id_field,c.ticket_url_field,
                      c.timeout_seconds,c.status AS connector_status,c.deleted_at
               FROM work_order_syncs s JOIN work_order_connectors c ON c.id = s.connector_id WHERE s.id = ?""",
            (sync_id,),
        ).fetchone()
        sync = dict(row) if row else {}
        credential_row = None
        if sync.get("secret_ref"):
            credential_row = conn.execute(
                "SELECT encrypted_value,status,expires_at FROM secrets WHERE project_id = ? AND ref = ?",
                (sync.get("project_id", ""), sync.get("secret_ref", "")),
            ).fetchone()
        prior_create = None
        if sync.get("operation") not in {"create", "test"}:
            prior_create = conn.execute(
                """SELECT status,remote_ticket_id,remote_ticket_url,error FROM work_order_syncs
                   WHERE project_id = ? AND connector_id = ? AND event_id = ? AND operation = 'create' AND id != ?
                   ORDER BY created_at DESC LIMIT 1""",
                (sync.get("project_id", ""), sync.get("connector_id", ""), sync.get("event_id", ""), sync_id),
            ).fetchone()

    if not sync:
        return {"id": sync_id, "status": "missing", "status_label": "不存在"}

    operation = str(sync.get("operation") or "")
    if operation not in {"create", "test"} and (not prior_create or prior_create["status"] != "delivered" or not prior_create["remote_ticket_id"]):
        terminal_dependency = bool(prior_create and prior_create["status"] in {"failed", "cancelled"})
        dependency_error = (
            "前置外部建单失败，无法同步后续状态" if terminal_dependency
            else "等待前置外部建单返回工单号"
        )
        next_attempt_at = None if terminal_dependency else (
            datetime.now().astimezone() + timedelta(seconds=10)
        ).isoformat(timespec="seconds")
        final_status = "failed" if terminal_dependency else "retrying"
        with connection(db_path) as conn:
            project_token = set_current_project(str(sync.get("project_id") or DEFAULT_PROJECT_ID))
            try:
                conn.execute(
                    """UPDATE work_order_syncs SET status = ?,next_attempt_at = ?,lease_owner = '',lease_expires_at = NULL,
                       error = ?,updated_at = ? WHERE id = ?""",
                    (final_status, next_attempt_at, dependency_error, now_iso(), sync_id),
                )
                if terminal_dependency:
                    audit(conn, "dependency_failed", "work_order_sync", sync_id, {
                        "connector_id": sync.get("connector_id"), "event_id": sync.get("event_id"), "error": dependency_error,
                    }, actor="外部工单同步器", result="failure", error_code="work_order_dependency_failed")
            finally:
                reset_current_project(project_token)
            result_row = conn.execute(
                """SELECT s.*,c.name AS connector_name,c.provider FROM work_order_syncs s
                   JOIN work_order_connectors c ON c.id = s.connector_id WHERE s.id = ?""",
                (sync_id,),
            ).fetchone()
        return parse_work_order_sync(dict(result_row))

    error = ""
    response_excerpt = ""
    http_status: Optional[int] = None
    remote_ticket_id = str(prior_create["remote_ticket_id"] or "") if prior_create else ""
    remote_ticket_url = str(prior_create["remote_ticket_url"] or "") if prior_create else ""
    transient_error = False
    credential = ""
    if sync.get("connector_status") != "启用" or sync.get("deleted_at"):
        error = "工单连接器已停用或删除"
    elif sync.get("auth_mode") != "none":
        if not credential_row or credential_row["status"] != "启用" or (
            credential_row["expires_at"] and is_expired(str(credential_row["expires_at"]))
        ):
            error = "工单连接器凭据不存在、已停用或已过期"
        else:
            credential = cipher.decrypt(str(credential_row["encrypted_value"]))

    if not error:
        try:
            payload_value = json.loads(sync.get("payload_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            payload_value = {}
        endpoint = str(sync.get("endpoint") or "")
        method = str(sync.get("create_method") or "POST") if operation in {"create", "test"} else str(sync.get("update_method") or "PATCH")
        if operation not in {"create", "test"}:
            template = str(sync.get("update_url_template") or "").strip()
            if template:
                endpoint = template.replace("{ticket_id}", quote(remote_ticket_id, safe="")).replace(
                    "{event_id}", quote(str(sync.get("event_id") or ""), safe="")
                )
            else:
                endpoint = "{}/{}".format(endpoint.rstrip("/"), quote(remote_ticket_id, safe=""))
        headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "cvops-work-order-sync/1.0"}
        auth_mode = str(sync.get("auth_mode") or "none")
        if auth_mode == "bearer":
            headers["Authorization"] = "Bearer {}".format(credential)
        elif auth_mode == "basic":
            token = base64.b64encode("{}:{}".format(sync.get("username") or "", credential).encode("utf-8")).decode("ascii")
            headers["Authorization"] = "Basic {}".format(token)
        elif auth_mode == "header":
            headers[str(sync.get("header_name") or "X-API-Key")] = credential
        request = urlrequest.Request(
            endpoint,
            data=json.dumps(payload_value, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method=method,
        )
        response_body: Any = {}
        try:
            with urlrequest.urlopen(request, timeout=float(sync.get("timeout_seconds") or 5)) as response:
                http_status = int(response.status)
                raw_response = response.read(4096)
                response_excerpt = raw_response.decode("utf-8", errors="replace")[:1000]
                try:
                    response_body = json.loads(response_excerpt) if response_excerpt.strip() else {}
                except json.JSONDecodeError:
                    response_body = {}
                if not 200 <= http_status < 300:
                    error = "工单接口返回 HTTP {}".format(http_status)
                    transient_error = http_status == 408 or http_status == 429 or http_status >= 500
                elif operation in {"create", "test"}:
                    extracted_id = extract_json_field(response_body, str(sync.get("ticket_id_field") or "ticket_id"))
                    extracted_url = extract_json_field(response_body, str(sync.get("ticket_url_field") or "ticket_url"))
                    remote_ticket_id = str(extracted_id or "").strip()
                    remote_ticket_url = str(extracted_url or "").strip()
                    if not remote_ticket_id:
                        error = "工单接口响应未返回字段 {}".format(sync.get("ticket_id_field") or "ticket_id")
                else:
                    extracted_url = extract_json_field(response_body, str(sync.get("ticket_url_field") or "ticket_url"))
                    if extracted_url:
                        remote_ticket_url = str(extracted_url).strip()
        except urlerror.HTTPError as exc:
            http_status = int(exc.code)
            response_excerpt = exc.read(4096).decode("utf-8", errors="replace")[:1000]
            error = "工单接口返回 HTTP {}".format(exc.code)
            transient_error = http_status == 408 or http_status == 429 or http_status >= 500
        except Exception as exc:
            error = str(exc)[:500]
            transient_error = True

    attempted_at = now_iso()
    attempt_count = int(sync.get("attempt_count") or 0) + 1
    max_attempts = max(1, int(sync.get("max_attempts") or 3))
    delivered = not error
    retrying = bool(error) and transient_error and attempt_count < max_attempts and sync.get("connector_status") == "启用" and not sync.get("deleted_at")
    delays = [10, 30, 120, 300]
    next_attempt_at = (
        (datetime.now().astimezone() + timedelta(seconds=delays[min(attempt_count - 1, len(delays) - 1)])).isoformat(timespec="seconds")
        if retrying else None
    )
    final_status = "delivered" if delivered else "retrying" if retrying else "failed"
    with connection(db_path) as conn:
        project_token = set_current_project(str(sync.get("project_id") or DEFAULT_PROJECT_ID))
        try:
            conn.execute(
                """UPDATE work_order_syncs SET status = ?,attempt_count = ?,next_attempt_at = ?,last_attempt_at = ?,
                   lease_owner = '',lease_expires_at = NULL,http_status = ?,response_excerpt = ?,error = ?,
                   remote_ticket_id = ?,remote_ticket_url = ?,sent_at = ?,updated_at = ? WHERE id = ?""",
                (
                    final_status, attempt_count, next_attempt_at, attempted_at, http_status, response_excerpt, error,
                    remote_ticket_id, remote_ticket_url, attempted_at if delivered else None, attempted_at, sync_id,
                ),
            )
            if operation == "test":
                conn.execute(
                    "UPDATE work_order_connectors SET last_tested_at = ?,last_test_status = ?,last_error = ?,updated_at = ? WHERE id = ?",
                    (attempted_at, final_status, error, attempted_at, sync["connector_id"]),
                )
            audit(conn, "sync_succeeded" if delivered else "sync_retry_scheduled" if retrying else "sync_failed", "work_order_sync", sync_id, {
                "connector_id": sync.get("connector_id"), "event_id": sync.get("event_id"), "operation": operation,
                "attempt_count": attempt_count, "max_attempts": max_attempts, "http_status": http_status,
                "remote_ticket_id": remote_ticket_id, "next_attempt_at": next_attempt_at, "error": error,
            }, actor="外部工单同步器", result="success" if delivered else "failure", error_code="" if delivered else "work_order_sync_failed")
        finally:
            reset_current_project(project_token)
        result_row = conn.execute(
            """SELECT s.*,c.name AS connector_name,c.provider FROM work_order_syncs s
               JOIN work_order_connectors c ON c.id = s.connector_id WHERE s.id = ?""",
            (sync_id,),
        ).fetchone()
    return parse_work_order_sync(dict(result_row))


def on_call_shift_runtime(item: Dict[str, Any], timestamp: Optional[datetime] = None) -> Dict[str, Any]:
    current = timestamp or datetime.now().astimezone()
    starts_at = parse_alarm_datetime(item.get("starts_at"))
    ends_at = parse_alarm_datetime(item.get("ends_at"))
    if item.get("status") == "已取消":
        state = "cancelled"
    elif not starts_at or not ends_at:
        state = "invalid"
    elif current < starts_at:
        state = "scheduled"
    elif current >= ends_at:
        state = "ended"
    else:
        state = "on_duty"
    item["state"] = state
    item["is_active"] = state == "on_duty"
    item["remaining_seconds"] = max(0, round((ends_at - current).total_seconds())) if state == "on_duty" and ends_at else 0
    return item


def normalize_on_call_window(starts_at: str, ends_at: str) -> Tuple[str, str]:
    start = parse_alarm_datetime(starts_at)
    end = parse_alarm_datetime(ends_at)
    if not start or not end:
        raise HTTPException(status_code=422, detail="值班开始和结束时间格式不正确")
    if end <= start:
        raise HTTPException(status_code=422, detail="值班结束时间必须晚于开始时间")
    if (end - start).total_seconds() < 15 * 60:
        raise HTTPException(status_code=422, detail="单个班次不能少于15分钟")
    if (end - start).total_seconds() > 14 * 86400:
        raise HTTPException(status_code=422, detail="单个班次不能超过14天")
    if end <= datetime.now().astimezone():
        raise HTTPException(status_code=422, detail="不能创建或修改已经结束的班次")
    return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")


ON_CALL_SHIFT_SELECT = """SELECT s.*,u.name AS user_name,u.email AS user_email,u.org AS user_org,
                                   bu.name AS backup_user_name,bu.email AS backup_user_email,bu.org AS backup_user_org
                            FROM on_call_shifts s
                            JOIN users u ON u.id = s.user_id
                            LEFT JOIN users bu ON bu.id = s.backup_user_id"""


def load_on_call_shift(
    conn: sqlite3.Connection,
    shift_id: str,
    selected_project_id: str,
    timestamp: Optional[datetime] = None,
) -> Dict[str, Any]:
    row = conn.execute(
        "{} WHERE s.id = ? AND s.project_id = ?".format(ON_CALL_SHIFT_SELECT),
        (shift_id, selected_project_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="值班班次不存在")
    return on_call_shift_runtime(dict(row), timestamp)


def validate_on_call_shift_users(
    conn: sqlite3.Connection,
    user_id: str,
    backup_user_id: str,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    primary_row = conn.execute(
        "SELECT id,name,email,org,role,status FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if not primary_row or primary_row["status"] != "启用":
        raise HTTPException(status_code=422, detail="主值班人必须是已启用的平台账号")
    primary = dict(primary_row)
    backup: Optional[Dict[str, Any]] = None
    if backup_user_id:
        if backup_user_id == user_id:
            raise HTTPException(status_code=422, detail="主值班人和备班人不能是同一账号")
        backup_row = conn.execute(
            "SELECT id,name,email,org,role,status FROM users WHERE id = ?",
            (backup_user_id,),
        ).fetchone()
        if not backup_row or backup_row["status"] != "启用":
            raise HTTPException(status_code=422, detail="备班人必须是已启用的平台账号")
        backup = dict(backup_row)
    return primary, backup


def ensure_on_call_shift_available(
    conn: sqlite3.Connection,
    selected_project_id: str,
    team_name: str,
    user_id: str,
    backup_user_id: str,
    starts_at: str,
    ends_at: str,
    exclude_shift_id: str = "",
) -> None:
    candidates = [user_id] + ([backup_user_id] if backup_user_id else [])
    placeholders = ",".join(["?"] * len(candidates))
    row = conn.execute(
        """SELECT id,team_name,starts_at,ends_at FROM on_call_shifts
           WHERE project_id = ? AND status = '已排班' AND id != ?
           AND starts_at < ? AND ends_at > ?
           AND (team_name = ? OR user_id IN ({0}) OR backup_user_id IN ({0}))
           ORDER BY starts_at LIMIT 1""".format(placeholders),
        (selected_project_id, exclude_shift_id, ends_at, starts_at, team_name, *candidates, *candidates),
    ).fetchone()
    if row:
        raise HTTPException(
            status_code=409,
            detail="与班次 {}（{} 至 {}）存在团队或人员重叠".format(row["id"], row["starts_at"], row["ends_at"]),
        )


def event_stage_minutes(level: str, stage: str) -> int:
    policies = {
        "dispatch": {"高": 5, "中": 10, "低": 15},
        "acceptance": {"高": 3, "中": 5, "低": 10},
        "resolution": {"高": 30, "中": 60, "低": 120},
        "review": {"高": 15, "中": 30, "低": 60},
    }
    return int(policies[stage].get(level, policies[stage]["中"]))


def process_event_sla_escalations(db_path: Path, timestamp: Optional[datetime] = None) -> Dict[str, int]:
    current = timestamp or datetime.now().astimezone()
    current_iso = current.isoformat(timespec="seconds")
    counts = {"dispatch": 0, "acceptance": 0, "resolution": 0, "review": 0, "notifications": 0, "work_order_syncs": 0}
    stages = [
        ("dispatch", "待派单", "dispatch_deadline_at", 1, "事件派单已超时"),
        ("acceptance", "待接单", "acceptance_deadline_at", 2, "事件接单确认已超时"),
        ("resolution", "处置中", "resolution_deadline_at", 2, "事件现场处置已超时"),
        ("review", "待复核", "review_deadline_at", 3, "事件复核已超时"),
    ]
    with connection(db_path) as conn:
        for stage, state, deadline_field, target_level, title in stages:
            rows = rows_to_dict(conn.execute(
                """SELECT * FROM events WHERE state = ? AND suppression_state = 'normal'
                   AND {} IS NOT NULL AND {} < ? AND escalation_level < ?
                   AND merged_into_event_id IS NULL ORDER BY {} LIMIT 200""".format(deadline_field, deadline_field, deadline_field),
                (state, current_iso, target_level),
            ).fetchall())
            for event in rows:
                updated = conn.execute(
                    "UPDATE events SET escalation_level = ?, escalated_at = ?, updated_at = ? WHERE id = ? AND escalation_level < ?",
                    (target_level, current_iso, current_iso, event["id"], target_level),
                ).rowcount
                if updated != 1:
                    continue
                selected_project_id = str(event["project_id"])
                recipients: Set[str] = set()
                if stage == "dispatch":
                    roster = conn.execute(
                        """SELECT user_id,backup_user_id FROM on_call_shifts WHERE project_id = ? AND status = '已排班'
                           AND starts_at <= ? AND ends_at > ?""",
                        (selected_project_id, current_iso, current_iso),
                    ).fetchall()
                    recipients.update(str(row["user_id"]) for row in roster if row["user_id"])
                elif stage in {"acceptance", "resolution"} and event.get("on_call_shift_id"):
                    shift = conn.execute(
                        "SELECT backup_user_id FROM on_call_shifts WHERE id = ? AND project_id = ?",
                        (event["on_call_shift_id"], selected_project_id),
                    ).fetchone()
                    if shift and shift["backup_user_id"]:
                        recipients.add(str(shift["backup_user_id"]))
                    if stage == "acceptance" and event.get("assignee_user_id"):
                        recipients.add(str(event["assignee_user_id"]))
                admins = conn.execute(
                    """SELECT DISTINCT u.id FROM users u LEFT JOIN project_members pm
                       ON pm.user_id = u.id AND pm.project_id = ?
                       WHERE u.status = '启用' AND (u.role = '平台管理员' OR pm.role = '平台管理员')""",
                    (selected_project_id,),
                ).fetchall()
                if stage != "dispatch" or not recipients:
                    recipients.update(str(row["id"]) for row in admins)
                recipients.discard(str(event.get("assignee_user_id") or "") if stage == "review" else "")
                message = "{} · {} · {}，请立即处理并在事件时间线中反馈。".format(event["id"], event["type"], event["place"])
                for user_id in recipients:
                    insert_user_notification(conn, selected_project_id, user_id, "事件升级", title, message, "高", "event", str(event["id"]), current_iso)
                    counts["notifications"] += 1
                project_token = set_current_project(selected_project_id)
                try:
                    audit(conn, "sla_escalate_{}".format(stage), "event", str(event["id"]), {
                        "state": state, "deadline": event.get(deadline_field), "escalation_level": target_level,
                        "notified_user_ids": sorted(recipients),
                    }, actor="系统SLA监控")
                    event_snapshot = dict(event)
                    event_snapshot.update({
                        "escalation_level": target_level,
                        "escalated_at": current_iso,
                        "updated_at": current_iso,
                    })
                    counts["work_order_syncs"] += enqueue_work_order_syncs(
                        conn,
                        selected_project_id,
                        event_snapshot,
                        "escalate",
                        "{}:{}:{}".format(stage, target_level, current_iso),
                        {"stage": stage, "deadline": event.get(deadline_field), "title": title},
                        current_iso,
                    )
                finally:
                    reset_current_project(project_token)
                counts[stage] += 1
    return counts


def public_user(item: Dict[str, Any]) -> Dict[str, Any]:
    safe = dict(item)
    for field in ["password_hash", "mfa_secret_enc", "mfa_pending_secret_enc", "failed_login_count", "locked_until"]:
        safe.pop(field, None)
    safe["mfa"] = bool(safe.get("mfa"))
    return safe


def row_or_404(conn: sqlite3.Connection, table: str, entity_id: str) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM {} WHERE id = ?".format(table), (entity_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="{} 不存在".format(entity_id))
    return dict(row)


PROJECT_SCOPED_TABLES = {
    "video_devices", "cameras", "capture_policies", "datasets", "models", "training_jobs",
    "workflows", "alarm_tasks", "deployments", "events", "evaluations", "resources", "integrations", "gb_platforms", "model_families", "annotation_tasks", "release_approvals", "export_requests", "notifications", "notification_channels", "work_order_connectors", "on_call_shifts",
}

EXPORT_RESOURCE_PERMISSIONS: Dict[str, Tuple[str, str]] = {
    "overview": ("运营总览", "overview.view"),
    "video": ("视频资源", "video.view"),
    "capture": ("截帧策略", "data.view"),
    "data": ("数据中心", "data.view"),
    "models": ("模型中心", "model.view"),
    "training": ("训练中心", "model.view"),
    "workflow": ("工作流", "workflow.view"),
    "tasks": ("任务配置", "workflow.view"),
    "deployment": ("部署中心", "deploy.view"),
    "alarms": ("告警中心", "event.view"),
    "events": ("事件研判", "event.view"),
    "evaluation": ("评测中心", "model.view"),
    "resources": ("资源中心", "resource.view"),
    "system": ("系统管理", "system.view"),
}


def scoped_row_or_404(conn: sqlite3.Connection, table: str, entity_id: str, project_id: str) -> Dict[str, Any]:
    if table not in PROJECT_SCOPED_TABLES:
        raise ValueError("不支持的项目实体表")
    row = conn.execute(
        "SELECT * FROM {} WHERE id = ? AND project_id = ?".format(table),
        (entity_id, project_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="{} {} 不存在或不属于当前项目".format(table, entity_id))
    return dict(row)


def update_fields(
    conn: sqlite3.Connection,
    table: str,
    entity_id: str,
    payload: Dict[str, Any],
    allowed: List[str],
    json_fields: Optional[List[str]] = None,
) -> None:
    json_fields = json_fields or []
    changes: Dict[str, Any] = {}
    for key, value in payload.items():
        if key not in allowed:
            continue
        db_key = "{}_json".format(key) if key in json_fields else key
        changes[db_key] = json.dumps(value, ensure_ascii=False) if key in json_fields else value
    if not changes:
        return
    changes["updated_at"] = now_iso()
    assignments = ", ".join(["{} = ?".format(key) for key in changes])
    conn.execute(
        "UPDATE {} SET {} WHERE id = ?".format(table, assignments),
        list(changes.values()) + [entity_id],
    )


def parse_camera(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["algorithms_json"])
    row["algorithms"] = row.pop("algorithms_json", []) or []
    row["algorithm_running"] = bool(row.get("algorithm_running"))
    return row


def parse_policy(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["config_json"])
    row["config"] = row.pop("config_json", {}) or {}
    for key in ["quality_filter", "dedup", "privacy_mask"]:
        row[key] = bool(row.get(key))
    return row


def capture_policy_snapshot(policy: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "name": policy["name"], "trigger_type": policy["trigger_type"], "scope": policy["scope"],
        "scope_count": policy["scope_count"], "fps": policy["fps"],
        "confidence_min": policy["confidence_min"], "confidence_max": policy["confidence_max"],
        "representative_rule": policy["representative_rule"], "quality_filter": bool(policy["quality_filter"]),
        "dedup": bool(policy["dedup"]), "privacy_mask": bool(policy["privacy_mask"]),
        "output_target": policy["output_target"], "config": policy.get("config", {}),
    }


def capture_policy_hash(policy: Dict[str, Any]) -> str:
    encoded = json.dumps(capture_policy_snapshot(policy), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


REAL_CAPTURE_TRIGGERS = {"固定FPS", "时间间隔", "固定时间间隔", "场景变化"}


def normalized_capture_trigger(policy: Dict[str, Any]) -> str:
    trigger = str(policy.get("trigger_type") or "固定FPS")
    return "时间间隔" if trigger == "固定时间间隔" else trigger


def capture_candidate_rate(policy: Dict[str, Any]) -> float:
    trigger = normalized_capture_trigger(policy)
    config = policy.get("config", {}) or {}
    if trigger == "时间间隔":
        interval = max(0.1, float(config.get("interval_seconds", 5)))
        images_per_interval = max(1, int(config.get("images_per_interval", 1) or 1))
        return images_per_interval / interval
    if trigger == "场景变化":
        minimum_interval = max(0.1, float(config.get("min_interval_seconds", 1)))
        return min(1.0 / minimum_interval, 0.2)
    return max(float(policy.get("fps", 1)), 0.1)


def sample_video_capture(
    capture: Any,
    output_dir: Path,
    run_id: str,
    policy_id: str,
    policy: Dict[str, Any],
    video_uri: str,
    camera_id: str = "",
    workflow_version_id: str = "",
    max_kept: int = 500,
    max_duration_seconds: Optional[int] = None,
    include_rejected_previews: bool = False,
    max_candidate_previews: int = 24,
) -> Dict[str, Any]:
    import cv2

    output_dir.mkdir(parents=True, exist_ok=True)
    source_fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
    if source_fps <= 0:
        source_fps = 25.0
    trigger_type = normalized_capture_trigger(policy)
    config = policy.get("config", {}) or {}
    interval_seconds = max(0.1, float(config.get("interval_seconds", 5)))
    images_per_interval = max(1, int(config.get("images_per_interval", 1) or 1))
    scene_threshold = min(1.0, max(0.01, float(config.get("scene_change_threshold", 0.12))))
    minimum_interval = max(0.1, float(config.get("min_interval_seconds", 1)))
    if trigger_type == "时间间隔":
        sample_every = max(1, int(round(source_fps * interval_seconds / images_per_interval)))
    else:
        sample_every = max(1, int(round(source_fps / max(float(policy["fps"]), 0.1))))
    scene_analysis_every = max(1, int(round(source_fps / 5.0)))
    scene_minimum_frames = max(1, int(round(source_fps * minimum_interval)))
    max_source_frames = int(round(source_fps * max_duration_seconds)) if max_duration_seconds else None
    frame_index = 0
    sampled = 0
    quality_filtered = 0
    deduped = 0
    kept = 0
    metadata: List[Dict[str, Any]] = []
    candidate_previews: List[Dict[str, Any]] = []
    previous_hashes: List[int] = []
    previous_scene_frame = None
    last_scene_capture = -scene_minimum_frames
    face_detector = None
    if policy["privacy_mask"]:
        cascade_path = Path(getattr(cv2.data, "haarcascades", "")) / "haarcascade_frontalface_default.xml"
        if cascade_path.exists():
            face_detector = cv2.CascadeClassifier(str(cascade_path))

    def apply_privacy_mask(target_frame: Any, gray_frame: Any) -> None:
        if face_detector is None:
            return
        faces = face_detector.detectMultiScale(gray_frame, scaleFactor=1.15, minNeighbors=5, minSize=(24, 24))
        for x, y, width, height in faces:
            roi = target_frame[y:y + height, x:x + width]
            target_frame[y:y + height, x:x + width] = cv2.GaussianBlur(roi, (31, 31), 0)

    def write_rejected_preview(
        source_frame: Any,
        gray_frame: Any,
        current_index: int,
        captured_at_ms: int,
        disposition: str,
        rejection_reason: str,
        sharpness: float,
        brightness: float,
        trigger_score: Optional[float],
    ) -> None:
        if not include_rejected_previews or len(candidate_previews) >= max_candidate_previews:
            return
        preview_frame = source_frame.copy()
        apply_privacy_mask(preview_frame, gray_frame)
        filename = "candidate_{:04d}_{:010d}ms.jpg".format(sampled, captured_at_ms)
        frame_path = output_dir / filename
        if not cv2.imwrite(str(frame_path), preview_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88]):
            return
        candidate_previews.append({
            "frame_id": "{}-candidate-{:04d}".format(run_id, sampled),
            "camera_id": camera_id,
            "video_uri": video_uri,
            "frame_index": current_index,
            "captured_at_ms": captured_at_ms,
            "trigger": trigger_type,
            "trigger_score": round(trigger_score, 4) if trigger_score is not None else None,
            "width": int(source_frame.shape[1]),
            "height": int(source_frame.shape[0]),
            "uri": "/captures/{}/{}".format(run_id, filename),
            "quality_score": round(min(1.0, sharpness / 250.0), 3),
            "sharpness": round(sharpness, 2),
            "brightness": round(brightness, 2),
            "disposition": disposition,
            "rejection_reason": rejection_reason,
            "confidence": None,
        })

    def frame_hash(gray_frame: Any) -> int:
        tiny = cv2.resize(gray_frame, (8, 8), interpolation=cv2.INTER_AREA)
        mean = float(tiny.mean())
        value = 0
        for pixel in tiny.flatten():
            value = (value << 1) | int(pixel >= mean)
        return value

    try:
        while kept < max_kept and (max_source_frames is None or frame_index < max_source_frames):
            ok, frame = capture.read()
            if not ok or frame is None:
                break
            current_index = frame_index
            frame_index += 1
            gray = None
            trigger_score: Optional[float] = None
            should_sample = False
            if trigger_type in {"固定FPS", "时间间隔"}:
                should_sample = current_index % sample_every == 0
            elif current_index % scene_analysis_every == 0:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                scene_frame = cv2.resize(gray, (160, 90), interpolation=cv2.INTER_AREA)
                if previous_scene_frame is not None:
                    trigger_score = float(cv2.absdiff(scene_frame, previous_scene_frame).mean()) / 255.0
                    should_sample = trigger_score >= scene_threshold and current_index - last_scene_capture >= scene_minimum_frames
                previous_scene_frame = scene_frame
            if not should_sample:
                continue
            sampled += 1
            if trigger_type == "场景变化":
                last_scene_capture = current_index
            if gray is None:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
            brightness = float(gray.mean())
            captured_at_ms = round(current_index / source_fps * 1000)
            quality_reasons: List[str] = []
            if sharpness < 15:
                quality_reasons.append("清晰度 {:.1f} 低于阈值 15".format(sharpness))
            if brightness < 8:
                quality_reasons.append("画面过黑（亮度 {:.1f}）".format(brightness))
            elif brightness > 248:
                quality_reasons.append("画面过曝（亮度 {:.1f}）".format(brightness))
            if policy["quality_filter"] and quality_reasons:
                quality_filtered += 1
                write_rejected_preview(frame, gray, current_index, captured_at_ms, "quality_filtered", "；".join(quality_reasons), sharpness, brightness, trigger_score)
                continue
            hash_value = frame_hash(gray)
            hash_distances = [bin(hash_value ^ old).count("1") for old in previous_hashes[-30:]]
            nearest_hash_distance = min(hash_distances) if hash_distances else None
            if policy["dedup"] and nearest_hash_distance is not None and nearest_hash_distance <= 4:
                deduped += 1
                write_rejected_preview(frame, gray, current_index, captured_at_ms, "deduped", "与最近已保留帧过于相似（哈希距离 {} <= 4）".format(nearest_hash_distance), sharpness, brightness, trigger_score)
                continue
            previous_hashes.append(hash_value)
            apply_privacy_mask(frame, gray)
            filename = "frame_{:06d}_{:010d}ms.jpg".format(kept + 1, captured_at_ms)
            frame_path = output_dir / filename
            if not cv2.imwrite(str(frame_path), frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90]):
                continue
            digest = hashlib.sha256(frame_path.read_bytes()).hexdigest()
            metadata.append({
                "frame_id": "{}-{:04d}".format(run_id, kept + 1),
                "camera_id": camera_id,
                "video_uri": video_uri,
                "captured_at": (datetime.now().astimezone() + timedelta(milliseconds=captured_at_ms)).isoformat(timespec="milliseconds"),
                "frame_index": current_index,
                "captured_at_ms": captured_at_ms,
                "policy_version_id": "{}:v{}".format(policy_id, policy["version"]),
                "workflow_version_id": workflow_version_id,
                "trigger": trigger_type,
                "trigger_score": round(trigger_score, 4) if trigger_score is not None else None,
                "width": int(frame.shape[1]),
                "height": int(frame.shape[0]),
                "uri": "/captures/{}/{}".format(run_id, filename),
                "sha256": digest,
                "quality_score": round(min(1.0, sharpness / 250.0), 3),
                "sharpness": round(sharpness, 2),
                "brightness": round(brightness, 2),
                "disposition": "kept",
                "rejection_reason": "",
                "confidence": None,
                "retention_until": (datetime.now().astimezone() + timedelta(days=int(config.get("retention_days", 30)))).isoformat(timespec="seconds"),
            })
            if include_rejected_previews and len(candidate_previews) < max_candidate_previews:
                candidate_previews.append(dict(metadata[-1]))
            kept += 1
    finally:
        capture.release()

    tested_seconds = round(frame_index / source_fps, 3)
    timestamps = [int(item["captured_at_ms"]) for item in metadata]
    average_interval_ms = round(sum(b - a for a, b in zip(timestamps, timestamps[1:])) / max(len(timestamps) - 1, 1)) if len(timestamps) > 1 else None
    return {
        "source_fps": round(source_fps, 3),
        "decoded_frames": frame_index,
        "tested_seconds": tested_seconds,
        "target_fps": round(capture_candidate_rate(policy), 3),
        "actual_fps": round(kept / tested_seconds, 3) if tested_seconds > 0 else 0,
        "average_interval_ms": average_interval_ms,
        "sampled": sampled,
        "quality_filtered": quality_filtered,
        "deduped": deduped,
        "kept": kept,
        "metadata": metadata,
        "candidate_previews": candidate_previews,
    }


def parse_dataset(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["labels_json", "lineage_json"])
    row["labels"] = row.pop("labels_json", {}) or {}
    row["lineage"] = row.pop("lineage_json", {}) or {}
    return row


def parse_dataset_version(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["manifest_json", "lineage_json", "quality_report_json"])
    row["manifest"] = row.pop("manifest_json", {}) or {}
    row["lineage"] = row.pop("lineage_json", {}) or {}
    row["quality_report"] = row.pop("quality_report_json", {}) or {}
    row["locked"] = bool(row.get("locked"))
    return row


def parse_dataset_sample(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["metadata_json"])
    row["metadata"] = row.pop("metadata_json", {}) or {}
    return row


def dataset_sample_review(sample: Dict[str, Any], annotation: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    def metadata_from(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not row:
            return {}
        value = row.get("metadata_json", {})
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(value or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, json.JSONDecodeError):
            return {}

    annotation_metadata = metadata_from(annotation)
    sample_metadata = metadata_from(sample)
    raw_status = str(annotation_metadata.get("review_status", "")).strip().lower()
    if not raw_status and not annotation:
        declared_status = str(sample_metadata.get("annotation_status", "")).strip()
        if declared_status in {"人工复核通过", "已复核", "复核通过"}:
            raw_status = "approved"
        elif "退回" in declared_status or "拒绝" in declared_status:
            raw_status = "rejected"
    status = raw_status if raw_status in {"approved", "rejected"} else "pending"
    return {
        "status": status,
        "label": {"approved": "已复核", "rejected": "已退回"}.get(status, "待人工复核"),
        "reviewer_id": str(annotation_metadata.get("reviewer_id", "")),
        "reviewer_name": str(annotation_metadata.get("reviewer_name", "")),
        "reviewed_at": annotation_metadata.get("reviewed_at"),
        "note": str(annotation_metadata.get("review_note", "")),
    }


def effective_sample_annotation(
    conn: sqlite3.Connection,
    dataset_id: str,
    selected_project_id: str,
    sample_id: str,
    target_version: int,
    base_label_uri: str = "",
) -> Dict[str, Any]:
    row = conn.execute(
        """SELECT * FROM dataset_sample_annotations
           WHERE dataset_id = ? AND project_id = ? AND sample_id = ? AND version <= ?
           ORDER BY version DESC LIMIT 1""",
        (dataset_id, selected_project_id, sample_id, target_version),
    ).fetchone()
    if row:
        return dict(row)
    return {"label_uri": base_label_uri, "version": None, "format": ""}


def resolve_dataset_artifact_path(storage_root: Path, dataset_id: str, relative_uri: str) -> Optional[Path]:
    uri = str(relative_uri or "").strip()
    if not uri:
        return None
    root = (storage_root / "dataset_artifacts" / dataset_id).resolve()
    target = (root / uri).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target if target.is_file() else None


def load_sample_annotation(storage_root: Path, dataset_id: str, sample: Dict[str, Any], label_names: List[str]) -> Dict[str, Any]:
    metadata = sample.get("metadata") if isinstance(sample.get("metadata"), dict) else {}
    annotation: Dict[str, Any] = {
        "format": "none", "boxes": [], "text": "",
        "prompt": str(metadata.get("prompt", "")), "response": str(metadata.get("response", "")),
    }
    label_uri = str(sample.get("label_uri", "")).strip()
    if not label_uri:
        if annotation["prompt"] or annotation["response"]:
            annotation["format"] = "multimodal"
        return annotation
    target = resolve_dataset_artifact_path(storage_root, dataset_id, label_uri)
    if target is None:
        return annotation
    try:
        if target.suffix.lower() == ".txt":
            raw = target.read_text(encoding="utf-8", errors="replace")
            boxes = []
            for line in raw.splitlines():
                parts = line.strip().split()
                if len(parts) < 5:
                    continue
                class_id = int(float(parts[0]))
                center_x, center_y, width, height = [float(value) for value in parts[1:5]]
                boxes.append({
                    "class_id": class_id,
                    "label": label_names[class_id] if 0 <= class_id < len(label_names) else str(class_id),
                    "bbox": [center_x - width / 2, center_y - height / 2, width, height],
                    "normalized": True,
                })
            annotation.update({"format": "yolo", "boxes": boxes, "text": raw[:12000]})
        elif target.suffix.lower() == ".json":
            payload = json.loads(target.read_text(encoding="utf-8"))
            boxes = []
            candidates = payload.get("detections", []) if isinstance(payload, dict) else payload
            if not isinstance(candidates, list):
                candidates = []
            for item in candidates:
                if not isinstance(item, dict) or not isinstance(item.get("bbox"), list):
                    continue
                bbox = [float(value) for value in item["bbox"][:4]]
                boxes.append({
                    "class_id": int(item.get("class_id", item.get("category_id", -1))),
                    "label": str(item.get("label", item.get("name", item.get("category_id", "object")))),
                    "bbox": bbox,
                    "normalized": bool(item.get("normalized")) if "normalized" in item else max([abs(value) for value in bbox] or [0]) <= 1.5,
                })
            if isinstance(payload, dict):
                for annotation_item in payload.get("annotations", []) if isinstance(payload.get("annotations"), list) else []:
                    results = annotation_item.get("result", []) if isinstance(annotation_item, dict) else []
                    for result_item in results if isinstance(results, list) else []:
                        value = result_item.get("value") if isinstance(result_item, dict) else None
                        if not isinstance(value, dict) or not all(key in value for key in ("x", "y", "width", "height")):
                            continue
                        labels = value.get("rectanglelabels", value.get("labels", []))
                        label = str(labels[0]) if isinstance(labels, list) and labels else "object"
                        boxes.append({
                            "class_id": label_names.index(label) if label in label_names else -1,
                            "label": label,
                            "bbox": [float(value["x"]) / 100, float(value["y"]) / 100, float(value["width"]) / 100, float(value["height"]) / 100],
                            "normalized": True,
                        })
                for shape in payload.get("shapes", []) if isinstance(payload.get("shapes"), list) else []:
                    points = shape.get("points") if isinstance(shape, dict) else None
                    if not isinstance(points, list) or len(points) < 2:
                        continue
                    if all(isinstance(point, list) and len(point) >= 2 for point in points):
                        xs = [float(point[0]) for point in points]
                        ys = [float(point[1]) for point in points]
                        x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
                    elif len(points) >= 4:
                        x1, y1, x2, y2 = [float(value) for value in points[:4]]
                    else:
                        continue
                    label = str(shape.get("label", shape.get("name", shape.get("label_id", "object"))))
                    boxes.append({
                        "class_id": label_names.index(label) if label in label_names else int(shape.get("label_id", -1)) if str(shape.get("label_id", -1)).lstrip("-").isdigit() else -1,
                        "label": label,
                        "bbox": [x1, y1, max(0, x2 - x1), max(0, y2 - y1)],
                        "normalized": False,
                    })
                prompt = payload.get("prompt", payload.get("question", payload.get("instruction", "")))
                response = payload.get("response", payload.get("answer", payload.get("output", "")))
                annotation["prompt"] = str(prompt or "")
                annotation["response"] = json.dumps(response, ensure_ascii=False) if isinstance(response, (dict, list)) else str(response or "")
            annotation.update({"format": "json", "boxes": boxes, "text": json.dumps(payload, ensure_ascii=False)[:12000]})
        elif target.suffix.lower() == ".xml":
            root_node = ET.fromstring(target.read_text(encoding="utf-8", errors="replace"))
            boxes = []
            for object_node in root_node.findall(".//object"):
                label = str(object_node.findtext("name") or "object")
                box_node = object_node.find("bndbox")
                if box_node is None:
                    continue
                x1 = float(box_node.findtext("xmin") or 0)
                y1 = float(box_node.findtext("ymin") or 0)
                x2 = float(box_node.findtext("xmax") or x1)
                y2 = float(box_node.findtext("ymax") or y1)
                boxes.append({
                    "class_id": label_names.index(label) if label in label_names else -1,
                    "label": label,
                    "bbox": [x1, y1, max(0, x2 - x1), max(0, y2 - y1)],
                    "normalized": False,
                })
            annotation.update({
                "format": "voc",
                "boxes": boxes,
                "text": target.read_text(encoding="utf-8", errors="replace")[:12000],
            })
        else:
            annotation.update({"format": target.suffix.lower().lstrip(".") or "text", "text": target.read_text(encoding="utf-8", errors="replace")[:12000]})
    except (OSError, ValueError, json.JSONDecodeError, ET.ParseError):
        annotation.update({"format": "invalid", "text": "标注文件无法解析"})
    return annotation


def dataset_preflight_report(
    conn: sqlite3.Connection,
    storage_root: Path,
    dataset: Dict[str, Any],
    selected_project_id: str,
    compare_dataset_id: str = "",
    inspect_images: bool = False,
) -> Dict[str, Any]:
    dataset_id = str(dataset["id"])
    target_version = int(dataset["version"])
    sample_rows = rows_to_dict(conn.execute(
        """SELECT * FROM dataset_samples
           WHERE dataset_id = ? AND project_id = ? AND version <= ?
           ORDER BY created_at, id""",
        (dataset_id, selected_project_id, target_version),
    ).fetchall())
    annotation_rows = rows_to_dict(conn.execute(
        """SELECT sample_id,version,label_uri,format,metadata_json,created_by,created_at FROM dataset_sample_annotations
           WHERE dataset_id = ? AND project_id = ? AND version <= ?
           ORDER BY sample_id, version DESC""",
        (dataset_id, selected_project_id, target_version),
    ).fetchall())
    latest_annotations: Dict[str, Dict[str, Any]] = {}
    for annotation in annotation_rows:
        latest_annotations.setdefault(str(annotation["sample_id"]), annotation)

    labels_payload = json.loads(dataset.get("labels_json") or "{}")
    label_names = list(labels_payload.keys()) if isinstance(labels_payload, dict) else []
    task_type = str(dataset.get("task_type", "")).lower()
    requires_detection_labels = any(token in task_type for token in ["检测", "分类", "分割", "ocr", "yolo", "框"])
    requires_multimodal_contract = any(token in task_type for token in ["多模态", "图文", "视觉语言", "vlm"])
    hash_groups: Dict[str, List[Dict[str, Any]]] = {}
    split_counts: Dict[str, int] = {}
    missing_hash_count = 0
    missing_label_count = 0
    invalid_label_count = 0
    labeled_count = 0
    multimodal_contract_count = 0
    approved_review_count = 0
    rejected_review_count = 0
    pending_review_count = 0
    production_evaluation_eligible_count = 0
    root = (storage_root / "dataset_artifacts" / dataset_id).resolve()

    for sample in sample_rows:
        digest = str(sample.get("sha256", "")).strip().lower()
        if digest:
            hash_groups.setdefault(digest, []).append(sample)
        else:
            missing_hash_count += 1
        split = str(sample.get("split", "unassigned") or "unassigned")
        split_counts[split] = split_counts.get(split, 0) + 1
        if str(sample.get("media_type", "")) != "image":
            continue
        override = latest_annotations.get(str(sample["id"]))
        review = dataset_sample_review(sample, override)
        if review["status"] == "approved":
            approved_review_count += 1
        elif review["status"] == "rejected":
            rejected_review_count += 1
        else:
            pending_review_count += 1
        label_uri = str((override or {}).get("label_uri") or sample.get("label_uri") or "").strip()
        has_valid_detection_label = False
        if label_uri:
            label_path = (root / label_uri).resolve()
            try:
                label_path.relative_to(root)
            except ValueError:
                label_path = Path()
            if not label_path.is_file():
                invalid_label_count += 1
            else:
                labeled_count += 1
                has_valid_detection_label = True
        if requires_detection_labels and not label_uri:
            missing_label_count += 1
        if requires_multimodal_contract:
            parsed_sample = parse_dataset_sample(dict(sample))
            parsed_sample["label_uri"] = label_uri
            annotation = load_sample_annotation(storage_root, dataset_id, parsed_sample, label_names)
            if annotation.get("prompt") and annotation.get("response"):
                multimodal_contract_count += 1
            else:
                missing_label_count += 1
        else:
            annotation = {}
        has_truth = has_valid_detection_label if requires_detection_labels else (
            bool(annotation.get("prompt") and annotation.get("response")) if requires_multimodal_contract else has_valid_detection_label
        )
        if review["status"] == "approved" and has_truth:
            production_evaluation_eligible_count += 1

    duplicate_groups = [items for items in hash_groups.values() if len(items) > 1]
    duplicate_count = sum(len(items) - 1 for items in duplicate_groups)
    leakage_groups = []
    for items in duplicate_groups:
        assigned_splits = {str(item.get("split", "unassigned")) for item in items if str(item.get("split", "unassigned")) != "unassigned"}
        if len(assigned_splits) > 1:
            leakage_groups.append(items)
    leakage_sample_count = sum(len(items) for items in leakage_groups)

    def group_preview(items: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {
            "sha256": str(items[0].get("sha256", "")),
            "count": len(items),
            "splits": sorted({str(item.get("split", "unassigned")) for item in items}),
            "samples": [
                {"id": str(item["id"]), "uri": str(item.get("uri", "")), "split": str(item.get("split", "unassigned"))}
                for item in items[:5]
            ],
        }

    low_quality_count = 0
    corrupt_count = 0
    image_quality_analyzed = 0
    if inspect_images:
        try:
            import cv2
            for sample in [item for item in sample_rows if item.get("media_type") == "image"][:500]:
                image_path = root / str(sample.get("uri", ""))
                frame = cv2.imread(str(image_path))
                image_quality_analyzed += 1
                if frame is None:
                    corrupt_count += 1
                    continue
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
                brightness = float(gray.mean())
                low_quality_count += int(sharpness < 15 or brightness < 8 or brightness > 248)
        except Exception:
            pass

    comparison: Dict[str, Any] = {}
    if compare_dataset_id:
        compare_row = conn.execute(
            "SELECT * FROM datasets WHERE id = ? AND project_id = ?",
            (compare_dataset_id, selected_project_id),
        ).fetchone()
        if not compare_row:
            raise HTTPException(status_code=404, detail="对比数据集不存在")
        compared = dict(compare_row)
        compare_rows = rows_to_dict(conn.execute(
            """SELECT id,uri,sha256,split FROM dataset_samples
               WHERE dataset_id = ? AND project_id = ? AND version <= ?""",
            (compare_dataset_id, selected_project_id, int(compared["version"])),
        ).fetchall())
        compare_hashes = {str(item.get("sha256", "")).strip().lower() for item in compare_rows if str(item.get("sha256", "")).strip()}
        overlap_hashes = sorted(set(hash_groups).intersection(compare_hashes))
        overlap_samples = [item for digest in overlap_hashes for item in hash_groups[digest]]
        comparison = {
            "dataset_id": compare_dataset_id,
            "dataset_name": str(compared["name"]),
            "dataset_version": int(compared["version"]),
            "detail_available": bool(compare_rows),
            "compared_samples": len(compare_rows),
            "overlap_hash_count": len(overlap_hashes),
            "overlap_count": len(overlap_samples),
            "overlap_rate": round(len(overlap_samples) / max(len(sample_rows), 1) * 100, 2),
            "examples": [group_preview(hash_groups[digest]) for digest in overlap_hashes[:5]],
        }

    declared_samples = int(dataset.get("sample_count", 0) or 0)
    blocking_issues: List[str] = []
    warnings: List[str] = []
    if not sample_rows:
        blocking_issues.append("数据集没有可追踪的样本清单")
    if declared_samples != len(sample_rows):
        blocking_issues.append("登记样本数 {} 与可追踪明细 {} 不一致".format(declared_samples, len(sample_rows)))
    if missing_hash_count:
        blocking_issues.append("{} 个样本缺少内容哈希".format(missing_hash_count))
    if missing_label_count:
        blocking_issues.append("{} 个图片样本缺少训练标注或图文答案".format(missing_label_count))
    if invalid_label_count:
        blocking_issues.append("{} 个标注文件不存在或路径无效".format(invalid_label_count))
    if leakage_groups:
        blocking_issues.append("{} 组相同图片跨训练/验证/测试分组".format(len(leakage_groups)))
    if comparison and not comparison["detail_available"]:
        blocking_issues.append("对比数据集没有可追踪的样本清单")
    if comparison.get("overlap_count"):
        blocking_issues.append("与对比数据集存在 {} 个重复样本".format(comparison["overlap_count"]))
    if duplicate_count:
        warnings.append("发现 {} 个精确重复样本，建议去重后训练".format(duplicate_count))
    if not split_counts.get("train"):
        warnings.append("没有明确的训练集分组")
    if not (split_counts.get("val") or split_counts.get("validation")):
        warnings.append("没有独立验证集，训练指标只能用于试跑")
    if not split_counts.get("test"):
        warnings.append("没有独立测试集，不能仅凭训练结果申请生产发布")

    production_evaluation_blocking_issues = list(blocking_issues)
    if pending_review_count:
        warnings.append("{} 个图片样本仍待人工复核，生产评测会自动排除".format(pending_review_count))
    if rejected_review_count:
        warnings.append("{} 个图片样本已退回，生产评测会自动排除".format(rejected_review_count))
    if not production_evaluation_eligible_count:
        production_evaluation_blocking_issues.append("没有已复核且带真值的图片样本")

    denominator = max(len(sample_rows), 1)
    return {
        "dataset_id": dataset_id,
        "version": target_version,
        "generated_at": now_iso(),
        "detail_available": bool(sample_rows),
        "declared_samples": declared_samples,
        "analyzed_samples": len(sample_rows),
        "split_counts": split_counts,
        "duplicate_count": duplicate_count,
        "duplicate_group_count": len(duplicate_groups),
        "duplicate_rate": round(duplicate_count / denominator * 100, 2),
        "duplicate_examples": [group_preview(items) for items in duplicate_groups[:5]],
        "leakage_count": len(leakage_groups),
        "leakage_sample_count": leakage_sample_count,
        "leakage_rate": round(leakage_sample_count / denominator * 100, 2),
        "leakage_examples": [group_preview(items) for items in leakage_groups[:5]],
        "missing_hash_count": missing_hash_count,
        "missing_label_count": missing_label_count,
        "missing_label_rate": round(missing_label_count / denominator * 100, 2),
        "invalid_label_count": invalid_label_count,
        "labeled_count": labeled_count,
        "multimodal_contract_count": multimodal_contract_count,
        "approved_review_count": approved_review_count,
        "rejected_review_count": rejected_review_count,
        "pending_review_count": pending_review_count,
        "review_rate": round(approved_review_count / denominator * 100, 2),
        "production_evaluation_eligible_count": production_evaluation_eligible_count,
        "low_quality_count": low_quality_count,
        "low_quality_rate": round(low_quality_count / max(image_quality_analyzed, 1) * 100, 2),
        "corrupt_count": corrupt_count,
        "image_quality_analyzed_samples": image_quality_analyzed,
        "comparison": comparison,
        "blocking_issues": blocking_issues,
        "warnings": warnings,
        "can_train": not blocking_issues,
        "production_evaluation_blocking_issues": production_evaluation_blocking_issues,
        "can_production_evaluate": not production_evaluation_blocking_issues,
    }


def parse_video_device(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["config_json"])
    row["config"] = row.pop("config_json", {}) or {}
    return row


def parse_gb_platform(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["config_json"])
    row["config"] = row.pop("config_json", {}) or {}
    row["catalog_subscribe"] = bool(row.get("catalog_subscribe"))
    auth_mode = str(row["config"].get("gateway_auth_mode", "")).strip().lower()
    if auth_mode not in {"none", "bearer", "basic", "query"}:
        auth_mode = "bearer" if row.get("gateway_secret_ref") else "none"
    row["gateway_auth_mode"] = auth_mode
    row["gateway_auth_username"] = str(row["config"].get("gateway_auth_username", ""))
    row["gateway_auth_param"] = str(row["config"].get("gateway_auth_param", "access_token"))
    row["has_sip_password"] = bool(row.get("secret_ref"))
    row["has_gateway_credential"] = bool(row.get("gateway_secret_ref"))
    row["health"] = {
        "gateway": {"state": row.get("gateway_state", "unknown"), "checked_at": row.get("gateway_checked_at")},
        "registration": {"state": row.get("registration_state", "unregistered"), "registered_at": row.get("registered_at")},
        "heartbeat": {
            "state": row.get("heartbeat_state", "unknown"),
            "last_at": row.get("last_heartbeat_at"),
            "deadline_at": row.get("heartbeat_deadline_at"),
            "threshold_cycles": 3,
        },
        "catalog": {
            "state": row.get("catalog_state", "never_synced"),
            "synced_at": row.get("catalog_synced_at"),
            "channel_count": int(row.get("channel_count") or 0),
            "error": row.get("catalog_error", ""),
        },
    }
    return row


def parse_gb_play_session(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["gateway_result_json"])
    row["gateway_result"] = row.pop("gateway_result_json", {}) or {}
    row["port_released"] = bool(row.get("port_released"))
    return row


def gb_catalog_item_status(entry: Dict[str, Any]) -> str:
    raw = entry.get("status", entry.get("Status", entry.get("online", entry.get("Online"))))
    if isinstance(raw, bool):
        return "在线" if raw else "离线"
    value = str(raw or "").strip().lower()
    if value in {"on", "online", "ok", "ready", "1", "true", "在线"}:
        return "在线"
    if value in {"off", "offline", "down", "0", "false", "离线"}:
        return "离线"
    return "状态未知"


def parse_annotation_task(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["config_json"])
    row["config"] = row.pop("config_json", {}) or {}
    return row


def parse_model(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["metadata_json", "model_card_json", "input_schema_json", "output_schema_json", "runtime_json", "lineage_json"])
    row["metadata"] = row.pop("metadata_json", {}) or {}
    row["model_card"] = row.pop("model_card_json", {}) or {}
    row["input_schema"] = row.pop("input_schema_json", {}) or {}
    row["output_schema"] = row.pop("output_schema_json", {}) or {}
    row["runtime"] = row.pop("runtime_json", {}) or {}
    row["lineage"] = row.pop("lineage_json", {}) or {}
    return row


def _contract_type_matches(value: Any, expected: str) -> bool:
    expected = expected.lower()
    if expected in {"array", "list"}:
        return isinstance(value, list)
    if expected in {"object", "dict", "map"}:
        return isinstance(value, dict)
    if expected in {"string", "str", "text"}:
        return isinstance(value, str)
    if expected in {"number", "float"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected in {"integer", "int"}:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected in {"boolean", "bool"}:
        return isinstance(value, bool)
    if expected in {"null", "none"}:
        return value is None
    return True


def validate_model_output_contract(result: Any, schema: Dict[str, Any]) -> Tuple[Optional[bool], List[str]]:
    if not schema:
        return None, []
    errors: List[str] = []
    expected_root = schema.get("type")
    if isinstance(expected_root, str) and not _contract_type_matches(result, expected_root):
        return False, ["返回根节点应为 {}".format(expected_root)]
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else None
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    if properties is not None:
        if not isinstance(result, dict):
            return False, ["返回根节点必须是对象"]
        for key in required:
            if str(key) not in result:
                errors.append("缺少必填字段 {}".format(key))
        for key, declaration in properties.items():
            if key not in result or not isinstance(declaration, dict):
                continue
            expected = declaration.get("type")
            if isinstance(expected, str) and not _contract_type_matches(result[key], expected):
                errors.append("字段 {} 应为 {}".format(key, expected))
    elif isinstance(result, dict):
        for key, declaration in schema.items():
            if key in {"$schema", "title", "description", "additionalProperties"}:
                continue
            expected = declaration if isinstance(declaration, str) else declaration.get("type") if isinstance(declaration, dict) else None
            if key not in result:
                errors.append("缺少约定字段 {}".format(key))
            elif isinstance(expected, str) and not _contract_type_matches(result[key], expected):
                errors.append("字段 {} 应为 {}".format(key, expected))
    return not errors, errors[:20]


def attach_model_health(conn: sqlite3.Connection, items: List[Dict[str, Any]], selected_project_id: str) -> None:
    for item in items:
        runs = conn.execute(
            """SELECT status,latency_ms,schema_valid,schema_errors_json,created_at,completed_at
               FROM model_inference_runs WHERE project_id = ? AND model_id = ?
               ORDER BY created_at DESC LIMIT 100""",
            (selected_project_id, item["id"]),
        ).fetchall()
        completed = [row for row in runs if row["status"] == "completed"]
        latencies = sorted(float(row["latency_ms"] or 0) for row in completed)
        p95 = latencies[max(0, math.ceil(len(latencies) * 0.95) - 1)] if latencies else 0.0
        latest_completed = completed[0] if completed else None
        schema_state = "unknown"
        schema_errors: List[str] = []
        if latest_completed and int(latest_completed["schema_valid"] or 0) >= 0:
            schema_state = "valid" if int(latest_completed["schema_valid"]) == 1 else "invalid"
            try:
                parsed_errors = json.loads(latest_completed["schema_errors_json"] or "[]")
                schema_errors = parsed_errors if isinstance(parsed_errors, list) else []
            except json.JSONDecodeError:
                schema_errors = []

        evaluation_evidence: Optional[Dict[str, Any]] = None
        evaluation_rows = conn.execute(
            """SELECT id,status,report_json,completed_at FROM evaluations
               WHERE project_id = ? AND data_origin = 'real' ORDER BY COALESCE(completed_at,created_at) DESC LIMIT 100""",
            (selected_project_id,),
        ).fetchall()
        for evaluation in evaluation_rows:
            try:
                report = json.loads(evaluation["report_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if str((report.get("bindings") or {}).get("model_id", "")) != item["id"]:
                continue
            gate_summary = report.get("gate_summary") or {}
            evaluation_evidence = {
                "id": evaluation["id"],
                "status": evaluation["status"],
                "completed_at": evaluation["completed_at"],
                "release_eligible": bool(gate_summary.get("release_eligible")),
                "required_passed": bool(gate_summary.get("required_passed")),
            }
            break

        approval = conn.execute(
            """SELECT id,status,reviewed_at,reviewer_name FROM release_approvals
               WHERE project_id = ? AND entity_type = 'model' AND entity_id = ?
               ORDER BY requested_at DESC LIMIT 1""",
            (selected_project_id, item["id"]),
        ).fetchone()
        runtime = item.get("runtime") if isinstance(item.get("runtime"), dict) else {}
        configured_callable = bool(
            runtime.get("runnable", True) is not False
            and not runtime.get("conversion_required")
            and not runtime.get("deployment_required")
            and (item.get("artifact_uri") or runtime.get("endpoint") or runtime.get("integration_id"))
        )
        evaluation_passed = bool(
            evaluation_evidence
            and evaluation_evidence["status"] == "通过"
            and evaluation_evidence["release_eligible"]
        )
        approval_passed = bool(approval and approval["status"] == "已通过")
        callable_verified = bool(completed) or evaluation_passed
        success_rate = round(len(completed) / len(runs) * 100, 2) if runs else 0.0
        reliability_ready = bool(success_rate >= 99.0) if runs else evaluation_passed
        item["health"] = {
            "registered": True,
            "configured_callable": configured_callable,
            "callable_verified": callable_verified,
            "reliability_ready": reliability_ready,
            "evaluation_passed": evaluation_passed,
            "production_approved": approval_passed,
            "production_ready": bool(configured_callable and callable_verified and reliability_ready and evaluation_passed and approval_passed and schema_state != "invalid"),
            "inference_window": len(runs),
            "success_rate": success_rate,
            "p95_latency_ms": round(p95, 2),
            "last_success_at": latest_completed["completed_at"] if latest_completed else None,
            "schema_state": schema_state,
            "schema_errors": schema_errors,
            "evaluation": evaluation_evidence,
            "approval": dict(approval) if approval else None,
        }


def build_model_operations(
    conn: sqlite3.Connection,
    selected_project_id: str,
    model_id: str,
    timestamp: Optional[datetime] = None,
) -> Dict[str, Any]:
    generated_at = timestamp or datetime.now().astimezone()
    recent_start = generated_at - timedelta(hours=24)
    baseline_start = recent_start - timedelta(days=7)
    generated_at_iso = generated_at.isoformat(timespec="seconds")
    recent_start_iso = recent_start.isoformat(timespec="seconds")
    baseline_start_iso = baseline_start.isoformat(timespec="seconds")

    inference_rows = rows_to_dict(conn.execute(
        """SELECT id,status,executor,latency_ms,schema_valid,error,created_at,completed_at
           FROM model_inference_runs
           WHERE project_id = ? AND model_id = ? AND created_at >= ?
           ORDER BY created_at DESC""",
        (selected_project_id, model_id, baseline_start_iso),
    ).fetchall())
    occurrence_rows = rows_to_dict(conn.execute(
        """SELECT o.id,o.event_id,o.detected_at,o.confidence,o.suppression_state,o.evidence_uri,
                  e.state,e.type,e.place,e.camera_id
           FROM event_occurrences o
           JOIN events e ON e.id = o.event_id AND e.project_id = o.project_id
           WHERE o.project_id = ? AND o.model_id = ? AND o.detected_at >= ?
           ORDER BY o.detected_at DESC""",
        (selected_project_id, model_id, baseline_start_iso),
    ).fetchall())

    recent_inference = [row for row in inference_rows if str(row["created_at"]) >= recent_start_iso]
    baseline_inference = [row for row in inference_rows if str(row["created_at"]) < recent_start_iso]
    recent_occurrences = [row for row in occurrence_rows if str(row["detected_at"]) >= recent_start_iso]
    baseline_occurrences = [row for row in occurrence_rows if str(row["detected_at"]) < recent_start_iso]

    def summarize_inference(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        completed = [row for row in rows if row["status"] == "completed"]
        failed = [row for row in rows if row["status"] == "failed"]
        terminal_count = len(completed) + len(failed)
        checked = [row for row in completed if int(row.get("schema_valid", -1) or 0) >= 0]
        invalid = [row for row in checked if int(row.get("schema_valid", -1) or 0) == 0]
        latencies = sorted(float(row.get("latency_ms", 0) or 0) for row in completed)
        p95 = latencies[max(0, math.ceil(len(latencies) * 0.95) - 1)] if latencies else None
        return {
            "total_calls": len(rows),
            "terminal_calls": terminal_count,
            "completed_calls": len(completed),
            "failed_calls": len(failed),
            "in_progress_calls": len(rows) - terminal_count,
            "success_rate": round(len(completed) / terminal_count * 100, 2) if terminal_count else None,
            "schema_checked_calls": len(checked),
            "schema_invalid_calls": len(invalid),
            "schema_invalid_rate": round(len(invalid) / len(checked) * 100, 2) if checked else None,
            "p95_latency_ms": round(p95, 2) if p95 is not None else None,
        }

    confirmed_states = {"待派单", "待接单", "处置中", "待复核", "已闭环"}

    def summarize_occurrences(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        confirmed = [row for row in rows if row["state"] in confirmed_states]
        rejected = [row for row in rows if row["state"] == "已驳回"]
        labeled_count = len(confirmed) + len(rejected)
        confidences = [float(row.get("confidence", 0) or 0) for row in rows]
        return {
            "occurrences": len(rows),
            "labeled_occurrences": labeled_count,
            "confirmed_occurrences": len(confirmed),
            "rejected_occurrences": len(rejected),
            "pending_occurrences": len(rows) - labeled_count,
            "suppressed_occurrences": sum(1 for row in rows if row.get("suppression_state") != "normal"),
            "average_confidence": round(sum(confidences) / len(confidences), 4) if confidences else None,
            "confirmation_rate": round(len(confirmed) / labeled_count * 100, 2) if labeled_count else None,
            "false_positive_rate": round(len(rejected) / labeled_count * 100, 2) if labeled_count else None,
        }

    current_inference = summarize_inference(recent_inference)
    baseline_inference_summary = summarize_inference(baseline_inference)
    current_outcomes = summarize_occurrences(recent_occurrences)
    baseline_outcomes = summarize_occurrences(baseline_occurrences)

    service_sufficient = bool(
        current_inference["terminal_calls"] >= 10
        and baseline_inference_summary["terminal_calls"] >= 30
    )
    schema_sufficient = bool(
        current_inference["schema_checked_calls"] >= 5
        and baseline_inference_summary["schema_checked_calls"] >= 15
    )
    outcome_sufficient = bool(
        current_outcomes["labeled_occurrences"] >= 10
        and baseline_outcomes["labeled_occurrences"] >= 30
    )

    def delta(current: Optional[float], baseline: Optional[float]) -> Optional[float]:
        if current is None or baseline is None:
            return None
        return round(current - baseline, 2)

    success_delta = delta(current_inference["success_rate"], baseline_inference_summary["success_rate"])
    schema_delta = delta(current_inference["schema_invalid_rate"], baseline_inference_summary["schema_invalid_rate"])
    confirmation_delta = delta(current_outcomes["confirmation_rate"], baseline_outcomes["confirmation_rate"])
    false_positive_delta = delta(current_outcomes["false_positive_rate"], baseline_outcomes["false_positive_rate"])
    recent_p95 = current_inference["p95_latency_ms"]
    baseline_p95 = baseline_inference_summary["p95_latency_ms"]
    latency_ratio = round(recent_p95 / baseline_p95, 3) if recent_p95 is not None and baseline_p95 else None

    issues: List[Dict[str, Any]] = []

    def add_issue(signal: str, severity: str, summary: str, current: Any, baseline: Any) -> None:
        issues.append({
            "signal": signal,
            "severity": severity,
            "summary": summary,
            "current": current,
            "baseline": baseline,
        })

    if service_sufficient and success_delta is not None:
        if success_delta <= -10:
            add_issue("success_rate", "critical", "近24小时调用成功率较基线下降至少10个百分点", current_inference["success_rate"], baseline_inference_summary["success_rate"])
        elif success_delta <= -5:
            add_issue("success_rate", "warning", "近24小时调用成功率较基线下降至少5个百分点", current_inference["success_rate"], baseline_inference_summary["success_rate"])
    if schema_sufficient and schema_delta is not None:
        if schema_delta >= 5:
            add_issue("schema_invalid_rate", "critical", "返回契约失败率较基线上升至少5个百分点", current_inference["schema_invalid_rate"], baseline_inference_summary["schema_invalid_rate"])
        elif schema_delta >= 2:
            add_issue("schema_invalid_rate", "warning", "返回契约失败率较基线上升至少2个百分点", current_inference["schema_invalid_rate"], baseline_inference_summary["schema_invalid_rate"])
    if service_sufficient and latency_ratio is not None:
        if latency_ratio >= 2:
            add_issue("p95_latency", "critical", "P95延迟达到基线的2倍或以上", recent_p95, baseline_p95)
        elif latency_ratio >= 1.5:
            add_issue("p95_latency", "warning", "P95延迟达到基线的1.5倍或以上", recent_p95, baseline_p95)
    if outcome_sufficient and false_positive_delta is not None:
        if false_positive_delta >= 15:
            add_issue("false_positive_rate", "critical", "人工确认误报率较基线上升至少15个百分点", current_outcomes["false_positive_rate"], baseline_outcomes["false_positive_rate"])
        elif false_positive_delta >= 8:
            add_issue("false_positive_rate", "warning", "人工确认误报率较基线上升至少8个百分点", current_outcomes["false_positive_rate"], baseline_outcomes["false_positive_rate"])

    severities = {issue["severity"] for issue in issues}
    if "critical" in severities:
        state, label = "critical", "高风险退化"
        status_summary = "已发现达到严重阈值的线上退化信号，请按证据记录排查模型或接口。"
    elif "warning" in severities:
        state, label = "warning", "需要关注"
        status_summary = "已发现线上指标偏离基线，建议复核调用记录和人工研判结果。"
    elif service_sufficient and outcome_sufficient:
        state, label = "stable", "指标稳定"
        status_summary = "服务调用和人工效果样本均达到门槛，当前未发现达到阈值的退化信号。"
    else:
        state, label = "insufficient_data", "证据不足"
        status_summary = "样本尚未同时达到服务与人工效果门槛，平台不会据此宣称模型稳定或发生漂移。"

    legacy_unattributed = int(conn.execute(
        "SELECT COUNT(*) FROM event_occurrences WHERE project_id = ? AND model_id = ''",
        (selected_project_id,),
    ).fetchone()[0])
    evidence_runs = [{
        "id": row["id"],
        "status": row["status"],
        "executor": row["executor"],
        "latency_ms": round(float(row.get("latency_ms", 0) or 0), 2),
        "schema_state": "unknown" if int(row.get("schema_valid", -1) or 0) < 0 else "valid" if int(row.get("schema_valid", -1) or 0) == 1 else "invalid",
        "error": row.get("error", ""),
        "created_at": row["created_at"],
    } for row in recent_inference[:5]]
    evidence_events = [{
        "occurrence_id": row["id"],
        "event_id": row["event_id"],
        "state": row["state"],
        "type": row["type"],
        "place": row["place"],
        "camera_id": row["camera_id"],
        "confidence": round(float(row.get("confidence", 0) or 0), 4),
        "suppression_state": row["suppression_state"],
        "evidence_uri": row.get("evidence_uri", ""),
        "detected_at": row["detected_at"],
    } for row in recent_occurrences[:5]]

    return {
        "model_id": model_id,
        "generated_at": generated_at_iso,
        "windows": {
            "recent": {"start": recent_start_iso, "end": generated_at_iso, "hours": 24},
            "baseline": {"start": baseline_start_iso, "end": recent_start_iso, "days": 7},
        },
        "minimum_samples": {
            "service": {"recent_terminal_calls": 10, "baseline_terminal_calls": 30},
            "schema": {"recent_checked_calls": 5, "baseline_checked_calls": 15},
            "outcome": {"recent_labeled_occurrences": 10, "baseline_labeled_occurrences": 30},
        },
        "data_sufficiency": {
            "service": {"sufficient": service_sufficient, "recent": current_inference["terminal_calls"], "baseline": baseline_inference_summary["terminal_calls"]},
            "schema": {"sufficient": schema_sufficient, "recent": current_inference["schema_checked_calls"], "baseline": baseline_inference_summary["schema_checked_calls"]},
            "outcome": {"sufficient": outcome_sufficient, "recent": current_outcomes["labeled_occurrences"], "baseline": baseline_outcomes["labeled_occurrences"]},
            "overall": service_sufficient and outcome_sufficient,
        },
        "current": {"inference": current_inference, "outcomes": current_outcomes},
        "baseline": {"inference": baseline_inference_summary, "outcomes": baseline_outcomes},
        "comparison": {
            "success_rate_delta_pp": success_delta,
            "schema_invalid_rate_delta_pp": schema_delta,
            "p95_latency_ratio": latency_ratio,
            "confirmation_rate_delta_pp": confirmation_delta,
            "false_positive_rate_delta_pp": false_positive_delta,
        },
        "status": {"state": state, "label": label, "summary": status_summary, "issues": issues},
        "lineage": {
            "attributed_occurrences_in_window": len(occurrence_rows),
            "legacy_unattributed_project_occurrences": legacy_unattributed,
            "backfill_policy": "历史记录不按模型名称模糊回填；仅新执行记录使用model_id精确归因。",
        },
        "evidence": {"inference_runs": evidence_runs, "event_occurrences": evidence_events},
    }


def parse_model_family(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["tags_json"])
    row["tags"] = row.pop("tags_json", []) or []
    return row


def parse_training(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["config_json", "metrics_json", "artifacts_json"])
    row["config"] = row.pop("config_json", {}) or {}
    row["metrics"] = row.pop("metrics_json", {}) or {}
    row["artifacts"] = row.pop("artifacts_json", []) or []
    return row


def parse_gb_acceptance_run(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["steps_json", "evidence_json"])
    row["steps"] = row.pop("steps_json", []) or []
    row["evidence"] = row.pop("evidence_json", {}) or {}
    for key in [
        "technical_passed", "production_accepted", "external_catalog_confirmed",
        "external_playback_confirmed",
    ]:
        row[key] = bool(row.get(key))
    return row


def local_training_contract_issues(trainer: str, model: Dict[str, Any], dataset: Dict[str, Any]) -> List[str]:
    normalized_trainer = str(trainer).strip().lower()
    task_type = str(dataset.get("task_type", "")).strip().lower()
    model_format = str(model.get("format", "")).strip().lower()
    artifact_uri = str(model.get("artifact_uri", "")).strip()
    runtime = model.get("runtime") if isinstance(model.get("runtime"), dict) else {}
    issues: List[str] = []
    if normalized_trainer == "yolo":
        if not any(token in task_type for token in ("检测", "目标", "yolo", "框")):
            issues.append("YOLO训练只能使用目标检测或画框数据集")
        if not (artifact_uri.lower().endswith(".pt") or model_format in {"pt", "pytorch", "pytorch package"}):
            issues.append("YOLO训练必须绑定真实PT基础模型")
        else:
            try:
                artifact_exists = local_artifact_path(artifact_uri).is_file()
            except OSError:
                artifact_exists = False
            if not artifact_exists:
                issues.append("YOLO基础模型文件不存在或当前服务不可读")
    elif normalized_trainer == "multimodal":
        if not any(token in task_type for token in ("多模态", "图文", "视觉语言", "vlm")):
            issues.append("多模态训练只能使用带图片、问题和标准回答的图文数据集")
        base_model = str(runtime.get("base_model") or runtime.get("model") or artifact_uri).strip()
        model_is_vlm = (
            any(token in model_format for token in ("huggingface", "transformers"))
            or str(runtime.get("trainer", "")).lower() == "multimodal"
            or bool(runtime.get("multimodal"))
        )
        if not model_is_vlm or not base_model:
            issues.append("多模态训练必须绑定Hugging Face/Transformers视觉语言基础模型")
    else:
        issues.append("本地训练只支持YOLO目标检测或多模态LoRA模板")
    return issues


def parse_deployment(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["health_json", "alerts_json", "config_json", "previous_snapshot_json"])
    row["health"] = row.pop("health_json", {}) or {}
    row["alerts"] = row.pop("alerts_json", []) or []
    row["config"] = row.pop("config_json", {}) or {}
    row["previous_snapshot"] = row.pop("previous_snapshot_json", {}) or {}
    if not row.get("integration_id") and not row.get("external_name"):
        row["status"] = "待接入"
    return row


def parse_workflow(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["definition_json"])
    row["definition"] = row.pop("definition_json", {}) or {}
    return row


def parse_workflow_test_case(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["input_json", "expected_json"])
    row["input"] = row.pop("input_json", {}) or {}
    row["expected"] = row.pop("expected_json", {}) or {}
    return row


def parse_evaluation(row: Dict[str, Any], storage_root: Optional[Path] = None) -> Dict[str, Any]:
    parse_json_fields(row, ["report_json", "config_json"])
    row["report"] = row.pop("report_json", {}) or {}
    row["config"] = row.pop("config_json", {}) or {}
    if storage_root is not None:
        for model_role in ("primary", "baseline"):
            model_result = row["report"].get(model_role)
            if not isinstance(model_result, dict):
                continue
            previews = model_result.get("previews")
            if not isinstance(previews, list):
                continue
            for preview in previews:
                if isinstance(preview, dict):
                    normalize_evaluation_artifact_fields(preview, storage_root, str(row.get("id", "")))
    return row


def parse_evaluation_sample(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["detections_json", "ground_truth_json", "semantic_ground_truth_json", "semantic_json", "result_json"])
    row["detections"] = row.pop("detections_json", []) or []
    row["ground_truth"] = row.pop("ground_truth_json", []) or []
    row["semantic_ground_truth"] = row.pop("semantic_ground_truth_json", None)
    row["semantic"] = row.pop("semantic_json", {}) or {}
    row["result"] = row.pop("result_json", {}) or {}
    row["failure_types"] = evaluation_sample_failure_types(row)
    return row


def evaluation_sample_failure_types(sample: Dict[str, Any]) -> List[str]:
    failures: List[str] = []
    if str(sample.get("status", "completed")) != "completed":
        failures.append("inference_error")
    if int(sample.get("false_positives", 0) or 0) > 0:
        failures.append("false_positive")
    if int(sample.get("false_negatives", 0) or 0) > 0:
        failures.append("false_negative")
    return failures


def resolve_evaluation_input_image(storage_root: Path, evaluation_id: str, uri: str) -> Optional[Path]:
    parsed = urlparse(str(uri or ""))
    prefix = "/api/evaluations/{}/artifacts/".format(evaluation_id)
    if not parsed.path.startswith(prefix):
        return None
    filename = unquote(parsed.path[len(prefix):])
    if Path(filename).name != filename or Path(filename).suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        return None
    root = (storage_root / "evaluation_artifacts" / evaluation_id).resolve()
    target = (root / filename).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target if target.is_file() else None


def normalize_evaluation_artifact_fields(payload: Dict[str, Any], storage_root: Path, evaluation_id: str) -> Dict[str, Any]:
    missing = False
    available = False
    for uri_field, state_field in (
        ("input_image_uri", "input_image_state"),
        ("annotated_image_uri", "annotated_image_state"),
    ):
        uri = str(payload.get(uri_field, "") or "").strip()
        if not uri:
            payload[uri_field] = ""
            payload[state_field] = "not_recorded"
        elif resolve_evaluation_input_image(storage_root, evaluation_id, uri) is None:
            payload[uri_field] = ""
            payload[state_field] = "missing"
            missing = True
        else:
            payload[uri_field] = uri
            payload[state_field] = "available"
            available = True
    payload["artifact_state"] = "available" if available else "missing" if missing else "not_recorded"
    return payload


def merge_evaluation_artifact_fallback(payload: Dict[str, Any], fallback: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if fallback:
        for uri_field, state_field in (
            ("input_image_uri", "input_image_state"),
            ("annotated_image_uri", "annotated_image_state"),
        ):
            if payload.get(state_field) != "available" and fallback.get(state_field) == "available":
                payload[uri_field] = fallback.get(uri_field, "")
                payload[state_field] = "available"
            elif payload.get(state_field) == "not_recorded" and fallback.get(state_field) == "missing":
                payload[state_field] = "missing"
    states = {payload.get("input_image_state"), payload.get("annotated_image_state")}
    payload["artifact_state"] = (
        "available" if "available" in states
        else "missing" if "missing" in states
        else "not_recorded"
    )
    return payload


def parse_alarm_datetime(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone() if parsed.tzinfo else parsed.astimezone()


def normalize_alarm_task_config(config: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(config or {})
    numeric_rules = {
        "incident_merge_window_seconds": (300, 30, 86400),
        "alert_window_seconds": (300, 60, 86400),
        "max_alerts_per_window": (20, 1, 1000),
        "alert_sla_minutes": (10, 1, 10080),
        "recovery_after_seconds": (300, 30, 86400),
    }
    for key, (default, minimum, maximum) in numeric_rules.items():
        try:
            value = int(normalized.get(key, default) or default)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="{} 必须是整数".format(key))
        normalized[key] = max(minimum, min(maximum, value))
    silenced_until = str(normalized.get("silenced_until", "") or "").strip()
    if silenced_until:
        parsed = parse_alarm_datetime(silenced_until)
        if not parsed:
            raise HTTPException(status_code=422, detail="静默结束时间格式不正确")
        silenced_until = parsed.isoformat(timespec="seconds")
    normalized["silenced_until"] = silenced_until
    normalized["silence_reason"] = str(normalized.get("silence_reason", "") or "").strip()[:240]
    return normalized


def alarm_rule_snapshot(config: Dict[str, Any], timestamp: Optional[datetime] = None) -> Dict[str, Any]:
    normalized = normalize_alarm_task_config(config)
    current = timestamp or datetime.now().astimezone()
    silenced_until = parse_alarm_datetime(normalized.get("silenced_until"))
    is_silenced = bool(silenced_until and silenced_until > current)
    return {
        "incident_merge_window_seconds": normalized["incident_merge_window_seconds"],
        "alert_window_seconds": normalized["alert_window_seconds"],
        "max_alerts_per_window": normalized["max_alerts_per_window"],
        "alert_sla_minutes": normalized["alert_sla_minutes"],
        "recovery_after_seconds": normalized["recovery_after_seconds"],
        "silenced_until": normalized["silenced_until"],
        "silence_reason": normalized["silence_reason"],
        "is_silenced": is_silenced,
        "silence_remaining_seconds": max(0, round((silenced_until - current).total_seconds())) if is_silenced and silenced_until else 0,
    }


def enrich_event_runtime(item: Dict[str, Any], timestamp: Optional[datetime] = None) -> Dict[str, Any]:
    current = timestamp or datetime.now().astimezone()
    suppression_state = str(item.get("suppression_state") or "normal")
    deadline = parse_alarm_datetime(item.get("sla_deadline_at"))
    acknowledged = parse_alarm_datetime(item.get("acknowledged_at"))
    if suppression_state != "normal":
        sla_status = "not_applicable"
        remaining_seconds = None
    elif not deadline:
        sla_status = "unknown"
        remaining_seconds = None
    elif acknowledged:
        sla_status = "met" if acknowledged <= deadline else "breached"
        remaining_seconds = round((deadline - acknowledged).total_seconds())
    else:
        remaining_seconds = round((deadline - current).total_seconds())
        sla_status = "pending" if remaining_seconds >= 0 else "breached"
    item["sla_status"] = sla_status
    item["sla_remaining_seconds"] = remaining_seconds
    item["needs_attention"] = bool(
        item.get("state") in {"待研判", "待派单", "待接单", "处置中", "待复核"}
        and suppression_state == "normal"
    )
    stage_by_state = {
        "待派单": ("dispatch", "等待派单", "dispatch_deadline_at", 1),
        "待接单": ("acceptance", "等待接单", "acceptance_deadline_at", 2),
        "处置中": ("resolution", "现场处置", "resolution_deadline_at", 2),
        "待复核": ("review", "等待复核", "review_deadline_at", 3),
    }
    stage = stage_by_state.get(str(item.get("state") or ""))
    if stage:
        stage_key, stage_label, deadline_key, escalation_threshold = stage
        if stage_key == "resolution" and not item.get("arrived_at"):
            stage_label = "等待到场反馈"
        operation_deadline = parse_alarm_datetime(item.get(deadline_key))
        operation_remaining = round((operation_deadline - current).total_seconds()) if operation_deadline else None
        operation_status = "breached" if operation_remaining is not None and operation_remaining < 0 else "pending"
        if int(item.get("escalation_level", 0) or 0) >= escalation_threshold:
            operation_status = "escalated"
        item["operation_sla"] = {
            "stage": stage_key,
            "label": stage_label,
            "deadline_at": operation_deadline.isoformat(timespec="seconds") if operation_deadline else None,
            "remaining_seconds": operation_remaining,
            "status": operation_status if operation_deadline else "unknown",
            "escalation_level": int(item.get("escalation_level", 0) or 0),
        }
    else:
        item["operation_sla"] = {
            "stage": "complete" if item.get("state") in {"已闭环", "已驳回"} else "triage",
            "label": "流程已结束" if item.get("state") in {"已闭环", "已驳回"} else "等待研判",
            "deadline_at": None,
            "remaining_seconds": None,
            "status": "complete" if item.get("state") in {"已闭环", "已驳回"} else "pending",
            "escalation_level": int(item.get("escalation_level", 0) or 0),
        }
    return item


def parse_disaster_recovery_run(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    parse_json_fields(item, ["details_json"])
    item["details"] = item.pop("details_json", {}) or {}
    return item


def parse_alarm_task(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["config_json"])
    row["config"] = row.pop("config_json", {}) or {}
    row["rule"] = alarm_rule_snapshot(row["config"])
    return row


def parse_workflow_run(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["definition_snapshot_json", "summary_json"])
    row["definition_snapshot"] = row.pop("definition_snapshot_json", {}) or {}
    row["summary"] = row.pop("summary_json", {}) or {}
    row["is_final_attempt"] = bool(row.get("is_final_attempt", 1))
    return row


def attach_alarm_task_slo(
    conn: sqlite3.Connection,
    items: List[Dict[str, Any]],
    selected_project_id: str,
) -> List[Dict[str, Any]]:
    if not items:
        return items
    task_ids = [str(item["id"]) for item in items]
    placeholders = ",".join(["?"] * len(task_ids))
    current = datetime.now().astimezone()
    cutoff_time = current - timedelta(hours=24)
    cutoff = cutoff_time.isoformat(timespec="seconds")
    rows = rows_to_dict(conn.execute(
        """SELECT task_id,status,duration_ms,candidate_events,summary_json,started_at,completed_at
           FROM workflow_runs WHERE project_id = ? AND task_id IN ({}) AND started_at >= ?
           AND is_final_attempt = 1
           ORDER BY started_at""".format(placeholders),
        [selected_project_id, *task_ids, cutoff],
    ).fetchall())
    grouped: Dict[str, List[Dict[str, Any]]] = {task_id: [] for task_id in task_ids}
    for row in rows:
        grouped.setdefault(str(row["task_id"]), []).append(row)
    for item in items:
        task_runs = grouped.get(str(item["id"]), [])
        successful = [row for row in task_runs if row["status"] == "已完成"]
        failed = [row for row in task_runs if row["status"] == "失败"]
        durations = sorted(max(0, int(row.get("duration_ms", 0) or 0)) for row in task_runs if int(row.get("duration_ms", 0) or 0) > 0)
        p95_index = min(len(durations) - 1, max(0, math.ceil(len(durations) * 0.95) - 1)) if durations else 0
        retry_summaries: List[Dict[str, Any]] = []
        for row in task_runs:
            try:
                summary = json.loads(str(row.get("summary_json") or "{}"))
            except (TypeError, json.JSONDecodeError):
                summary = {}
            retry = summary.get("retry") if isinstance(summary.get("retry"), dict) else {}
            retry_summaries.append(retry)
        retried_runs = sum(1 for retry in retry_summaries if int(retry.get("attempts_made", 1) or 1) > 1)
        retry_attempts = sum(max(0, int(retry.get("attempts_made", 1) or 1) - 1) for retry in retry_summaries)
        recovered_runs = sum(1 for retry in retry_summaries if bool(retry.get("recovered")))
        run_times = [parsed for row in task_runs if (parsed := parse_alarm_datetime(row.get("started_at"))) is not None]
        run_times.sort()
        interval_seconds = max(5, int(item.get("min_interval_seconds", 60) or 60))
        allowed_gap_seconds = max(120, int(math.ceil(interval_seconds * 1.5)))
        expected_runs = max(1, int(math.ceil(24 * 60 * 60 / interval_seconds)))
        required_runs = max(1, int(math.ceil(expected_runs * 0.95)))
        run_gaps = [max(0.0, (later - earlier).total_seconds()) for earlier, later in zip(run_times, run_times[1:])]
        first_run_at = run_times[0] if run_times else None
        last_run_at = run_times[-1] if run_times else None
        latest_gap_seconds = max(0.0, (current - last_run_at).total_seconds()) if last_run_at else None
        max_gap_seconds = max(run_gaps) if run_gaps else latest_gap_seconds
        observed_seconds = (
            min(24 * 60 * 60, max(0.0, (last_run_at - first_run_at).total_seconds()) + interval_seconds)
            if first_run_at and last_run_at else 0.0
        )
        coverage_hours = round(observed_seconds / 3600, 2)
        run_coverage_rate = round(min(1.0, len(task_runs) / expected_runs) * 100, 1)
        success_rate = round(len(successful) / len(task_runs) * 100, 1) if task_runs else None
        p95_duration_ms = durations[p95_index] if durations else None
        continuous = item.get("schedule_mode") == "continuous"
        enabled = item.get("status") == "已启用"
        window_edges_covered = bool(
            first_run_at
            and last_run_at
            and first_run_at <= cutoff_time + timedelta(seconds=allowed_gap_seconds)
            and latest_gap_seconds is not None
            and latest_gap_seconds <= allowed_gap_seconds
        )
        stability_checks = [
            {
                "key": "continuous_schedule",
                "label": "持续调度已启用",
                "passed": bool(continuous and enabled),
                "detail": "持续任务且当前启用" if continuous and enabled else "任务必须采用持续调度并保持启用",
            },
            {
                "key": "window_coverage",
                "label": "覆盖完整24小时窗口",
                "passed": window_edges_covered,
                "detail": "首尾调度均覆盖窗口边界" if window_edges_covered else "仍需持续运行到窗口首尾均有调度记录",
            },
            {
                "key": "run_coverage",
                "label": "计划执行覆盖率不低于95%",
                "passed": len(task_runs) >= required_runs,
                "detail": "实际 {} / 要求至少 {} 次，计划 {} 次".format(len(task_runs), required_runs, expected_runs),
            },
            {
                "key": "success_rate",
                "label": "执行成功率不低于99%",
                "passed": success_rate is not None and success_rate >= 99.0,
                "detail": "{}%".format(success_rate) if success_rate is not None else "暂无运行记录",
            },
            {
                "key": "latency_budget",
                "label": "P95耗时不超过调度周期",
                "passed": p95_duration_ms is not None and p95_duration_ms <= interval_seconds * 1000,
                "detail": "P95 {} ms / 周期 {} ms".format(p95_duration_ms, interval_seconds * 1000) if p95_duration_ms is not None else "暂无耗时证据",
            },
            {
                "key": "circuit_closed",
                "label": "运行保护未熔断",
                "passed": item.get("circuit_state") == "closed",
                "detail": "熔断器关闭" if item.get("circuit_state") == "closed" else "当前状态：{}".format(item.get("circuit_state") or "unknown"),
            },
        ]
        stability_blockers = [check["detail"] for check in stability_checks if not check["passed"]]
        if not continuous:
            stability_status = "not_applicable"
            stability_label = "非持续任务"
        elif not enabled:
            stability_status = "paused"
            stability_label = "任务未启用"
        elif not window_edges_covered or len(task_runs) < required_runs:
            stability_status = "collecting"
            stability_label = "长稳采集中"
        elif stability_blockers:
            stability_status = "failed"
            stability_label = "长稳未通过"
        else:
            stability_status = "passed"
            stability_label = "长稳已通过"
        item["slo"] = {
            "window_hours": 24,
            "runs": len(task_runs),
            "successful_runs": len(successful),
            "failed_runs": len(failed),
            "success_rate": success_rate,
            "p95_duration_ms": p95_duration_ms,
            "candidate_events": sum(int(row.get("candidate_events", 0) or 0) for row in successful),
            "retried_runs": retried_runs,
            "retry_attempts": retry_attempts,
            "recovered_runs": recovered_runs,
            "retry_rate": round(retried_runs / len(task_runs) * 100, 1) if task_runs else None,
            "last_success_at": successful[-1]["completed_at"] if successful else item.get("last_success_at"),
            "last_failure_at": failed[-1]["completed_at"] if failed else item.get("last_failure_at"),
            "stability": {
                "status": stability_status,
                "label": stability_label,
                "qualified": stability_status == "passed",
                "required_hours": 24,
                "coverage_hours": coverage_hours,
                "progress_percent": round(min(100.0, coverage_hours / 24 * 100), 1),
                "window_start": cutoff,
                "window_end": current.isoformat(timespec="seconds"),
                "first_run_at": first_run_at.isoformat(timespec="seconds") if first_run_at else None,
                "last_run_at": last_run_at.isoformat(timespec="seconds") if last_run_at else None,
                "expected_runs": expected_runs,
                "required_runs": required_runs,
                "actual_runs": len(task_runs),
                "run_coverage_rate": run_coverage_rate,
                "allowed_gap_seconds": allowed_gap_seconds,
                "max_gap_seconds": round(max_gap_seconds, 1) if max_gap_seconds is not None else None,
                "latest_gap_seconds": round(latest_gap_seconds, 1) if latest_gap_seconds is not None else None,
                "checks": stability_checks,
                "blocking_reasons": stability_blockers,
                "evaluated_at": current.isoformat(timespec="seconds"),
            },
        }
    return items


def attach_event_timelines(conn: sqlite3.Connection, items: List[Dict[str, Any]], selected_project_id: str) -> List[Dict[str, Any]]:
    if not items:
        return items
    event_ids = [str(item["id"]) for item in items]
    placeholders = ",".join(["?"] * len(event_ids))
    rows = conn.execute(
        """SELECT actor,action,entity_id,details_json,created_at FROM audit_logs
           WHERE project_id = ? AND entity_type = 'event' AND entity_id IN ({})
           ORDER BY created_at""".format(placeholders),
        [selected_project_id] + event_ids,
    ).fetchall()
    timelines: Dict[str, List[Dict[str, Any]]] = {event_id: [] for event_id in event_ids}
    for row in rows:
        try:
            details = json.loads(row["details_json"] or "{}")
        except json.JSONDecodeError:
            details = {}
        timelines[str(row["entity_id"])].append({
            "action": row["action"],
            "actor": row["actor"],
            "created_at": row["created_at"],
            "details": details,
        })
    sync_rows = rows_to_dict(conn.execute(
        """SELECT s.*,c.name AS connector_name,c.provider FROM work_order_syncs s
           JOIN work_order_connectors c ON c.id = s.connector_id
           WHERE s.project_id = ? AND s.event_id IN ({}) ORDER BY s.created_at DESC,s.rowid DESC""".format(placeholders),
        [selected_project_id] + event_ids,
    ).fetchall())
    external_work_orders: Dict[str, List[Dict[str, Any]]] = {event_id: [] for event_id in event_ids}
    for sync_row in sync_rows:
        external_work_orders.setdefault(str(sync_row["event_id"]), []).append(parse_work_order_sync(sync_row))
    for item in items:
        item["timeline"] = timelines.get(str(item["id"]), [])
        item["external_work_orders"] = external_work_orders.get(str(item["id"]), [])
    return items


def resolve_canonical_event(
    conn: sqlite3.Connection,
    event_id: str,
    selected_project_id: str,
) -> Dict[str, Any]:
    requested = scoped_row_or_404(conn, "events", event_id, selected_project_id)
    canonical_id = str(requested.get("merged_into_event_id") or "")
    if not canonical_id:
        requested["requested_event_id"] = event_id
        requested["canonical_event_id"] = event_id
        requested["migrated_alias"] = False
        requested["migration_notice"] = ""
        return requested
    canonical = scoped_row_or_404(conn, "events", canonical_id, selected_project_id)
    canonical["requested_event_id"] = event_id
    canonical["canonical_event_id"] = canonical_id
    canonical["migrated_alias"] = True
    canonical["migration_notice"] = "历史事件 {} 已聚合到主事件 {}，原记录仍保留用于审计".format(event_id, canonical_id)
    return canonical


def _json_contains_model_id(value: Any, model_id: str) -> bool:
    if isinstance(value, dict):
        return any(
            (str(key).lower() in {"model_id", "modelid", "base_model_id"} and str(item) == model_id)
            or _json_contains_model_id(item, model_id)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_json_contains_model_id(item, model_id) for item in value)
    return False


def model_reference_details(conn: sqlite3.Connection, selected_project_id: str, model_id: str) -> List[Dict[str, str]]:
    references: List[Dict[str, str]] = []
    seen: Set[Tuple[str, str, str]] = set()

    def add(kind: str, entity_id: str, name: str, detail: str = "") -> None:
        key = (kind, entity_id, detail)
        if key not in seen:
            seen.add(key)
            references.append({"kind": kind, "id": entity_id, "name": name, "detail": detail})

    workflows = conn.execute(
        "SELECT id,name,definition_json FROM workflows WHERE project_id = ?", (selected_project_id,)
    ).fetchall()
    for row in workflows:
        try:
            definition = json.loads(row["definition_json"] or "{}")
        except json.JSONDecodeError:
            definition = {}
        if _json_contains_model_id(definition, model_id):
            add("workflow_draft", str(row["id"]), str(row["name"]), "当前草稿")
    versions = conn.execute(
        """SELECT v.workflow_id,v.version,v.definition_json,w.name
           FROM workflow_versions v JOIN workflows w ON w.id = v.workflow_id
           WHERE v.project_id = ?""",
        (selected_project_id,),
    ).fetchall()
    for row in versions:
        try:
            definition = json.loads(row["definition_json"] or "{}")
        except json.JSONDecodeError:
            definition = {}
        if _json_contains_model_id(definition, model_id):
            add("workflow_version", str(row["workflow_id"]), str(row["name"]), "v{}".format(row["version"]))
    for row in conn.execute(
        "SELECT id,name,status FROM deployments WHERE project_id = ? AND model_id = ?",
        (selected_project_id, model_id),
    ).fetchall():
        add("deployment", str(row["id"]), str(row["name"]), str(row["status"]))
    for row in conn.execute(
        "SELECT id,name,status FROM training_jobs WHERE project_id = ? AND model_id = ?",
        (selected_project_id, model_id),
    ).fetchall():
        add("training", str(row["id"]), str(row["name"]), str(row["status"]))
    for row in conn.execute(
        "SELECT id,name,status,config_json FROM evaluations WHERE project_id = ?",
        (selected_project_id,),
    ).fetchall():
        try:
            config = json.loads(row["config_json"] or "{}")
        except json.JSONDecodeError:
            config = {}
        if str(config.get("model_id", "")) == model_id or str(config.get("baseline_model_id", "")) == model_id:
            add("evaluation", str(row["id"]), str(row["name"]), str(row["status"]))
    return references


def attach_model_references(conn: sqlite3.Connection, items: List[Dict[str, Any]], selected_project_id: str) -> List[Dict[str, Any]]:
    for item in items:
        references = model_reference_details(conn, selected_project_id, str(item["id"]))
        item["references"] = references
        item["references_count"] = len(references)
    return items


def event_incident_key(camera_id: str, event: Dict[str, Any]) -> str:
    event_type = str(event.get("event_type", "unknown")).strip().lower()
    result = event.get("result") if isinstance(event.get("result"), dict) else {}
    inference_result = result.get("result") if isinstance(result.get("result"), dict) else result
    detections = inference_result.get("detections") if isinstance(inference_result, dict) else []
    target = None
    if isinstance(detections, list):
        candidates = [item for item in detections if isinstance(item, dict)]
        if candidates:
            confidence = float(event.get("confidence", 0) or 0)
            target = min(candidates, key=lambda item: abs(float(item.get("confidence", item.get("score", 0)) or 0) - confidence))
    region = "global"
    if isinstance(target, dict) and isinstance(target.get("bbox"), list) and len(target["bbox"]) >= 4:
        left, top, width, height = [float(value) for value in target["bbox"][:4]]
        frame_width = max(1.0, float(result.get("width", 0) or result.get("image_width", 0) or 640))
        frame_height = max(1.0, float(result.get("height", 0) or result.get("image_height", 0) or 360))
        center_x = min(0.999, max(0.0, (left + width / 2) / frame_width))
        center_y = min(0.999, max(0.0, (top + height / 2) / frame_height))
        region = "{}:{}".format(int(center_x * 4), int(center_y * 4))
    raw = "{}|{}|{}".format(camera_id, event_type, region)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def resolve_evidence_file(storage_root: Path, evidence_uri: str) -> Optional[Path]:
    path = urlparse(str(evidence_uri or "")).path
    parts = [part for part in path.split("/") if part]
    target: Optional[Path] = None
    if len(parts) >= 6 and parts[:2] == ["api", "workflow-runs"] and parts[3] == "artifacts":
        run_id, node_id, artifact_index = parts[2], unquote(parts[4]), parts[5]
        # Older URLs can contain an additional escaped segment; only numeric indices are accepted.
        if not artifact_index.isdigit() and len(parts) > 6 and parts[6].isdigit():
            artifact_index = parts[6]
        if artifact_index.isdigit():
            node_key = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:16]
            target = storage_root / "workflow_artifacts" / run_id / "{}-{:02d}.jpg".format(node_key, int(artifact_index))
    elif len(parts) >= 3 and parts[0] == "captures":
        target = storage_root.joinpath(*parts)
    if target is None:
        return None
    resolved_root = storage_root.resolve()
    resolved = target.resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError:
        return None
    return resolved if resolved.is_file() else None


def attach_event_evidence_availability(items: List[Dict[str, Any]], storage_root: Path) -> List[Dict[str, Any]]:
    for item in items:
        evidence_uri = str(item.get("evidence_uri") or "")
        item["evidence_available"] = bool(evidence_uri and resolve_evidence_file(storage_root, evidence_uri))
    return items


def resolve_event_attachment_path(storage_root: Path, event_id: str, uri: str) -> Optional[Path]:
    filename = str(uri or "").strip()
    if not filename or Path(filename).name != filename:
        return None
    root = (storage_root / "event_artifacts" / event_id).resolve()
    target = (root / filename).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target if target.is_file() else None


def parse_event_attachment(row: Dict[str, Any], storage_root: Path) -> Dict[str, Any]:
    item = dict(row)
    item["available"] = resolve_event_attachment_path(storage_root, str(item["event_id"]), str(item["uri"])) is not None
    item["download_uri"] = "/api/events/{}/attachments/{}".format(item["event_id"], item["id"])
    return item


def attach_event_attachments(
    conn: sqlite3.Connection,
    items: List[Dict[str, Any]],
    selected_project_id: str,
    storage_root: Path,
) -> List[Dict[str, Any]]:
    if not items:
        return items
    event_ids = [str(item["id"]) for item in items]
    placeholders = ",".join(["?"] * len(event_ids))
    rows = rows_to_dict(conn.execute(
        """SELECT * FROM event_attachments WHERE project_id = ? AND event_id IN ({})
           ORDER BY created_at,id""".format(placeholders),
        [selected_project_id, *event_ids],
    ).fetchall())
    grouped: Dict[str, List[Dict[str, Any]]] = {event_id: [] for event_id in event_ids}
    for row in rows:
        grouped.setdefault(str(row["event_id"]), []).append(parse_event_attachment(row, storage_root))
    for item in items:
        attachments = grouped.get(str(item["id"]), [])
        arrived_at = str(item.get("arrived_at") or "")
        valid = [attachment for attachment in attachments if attachment["available"] and arrived_at and str(attachment["created_at"]) >= arrived_at]
        item["attachments"] = attachments
        item["attachment_count"] = len(attachments)
        item["valid_attachment_count"] = len(valid)
        item["disposition_evidence_ready"] = bool(valid)
    return items


def event_has_valid_disposition_evidence(
    conn: sqlite3.Connection,
    event: Dict[str, Any],
    storage_root: Path,
) -> bool:
    arrived_at = str(event.get("arrived_at") or "")
    if not arrived_at:
        return False
    rows = rows_to_dict(conn.execute(
        """SELECT * FROM event_attachments WHERE project_id = ? AND event_id = ? AND created_at >= ?
           ORDER BY created_at""",
        (event["project_id"], event["id"], arrived_at),
    ).fetchall())
    return any(resolve_event_attachment_path(storage_root, str(event["id"]), str(row["uri"])) for row in rows)


def detect_event_image_type(header: bytes) -> Optional[Tuple[str, str]]:
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if len(header) >= 12 and header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return None


def persist_event_feedback_sample(
    conn: sqlite3.Connection,
    storage_root: Path,
    selected_project_id: str,
    event: Dict[str, Any],
    dataset: Dict[str, Any],
    note: str,
    actor: str,
) -> Tuple[str, int]:
    evidence = resolve_evidence_file(storage_root, str(event.get("evidence_uri", "")))
    if evidence is None:
        raise HTTPException(status_code=409, detail="事件没有可回流的证据图片，不能只增加数据集计数")
    dataset_id = str(dataset["id"])
    next_version = int(dataset["version"]) + 1
    sample_id = make_id("SAMPLE")
    dataset_root = (storage_root / "dataset_artifacts" / dataset_id).resolve()
    version_root = (dataset_root / "v{}".format(next_version) / "event_feedback" / sample_id).resolve()
    try:
        version_root.relative_to(dataset_root)
    except ValueError:
        raise HTTPException(status_code=400, detail="难例回流目录无效")
    version_root.mkdir(parents=True, exist_ok=False)
    image_path = version_root / "evidence.jpg"
    label_path = version_root / "annotation.json"
    try:
        shutil.copy2(str(evidence), str(image_path))
        try:
            original_result: Any = json.loads(str(event.get("vlm_result", "") or "{}"))
        except json.JSONDecodeError:
            original_result = str(event.get("vlm_result", ""))
        annotation = {
            "schema_version": 1,
            "task": "event_feedback",
            "decision": "false_positive",
            "event_id": event["id"],
            "event_type": event["type"],
            "review_note": note,
            "labels": {"fire": False, "smoke": False, "risk_level": "none"},
            "original_inference": original_result,
        }
        label_path.write_text(json.dumps(annotation, ensure_ascii=False, indent=2), encoding="utf-8")
        image_bytes = image_path.read_bytes()
        image_uri = image_path.relative_to(dataset_root).as_posix()
        label_uri = label_path.relative_to(dataset_root).as_posix()
        timestamp = now_iso()
        conn.execute(
            """INSERT INTO dataset_samples
               (id,project_id,dataset_id,version,media_type,uri,sha256,label_uri,split,source,metadata_json,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sample_id, selected_project_id, dataset_id, next_version, "image", image_uri,
             hashlib.sha256(image_bytes).hexdigest(), label_uri, "unassigned", "event:{}".format(event["id"]),
             json.dumps({"source_event_id": event["id"], "decision": "false_positive", "reviewed_by": actor}, ensure_ascii=False), timestamp),
        )
        sample_count = int(conn.execute(
            "SELECT COUNT(*) FROM dataset_samples WHERE dataset_id = ? AND project_id = ? AND version <= ?",
            (dataset_id, selected_project_id, next_version),
        ).fetchone()[0])
        conn.execute(
            """INSERT INTO dataset_versions
               (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dataset_id, selected_project_id, next_version, "可训练", sample_count, float(dataset.get("quality_score", 0) or 0),
             "", json.dumps({"source": "event_feedback", "event_id": event["id"], "sample_id": sample_id}, ensure_ascii=False),
             dataset.get("lineage_json", "{}"), json.dumps({"feedback_samples": 1}, ensure_ascii=False), 1, actor, timestamp),
        )
        conn.execute(
            "UPDATE datasets SET version = ?, sample_count = ?, status = '可训练', updated_at = ? WHERE id = ? AND project_id = ?",
            (next_version, sample_count, timestamp, dataset_id, selected_project_id),
        )
        return sample_id, next_version
    except Exception:
        shutil.rmtree(version_root, ignore_errors=True)
        raise


def normalize_evaluation_gates(model: Dict[str, Any], values: Dict[str, Any]) -> Dict[str, Any]:
    profile = str(values.get("gate_profile") or "production").strip().lower()
    if profile not in {"production", "exploratory"}:
        raise HTTPException(status_code=422, detail="评测门禁类型必须是 production 或 exploratory")
    requested = dict(values.get("gates") or {})
    model_type = "{} {}".format(model.get("type", ""), model.get("format", "")).lower()
    semantic = any(token in model_type for token in ["多模态", "视觉语言", "vlm", "语言", "openai compatible", "gguf"])
    if profile == "production":
        policy = {
            "min_samples": 30 if semantic else 50,
            "min_success_rate": 0.99,
            "max_p95_latency_ms": 5000 if semantic else 2000,
            "min_precision": 0.85 if semantic else 0.80,
            "min_recall": 0.90 if semantic else 0.85,
            "require_accuracy": True,
        }
        if semantic:
            policy.update({"min_semantic_contract_rate": 0.99, "min_fire_recall": 0.90, "min_smoke_recall": 0.85})
        weaker: List[str] = []
        for key in ["min_samples", "min_success_rate", "min_precision", "min_recall", "min_semantic_contract_rate", "min_fire_recall", "min_smoke_recall"]:
            if key in requested and key in policy and float(requested[key]) < float(policy[key]):
                weaker.append("{} 不得低于 {}".format(key, policy[key]))
        if "max_p95_latency_ms" in requested and float(requested["max_p95_latency_ms"]) > float(policy["max_p95_latency_ms"]):
            weaker.append("max_p95_latency_ms 不得高于 {}".format(policy["max_p95_latency_ms"]))
        if weaker:
            raise HTTPException(status_code=422, detail="生产门禁不能被放宽：{}".format("；".join(weaker)))
        policy.update(requested)
    else:
        policy = {
            "min_samples": max(1, int(requested.get("min_samples", 1))),
            "min_success_rate": max(0.0, min(1.0, float(requested.get("min_success_rate", 0.5)))),
            "max_p95_latency_ms": max(1.0, float(requested.get("max_p95_latency_ms", 30000))),
            "min_precision": max(0.0, min(1.0, float(requested.get("min_precision", 0)))),
            "min_recall": max(0.0, min(1.0, float(requested.get("min_recall", 0)))),
            "require_accuracy": bool(requested.get("require_accuracy", False)),
        }
        if semantic:
            policy.update({
                "min_semantic_contract_rate": max(0.0, min(1.0, float(requested.get("min_semantic_contract_rate", 0)))),
                "min_fire_recall": max(0.0, min(1.0, float(requested.get("min_fire_recall", 0)))),
                "min_smoke_recall": max(0.0, min(1.0, float(requested.get("min_smoke_recall", 0)))),
            })
    policy["_profile"] = profile
    policy["_task_contract"] = "semantic" if semantic else "detection"
    return policy


def _workflow_node(raw: Any, index: int) -> Dict[str, Any]:
    if isinstance(raw, str):
        node_id = raw
        title = {
            "source": "GB28181视频源", "sample": "抽帧采样", "detect": "烟火目标检测",
            "track": "多目标跟踪", "window": "连续命中窗口", "vlm": "VLM二次复核",
            "event": "生成标准事件",
        }.get(raw, raw)
        data: Dict[str, Any] = {}
    elif isinstance(raw, dict):
        node_id = str(raw.get("id", "node-{}".format(index)))
        data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        title = str(data.get("title", raw.get("title", node_id)))
    else:
        node_id = "node-{}".format(index)
        title = node_id
        data = {}
    kind = str(data.get("kind", ""))
    lowered = "{} {}".format(node_id, title).lower()
    if not kind:
        if node_id == "source" or any(token in lowered for token in ["视频源", "camera", "input"]):
            kind = "source"
        elif node_id == "event" or any(token in lowered for token in ["事件输出", "webhook", "日志"]):
            kind = "output"
        elif any(token in lowered for token in ["检测", "跟踪", "model"]):
            kind = "model"
        elif any(token in lowered for token in ["窗口", "阈值", "去重", "条件"]):
            kind = "logic"
        else:
            kind = "process"
    input_type = str(data.get("inputType", ""))
    output_type = str(data.get("outputType", ""))
    legacy_types = {
        "source": ("", "VideoStream"), "sample": ("VideoStream", "Frame"),
        "detect": ("Frame", "Detection[]"), "track": ("Detection[]", "Detection[]"),
        "window": ("Detection[]", "Detection[]"), "vlm": ("Detection[]", "JSON"),
        "event": ("JSON", "Event"),
    }
    if node_id in legacy_types:
        default_input, default_output = legacy_types[node_id]
        input_type = input_type or default_input
        output_type = output_type or default_output
    config = data.get("config") if isinstance(data.get("config"), dict) else {}
    operation = str(config.get("operation", ""))
    is_condition = operation == "threshold" or "阈值" in title
    return {
        "id": node_id,
        "title": title,
        "kind": kind,
        "meta": str(data.get("meta", "")),
        "input_type": input_type,
        "output_type": output_type,
        "operation": operation,
        "is_condition": is_condition,
        "config": config,
    }


def validate_workflow_definition(definition: Dict[str, Any]) -> Dict[str, Any]:
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    raw_nodes = definition.get("nodes", [])
    raw_edges = definition.get("edges", [])
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return {"valid": False, "errors": [{"code": "NO_NODES", "message": "工作流至少需要一个节点"}], "warnings": [], "node_count": 0, "edge_count": 0, "topological_order": []}
    if not isinstance(raw_edges, list):
        raw_edges = []
    nodes = [_workflow_node(raw, index) for index, raw in enumerate(raw_nodes)]
    node_ids = [node["id"] for node in nodes]
    node_map = {node["id"]: node for node in nodes}
    if len(node_ids) != len(set(node_ids)):
        errors.append({"code": "DUPLICATE_NODE", "message": "节点 ID 必须唯一"})
    edges: List[Dict[str, str]] = []
    seen_edges = set()
    for index, raw in enumerate(raw_edges):
        if isinstance(raw, list) and len(raw) >= 2:
            source, target = str(raw[0]), str(raw[1])
            data_type = ""
            source_handle = ""
            target_handle = ""
        elif isinstance(raw, dict):
            source, target = str(raw.get("source", "")), str(raw.get("target", ""))
            edge_data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
            data_type = str(edge_data.get("dataType", ""))
            source_handle = str(raw.get("sourceHandle", raw.get("source_handle", "")) or "")
            target_handle = str(raw.get("targetHandle", raw.get("target_handle", "")) or "")
        else:
            errors.append({"code": "INVALID_EDGE", "message": "第 {} 条连线格式无效".format(index + 1)})
            continue
        if not source or not target or source not in node_map or target not in node_map:
            errors.append({"code": "MISSING_ENDPOINT", "message": "连线 {} → {} 引用了不存在的节点".format(source or "?", target or "?")})
            continue
        if source == target:
            errors.append({"code": "SELF_LOOP", "message": "节点 {} 不能连接自身".format(source), "node_id": source})
            continue
        key = (source, target, source_handle, target_handle)
        if key in seen_edges:
            warnings.append({"code": "DUPLICATE_EDGE", "message": "重复连线 {} → {}".format(source, target)})
            continue
        seen_edges.add(key)
        source_output_type = node_map[source]["output_type"]
        expected_type = node_map[target]["input_type"]
        if not source_output_type:
            errors.append({"code": "MISSING_OUTPUT_PORT", "message": "节点“{}”没有输出端口，不能连接到“{}”".format(node_map[source]["title"], node_map[target]["title"]), "node_id": source})
        if not expected_type:
            errors.append({"code": "MISSING_INPUT_PORT", "message": "节点“{}”没有输入端口，不能接收“{}”的输出".format(node_map[target]["title"], node_map[source]["title"]), "node_id": target})
        inferred_type = data_type or source_output_type
        if inferred_type and expected_type and inferred_type != expected_type and expected_type != "Any":
            errors.append({"code": "TYPE_MISMATCH", "message": "{} 输出 {}，但 {} 需要 {}".format(node_map[source]["title"], inferred_type, node_map[target]["title"], expected_type), "node_id": target})
        edges.append({"source": source, "target": target, "source_handle": source_handle, "target_handle": target_handle})
    incoming = {node_id: 0 for node_id in node_ids}
    outgoing: Dict[str, List[str]] = {node_id: [] for node_id in node_ids}
    for edge in edges:
        outgoing[edge["source"]].append(edge["target"])
        incoming[edge["target"]] += 1
    queue = [node_id for node_id in node_ids if incoming[node_id] == 0]
    order: List[str] = []
    cursor = 0
    while cursor < len(queue):
        node_id = queue[cursor]
        cursor += 1
        order.append(node_id)
        for target in outgoing[node_id]:
            incoming[target] -= 1
            if incoming[target] == 0:
                queue.append(target)
    if len(order) != len(node_ids):
        errors.append({"code": "CYCLE", "message": "工作流存在环路，请移除循环连线"})
    source_nodes = [node for node in nodes if node["kind"] == "source"]
    output_nodes = [node for node in nodes if node["kind"] == "output"]
    if not source_nodes:
        errors.append({"code": "NO_SOURCE", "message": "工作流至少需要一个输入或触发节点"})
    if not output_nodes:
        errors.append({"code": "NO_OUTPUT", "message": "工作流至少需要一个事件或输出节点"})
    connected = {edge["source"] for edge in edges} | {edge["target"] for edge in edges}
    reachable_from_source = {node["id"] for node in source_nodes}
    reach_queue = list(reachable_from_source)
    reach_cursor = 0
    while reach_cursor < len(reach_queue):
        source_id = reach_queue[reach_cursor]
        reach_cursor += 1
        for target_id in outgoing.get(source_id, []):
            if target_id not in reachable_from_source:
                reachable_from_source.add(target_id)
                reach_queue.append(target_id)
    incoming_sources: Dict[str, List[str]] = {node_id: [] for node_id in node_ids}
    for edge in edges:
        incoming_sources[edge["target"]].append(edge["source"])
    reaches_output = {node["id"] for node in output_nodes}
    output_queue = list(reaches_output)
    output_cursor = 0
    while output_cursor < len(output_queue):
        target_id = output_queue[output_cursor]
        output_cursor += 1
        for source_id in incoming_sources.get(target_id, []):
            if source_id not in reaches_output:
                reaches_output.add(source_id)
                output_queue.append(source_id)
    for node in nodes:
        if len(nodes) > 1 and node["id"] not in connected:
            errors.append({"code": "DISCONNECTED_NODE", "message": "节点“{}”尚未连接".format(node["title"]), "node_id": node["id"]})
        elif source_nodes and node["id"] not in reachable_from_source:
            errors.append({"code": "UNREACHABLE_FROM_SOURCE", "message": "节点“{}”无法从任何输入或触发节点到达".format(node["title"]), "node_id": node["id"]})
        elif output_nodes and node["id"] not in reaches_output:
            errors.append({"code": "DEAD_END_NODE", "message": "节点“{}”的结果无法到达任何事件或输出节点".format(node["title"]), "node_id": node["id"]})
        if node["meta"] == "待配置":
            errors.append({"code": "UNCONFIGURED_NODE", "message": "节点“{}”仍为待配置".format(node["title"]), "node_id": node["id"]})
        elif node["kind"] in ["source", "model", "ai"] and not node["meta"]:
            warnings.append({"code": "MISSING_METADATA", "message": "节点“{}”未固定来源或模型版本".format(node["title"]), "node_id": node["id"]})
    condition_nodes = [node for node in nodes if node["is_condition"]]
    connected_branches = 0
    fully_connected_conditions = 0
    for node in condition_nodes:
        operator = str(node["config"].get("operator", ">=")).strip()
        if operator not in {">", ">=", "<", "<="}:
            errors.append({"code": "INVALID_CONDITION_OPERATOR", "message": "条件节点“{}”的比较符无效".format(node["title"]), "node_id": node["id"]})
        try:
            confidence = float(node["config"].get("confidence", 0.5))
            if not 0 <= confidence <= 1:
                raise ValueError
        except (TypeError, ValueError):
            errors.append({"code": "INVALID_CONDITION_THRESHOLD", "message": "条件节点“{}”的置信度阈值必须在 0 到 1 之间".format(node["title"]), "node_id": node["id"]})
        handles = {
            edge["source_handle"]
            for edge in edges
            if edge["source"] == node["id"] and edge["source_handle"] in {"true", "false"}
        }
        connected_branches += len(handles)
        if "true" not in handles:
            errors.append({"code": "MISSING_TRUE_BRANCH", "message": "条件节点“{}”的“满足”出口尚未连接".format(node["title"]), "node_id": node["id"]})
        if "false" not in handles:
            errors.append({"code": "MISSING_FALSE_BRANCH", "message": "条件节点“{}”的“不满足”出口尚未连接".format(node["title"]), "node_id": node["id"]})
        if handles == {"true", "false"}:
            fully_connected_conditions += 1
    if not raw_edges and len(nodes) > 1:
        errors.append({"code": "NO_EDGES", "message": "工作流节点尚未连线"})
    required_branches = len(condition_nodes) * 2
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "topological_order": order,
        "nodes": nodes,
        "branch_coverage": {
            "condition_nodes": len(condition_nodes),
            "fully_connected": fully_connected_conditions,
            "required_branches": required_branches,
            "connected_branches": connected_branches,
            "coverage_rate": round(connected_branches / required_branches, 4) if required_branches else 1.0,
        },
    }


def _integration_http_target(provider: str, endpoint: str, config: Dict[str, Any]) -> str:
    override = str(config.get("health_url", "")).strip()
    if override:
        return override
    base = endpoint.rstrip("/")
    provider_lower = provider.lower()
    if "triton" in provider_lower:
        return base if base.endswith("/v2/health/ready") else base + "/v2/health/ready"
    if provider in ["OpenAI Compatible", "vLLM", "TGI"] or "openai" in provider_lower or "vllm" in provider_lower:
        return base + "/models" if base.endswith("/v1") else base + "/v1/models"
    if "label studio" in provider_lower:
        return base + "/api/health"
    if "cvat" in provider_lower:
        return base + "/api/server/about"
    if provider in ["MinIO", "S3"] or "minio" in provider_lower:
        return base + "/minio/health/live"
    return base


def _resolve_probe_secret(secret_ref: str, resolver: Optional[Callable[[str], Optional[str]]] = None) -> Optional[str]:
    prefix = "secret://env/"
    if secret_ref.startswith(prefix):
        return os.environ.get(secret_ref[len(prefix):])
    if resolver and secret_ref.startswith("secret://"):
        return resolver(secret_ref)
    return None


def probe_integration(current: Dict[str, Any], secret_resolver: Optional[Callable[[str], Optional[str]]] = None) -> Dict[str, Any]:
    endpoint = str(current["endpoint"]).strip()
    parsed = urlparse(endpoint)
    scheme = parsed.scheme.lower()
    config = current.get("config") if isinstance(current.get("config"), dict) else {}
    timeout = max(0.5, min(float(config.get("timeout_seconds", 3)), 10.0))
    started = time.perf_counter()
    if scheme in ["http", "https"]:
        target = _integration_http_target(str(current["provider"]), endpoint, config)
        headers = {"User-Agent": "cvops-integration-probe/0.3", "Accept": "application/json,text/plain,*/*"}
        secret = _resolve_probe_secret(str(current.get("secret_ref", "")), secret_resolver)
        auth_mode = str(config.get("gateway_auth_mode", config.get("auth_mode", ""))).strip().lower()
        if not auth_mode:
            auth_mode = "bearer" if secret else "none"
        if secret and auth_mode == "basic":
            username = str(config.get("gateway_auth_username", config.get("auth_username", "")))
            encoded = base64.b64encode("{}:{}".format(username, secret).encode("utf-8")).decode("ascii")
            headers["Authorization"] = "Basic {}".format(encoded)
        elif secret and auth_mode == "query":
            parameter = str(config.get("gateway_auth_param", config.get("auth_param", "access_token"))).strip() or "access_token"
            separator = "&" if "?" in target else "?"
            target = "{}{}{}={}".format(target, separator, quote(parameter, safe=""), quote(secret, safe=""))
        elif secret and auth_mode != "none":
            auth_scheme = str(config.get("gateway_auth_scheme", config.get("auth_scheme", "Bearer"))).strip()
            headers[str(config.get("gateway_auth_header", config.get("auth_header", "Authorization")))] = "{} {}".format(auth_scheme, secret).strip()
        request = urlrequest.Request(target, headers=headers, method="GET")
        try:
            with urlrequest.urlopen(request, timeout=timeout) as response:
                response.read(2048)
                latency = round((time.perf_counter() - started) * 1000, 1)
                return {"network_probe": True, "connected": 200 <= response.status < 400, "status_code": response.status, "latency_ms": latency, "probe_target": target, "error": "", "note": "外部端点响应正常"}
        except urlerror.HTTPError as exc:
            latency = round((time.perf_counter() - started) * 1000, 1)
            auth_error = exc.code in [401, 403]
            return {"network_probe": True, "connected": False, "status_code": exc.code, "latency_ms": latency, "probe_target": target, "error": "认证失败" if auth_error else "HTTP {}".format(exc.code), "note": "端点可达，但{}".format("密钥引用不可用或权限不足" if auth_error else "健康检查未通过")}
        except Exception as exc:
            return {"network_probe": True, "connected": False, "latency_ms": round((time.perf_counter() - started) * 1000, 1), "probe_target": target, "error": str(exc)[:300], "note": "无法连接外部端点"}
    if scheme in ["s3", "minio"]:
        endpoint_url = str(config.get("endpoint_url", "")).strip()
        if endpoint_url:
            nested = dict(current)
            nested["endpoint"] = endpoint_url
            return probe_integration(nested, secret_resolver)
        return {"network_probe": False, "connected": False, "latency_ms": None, "probe_target": endpoint, "error": "", "note": "对象存储桶 URI 配置有效；需配置 endpoint_url 才能执行网络探测"}
    default_ports = {"rtsp": 554, "rtsps": 322, "gb28181": 5060, "grpc": 8001, "kafka": 9092, "pulsar": 6650, "mqtt": 1883}
    if scheme in default_ports:
        host = parsed.hostname
        port = parsed.port or default_ports[scheme]
        if not host:
            return {"network_probe": False, "connected": False, "latency_ms": None, "probe_target": endpoint, "error": "缺少主机名", "note": "地址无法探测"}
        if scheme == "gb28181" and str(config.get("transport", "TCP")).upper() == "UDP":
            return {"network_probe": False, "connected": False, "latency_ms": None, "probe_target": "{}:{}".format(host, port), "error": "", "note": "GB28181 UDP 需要完成 SIP 注册；当前仅验证配置"}
        try:
            with socket.create_connection((host, port), timeout=timeout) as client:
                if scheme in ["rtsp", "rtsps"]:
                    client.settimeout(timeout)
                    client.sendall("OPTIONS {} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: CVOPS\r\n\r\n".format(endpoint).encode("ascii", errors="ignore"))
                    response = client.recv(256).decode("latin-1", errors="ignore")
                    if not response.startswith("RTSP/"):
                        raise ConnectionError("未收到有效RTSP响应")
                latency = round((time.perf_counter() - started) * 1000, 1)
                return {"network_probe": True, "connected": True, "latency_ms": latency, "probe_target": "{}:{}".format(host, port), "error": "", "note": "TCP端点可达" if scheme not in ["rtsp", "rtsps"] else "RTSP服务响应正常"}
        except Exception as exc:
            return {"network_probe": True, "connected": False, "latency_ms": round((time.perf_counter() - started) * 1000, 1), "probe_target": "{}:{}".format(host, port), "error": str(exc)[:300], "note": "网络连接失败"}
    return {"network_probe": False, "connected": False, "latency_ms": None, "probe_target": endpoint, "error": "", "note": "协议配置有效，但当前没有对应网络探针"}


def call_gb_gateway(
    platform: Dict[str, Any],
    action: str,
    secret_resolver: Callable[[str], Optional[str]],
    extra_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    config = platform.get("config") if isinstance(platform.get("config"), dict) else {}
    path_key = {"register": "register_path", "unregister": "unregister_path", "heartbeat": "heartbeat_path", "catalog": "catalog_path", "play": "play_path", "stop_play": "stop_play_path"}[action]
    path = str(config.get(path_key, "")).strip()
    base_url = str(platform.get("gateway_base_url", "")).rstrip("/")
    if not base_url:
        raise ValueError("请先配置 WVP-GB28181 或自定义 SIP 网关地址")
    if not path:
        raise ValueError("当前网关未配置 {}，请按网关版本填写适配器路径".format(path_key))
    target = path if path.startswith("http://") or path.startswith("https://") else base_url + "/" + path.lstrip("/")
    method = str(config.get("{}_method".format(action), "GET" if action == "catalog" else "POST")).upper()
    sip_secret = secret_resolver(str(platform.get("secret_ref", ""))) if platform.get("secret_ref") else None
    payload = {
        "id": platform["id"],
        "name": platform["name"],
        "direction": platform["direction"],
        "local_sip_id": platform["local_sip_id"],
        "local_domain": platform["local_domain"],
        "local_ip": platform["local_ip"],
        "local_port": platform["local_port"],
        "remote_sip_id": platform["remote_sip_id"],
        "remote_domain": platform["remote_domain"],
        "remote_host": platform["remote_host"],
        "remote_port": platform["remote_port"],
        "transport": platform["transport"],
        "username": platform["username"],
        "password": sip_secret,
        "register_expires": platform["register_expires"],
        "heartbeat_interval": platform["heartbeat_interval"],
        "catalog_subscribe": bool(platform["catalog_subscribe"]),
    }
    if extra_payload:
        payload.update(extra_payload)
    headers = {"User-Agent": "cvops-gb28181-adapter/1.0", "Accept": "application/json"}
    gateway_secret = secret_resolver(str(platform.get("gateway_secret_ref", ""))) if platform.get("gateway_secret_ref") else None
    auth_mode = str(config.get("gateway_auth_mode", "")).strip().lower()
    if auth_mode not in {"none", "bearer", "basic", "query"}:
        auth_mode = "bearer" if gateway_secret else "none"
    if gateway_secret and auth_mode == "basic":
        username = str(config.get("gateway_auth_username", ""))
        encoded = base64.b64encode("{}:{}".format(username, gateway_secret).encode("utf-8")).decode("ascii")
        headers["Authorization"] = "Basic {}".format(encoded)
    elif gateway_secret and auth_mode == "query":
        parameter = str(config.get("gateway_auth_param", "access_token")).strip() or "access_token"
        separator = "&" if "?" in target else "?"
        target = "{}{}{}={}".format(target, separator, quote(parameter, safe=""), quote(gateway_secret, safe=""))
    elif gateway_secret and auth_mode == "bearer":
        headers[str(config.get("gateway_auth_header", "Authorization"))] = "{} {}".format(str(config.get("gateway_auth_scheme", "Bearer")), gateway_secret).strip()
    body = None
    if method != "GET":
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urlrequest.Request(target, data=body, headers=headers, method=method)
    timeout = max(1.0, min(float(config.get("timeout_seconds", 8)), 30.0))
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:
            raw = response.read(5 * 1024 * 1024)
            if not 200 <= response.status < 300:
                raise ValueError("网关返回 HTTP {}".format(response.status))
    except urlerror.HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", errors="replace")
        raise ValueError("网关返回 HTTP {}：{}".format(exc.code, detail[:300])) from exc
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError("无法调用 GB28181 网关：{}".format(str(exc)[:300])) from exc
    if not raw:
        return {"ok": True, "status_code": 204}
    try:
        result = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        result = {"raw": raw.decode("utf-8", errors="replace")[:1000]}
    normalized = result if isinstance(result, dict) else {"items": result}
    if normalized.get("ok") is False:
        raise ValueError(str(normalized.get("error") or normalized.get("note") or "GB28181网关返回失败状态")[:500])
    return normalized


def render_inference_artifacts(storage_root: Path, run_id: str, image_bytes: bytes, execution: Dict[str, Any]) -> Dict[str, Any]:
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise InferenceExecutionError("OpenCV不可用，无法生成识别标注图") from exc
    image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise InferenceExecutionError("输入图片无法生成识别标注图")
    artifact_dir = storage_root / "inference_artifacts" / run_id
    artifact_dir.mkdir(parents=True, exist_ok=False)
    input_path = artifact_dir / "input.jpg"
    annotated_path = artifact_dir / "annotated.jpg"
    annotated = image.copy()
    result = execution.get("result") if isinstance(execution.get("result"), dict) else {}
    detections = result.get("detections") if isinstance(result.get("detections"), list) else []
    height, width = annotated.shape[:2]
    drawn = 0
    for detection in detections[:1000]:
        if not isinstance(detection, dict) or not isinstance(detection.get("bbox"), list) or len(detection["bbox"]) < 4:
            continue
        left, top, box_width, box_height = [float(value) for value in detection["bbox"][:4]]
        x1 = max(0, min(width - 1, int(round(left))))
        y1 = max(0, min(height - 1, int(round(top))))
        x2 = max(x1 + 1, min(width - 1, int(round(left + box_width))))
        y2 = max(y1 + 1, min(height - 1, int(round(top + box_height))))
        class_id = int(detection.get("class_id", 0) or 0)
        color = ((37 + class_id * 67) % 205 + 35, (109 + class_id * 43) % 205 + 35, (229 + class_id * 29) % 205 + 35)
        label = str(detection.get("label") or class_id)
        confidence = float(detection.get("confidence", 0) or 0)
        caption = "{} {:.1f}%".format(label, confidence * 100)
        thickness = max(2, round(min(width, height) / 360))
        cv2.rectangle(annotated, (x1, y1), (x2, y2), color, thickness)
        font_scale = max(0.45, min(width, height) / 1400)
        (text_width, text_height), baseline = cv2.getTextSize(caption, cv2.FONT_HERSHEY_SIMPLEX, font_scale, max(1, thickness - 1))
        text_top = max(0, y1 - text_height - baseline - 7)
        cv2.rectangle(annotated, (x1, text_top), (min(width - 1, x1 + text_width + 10), y1), color, -1)
        cv2.putText(annotated, caption, (x1 + 5, max(text_height + 1, y1 - baseline - 4)), cv2.FONT_HERSHEY_SIMPLEX, font_scale, (255, 255, 255), max(1, thickness - 1), cv2.LINE_AA)
        drawn += 1
    if not cv2.imwrite(str(input_path), image, [cv2.IMWRITE_JPEG_QUALITY, 94]) or not cv2.imwrite(str(annotated_path), annotated, [cv2.IMWRITE_JPEG_QUALITY, 94]):
        shutil.rmtree(artifact_dir, ignore_errors=True)
        raise InferenceExecutionError("识别图片产物保存失败")
    return {
        "input_image_uri": "/api/model-inference-runs/{}/artifacts/input".format(run_id),
        "annotated_image_uri": "/api/model-inference-runs/{}/artifacts/annotated".format(run_id),
        "detection_count": drawn,
    }


def persist_workflow_trace_artifacts(
    storage_root: Path,
    run_id: str,
    traces: List[Dict[str, Any]],
    *,
    max_artifacts_per_node: int = 4,
) -> List[str]:
    import cv2
    import numpy as np

    artifact_root = storage_root / "workflow_artifacts" / run_id
    shutil.rmtree(artifact_root, ignore_errors=True)
    artifact_root.mkdir(parents=True, exist_ok=True)
    all_uris: List[str] = []
    persisted_by_hash: Dict[str, Path] = {}
    per_node_limit = max(1, min(4, int(max_artifacts_per_node)))
    for trace in traces:
        node_id = str(trace.get("node_id", "node"))
        node_key = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:16]
        persisted: List[Dict[str, Any]] = []
        for index, artifact in enumerate(trace.pop("artifacts", [])[:per_node_limit]):
            image = cv2.imdecode(np.frombuffer(artifact.get("jpeg", b""), dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                continue
            annotated = image.copy()
            height, width = annotated.shape[:2]
            detections = artifact.get("detections") if isinstance(artifact.get("detections"), list) else []
            for detection in detections[:100]:
                bbox = detection.get("bbox") if isinstance(detection, dict) else None
                if not isinstance(bbox, list) or len(bbox) < 4:
                    continue
                left, top, box_width, box_height = [float(value) for value in bbox[:4]]
                x1, y1 = max(0, int(left)), max(0, int(top))
                x2, y2 = min(width - 1, int(left + box_width)), min(height - 1, int(top + box_height))
                label = str(detection.get("label", detection.get("class_id", "object")))
                confidence = float(detection.get("confidence", detection.get("score", 0)) or 0)
                color = (41, 91, 235) if label.lower() == "smoke" else (45, 184, 81)
                cv2.rectangle(annotated, (x1, y1), (max(x1 + 1, x2), max(y1 + 1, y2)), color, 2)
                cv2.putText(annotated, "{} {:.1f}%".format(label, confidence * 100), (x1, max(18, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, .52, color, 2, cv2.LINE_AA)
            filename = "{}-{:02d}.jpg".format(node_key, index)
            encoded_ok, encoded = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 92])
            if not encoded_ok:
                continue
            payload = encoded.tobytes()
            content_sha256 = hashlib.sha256(payload).hexdigest()
            target = artifact_root / filename
            duplicate_source = persisted_by_hash.get(content_sha256)
            deduplicated = False
            try:
                if duplicate_source is not None:
                    try:
                        os.link(str(duplicate_source), str(target))
                        deduplicated = True
                    except OSError:
                        target.write_bytes(payload)
                else:
                    target.write_bytes(payload)
                    persisted_by_hash[content_sha256] = target
            except OSError:
                continue
            uri = "/api/workflow-runs/{}/artifacts/{}/{}".format(run_id, quote(node_id, safe=""), index)
            persisted.append({
                "uri": uri,
                "frame_index": artifact.get("frame_index", 0),
                "timestamp_ms": artifact.get("timestamp_ms", 0),
                "width": artifact.get("width", width),
                "height": artifact.get("height", height),
                "detections": detections,
                "content_sha256": content_sha256,
                "deduplicated": deduplicated,
            })
            all_uris.append(uri)
        if persisted:
            trace.setdefault("output_summary", {})["artifacts"] = persisted
    return all_uris


def create_app(db_path: Optional[Path] = None, allow_test_identity: Optional[bool] = None) -> FastAPI:
    resolved_path = init_database(db_path)
    started_at = now_iso()
    schema_version = "2026.08.01.14"
    build_sha = os.environ.get("CVOPS_BUILD_SHA", "").strip() or hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
    storage_root = resolved_path.parent
    disaster_recovery_root = storage_root / "backups"
    disaster_recovery_lock = threading.Lock()
    asset_recovery_lock = threading.Lock()
    captures_root = storage_root / "captures"
    uploads_root = storage_root / "uploads"
    model_artifacts_root = storage_root / "model_artifacts"
    dataset_artifacts_root = storage_root / "dataset_artifacts"
    inference_artifacts_root = storage_root / "inference_artifacts"
    captures_root.mkdir(parents=True, exist_ok=True)
    uploads_root.mkdir(parents=True, exist_ok=True)
    model_artifacts_root.mkdir(parents=True, exist_ok=True)
    dataset_artifacts_root.mkdir(parents=True, exist_ok=True)
    inference_artifacts_root.mkdir(parents=True, exist_ok=True)
    video_runtime = VideoRuntimeManager(resolved_path)
    alarm_scheduler_stop = threading.Event()
    alarm_scheduler_thread: Optional[threading.Thread] = None
    alarm_scheduler_id = "scheduler-{}".format(uuid.uuid4().hex[:12])
    alarm_worker_limit = max(1, min(16, int(os.environ.get("CVOPS_ALARM_WORKERS", "4"))))
    alarm_worker_semaphore = threading.BoundedSemaphore(alarm_worker_limit)
    notification_worker_limit = max(1, min(8, int(os.environ.get("CVOPS_NOTIFICATION_WORKERS", "4"))))
    notification_worker_semaphore = threading.BoundedSemaphore(notification_worker_limit)
    work_order_worker_limit = max(1, min(8, int(os.environ.get("CVOPS_WORK_ORDER_WORKERS", "4"))))
    work_order_worker_semaphore = threading.BoundedSemaphore(work_order_worker_limit)
    storage_monitor = StorageMonitor(storage_root, interval_seconds=60)
    resource_telemetry_monitor = ResourceTelemetryMonitor(
        resolved_path,
        interval_seconds=float(os.environ.get("CVOPS_RESOURCE_TELEMETRY_INTERVAL", "60")),
        retention_hours=int(os.environ.get("CVOPS_RESOURCE_TELEMETRY_RETENTION_HOURS", "168")),
    )

    def stop_expired_gb_session(session: Dict[str, Any]) -> str:
        with connection(resolved_path) as conn:
            platform_row = conn.execute(
                "SELECT * FROM gb_platforms WHERE id = ? AND project_id = ?",
                (session.get("gb_platform_id", ""), session.get("project_id", "")),
            ).fetchone()
        if not platform_row:
            return "关联国标平台已不存在"
        platform = parse_gb_platform(dict(platform_row))
        if not platform.get("config", {}).get("stop_play_path"):
            return "媒体网关未配置停止点播路径"
        try:
            call_gb_gateway(platform, "stop_play", lambda ref: resolve_secret_for_project(str(session.get("project_id", "")), ref), {
                "session_id": session.get("id", ""),
                "stream_id": session.get("gateway_stream_id", ""),
                "device_code": session.get("device_code", ""),
                "channel_code": session.get("channel_code", ""),
            })
        except ValueError as exc:
            return str(exc)[:500]
        return ""

    gb_runtime_monitor = GbRuntimeMonitor(
        resolved_path,
        video_runtime,
        stop_expired_gb_session,
        interval_seconds=float(os.environ.get("CVOPS_GB_MONITOR_INTERVAL", "5")),
    )

    def load_storage_policy() -> Dict[str, Any]:
        with connection(resolved_path) as conn:
            row = conn.execute("SELECT value_json FROM settings WHERE key = 'storage'").fetchone()
        if not row:
            return {}
        try:
            value = json.loads(row["value_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            value = {}
        return value if isinstance(value, dict) else {}

    def prune_auth_sessions() -> int:
        timestamp = now_iso()
        revoked = 0
        with connection(resolved_path) as conn:
            revoked += conn.execute(
                """UPDATE auth_sessions SET revoked_at = ? WHERE revoked_at IS NULL AND (
                   refresh_expires_at <= ? OR user_id IN (SELECT id FROM users WHERE status != '启用'))""",
                (timestamp, timestamp),
            ).rowcount
            user_ids = [str(row["user_id"]) for row in conn.execute(
                "SELECT DISTINCT user_id FROM auth_sessions WHERE revoked_at IS NULL"
            ).fetchall()]
            for user_id in user_ids:
                stale = conn.execute(
                    """SELECT id FROM auth_sessions WHERE user_id = ? AND revoked_at IS NULL
                       ORDER BY last_seen_at DESC, created_at DESC LIMIT -1 OFFSET 5""",
                    (user_id,),
                ).fetchall()
                if stale:
                    ids = [str(row["id"]) for row in stale]
                    conn.execute(
                        "UPDATE auth_sessions SET revoked_at = ? WHERE id IN ({})".format(",".join(["?"] * len(ids))),
                        (timestamp, *ids),
                    )
                    revoked += len(ids)
                    audit(conn, "prune", "auth_session", user_id, {"revoked": len(ids), "max_active_sessions": 5}, actor="系统启动检查")
        return revoked

    def quarantine_unpublished_alarm_tasks() -> int:
        timestamp = now_iso()
        message = "任务绑定的是草稿或缺失的工作流版本，已在服务启动时自动停用；请发布工作流后重新绑定"
        with connection(resolved_path) as conn:
            rows = rows_to_dict(conn.execute(
                "SELECT id,project_id,workflow_id,workflow_version FROM alarm_tasks WHERE status = '已启用' AND workflow_version < 1"
            ).fetchall())
            for row in rows:
                conn.execute(
                    """UPDATE alarm_tasks SET status = '已停用', last_run_status = '已阻止', last_error = ?,
                       next_run_at = NULL, lease_owner = '', lease_expires_at = NULL, updated_at = ? WHERE id = ?""",
                    (message, timestamp, row["id"]),
                )
                audit(conn, "quarantine", "alarm_task", row["id"], {
                    "reason": "unpublished_workflow_version",
                    "workflow_id": row["workflow_id"],
                    "workflow_version": row["workflow_version"],
                }, actor="系统启动检查")
        return len(rows)

    def recover_interrupted_workflow_runs() -> int:
        timestamp = now_iso()
        message = "服务进程已重启，本次同步执行被中断；请检查视频源与模型状态后重新执行"
        with connection(resolved_path) as conn:
            rows = rows_to_dict(conn.execute(
                "SELECT id,workflow_id,summary_json FROM workflow_runs WHERE status = '运行中' AND completed_at IS NULL"
            ).fetchall())
            for row in rows:
                try:
                    summary = json.loads(row.get("summary_json") or "{}")
                except (TypeError, ValueError):
                    summary = {}
                summary.update({
                    "trace_complete": False,
                    "interrupted": True,
                    "recovered_at_startup": timestamp,
                })
                conn.execute(
                    """UPDATE workflow_runs SET status = '失败', error = ?, summary_json = ?, completed_at = ?
                       WHERE id = ? AND status = '运行中' AND completed_at IS NULL""",
                    (message, json.dumps(summary, ensure_ascii=False), timestamp, row["id"]),
                )
                audit(conn, "recover_interrupted", "workflow_run", row["id"], {
                    "workflow_id": row["workflow_id"],
                    "reason": "service_restart",
                }, actor="系统启动检查")
            conn.execute(
                """UPDATE alarm_tasks SET
                       last_run_status = CASE WHEN last_run_status = '运行中' THEN '失败' ELSE last_run_status END,
                       last_error = CASE WHEN last_run_status = '运行中' THEN ? ELSE last_error END,
                       consecutive_failures = CASE WHEN last_run_status = '运行中' THEN consecutive_failures + 1 ELSE consecutive_failures END,
                       total_runs = CASE WHEN last_run_status = '运行中' THEN total_runs + 1 ELSE total_runs END,
                       failed_runs = CASE WHEN last_run_status = '运行中' THEN failed_runs + 1 ELSE failed_runs END,
                       last_failure_at = CASE WHEN last_run_status = '运行中' THEN ? ELSE last_failure_at END,
                       next_run_at = CASE WHEN status = '已启用' AND schedule_mode = 'continuous' THEN ? ELSE next_run_at END,
                       lease_owner = '', lease_expires_at = NULL, updated_at = ?
                   WHERE lease_owner != '' OR last_run_status = '运行中'""",
                (message, timestamp, timestamp, timestamp),
            )
        return len(rows)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        nonlocal alarm_scheduler_thread
        video_runtime.restore()
        storage_monitor.start(load_storage_policy())
        gb_runtime_monitor.start()
        resource_telemetry_monitor.start()
        api.state.quarantined_alarm_tasks = quarantine_unpublished_alarm_tasks()
        api.state.recovered_workflow_runs = recover_interrupted_workflow_runs()
        api.state.pruned_auth_sessions = prune_auth_sessions()
        alarm_scheduler_stop.clear()
        alarm_scheduler_thread = threading.Thread(target=alarm_scheduler_loop, name="alarm-task-scheduler", daemon=True)
        alarm_scheduler_thread.start()
        try:
            yield
        finally:
            alarm_scheduler_stop.set()
            if alarm_scheduler_thread:
                alarm_scheduler_thread.join(timeout=5)
            storage_monitor.stop()
            gb_runtime_monitor.stop()
            resource_telemetry_monitor.stop()
            video_runtime.shutdown()

    api = FastAPI(title="CV运营管理平台 API", version="0.3.0", lifespan=lifespan)
    api.state.db_path = resolved_path
    api.state.storage_root = storage_root
    api.state.secret_cipher = SecretCipher(resolved_path)
    api.state.allow_test_identity = bool(allow_test_identity) if allow_test_identity is not None else os.environ.get("CVOPS_ALLOW_TEST_IDENTITY", "").lower() in {"1", "true", "yes"}
    api.state.started_at = started_at
    api.state.schema_version = schema_version
    api.state.build_sha = build_sha
    api.state.scheduler_id = alarm_scheduler_id
    api.state.notification_worker_limit = notification_worker_limit
    api.state.work_order_worker_limit = work_order_worker_limit
    api.state.quarantined_alarm_tasks = 0
    api.state.recovered_workflow_runs = 0
    api.state.pruned_auth_sessions = 0
    api.state.video_runtime = video_runtime
    api.state.gb_runtime_monitor = gb_runtime_monitor
    api.state.storage_monitor = storage_monitor
    api.state.resource_telemetry_monitor = resource_telemetry_monitor
    api.state.inference_executor = InferenceExecutor()
    if api.state.inference_executor.supports_ultralytics():
        with connection(resolved_path) as conn:
            rows = conn.execute("SELECT id,status,runtime_json FROM models WHERE lower(format) IN ('pt','pth','pytorch') AND deleted_at IS NULL").fetchall()
            for row in rows:
                runtime = json.loads(row["runtime_json"] or "{}")
                runtime.update({
                    "executor": "ultralytics",
                    "conversion_required": False,
                    "conversion_available": True,
                    "deployment_required": False,
                    "runnable": True,
                    "runtime_note": "本机已安装PyTorch与Ultralytics，可直接推理；ONNX导出仅用于跨平台部署或性能优化",
                })
                status = "待评测" if row["status"] == "已登记待转换" else row["status"]
                conn.execute("UPDATE models SET runtime_json = ?, status = ? WHERE id = ?", (json.dumps(runtime, ensure_ascii=False), status, row["id"]))
    if api.state.inference_executor.supports_transformers():
        with connection(resolved_path) as conn:
            rows = conn.execute(
                "SELECT id,artifact_uri,runtime_json FROM models WHERE lower(format) IN ('huggingface','transformers') AND deleted_at IS NULL"
            ).fetchall()
            for row in rows:
                artifact_path = Path(str(row["artifact_uri"] or "")).resolve()
                if not artifact_path.is_dir():
                    continue
                runtime = json.loads(row["runtime_json"] or "{}")
                runtime.update({
                    "executor": "transformers",
                    "online_inference_ready": True,
                    "deployment_required": False,
                    "runnable": True,
                    "device": "cuda",
                    "runtime_note": "本机CUDA、Transformers与本地权重已就绪，可直接上传图片推理",
                })
                conn.execute(
                    "UPDATE models SET runtime_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(runtime, ensure_ascii=False), now_iso(), row["id"]),
                )
    api.state.workflow_executor = WorkflowExecutor(api.state.inference_executor)
    api.state.evaluation_executor = EvaluationExecutor(api.state.inference_executor)
    api.state.evaluation_cancel_events = {}
    api.state.annotation_executor = AnnotationExecutor()
    api.state.training_executor = TrainingExecutor()
    api.state.training_environments = TrainingEnvironmentService(Path(__file__).resolve().parents[1])
    api.state.local_training_manager = LocalTrainingManager(
        resolved_path, storage_root, Path(__file__).resolve().parents[1], api.state.training_environments,
    )
    api.state.deployment_executor = DeploymentExecutor()
    api.mount("/captures", StaticFiles(directory=str(captures_root)), name="captures")
    api.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:4178", "http://127.0.0.1:5173", "http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-Id"],
    )

    access_minutes = max(5, int(os.environ.get("CVOPS_ACCESS_TOKEN_MINUTES", "30")))
    refresh_days = max(1, int(os.environ.get("CVOPS_REFRESH_TOKEN_DAYS", "14")))
    cookie_secure = os.environ.get("CVOPS_COOKIE_SECURE", "").lower() in {"1", "true", "yes"}

    def request_access_token(request: Request) -> str:
        authorization = request.headers.get("Authorization", "")
        if authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        return request.cookies.get("cvops_access", "")

    def issue_auth_session(conn: sqlite3.Connection, user: Dict[str, Any], request: Request, mfa_verified: bool) -> Dict[str, Any]:
        session_id = make_id("SES")
        access_token = generate_token()
        refresh_token = generate_token()
        created_at = now_iso()
        access_expires_at = utc_iso_after(minutes=access_minutes)
        refresh_expires_at = utc_iso_after(days=refresh_days)
        conn.execute(
            """INSERT INTO auth_sessions
               (id,user_id,access_token_hash,refresh_token_hash,access_expires_at,refresh_expires_at,mfa_verified,client_ip,user_agent,created_at,last_seen_at,revoked_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)""",
            (
                session_id,
                user["id"],
                hash_token(access_token),
                hash_token(refresh_token),
                access_expires_at,
                refresh_expires_at,
                int(mfa_verified),
                request.client.host if request.client else "",
                request.headers.get("User-Agent", "")[:500],
                created_at,
                created_at,
            ),
        )
        conn.execute("UPDATE users SET failed_login_count = 0, locked_until = NULL, last_login = ?, updated_at = ? WHERE id = ?", (created_at, created_at, user["id"]))
        stale = conn.execute(
            """SELECT id FROM auth_sessions WHERE user_id = ? AND revoked_at IS NULL
               ORDER BY last_seen_at DESC, created_at DESC LIMIT -1 OFFSET 5""",
            (user["id"],),
        ).fetchall()
        if stale:
            ids = [str(row["id"]) for row in stale]
            conn.execute(
                "UPDATE auth_sessions SET revoked_at = ? WHERE id IN ({})".format(",".join(["?"] * len(ids))),
                (created_at, *ids),
            )
        return {
            "session_id": session_id,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "access_expires_at": access_expires_at,
            "refresh_expires_at": refresh_expires_at,
        }

    def auth_response(payload: Dict[str, Any], tokens: Dict[str, Any]) -> JSONResponse:
        response = JSONResponse(content=payload)
        response.set_cookie(
            "cvops_access",
            tokens["access_token"],
            max_age=access_minutes * 60,
            httponly=True,
            secure=cookie_secure,
            samesite="strict",
            path="/",
        )
        response.set_cookie(
            "cvops_refresh",
            tokens["refresh_token"],
            max_age=refresh_days * 86400,
            httponly=True,
            secure=cookie_secure,
            samesite="strict",
            path="/api/auth",
        )
        return response

    def clear_auth_cookies(response: JSONResponse) -> None:
        response.delete_cookie("cvops_access", path="/")
        response.delete_cookie("cvops_refresh", path="/api/auth")

    def clear_access_cookie(response: JSONResponse) -> None:
        response.delete_cookie("cvops_access", path="/")

    def authenticated_session(conn: sqlite3.Connection, access_token: str) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        if not access_token:
            return None
        row = conn.execute(
            """SELECT s.*, u.name, u.email, u.org, u.role, u.last_login, u.status AS user_status, u.mfa,
                      u.auth_provider, u.password_hash, u.password_change_required,
                      u.mfa_secret_enc, u.mfa_pending_secret_enc
               FROM auth_sessions s JOIN users u ON u.id = s.user_id
               WHERE s.access_token_hash = ? AND s.revoked_at IS NULL""",
            (hash_token(access_token),),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        if is_expired(item["access_expires_at"]):
            return None
        user = {
            "id": item["user_id"], "name": item["name"], "email": item["email"], "org": item["org"],
            "role": item["role"], "last_login": item["last_login"], "status": item["user_status"],
            "mfa": item["mfa"], "auth_provider": item["auth_provider"], "password_hash": item["password_hash"],
            "password_change_required": item["password_change_required"],
            "mfa_secret_enc": item["mfa_secret_enc"], "mfa_pending_secret_enc": item["mfa_pending_secret_enc"],
        }
        conn.execute("UPDATE auth_sessions SET last_seen_at = ? WHERE id = ?", (now_iso(), item["id"]))
        return user, item

    def resolve_secret_value(conn: sqlite3.Connection, selected_project_id: str, secret_ref: str) -> Optional[str]:
        env_value = _resolve_probe_secret(secret_ref)
        if env_value is not None:
            return env_value
        row = conn.execute(
            "SELECT * FROM secrets WHERE project_id = ? AND ref = ? AND status = '启用'",
            (selected_project_id, secret_ref),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        if item.get("expires_at") and is_expired(item["expires_at"]):
            return None
        value = api.state.secret_cipher.decrypt(item["encrypted_value"])
        conn.execute("UPDATE secrets SET last_used_at = ? WHERE id = ?", (now_iso(), item["id"]))
        return value

    def resolve_secret_for_project(selected_project_id: str, secret_ref: str) -> Optional[str]:
        with connection(resolved_path) as secret_conn:
            return resolve_secret_value(secret_conn, selected_project_id, secret_ref)

    permission_by_prefix = [
        ("/api/workspaces", "system.view", "system.manage"),
        ("/api/projects", "system.view", "system.manage"),
        ("/api/users", "system.view", "system.manage"),
        ("/api/settings", "system.view", "system.manage"),
        ("/api/secrets", "system.view", "system.manage"),
        ("/api/integrations", "system.view", "system.manage"),
        ("/api/notification-channels", "system.view", "system.manage"),
        ("/api/notification-deliveries", "system.view", "system.manage"),
        ("/api/work-order-connectors", "system.view", "system.manage"),
        ("/api/work-order-syncs", "system.view", "system.manage"),
        ("/api/audit-logs", "system.view", "system.manage"),
        ("/api/disaster-recovery", "system.view", "system.manage"),
        ("/api/asset-recovery", "system.view", "system.manage"),
        ("/api/video-devices", "video.view", "video.manage"),
        ("/api/gb-platforms", "video.view", "video.manage"),
        ("/api/cameras", "video.view", "video.manage"),
        ("/api/capture-policies", "data.view", "data.manage"),
        ("/api/datasets", "data.view", "data.manage"),
        ("/api/annotation-tasks", "data.view", "data.manage"),
        ("/api/annotation-services", "data.view", "data.manage"),
        ("/api/models", "model.view", "model.manage"),
        ("/api/model-inference-runs", "model.view", "model.manage"),
        ("/api/release-approvals", "model.view", "model.manage"),
        ("/api/model-families", "model.view", "model.manage"),
        ("/api/training-jobs", "model.view", "model.manage"),
        ("/api/training-services", "model.view", "model.manage"),
        ("/api/training-environments", "model.view", "model.manage"),
        ("/api/evaluations", "model.view", "model.manage"),
        ("/api/workflow-runs", "workflow.view", "workflow.manage"),
        ("/api/workflows", "workflow.view", "workflow.manage"),
        ("/api/alarm-tasks", "workflow.view", "workflow.manage"),
        ("/api/alarms", "event.view", "event.manage"),
        ("/api/on-call-shifts", "event.view", "event.manage"),
        ("/api/events", "event.view", "event.manage"),
        ("/api/deployments", "deploy.view", "deploy.manage"),
        ("/api/storage", "resource.view", "resource.manage"),
        ("/api/resource-telemetry", "resource.view", "resource.manage"),
        ("/api/resources", "resource.view", "resource.manage"),
        ("/api/overview", "overview.view", "overview.manage"),
        ("/api/search", "overview.view", "overview.manage"),
    ]
    role_permissions = {
        "平台管理员": {"*"},
        "算法工程师": {"overview.view", "video.view", "data.manage", "model.manage", "workflow.manage", "deploy.manage", "resource.view", "event.view"},
        "数据管理员": {"overview.view", "video.view", "data.manage", "model.view", "workflow.view", "event.view"},
        "运营研判员": {"overview.view", "video.manage", "data.view", "model.view", "workflow.view", "event.manage"},
        "业务访客": {"overview.view", "video.view", "data.view", "model.view", "workflow.view", "event.view"},
    }
    known_permissions = {permission for _, view_permission, manage_permission in permission_by_prefix for permission in (view_permission, manage_permission)}

    def include_implied_view_permissions(granted: Set[str]) -> Set[str]:
        if "*" in granted:
            return granted
        expanded = set(granted)
        expanded.update("{}.view".format(permission[:-7]) for permission in granted if permission.endswith(".manage"))
        return expanded

    def effective_permissions(role: str, permissions_json: Any) -> Set[str]:
        granted = set(role_permissions.get(role, set()))
        try:
            explicit = json.loads(permissions_json or "[]") if isinstance(permissions_json, str) else permissions_json
        except (TypeError, json.JSONDecodeError):
            explicit = []
        if isinstance(explicit, list):
            granted.update(
                permission for permission in explicit
                if isinstance(permission, str) and permission in known_permissions
            )
        return include_implied_view_permissions(granted)

    def security_policy(conn: sqlite3.Connection) -> Dict[str, Any]:
        row = conn.execute("SELECT value_json FROM settings WHERE key = 'security'").fetchone()
        if not row:
            return {"mfa_required": False}
        try:
            value = json.loads(row["value_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            value = {}
        return value if isinstance(value, dict) else {"mfa_required": False}

    def permissions_require_mfa(permissions: Set[str]) -> bool:
        return "*" in permissions or any(permission.endswith(".manage") for permission in permissions)

    def user_permissions(conn: sqlite3.Connection, user: Dict[str, Any]) -> Set[str]:
        if user.get("role") == "平台管理员":
            return {"*"}
        member = conn.execute(
            "SELECT role,permissions_json FROM project_members WHERE project_id = ? AND user_id = ?",
            (DEFAULT_PROJECT_ID, user["id"]),
        ).fetchone()
        if not member:
            return set()
        return effective_permissions(str(member["role"] or user.get("role", "")), member["permissions_json"])

    def user_mfa_enrollment_required(conn: sqlite3.Connection, user: Dict[str, Any]) -> bool:
        return bool(security_policy(conn).get("mfa_required")) and permissions_require_mfa(user_permissions(conn, user)) and not bool(user.get("mfa"))

    @api.middleware("http")
    async def authenticate_and_authorize(request: Request, call_next: Any) -> Any:
        path = request.url.path
        public_paths = {
            "/api/health",
            "/api/auth/login",
            "/api/auth/logout",
            "/api/auth/refresh",
            "/api/auth/mfa/verify",
            "/api/auth/oidc/config",
            "/api/auth/oidc/start",
            "/api/auth/oidc/callback",
        }
        if (not path.startswith("/api") and not path.startswith("/captures")) or path in public_paths or request.method == "OPTIONS":
            return await call_next(request)

        access_token = request_access_token(request)
        auth_session: Optional[Dict[str, Any]] = None
        user: Optional[Dict[str, Any]] = None
        if access_token:
            with connection(Path(request.app.state.db_path)) as conn:
                authenticated = authenticated_session(conn, access_token)
            if not authenticated:
                response = JSONResponse(status_code=401, content={"detail": "登录已过期，请重新登录"})
                # Keep the valid refresh session so the browser can renew an expired access cookie.
                clear_access_cookie(response)
                return response
            user, auth_session = authenticated
        elif request.app.state.allow_test_identity:
            user_id = request.headers.get("X-User-Id", "USR-001")
            with connection(Path(request.app.state.db_path)) as conn:
                row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row:
                user = dict(row)
        if not user:
            return JSONResponse(status_code=401, content={"detail": "请先登录"})
        if user["status"] != "启用":
            return JSONResponse(status_code=403, content={"detail": "用户已停用"})
        request.state.user = user
        request.state.auth_session = auth_session
        user_id = str(user["id"])
        selected_project_id = DEFAULT_PROJECT_ID
        with connection(Path(request.app.state.db_path)) as conn:
            project_row = conn.execute(
                """SELECT p.*, w.name AS workspace_name, w.code AS workspace_code,
                          pm.role AS member_role, pm.permissions_json, pm.camera_scope_json
                   FROM projects p
                   JOIN workspaces w ON w.id = p.workspace_id
                   LEFT JOIN project_members pm ON pm.project_id = p.id AND pm.user_id = ?
                   WHERE p.id = ? AND p.status = '启用' AND w.status = '启用'""",
                (user_id, selected_project_id),
            ).fetchone()
        if not project_row:
            return JSONResponse(status_code=404, content={"detail": "项目不存在或已停用"})
        project = dict(project_row)
        if user["role"] != "平台管理员" and not project.get("member_role"):
            return JSONResponse(status_code=403, content={"detail": "当前用户不是该项目成员"})
        request.state.project = project
        request.state.effective_role = user["role"] if user["role"] == "平台管理员" else project.get("member_role", user["role"])
        request.state.permissions = effective_permissions(request.state.effective_role, project.get("permissions_json"))
        request.state.password_change_required = bool(user.get("password_change_required"))
        password_change_allowed_paths = {"/api/session", "/api/auth/password", "/api/auth/logout"}
        if request.state.password_change_required and path not in password_change_allowed_paths:
            return JSONResponse(
                status_code=403,
                content={"detail": "当前账号使用临时密码，请先修改密码", "code": "password_change_required"},
            )
        if path.startswith("/captures/"):
            run_id = path.split("/")[2] if len(path.split("/")) > 2 else ""
            with connection(Path(request.app.state.db_path)) as conn:
                permitted_capture = conn.execute(
                    """SELECT 1 FROM capture_runs cr JOIN capture_policies cp ON cp.id = cr.policy_id
                       WHERE cr.id = ? AND cp.project_id = ?""",
                    (run_id, project["id"]),
                ).fetchone()
            if not permitted_capture:
                return JSONResponse(status_code=404, content={"detail": "截帧产物不存在或无访问权限"})
        granted = request.state.permissions
        permission_pair = next(((view_permission, manage_permission) for prefix, view_permission, manage_permission in permission_by_prefix if path.startswith(prefix)), None)
        required = permission_pair[0] if permission_pair and request.method in ["GET", "HEAD"] else permission_pair[1] if permission_pair else None
        if required and "*" not in granted and required not in granted:
            return JSONResponse(status_code=403, content={"detail": "角色“{}”没有{}权限".format(request.state.effective_role, required)})
        with connection(Path(request.app.state.db_path)) as conn:
            mfa_required = bool(security_policy(conn).get("mfa_required")) and permissions_require_mfa(granted)
        mfa_required = mfa_required and (auth_session is not None or not request.app.state.allow_test_identity)
        request.state.mfa_enrollment_required = mfa_required and not bool(user.get("mfa"))
        mfa_allowed_paths = {"/api/session", "/api/auth/password", "/api/auth/mfa/enroll", "/api/auth/mfa/confirm", "/api/auth/logout"}
        if request.state.mfa_enrollment_required and path not in mfa_allowed_paths:
            return JSONResponse(status_code=403, content={"detail": "安全策略要求高权限账号先绑定MFA", "code": "mfa_enrollment_required"})
        if mfa_required and bool(user.get("mfa")) and auth_session and not bool(auth_session.get("mfa_verified")) and path not in mfa_allowed_paths:
            return JSONResponse(status_code=403, content={"detail": "当前会话尚未完成MFA验证", "code": "mfa_verification_required"})
        actor_token = set_current_actor(user["name"])
        project_token = set_current_project(project["id"])
        try:
            return await call_next(request)
        finally:
            reset_current_project(project_token)
            reset_current_actor(actor_token)

    @api.middleware("http")
    async def attach_audit_request_context(request: Request, call_next: Any) -> Any:
        supplied_request_id = request.headers.get("X-Request-Id", "").strip()
        request_id_valid = (
            0 < len(supplied_request_id) <= 128
            and all(character.isalnum() or character in "-_.:" for character in supplied_request_id)
        )
        request_id = supplied_request_id if request_id_valid else "REQ-{}".format(uuid.uuid4().hex.upper())
        direct_client_ip = request.client.host if request.client and request.client.host else "unknown"
        trust_proxy_headers = os.environ.get("CVOPS_TRUST_PROXY_HEADERS", "").lower() in {"1", "true", "yes"}
        forwarded_for = request.headers.get("X-Forwarded-For", "").split(",", 1)[0].strip()
        client_ip = forwarded_for if trust_proxy_headers and forwarded_for else direct_client_ip
        request.state.request_id = request_id
        audit_context_token = set_current_audit_context({
            "request_id": request_id,
            "client_ip": client_ip,
            "user_agent": request.headers.get("User-Agent", "")[:500],
            "request_method": request.method,
            "request_path": request.url.path,
        })
        try:
            response = await call_next(request)
            response.headers["X-Request-Id"] = request_id
            return response
        finally:
            reset_current_audit_context(audit_context_token)

    def db(request: Request) -> Path:
        return Path(request.app.state.db_path)

    def project_id(request: Request) -> str:
        return str(request.state.project["id"])

    def system_manager(request: Request) -> bool:
        permissions = request.state.permissions
        return "*" in permissions or "system.manage" in permissions

    def require_export_resource(request: Request, resource_key: str) -> Tuple[str, str]:
        resource = EXPORT_RESOURCE_PERMISSIONS.get(resource_key)
        if not resource:
            raise HTTPException(status_code=422, detail="不支持的导出资源")
        resource_label, permission = resource
        granted = request.state.permissions
        if "*" not in granted and permission not in granted:
            raise HTTPException(status_code=403, detail="当前角色没有{}的查看权限，不能申请导出".format(resource_label))
        return resource_label, permission

    def expire_export_requests(conn: sqlite3.Connection, selected_project_id: str) -> None:
        rows = conn.execute(
            "SELECT id,expires_at FROM export_requests WHERE project_id = ? AND status IN ('待审批','已批准') AND expires_at IS NOT NULL",
            (selected_project_id,),
        ).fetchall()
        expired_ids = [str(row["id"]) for row in rows if is_expired(str(row["expires_at"] or ""))]
        if expired_ids:
            conn.execute(
                "UPDATE export_requests SET status = '已过期', content_blob = X'', download_token_hash = '', download_token_expires_at = NULL, updated_at = ? WHERE id IN ({})".format(
                    ",".join(["?"] * len(expired_ids))
                ),
                (now_iso(), *expired_ids),
            )

    def storage_policy(request: Request) -> Dict[str, Any]:
        return load_storage_policy()

    def guard_storage_write(request: Request, operation: str, *, essential: bool = False) -> Dict[str, Any]:
        try:
            return assert_write_allowed(
                Path(request.app.state.storage_root),
                operation,
                storage_policy(request),
                essential=essential,
                test_mode=bool(request.app.state.allow_test_identity),
            )
        except StorageGuardError as exc:
            raise HTTPException(
                status_code=507,
                detail=str(exc),
                headers={"X-CVOPS-Storage-State": str(exc.snapshot.get("state", "unknown"))},
            ) from exc

    def accessible_project(conn: sqlite3.Connection, request: Request, target_project_id: str) -> Dict[str, Any]:
        if request.state.user["role"] == "平台管理员":
            return row_or_404(conn, "projects", target_project_id)
        row = conn.execute(
            """SELECT p.* FROM projects p JOIN project_members pm ON pm.project_id = p.id
               WHERE p.id = ? AND pm.user_id = ?""",
            (target_project_id, request.state.user["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="项目不存在或无访问权限")
        return dict(row)

    def camera_scope(request: Request) -> Optional[List[str]]:
        if request.state.effective_role == "平台管理员":
            return None
        raw = request.state.project.get("camera_scope_json") or "[]"
        try:
            scope = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            scope = []
        return [str(item) for item in scope] if scope else None

    def accessible_camera(conn: sqlite3.Connection, request: Request, camera_id: str) -> Dict[str, Any]:
        item = scoped_row_or_404(conn, "cameras", camera_id, project_id(request))
        scope = camera_scope(request)
        if scope is not None and camera_id not in scope:
            raise HTTPException(status_code=404, detail="点位不存在或无访问权限")
        return item

    def effective_capture_policy(conn: sqlite3.Connection, request: Request, policy: Dict[str, Any]) -> Dict[str, Any]:
        item = dict(policy)
        if "全部点位" not in str(item.get("scope", "")):
            return item
        params: List[Any] = [project_id(request)]
        where = "project_id = ?"
        scope = camera_scope(request)
        if scope is not None:
            where += " AND id IN ({})".format(",".join(["?"] * len(scope)))
            params.extend(scope)
        item["scope_count"] = int(conn.execute("SELECT COUNT(*) FROM cameras WHERE {}".format(where), params).fetchone()[0])
        return item

    def camera_stream_state(conn: sqlite3.Connection, request: Request, camera_id: str) -> Dict[str, Any]:
        camera = accessible_camera(conn, request, camera_id)
        conn.execute(
            """INSERT OR IGNORE INTO camera_stream_states (camera_id,project_id,desired_state,state,source_uri,updated_at)
               VALUES (?,?,'stopped','stopped',?,?)""",
            (camera_id, project_id(request), camera.get("stream_uri", ""), now_iso()),
        )
        row = conn.execute(
            """SELECT camera_id,project_id,desired_state,state,source_uri,session_id,playback_mode,gateway_stream_id,requested_at,
                      frames_read,input_fps,effective_fps,width,height,reconnect_count,stall_count,last_frame_gap_ms,
                      first_frame_latency_ms,last_stall_at,last_frame_at,last_error,started_at,updated_at
               FROM camera_stream_states WHERE camera_id = ? AND project_id = ?""",
            (camera_id, project_id(request)),
        ).fetchone()
        item = dict(row)
        alert = conn.execute(
            "SELECT id,level,message,state,first_seen_at,last_seen_at FROM camera_stream_alerts WHERE camera_id = ? AND project_id = ? AND state = 'open' ORDER BY id DESC LIMIT 1",
            (camera_id, project_id(request)),
        ).fetchone()
        item["open_alerts"] = 1 if alert else 0
        item["latest_alert"] = dict(alert) if alert else None
        session = None
        if camera.get("gb_platform_id") and item.get("session_id"):
            session_row = conn.execute(
                "SELECT * FROM gb_play_sessions WHERE id = ? AND project_id = ? AND camera_id = ?",
                (item["session_id"], project_id(request), camera_id),
            ).fetchone()
            session = parse_gb_play_session(dict(session_row)) if session_row else None
        item["gb_session"] = session
        browser_video_suffixes = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".ogv": "video/ogg", ".ogg": "video/ogg"}
        source_path = Path(str(item.get("source_uri") or ""))
        browser_media_type = browser_video_suffixes.get(source_path.suffix.lower())
        gateway_result = session.get("gateway_result", {}) if session else {}
        gateway_play_urls = gateway_result.get("play_urls", {}) if isinstance(gateway_result, dict) else {}
        fmp4_url = str(gateway_play_urls.get("fmp4") or "") if isinstance(gateway_play_urls, dict) else ""
        if item.get("desired_state") == "running" and item.get("playback_mode") == "local_recording" and browser_media_type:
            item["browser_playback_kind"] = "native_video"
            item["browser_playback_url"] = "/api/cameras/{}/stream/file".format(camera_id)
            item["browser_playback_media_type"] = browser_media_type
        elif item.get("desired_state") == "running" and item.get("playback_mode") == "gb28181_gateway" and fmp4_url:
            item["browser_playback_kind"] = "fmp4"
            item["browser_playback_url"] = fmp4_url
            item["browser_playback_media_type"] = "video/mp4"
        else:
            item["browser_playback_kind"] = "mjpeg"
            item["browser_playback_url"] = ""
            item["browser_playback_media_type"] = "multipart/x-mixed-replace"
        return item

    @api.get("/api/health")
    def health(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            conn.execute("SELECT 1").fetchone()
        current_storage = storage_snapshot(Path(request.app.state.storage_root), storage_policy(request))
        service_status = "ok"
        if not request.app.state.allow_test_identity and current_storage["state"] in {"severe", "critical"}:
            service_status = "degraded"
        return {
            "status": service_status,
            "service": "cvops-api",
            "version": api.version,
            "build_sha": api.state.build_sha,
            "started_at": api.state.started_at,
            "schema_version": api.state.schema_version,
            "scheduler_id": api.state.scheduler_id,
            "quarantined_alarm_tasks": api.state.quarantined_alarm_tasks,
            "recovered_workflow_runs": api.state.recovered_workflow_runs,
            "pruned_auth_sessions": api.state.pruned_auth_sessions,
            "storage": current_storage,
            "time": now_iso(),
        }

    @api.post("/api/auth/login")
    def login(payload: LoginRequest, request: Request) -> JSONResponse:
        email = payload.email.strip().lower()
        with connection(db(request)) as conn:
            row = conn.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="账号或密码错误")
            user = dict(row)
            if user["status"] != "启用":
                raise HTTPException(status_code=403, detail="账号已停用，请联系管理员")
            if user.get("locked_until") and not is_expired(user["locked_until"]):
                raise HTTPException(status_code=423, detail="登录失败次数过多，请稍后再试")
            if user.get("auth_provider") != "local" or not user.get("password_hash"):
                raise HTTPException(status_code=401, detail="该账号需要使用统一身份登录")
            if not verify_password(payload.password, user["password_hash"]):
                failures = int(user.get("failed_login_count") or 0) + 1
                locked_until = utc_iso_after(minutes=15) if failures >= 5 else None
                conn.execute(
                    "UPDATE users SET failed_login_count = ?, locked_until = ?, updated_at = ? WHERE id = ?",
                    (failures, locked_until, now_iso(), user["id"]),
                )
                raise HTTPException(status_code=401, detail="账号或密码错误")
            if bool(user.get("mfa")) and user.get("mfa_secret_enc"):
                challenge_id = make_id("MFA")
                conn.execute(
                    "INSERT INTO auth_challenges (id,user_id,kind,metadata_json,expires_at,created_at,consumed_at) VALUES (?,?,?,?,?,?,NULL)",
                    (challenge_id, user["id"], "login_mfa", "{}", utc_iso_after(minutes=5), now_iso()),
                )
                return JSONResponse(content={"status": "mfa_required", "challenge_id": challenge_id, "expires_in": 300, "user": {"name": user["name"], "email": user["email"]}})
            enrollment_required = user_mfa_enrollment_required(conn, user)
            tokens = issue_auth_session(conn, user, request, False)
            audit(conn, "login", "auth_session", tokens["session_id"], {"provider": "local", "mfa": False, "mfa_enrollment_required": enrollment_required}, actor=user["name"])
        return auth_response({
            "status": "authenticated",
            "expires_in": access_minutes * 60,
            "mfa_enrollment_required": enrollment_required,
            "password_change_required": bool(user.get("password_change_required")),
        }, tokens)

    @api.post("/api/auth/mfa/verify")
    def verify_login_mfa(payload: MfaVerifyRequest, request: Request) -> JSONResponse:
        with connection(db(request)) as conn:
            row = conn.execute(
                """SELECT c.expires_at, u.* FROM auth_challenges c JOIN users u ON u.id = c.user_id
                   WHERE c.id = ? AND c.kind = 'login_mfa' AND c.consumed_at IS NULL""",
                (payload.challenge_id,),
            ).fetchone()
            if not row or is_expired(row["expires_at"]):
                raise HTTPException(status_code=401, detail="MFA验证已过期，请重新登录")
            user = dict(row)
            secret = api.state.secret_cipher.decrypt(user["mfa_secret_enc"])
            if not verify_totp(secret, payload.code):
                raise HTTPException(status_code=401, detail="动态验证码错误")
            conn.execute("UPDATE auth_challenges SET consumed_at = ? WHERE id = ?", (now_iso(), payload.challenge_id))
            tokens = issue_auth_session(conn, user, request, True)
            audit(conn, "login", "auth_session", tokens["session_id"], {"provider": user.get("auth_provider", "local"), "mfa": True}, actor=user["name"])
        return auth_response({"status": "authenticated", "expires_in": access_minutes * 60, "mfa_enrollment_required": False}, tokens)

    @api.post("/api/auth/refresh")
    def refresh_auth_session(request: Request) -> JSONResponse:
        refresh_token = request.cookies.get("cvops_refresh", "")
        if not refresh_token:
            raise HTTPException(status_code=401, detail="刷新令牌不存在")
        with connection(db(request)) as conn:
            row = conn.execute(
                """SELECT s.*, u.status AS user_status FROM auth_sessions s JOIN users u ON u.id = s.user_id
                   WHERE s.refresh_token_hash = ? AND s.revoked_at IS NULL""",
                (hash_token(refresh_token),),
            ).fetchone()
            if not row or row["user_status"] != "启用" or is_expired(row["refresh_expires_at"]):
                response = JSONResponse(status_code=401, content={"detail": "刷新令牌已失效"})
                clear_auth_cookies(response)
                return response
            access_token = generate_token()
            next_refresh_token = generate_token()
            access_expires_at = utc_iso_after(minutes=access_minutes)
            refresh_expires_at = utc_iso_after(days=refresh_days)
            conn.execute(
                """UPDATE auth_sessions SET access_token_hash = ?, refresh_token_hash = ?, access_expires_at = ?,
                   refresh_expires_at = ?, last_seen_at = ? WHERE id = ?""",
                (hash_token(access_token), hash_token(next_refresh_token), access_expires_at, refresh_expires_at, now_iso(), row["id"]),
            )
        tokens = {"access_token": access_token, "refresh_token": next_refresh_token, "access_expires_at": access_expires_at, "refresh_expires_at": refresh_expires_at}
        return auth_response({"status": "authenticated", "expires_in": access_minutes * 60}, tokens)

    @api.post("/api/auth/logout")
    def logout(request: Request) -> JSONResponse:
        access_token = request_access_token(request)
        refresh_token = request.cookies.get("cvops_refresh", "")
        if access_token or refresh_token:
            with connection(db(request)) as conn:
                row = conn.execute(
                    """SELECT s.id,u.name FROM auth_sessions s JOIN users u ON u.id = s.user_id
                       WHERE (s.access_token_hash = ? OR s.refresh_token_hash = ?) AND s.revoked_at IS NULL LIMIT 1""",
                    (hash_token(access_token) if access_token else "", hash_token(refresh_token) if refresh_token else ""),
                ).fetchone()
                if row:
                    conn.execute("UPDATE auth_sessions SET revoked_at = ? WHERE id = ?", (now_iso(), row["id"]))
                    audit(conn, "logout", "auth_session", row["id"], {}, actor=row["name"])
        response = JSONResponse(content={"logged_out": True})
        clear_auth_cookies(response)
        return response

    @api.post("/api/auth/password")
    def change_password(payload: PasswordChangeRequest, request: Request) -> Dict[str, Any]:
        timestamp = now_iso()
        with connection(db(request)) as conn:
            user = dict(conn.execute("SELECT * FROM users WHERE id = ?", (request.state.user["id"],)).fetchone())
            if user.get("auth_provider") != "local" or not user.get("password_hash"):
                raise HTTPException(status_code=409, detail="统一身份账号不能在平台修改密码")
            if not verify_password(payload.current_password, user["password_hash"]):
                raise HTTPException(status_code=401, detail="当前密码错误")
            if verify_password(payload.new_password, user["password_hash"]):
                raise HTTPException(status_code=422, detail="新密码不能与当前密码相同")
            conn.execute(
                """UPDATE users SET password_hash = ?, password_changed_at = ?, password_change_required = 0,
                          failed_login_count = 0, locked_until = NULL, updated_at = ? WHERE id = ?""",
                (hash_password(payload.new_password), timestamp, timestamp, user["id"]),
            )
            current_session_id = request.state.auth_session["id"] if request.state.auth_session else ""
            conn.execute(
                "UPDATE auth_sessions SET revoked_at = ? WHERE user_id = ? AND id != ? AND revoked_at IS NULL",
                (timestamp, user["id"], current_session_id),
            )
            audit(conn, "change_password", "user", user["id"], {"revoked_other_sessions": True})
        return {"changed": True, "password_change_required": False}

    @api.post("/api/auth/mfa/enroll")
    def enroll_mfa(request: Request) -> Dict[str, Any]:
        secret = generate_totp_secret()
        encrypted = api.state.secret_cipher.encrypt(secret)
        with connection(db(request)) as conn:
            conn.execute("UPDATE users SET mfa_pending_secret_enc = ?, updated_at = ? WHERE id = ?", (encrypted, now_iso(), request.state.user["id"]))
            audit(conn, "enroll_start", "mfa", request.state.user["id"], {})
        label = quote("CV运营管理平台:{}".format(request.state.user["email"]), safe="")
        uri = "otpauth://totp/{}?{}".format(label, urlencode({"secret": secret, "issuer": "CV运营管理平台", "algorithm": "SHA1", "digits": 6, "period": 30}))
        return {"secret": secret, "otpauth_uri": uri}

    @api.post("/api/auth/mfa/confirm")
    def confirm_mfa(payload: MfaConfirmRequest, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            row = conn.execute("SELECT mfa_pending_secret_enc FROM users WHERE id = ?", (request.state.user["id"],)).fetchone()
            if not row or not row["mfa_pending_secret_enc"]:
                raise HTTPException(status_code=409, detail="请先开始MFA绑定")
            secret = api.state.secret_cipher.decrypt(row["mfa_pending_secret_enc"])
            if not verify_totp(secret, payload.code):
                raise HTTPException(status_code=422, detail="动态验证码错误")
            conn.execute(
                "UPDATE users SET mfa = 1, mfa_secret_enc = mfa_pending_secret_enc, mfa_pending_secret_enc = '', updated_at = ? WHERE id = ?",
                (now_iso(), request.state.user["id"]),
            )
            if request.state.auth_session:
                conn.execute("UPDATE auth_sessions SET mfa_verified = 1 WHERE id = ?", (request.state.auth_session["id"],))
                conn.execute(
                    "UPDATE auth_sessions SET revoked_at = ? WHERE user_id = ? AND id != ? AND revoked_at IS NULL",
                    (now_iso(), request.state.user["id"], request.state.auth_session["id"]),
                )
            audit(conn, "enable", "mfa", request.state.user["id"], {})
        return {"enabled": True}

    @api.post("/api/auth/mfa/disable")
    def disable_mfa(payload: MfaDisableRequest, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            user = dict(conn.execute("SELECT * FROM users WHERE id = ?", (request.state.user["id"],)).fetchone())
            if bool(security_policy(conn).get("mfa_required")) and permissions_require_mfa(request.state.permissions):
                raise HTTPException(status_code=409, detail="当前安全策略要求高权限账号启用MFA，不能停用")
            if not verify_password(payload.password, user.get("password_hash", "")):
                raise HTTPException(status_code=401, detail="当前密码错误")
            conn.execute("UPDATE users SET mfa = 0, mfa_secret_enc = '', mfa_pending_secret_enc = '', updated_at = ? WHERE id = ?", (now_iso(), user["id"]))
            current_session_id = request.state.auth_session["id"] if request.state.auth_session else ""
            conn.execute("UPDATE auth_sessions SET revoked_at = ? WHERE user_id = ? AND id != ? AND revoked_at IS NULL", (now_iso(), user["id"], current_session_id))
            audit(conn, "disable", "mfa", user["id"], {})
        return {"enabled": False}

    def oidc_settings(conn: sqlite3.Connection) -> Dict[str, Any]:
        row = conn.execute("SELECT value_json FROM settings WHERE key = 'oidc'").fetchone()
        return json.loads(row["value_json"]) if row else {"enabled": False}

    def oidc_discovery(issuer: str) -> Dict[str, Any]:
        target = issuer.rstrip("/") + "/.well-known/openid-configuration"
        try:
            with urlrequest.urlopen(urlrequest.Request(target, headers={"Accept": "application/json"}), timeout=5) as response:
                return json.loads(response.read(65536).decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=502, detail="OIDC发现失败：{}".format(str(exc)[:160]))

    @api.get("/api/auth/oidc/config")
    def get_oidc_config(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            config = oidc_settings(conn)
        return {"enabled": bool(config.get("enabled")), "issuer": config.get("issuer", ""), "client_id": config.get("client_id", "")}

    @api.post("/api/auth/oidc/start")
    def start_oidc(payload: OidcStartRequest, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            config = oidc_settings(conn)
            if not config.get("enabled") or not config.get("issuer") or not config.get("client_id"):
                raise HTTPException(status_code=409, detail="OIDC尚未启用")
            discovery = oidc_discovery(str(config["issuer"]))
            verifier = generate_token()
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
            state = generate_token()
            metadata = {
                "verifier": verifier,
                "redirect_uri": payload.redirect_uri,
                "token_endpoint": discovery.get("token_endpoint", ""),
                "userinfo_endpoint": discovery.get("userinfo_endpoint", ""),
                "client_id": config["client_id"],
                "client_secret_ref": config.get("client_secret_ref", ""),
            }
            conn.execute(
                "INSERT INTO auth_challenges (id,user_id,kind,metadata_json,expires_at,created_at,consumed_at) VALUES (?,NULL,'oidc',?,?,?,NULL)",
                (state, json.dumps(metadata), utc_iso_after(minutes=10), now_iso()),
            )
        params = {
            "response_type": "code", "client_id": config["client_id"], "redirect_uri": payload.redirect_uri,
            "scope": " ".join(config.get("scopes") or ["openid", "profile", "email"]), "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        }
        return {"authorization_url": "{}?{}".format(discovery["authorization_endpoint"], urlencode(params))}

    @api.post("/api/auth/oidc/callback")
    def complete_oidc(payload: OidcCallbackRequest, request: Request) -> JSONResponse:
        with connection(db(request)) as conn:
            challenge_row = conn.execute("SELECT * FROM auth_challenges WHERE id = ? AND kind = 'oidc' AND consumed_at IS NULL", (payload.state,)).fetchone()
            if not challenge_row or is_expired(challenge_row["expires_at"]):
                raise HTTPException(status_code=401, detail="OIDC登录状态已失效")
            metadata = json.loads(challenge_row["metadata_json"])
            if not hmac.compare_digest(str(metadata.get("redirect_uri", "")), payload.redirect_uri):
                raise HTTPException(status_code=400, detail="OIDC回调地址不匹配")
            form = {
                "grant_type": "authorization_code", "code": payload.code, "redirect_uri": payload.redirect_uri,
                "client_id": metadata["client_id"], "code_verifier": metadata["verifier"],
            }
            secret_ref = str(metadata.get("client_secret_ref", ""))
            if secret_ref:
                client_secret = resolve_secret_value(conn, DEFAULT_PROJECT_ID, secret_ref)
                if not client_secret:
                    raise HTTPException(status_code=409, detail="OIDC客户端密钥引用不可用")
                form["client_secret"] = client_secret
            try:
                token_request = urlrequest.Request(metadata["token_endpoint"], data=urlencode(form).encode("utf-8"), headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}, method="POST")
                with urlrequest.urlopen(token_request, timeout=8) as response:
                    token_payload = json.loads(response.read(65536).decode("utf-8"))
                access_token = token_payload.get("access_token", "")
                userinfo_request = urlrequest.Request(metadata["userinfo_endpoint"], headers={"Accept": "application/json", "Authorization": "Bearer {}".format(access_token)})
                with urlrequest.urlopen(userinfo_request, timeout=8) as response:
                    userinfo = json.loads(response.read(65536).decode("utf-8"))
            except Exception as exc:
                raise HTTPException(status_code=502, detail="OIDC令牌交换失败：{}".format(str(exc)[:160]))
            email = str(userinfo.get("email", "")).strip().lower()
            user_row = conn.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
            if not user_row:
                raise HTTPException(status_code=403, detail="统一身份账号尚未加入平台")
            user = dict(user_row)
            if user["status"] != "启用":
                raise HTTPException(status_code=403, detail="账号已停用")
            conn.execute("UPDATE auth_challenges SET consumed_at = ? WHERE id = ?", (now_iso(), payload.state))
            if bool(user.get("mfa")) and user.get("mfa_secret_enc"):
                challenge_id = make_id("MFA")
                conn.execute("INSERT INTO auth_challenges (id,user_id,kind,metadata_json,expires_at,created_at,consumed_at) VALUES (?,?,?,?,?,?,NULL)", (challenge_id, user["id"], "login_mfa", "{}", utc_iso_after(minutes=5), now_iso()))
                return JSONResponse(content={"status": "mfa_required", "challenge_id": challenge_id, "expires_in": 300, "user": {"name": user["name"], "email": user["email"]}})
            enrollment_required = user_mfa_enrollment_required(conn, user)
            tokens = issue_auth_session(conn, user, request, False)
            audit(conn, "login", "auth_session", tokens["session_id"], {"provider": "oidc", "mfa": False, "mfa_enrollment_required": enrollment_required}, actor=user["name"])
        return auth_response({"status": "authenticated", "expires_in": access_minutes * 60, "mfa_enrollment_required": enrollment_required}, tokens)

    @api.get("/api/session")
    def session(request: Request) -> Dict[str, Any]:
        user = dict(request.state.user)
        effective_role = request.state.effective_role
        permissions = request.state.permissions
        with connection(db(request)) as conn:
            if user["role"] == "平台管理员":
                rows = conn.execute(
                    """SELECT p.*, w.name AS workspace_name, w.code AS workspace_code
                       FROM projects p JOIN workspaces w ON w.id = p.workspace_id
                       WHERE p.status = '启用' AND w.status = '启用' ORDER BY w.name, p.name"""
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT p.*, w.name AS workspace_name, w.code AS workspace_code
                       FROM projects p JOIN workspaces w ON w.id = p.workspace_id
                       JOIN project_members pm ON pm.project_id = p.id
                       WHERE pm.user_id = ? AND p.status = '启用' AND w.status = '启用'
                       ORDER BY w.name, p.name""",
                    (user["id"],),
                ).fetchall()
        projects = rows_to_dict(rows)
        return {
            "user": {"id": user["id"], "name": user["name"], "email": user["email"], "org": user["org"], "role": effective_role, "platform_role": user["role"], "mfa": bool(user["mfa"]), "mfa_enrollment_required": bool(getattr(request.state, "mfa_enrollment_required", False)), "password_change_required": bool(getattr(request.state, "password_change_required", False)), "auth_provider": user.get("auth_provider", "local")},
            "permissions": sorted(permissions),
            "project": {key: request.state.project[key] for key in ["id", "name", "code", "workspace_id", "workspace_name", "environment"]},
            "projects": projects,
        }

    @api.get("/api/session/sessions")
    def list_auth_sessions(request: Request) -> Dict[str, Any]:
        current_id = str(request.state.auth_session.get("id", "")) if request.state.auth_session else ""
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute(
                """SELECT id,mfa_verified,client_ip,user_agent,created_at,last_seen_at,access_expires_at,refresh_expires_at,revoked_at
                   FROM auth_sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 100""",
                (request.state.user["id"],),
            ).fetchall())
        for item in items:
            item["current"] = item["id"] == current_id
            item["active"] = not bool(item.get("revoked_at")) and not is_expired(str(item["refresh_expires_at"]))
            item["mfa_verified"] = bool(item.get("mfa_verified"))
        return {"items": items, "total": len(items), "current_session_id": current_id}

    @api.post("/api/session/sessions/revoke-others")
    def revoke_other_auth_sessions(request: Request) -> Dict[str, Any]:
        current_id = str(request.state.auth_session.get("id", "")) if request.state.auth_session else ""
        if not current_id:
            raise HTTPException(status_code=409, detail="测试身份没有可管理的登录会话")
        timestamp = now_iso()
        with connection(db(request)) as conn:
            revoked = conn.execute(
                "UPDATE auth_sessions SET revoked_at = ? WHERE user_id = ? AND id != ? AND revoked_at IS NULL",
                (timestamp, request.state.user["id"], current_id),
            ).rowcount
            audit(conn, "revoke_others", "auth_session", current_id, {"count": revoked})
        return {"revoked": revoked, "current_session_id": current_id}

    @api.delete("/api/session/sessions/{session_id}")
    def revoke_auth_session(session_id: str, request: Request) -> Dict[str, Any]:
        current_id = str(request.state.auth_session.get("id", "")) if request.state.auth_session else ""
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT id,revoked_at FROM auth_sessions WHERE id = ? AND user_id = ?",
                (session_id, request.state.user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="登录会话不存在")
            timestamp = now_iso()
            conn.execute("UPDATE auth_sessions SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ?", (timestamp, session_id))
            audit(conn, "revoke", "auth_session", session_id, {"current": session_id == current_id})
        return {"revoked": True, "id": session_id, "current": session_id == current_id}

    @api.get("/api/workspaces")
    def list_workspaces(request: Request) -> Dict[str, Any]:
        user = request.state.user
        with connection(db(request)) as conn:
            if user["role"] == "平台管理员":
                rows = conn.execute(
                    """SELECT w.*, COUNT(p.id) AS project_count
                       FROM workspaces w LEFT JOIN projects p ON p.workspace_id = w.id
                       GROUP BY w.id ORDER BY w.created_at"""
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT w.*, COUNT(DISTINCT p.id) AS project_count
                       FROM workspaces w JOIN projects p ON p.workspace_id = w.id
                       JOIN project_members pm ON pm.project_id = p.id
                       WHERE pm.user_id = ? GROUP BY w.id ORDER BY w.created_at""",
                    (user["id"],),
                ).fetchall()
        items = rows_to_dict(rows)
        return {"items": items, "total": len(items)}

    @api.post("/api/workspaces", status_code=201)
    def create_workspace(payload: WorkspaceCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("WKS")
        timestamp = now_iso()
        values = payload.model_dump()
        try:
            with connection(db(request)) as conn:
                conn.execute(
                    "INSERT INTO workspaces (id,name,code,description,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                    (entity_id, values["name"], values["code"].upper(), values["description"], "启用", timestamp, timestamp),
                )
                audit(conn, "create", "workspace", entity_id, values)
                item = row_or_404(conn, "workspaces", entity_id)
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="空间编码已存在")
        return item

    @api.get("/api/projects")
    def list_projects(request: Request, workspace_id: str = "") -> Dict[str, Any]:
        user = request.state.user
        clauses = []
        params: List[Any] = []
        if user["role"] != "平台管理员":
            clauses.append("pm.user_id = ?")
            params.append(user["id"])
        if workspace_id:
            clauses.append("p.workspace_id = ?")
            params.append(workspace_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        join = " LEFT JOIN project_members pm ON pm.project_id = p.id" if user["role"] == "平台管理员" else " JOIN project_members pm ON pm.project_id = p.id"
        with connection(db(request)) as conn:
            rows = conn.execute(
                """SELECT p.*, w.name AS workspace_name, COUNT(DISTINCT pm.user_id) AS member_count
                   FROM projects p JOIN workspaces w ON w.id = p.workspace_id{}{}
                   GROUP BY p.id ORDER BY p.created_at""".format(join, where),
                params,
            ).fetchall()
        items = rows_to_dict(rows)
        return {"items": items, "total": len(items)}

    @api.post("/api/projects", status_code=201)
    def create_project(payload: ProjectCreate, request: Request) -> Dict[str, Any]:
        raise HTTPException(status_code=409, detail="平台已启用统一管理空间，不再创建独立项目")
        entity_id = make_id("PRJ")
        timestamp = now_iso()
        values = payload.model_dump()
        owner_id = values["owner_id"] or request.state.user["id"]
        try:
            with connection(db(request)) as conn:
                workspace = row_or_404(conn, "workspaces", values["workspace_id"])
                if workspace["status"] != "启用":
                    raise HTTPException(status_code=409, detail="所属空间已停用")
                owner = row_or_404(conn, "users", owner_id)
                conn.execute(
                    """INSERT INTO projects (id,workspace_id,name,code,description,environment,status,owner_id,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (entity_id, values["workspace_id"], values["name"], values["code"].upper(), values["description"], values["environment"], "启用", owner_id, timestamp, timestamp),
                )
                conn.execute(
                    """INSERT INTO project_members (project_id,user_id,role,permissions_json,camera_scope_json,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (entity_id, owner_id, owner["role"], "[]", "[]", timestamp, timestamp),
                )
                audit(conn, "create", "project", entity_id, {**values, "owner_id": owner_id})
                item = row_or_404(conn, "projects", entity_id)
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="同一空间内项目编码不能重复")
        return item

    @api.patch("/api/projects/{target_project_id}")
    def update_project(target_project_id: str, payload: ProjectUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        with connection(db(request)) as conn:
            row_or_404(conn, "projects", target_project_id)
            if "owner_id" in changes:
                row_or_404(conn, "users", changes["owner_id"])
            update_fields(conn, "projects", target_project_id, changes, ["name", "description", "environment", "status", "owner_id"])
            audit(conn, "update", "project", target_project_id, changes)
            item = row_or_404(conn, "projects", target_project_id)
        return item

    @api.get("/api/projects/{target_project_id}/members")
    def list_project_members(target_project_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            accessible_project(conn, request, target_project_id)
            rows = conn.execute(
                """SELECT pm.*, u.name, u.email, u.org, u.status
                   FROM project_members pm JOIN users u ON u.id = pm.user_id
                   WHERE pm.project_id = ? ORDER BY pm.created_at""",
                (target_project_id,),
            ).fetchall()
        items = rows_to_dict(rows)
        for item in items:
            parse_json_fields(item, ["permissions_json", "camera_scope_json"])
            item["permissions"] = item.pop("permissions_json") or []
            item["camera_scope"] = item.pop("camera_scope_json") or []
        return {"items": items, "total": len(items)}

    @api.put("/api/projects/{target_project_id}/members/{user_id}")
    def upsert_project_member(target_project_id: str, user_id: str, payload: ProjectMemberUpsert, request: Request) -> Dict[str, Any]:
        if payload.user_id != user_id:
            raise HTTPException(status_code=422, detail="路径用户与请求用户不一致")
        timestamp = now_iso()
        with connection(db(request)) as conn:
            row_or_404(conn, "projects", target_project_id)
            row_or_404(conn, "users", user_id)
            conn.execute(
                """INSERT INTO project_members (project_id,user_id,role,permissions_json,camera_scope_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(project_id,user_id) DO UPDATE SET role=excluded.role,
                   permissions_json=excluded.permissions_json,camera_scope_json=excluded.camera_scope_json,updated_at=excluded.updated_at""",
                (target_project_id, user_id, payload.role, json.dumps(payload.permissions, ensure_ascii=False), json.dumps(payload.camera_scope, ensure_ascii=False), timestamp, timestamp),
            )
            audit(conn, "upsert_member", "project", target_project_id, {"user_id": user_id, "role": payload.role, "camera_scope": payload.camera_scope})
        return {"project_id": target_project_id, **payload.model_dump(), "updated_at": timestamp}

    @api.delete("/api/projects/{target_project_id}/members/{user_id}")
    def delete_project_member(target_project_id: str, user_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            project = row_or_404(conn, "projects", target_project_id)
            if project["owner_id"] == user_id:
                raise HTTPException(status_code=409, detail="项目负责人不能从成员中移除")
            deleted = conn.execute("DELETE FROM project_members WHERE project_id = ? AND user_id = ?", (target_project_id, user_id)).rowcount
            if not deleted:
                raise HTTPException(status_code=404, detail="项目成员不存在")
            audit(conn, "remove_member", "project", target_project_id, {"user_id": user_id})
        return {"deleted": True, "project_id": target_project_id, "user_id": user_id}

    @api.get("/api/overview")
    def overview(request: Request) -> Dict[str, Any]:
        pid = project_id(request)
        scope = camera_scope(request)
        today = datetime.now().astimezone().date().isoformat()
        notification_cutoff = (datetime.now().astimezone() - timedelta(hours=24)).isoformat()
        camera_where = "project_id = ?"
        camera_params: List[Any] = [pid]
        event_where = "project_id = ? AND merged_into_event_id IS NULL"
        event_params: List[Any] = [pid]
        task_where = "project_id = ?"
        task_params: List[Any] = [pid]
        if scope is not None:
            placeholders = ",".join(["?"] * len(scope))
            camera_where += " AND id IN ({})".format(placeholders)
            event_where += " AND camera_id IN ({})".format(placeholders)
            task_where += " AND camera_id IN ({})".format(placeholders)
            camera_params.extend(scope)
            event_params.extend(scope)
            task_params.extend(scope)
        with connection(db(request)) as conn:
            camera_total = conn.execute("SELECT COUNT(*) FROM cameras WHERE {}".format(camera_where), camera_params).fetchone()[0]
            camera_online = conn.execute("SELECT COUNT(*) FROM cameras WHERE {} AND status = '在线'".format(camera_where), camera_params).fetchone()[0]
            workflow_total = conn.execute("SELECT COUNT(*) FROM workflows WHERE project_id = ?", (pid,)).fetchone()[0]
            active_workflow_runs = conn.execute(
                "SELECT COUNT(*) FROM workflow_runs WHERE project_id = ? AND status = '运行中' AND completed_at IS NULL",
                (pid,),
            ).fetchone()[0]
            events_total = conn.execute("SELECT COUNT(*) FROM events WHERE {}".format(event_where), event_params).fetchone()[0]
            valid_events = conn.execute("SELECT COUNT(*) FROM events WHERE {} AND state NOT IN ('已驳回')".format(event_where), event_params).fetchone()[0]
            closed_events = conn.execute("SELECT COUNT(*) FROM events WHERE {} AND state = '已闭环'".format(event_where), event_params).fetchone()[0]
            pending_events = conn.execute("SELECT COUNT(*) FROM events WHERE {} AND state = '待研判'".format(event_where), event_params).fetchone()[0]
            avg_gpu = conn.execute("SELECT COALESCE(AVG(utilization), 0) FROM resources WHERE project_id = ? AND type = 'GPU节点'", (pid,)).fetchone()[0]
            resource_total = conn.execute("SELECT COUNT(*) FROM resources WHERE project_id = ?", (pid,)).fetchone()[0]
            resource_healthy = conn.execute("SELECT COUNT(*) FROM resources WHERE project_id = ? AND status = '健康'", (pid,)).fetchone()[0]
            gpu_nodes = conn.execute("SELECT COUNT(*) FROM resources WHERE project_id = ? AND type = 'GPU节点'", (pid,)).fetchone()[0]
            deployments = conn.execute("SELECT COUNT(*) FROM deployments WHERE project_id = ?", (pid,)).fetchone()[0]
            healthy_deployments = conn.execute("SELECT COUNT(*) FROM deployments WHERE project_id = ? AND status = '健康'", (pid,)).fetchone()[0]
            datasets = conn.execute("SELECT COUNT(*) FROM datasets WHERE project_id = ?", (pid,)).fetchone()[0]
            model_rows = [parse_model(row) for row in rows_to_dict(conn.execute(
                "SELECT * FROM models WHERE project_id = ? AND deleted_at IS NULL ORDER BY updated_at DESC",
                (pid,),
            ).fetchall())]
            attach_model_health(conn, model_rows, pid)
            task_rows = [parse_alarm_task(row) for row in rows_to_dict(conn.execute(
                "SELECT * FROM alarm_tasks WHERE {} ORDER BY updated_at DESC".format(task_where),
                task_params,
            ).fetchall())]
            attach_alarm_task_slo(conn, task_rows, pid)
            offline_rows = rows_to_dict(conn.execute(
                "SELECT id,name,status,updated_at FROM cameras WHERE {} AND status != '在线' ORDER BY updated_at DESC LIMIT 3".format(camera_where),
                camera_params,
            ).fetchall())
            event_rows = rows_to_dict(conn.execute(
                "SELECT detected_at,state FROM events WHERE {} AND detected_at LIKE ? ORDER BY detected_at".format(event_where),
                [*event_params, "{}%".format(today)],
            ).fetchall())
            latest_backup_row = conn.execute(
                """SELECT * FROM disaster_recovery_runs
                   WHERE project_id = ? AND kind = 'backup' AND status = '成功'
                   ORDER BY completed_at DESC LIMIT 1""",
                (pid,),
            ).fetchone()
            latest_drill_row = conn.execute(
                """SELECT * FROM disaster_recovery_runs
                   WHERE project_id = ? AND kind = 'restore_drill' AND status = '成功'
                   ORDER BY completed_at DESC LIMIT 1""",
                (pid,),
            ).fetchone()
            notification_total_channels = conn.execute(
                "SELECT COUNT(*) FROM notification_channels WHERE project_id = ? AND deleted_at IS NULL",
                (pid,),
            ).fetchone()[0]
            notification_enabled_channels = conn.execute(
                "SELECT COUNT(*) FROM notification_channels WHERE project_id = ? AND status = '启用' AND deleted_at IS NULL",
                (pid,),
            ).fetchone()[0]
            notification_status_rows = rows_to_dict(conn.execute(
                """SELECT status,COUNT(*) AS count FROM notification_deliveries
                   WHERE project_id = ? AND created_at >= ? GROUP BY status""",
                (pid, notification_cutoff),
            ).fetchall())
        model_total = len(model_rows)
        production_models = [item for item in model_rows if bool((item.get("health") or {}).get("production_ready"))]
        callable_models = [item for item in model_rows if bool((item.get("health") or {}).get("callable_verified"))]
        reliable_models = [item for item in model_rows if bool((item.get("health") or {}).get("reliability_ready"))]
        contract_models = [item for item in model_rows if str((item.get("health") or {}).get("schema_state")) == "valid"]
        evaluated_models = [item for item in model_rows if (item.get("health") or {}).get("evaluation")]
        evaluation_passed_models = [item for item in model_rows if bool((item.get("health") or {}).get("evaluation_passed"))]
        approved_models = [item for item in model_rows if bool((item.get("health") or {}).get("production_approved"))]
        algorithm_rows = sorted(
            [
                {
                    "id": item["id"], "name": item["name"], "version": item["version"],
                    "score": float(item.get("score", 0) or 0), "references_count": int(item.get("references_count", 0) or 0),
                    "status": item.get("status", ""), "evaluation_id": (((item.get("health") or {}).get("evaluation") or {}).get("id", "")),
                }
                for item in evaluation_passed_models if float(item.get("score", 0) or 0) > 0
            ],
            key=lambda item: item["score"], reverse=True,
        )[:4]
        continuous_tasks = [item for item in task_rows if item.get("schedule_mode") == "continuous"]
        enabled_continuous_tasks = [item for item in continuous_tasks if item.get("status") == "已启用"]
        stable_tasks = [item for item in continuous_tasks if bool((item.get("slo") or {}).get("stability", {}).get("qualified"))]
        task_runs_24h = sum(int((item.get("slo") or {}).get("runs", 0) or 0) for item in continuous_tasks)
        task_success_24h = sum(int((item.get("slo") or {}).get("successful_runs", 0) or 0) for item in continuous_tasks)
        task_failures_24h = sum(int((item.get("slo") or {}).get("failed_runs", 0) or 0) for item in continuous_tasks)
        capacity_blocked_tasks = sum(
            1 for item in task_rows
            if isinstance((item.get("config") or {}).get("capacity_snapshot"), dict)
            and (item.get("config") or {}).get("capacity_snapshot", {}).get("can_enable") is False
        )
        storage = request.app.state.storage_monitor.snapshot(storage_policy(request))
        asset_recovery = asset_recovery_summary_for_project(pid)
        latest_backup = dict(latest_backup_row) if latest_backup_row else None
        latest_drill = dict(latest_drill_row) if latest_drill_row else None

        def recovery_age_hours(item: Optional[Dict[str, Any]]) -> Optional[float]:
            if not item:
                return None
            try:
                timestamp = datetime.fromisoformat(str(item.get("completed_at") or item.get("started_at")))
                return round(max(0.0, (datetime.now().astimezone() - timestamp).total_seconds() / 3600), 2)
            except (TypeError, ValueError):
                return None

        backup_age_hours = recovery_age_hours(latest_backup)
        drill_age_hours = recovery_age_hours(latest_drill)
        backup_exists = bool(
            latest_backup and latest_backup.get("filename")
            and (disaster_recovery_root / str(latest_backup["filename"])).is_file()
        )
        backup_current = backup_exists and backup_age_hours is not None and backup_age_hours <= 24
        restore_drill_current = bool(
            drill_age_hours is not None and drill_age_hours <= 24 * 30
            and int((latest_drill or {}).get("duration_ms", 0) or 0) <= 300_000
        )
        database_verified = bool(backup_current and restore_drill_current)
        assets_verified = asset_recovery["status"] == "verified"
        resilience_verified = bool(database_verified and assets_verified)
        notification_counts = {str(row["status"]): int(row["count"] or 0) for row in notification_status_rows}
        notification_delivered = notification_counts.get("delivered", 0)
        notification_failed = notification_counts.get("failed", 0)
        notification_pending = notification_counts.get("pending", 0) + notification_counts.get("sending", 0)
        notification_retrying = notification_counts.get("retrying", 0)
        notification_final = notification_delivered + notification_failed
        if not notification_total_channels:
            notification_state = "unconfigured"
        elif not notification_enabled_channels:
            notification_state = "disabled"
        elif notification_failed:
            notification_state = "critical"
        elif notification_pending or notification_retrying:
            notification_state = "degraded"
        else:
            notification_state = "healthy"
        trend_by_hour = {hour: {"hour": "{:02d}:00".format(hour), "events": 0, "closed": 0} for hour in range(24)}
        for event in event_rows:
            try:
                hour = datetime.fromisoformat(str(event["detected_at"])).hour
            except ValueError:
                continue
            trend_by_hour[hour]["events"] += 1
            trend_by_hour[hour]["closed"] += int(event["state"] == "已闭环")
        today_valid = sum(1 for item in event_rows if item["state"] != "已驳回")
        today_closed = sum(1 for item in event_rows if item["state"] == "已闭环")
        today_pending = sum(1 for item in event_rows if item["state"] == "待研判")
        pending_items: List[Dict[str, Any]] = []
        if storage["state"] != "healthy":
            pending_items.append({
                "id": "storage", "kind": "storage", "module": "resources", "title": "磁盘空间{}".format({"warning": "预警", "severe": "严重", "critical": "临界"}.get(storage["state"], "异常")),
                "detail": "剩余 {:.2f} GB（{:.2f}%）".format(float(storage["free_gb"]), float(storage["free_percent"])), "action": "查看容量",
            })
        if notification_state == "unconfigured":
            pending_items.append({
                "id": "notifications", "kind": "notification", "module": "system", "target": "system?section=notifications",
                "title": "外部告警仅站内留存", "detail": "尚未配置企业微信、钉钉、飞书或通用Webhook渠道", "action": "配置通知",
            })
        elif notification_state == "disabled":
            pending_items.append({
                "id": "notifications", "kind": "notification", "module": "system", "target": "system?section=notifications",
                "title": "外部通知渠道均已停用", "detail": "现有消息只会保留为站内通知", "action": "查看渠道",
            })
        elif notification_failed:
            pending_items.append({
                "id": "notification-deliveries", "kind": "notification", "module": "system", "target": "system?section=notifications",
                "title": "{} 条外部通知投递失败".format(notification_failed),
                "detail": "近24小时送达 {} 条；另有 {} 条等待处理".format(notification_delivered, notification_pending + notification_retrying),
                "action": "处理失败",
            })
        elif notification_pending or notification_retrying:
            pending_items.append({
                "id": "notification-deliveries", "kind": "notification", "module": "system", "target": "system?section=notifications",
                "title": "{} 条外部通知等待处理".format(notification_pending + notification_retrying),
                "detail": "其中 {} 条正在按退避策略重试".format(notification_retrying), "action": "查看投递",
            })
        pending_items.extend(
            {"id": row["id"], "kind": "camera", "module": "video", "title": "{}离线".format(row["name"]), "detail": "点位状态：{}".format(row["status"]), "action": "查看点位"}
            for row in offline_rows[:1]
        )
        if not database_verified:
            pending_items.append({
                "id": "disaster-recovery",
                "kind": "resilience",
                "module": "system",
                "title": "数据库灾备尚未验证" if not latest_drill else "数据库灾备证据已过期",
                "detail": "需要最近24小时数据库备份和30天内隔离恢复演练",
                "action": "验证数据库灾备",
            })
        if not assets_verified:
            asset_target = asset_recovery["target"]
            pending_items.append({
                "id": "asset-recovery",
                "kind": "resilience",
                "module": "system",
                "title": "业务资产异盘灾备尚未验证",
                "detail": asset_target.get("error") or (
                    "尚未配置异盘备份目标" if not asset_target.get("configured")
                    else "需要有效资产快照和隔离恢复演练"
                ),
                "action": "验证资产灾备",
            })
        if model_total == 0:
            pending_items.append({"id": "models", "kind": "model", "module": "models", "title": "尚未登记模型", "detail": "工作流无法形成真实推理与生产准入证据", "action": "登记模型"})
        elif len(production_models) < model_total:
            pending_items.append({
                "id": "models", "kind": "model", "module": "models", "title": "{}/{} 个模型达到生产准入".format(len(production_models), model_total),
                "detail": "仍需闭合调用稳定、返回契约、独立评测与生产审批", "action": "查看门禁",
            })
        if not continuous_tasks:
            pending_items.append({"id": "tasks", "kind": "task", "module": "tasks", "title": "尚未配置持续告警任务", "detail": "当前没有可采集24小时长稳证据的持续任务", "action": "配置任务"})
        elif len(stable_tasks) < len(continuous_tasks):
            pending_items.append({
                "id": "tasks", "kind": "task", "module": "tasks", "title": "{}/{} 个持续任务通过长稳门禁".format(len(stable_tasks), len(continuous_tasks)),
                "detail": "已启用 {} 个；近24小时运行 {} 次".format(len(enabled_continuous_tasks), task_runs_24h), "action": "查看任务",
            })
        return {
            "cameras": {"online": camera_online, "total": camera_total, "rate": round(camera_online / camera_total * 100, 1) if camera_total else 0},
            "workflows": {"configured": workflow_total, "active_runs": active_workflow_runs, "deployments": deployments, "healthy_deployments": healthy_deployments},
            "events": {"total": events_total, "valid": valid_events, "pending": pending_events, "closed": closed_events, "close_rate": round(closed_events / valid_events * 100, 1) if valid_events else 0,
                       "today_total": len(event_rows), "today_valid": today_valid, "today_pending": today_pending, "today_closed": today_closed,
                       "today_close_rate": round(today_closed / today_valid * 100, 1) if today_valid else 0},
            "resources": {"gpu_utilization": round(float(avg_gpu), 1), "total": resource_total, "healthy": resource_healthy, "gpu_nodes": gpu_nodes},
            "assets": {"models": model_total, "datasets": datasets, "deployments": deployments},
            "models": {"total": model_total, "callable": len(callable_models), "reliable": len(reliable_models), "contract_valid": len(contract_models),
                       "evaluated": len(evaluated_models), "evaluation_passed": len(evaluation_passed_models), "approved": len(approved_models), "production_ready": len(production_models)},
            "tasks": {"total": len(task_rows), "continuous": len(continuous_tasks), "enabled_continuous": len(enabled_continuous_tasks),
                      "stability_qualified": len(stable_tasks), "runs_24h": task_runs_24h, "successful_runs_24h": task_success_24h,
                      "failed_runs_24h": task_failures_24h, "success_rate_24h": round(task_success_24h / task_runs_24h * 100, 1) if task_runs_24h else None,
                      "capacity_blocked": capacity_blocked_tasks},
            "storage": {"state": storage["state"], "free_gb": storage["free_gb"], "free_percent": storage["free_percent"],
                        "large_writes_allowed": storage["large_writes_allowed"]},
            "resilience": {
                "verified": resilience_verified,
                "database_verified": database_verified,
                "assets_verified": assets_verified,
                "backup_current": backup_current,
                "restore_drill_current": restore_drill_current,
                "backup_age_hours": backup_age_hours,
                "drill_age_hours": drill_age_hours,
                "rpo_target_hours": 24,
                "rto_target_seconds": 300,
                "asset_backup_current": asset_recovery["backup"]["current"],
                "asset_restore_drill_current": asset_recovery["restore_drill"]["current"],
                "asset_backup_age_hours": asset_recovery["backup"]["age_hours"],
                "asset_drill_age_hours": asset_recovery["restore_drill"]["age_hours"],
                "asset_rpo_target_hours": asset_recovery["policy"]["rpo_target_hours"],
                "asset_rto_target_seconds": asset_recovery["policy"]["rto_target_seconds"],
                "asset_target_configured": asset_recovery["target"]["configured"],
                "asset_target_separate_volume": asset_recovery["target"]["separate_volume"],
            },
            "notifications": {
                "state": notification_state,
                "total_channels": int(notification_total_channels),
                "enabled_channels": int(notification_enabled_channels),
                "delivered_24h": notification_delivered,
                "failed_24h": notification_failed,
                "pending": notification_pending,
                "retrying": notification_retrying,
                "delivery_rate_24h": round(notification_delivered / notification_final * 100, 1) if notification_final else None,
            },
            "trend": list(trend_by_hour.values()),
            "algorithms": algorithm_rows,
            "pending_items": pending_items[:6],
            "generated_at": now_iso(),
        }

    @api.get("/api/search")
    def global_search(request: Request, q: str = Query(min_length=2, max_length=100), limit: int = Query(default=30, ge=1, le=60)) -> Dict[str, Any]:
        pid = project_id(request)
        pattern = "%{}%".format(q.strip())
        scope = camera_scope(request)
        camera_scope_sql = ""
        camera_scope_params: List[Any] = []
        if scope is not None:
            camera_scope_sql = " AND id IN ({})".format(",".join(["?"] * len(scope)))
            camera_scope_params = list(scope)
        items: List[Dict[str, Any]] = []
        with connection(db(request)) as conn:
            models = rows_to_dict(conn.execute(
                "SELECT id,name,version,type,format,status FROM models WHERE project_id = ? AND deleted_at IS NULL AND (name LIKE ? OR id LIKE ? OR version LIKE ?) ORDER BY updated_at DESC LIMIT 8",
                (pid, pattern, pattern, pattern),
            ).fetchall())
            cameras = rows_to_dict(conn.execute(
                "SELECT id,name,location,group_name,status FROM cameras WHERE project_id = ? AND (name LIKE ? OR id LIKE ? OR location LIKE ?){} ORDER BY updated_at DESC LIMIT 8".format(camera_scope_sql),
                (pid, pattern, pattern, pattern, *camera_scope_params),
            ).fetchall())
            datasets = rows_to_dict(conn.execute(
                "SELECT id,name,version,task_type,status FROM datasets WHERE project_id = ? AND (name LIKE ? OR id LIKE ? OR description LIKE ?) ORDER BY updated_at DESC LIMIT 8",
                (pid, pattern, pattern, pattern),
            ).fetchall())
            workflows = rows_to_dict(conn.execute(
                "SELECT id,name,published_version,status FROM workflows WHERE project_id = ? AND (name LIKE ? OR id LIKE ?) ORDER BY updated_at DESC LIMIT 8",
                (pid, pattern, pattern),
            ).fetchall())
            events = rows_to_dict(conn.execute(
                "SELECT id,type,place,state,level FROM events WHERE project_id = ? AND merged_into_event_id IS NULL AND (type LIKE ? OR place LIKE ? OR id LIKE ?){} ORDER BY detected_at DESC LIMIT 8".format(" AND camera_id IN ({})".format(",".join(["?"] * len(scope))) if scope is not None else ""),
                (pid, pattern, pattern, pattern, *(scope or [])),
            ).fetchall())
            deployments = rows_to_dict(conn.execute(
                "SELECT id,name,version,status,runtime FROM deployments WHERE project_id = ? AND (name LIKE ? OR id LIKE ? OR version LIKE ?) ORDER BY updated_at DESC LIMIT 8",
                (pid, pattern, pattern, pattern),
            ).fetchall())
        items.extend({"id": row["id"], "kind": "模型", "module": "models", "title": "{} {}".format(row["name"], row["version"]), "subtitle": "{} · {} · {}".format(row["type"], row["format"], row["status"])} for row in models)
        items.extend({"id": row["id"], "kind": "点位", "module": "video", "title": row["name"], "subtitle": "{} · {} · {}".format(row["location"], row["group_name"], row["status"])} for row in cameras)
        items.extend({"id": row["id"], "kind": "数据集", "module": "data", "title": "{} v{}".format(row["name"], row["version"]), "subtitle": "{} · {}".format(row["task_type"], row["status"])} for row in datasets)
        items.extend({"id": row["id"], "kind": "工作流", "module": "workflow", "title": row["name"], "subtitle": "v{} · {}".format(row["published_version"], row["status"])} for row in workflows)
        items.extend({"id": row["id"], "kind": "事件", "module": "events", "title": "{} · {}".format(row["type"], row["place"]), "subtitle": "{} · {}".format(row["level"], row["state"])} for row in events)
        items.extend({"id": row["id"], "kind": "部署", "module": "deployment", "title": "{} {}".format(row["name"], row["version"]), "subtitle": "{} · {}".format(row["runtime"], row["status"])} for row in deployments)
        return {"items": items[:limit], "total": min(len(items), limit), "query": q.strip()}

    def validate_notification_webhook_url(value: str) -> Tuple[str, str]:
        endpoint = value.strip()
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise HTTPException(status_code=422, detail="机器人 Webhook 必须是有效的 HTTP(S) 地址")
        if parsed.username or parsed.password:
            raise HTTPException(status_code=422, detail="Webhook 地址不能包含 URL 用户名或密码")
        if parsed.fragment:
            raise HTTPException(status_code=422, detail="Webhook 地址不能包含 # 片段")
        masked = "{}://{}/••••".format(parsed.scheme, parsed.netloc)
        return endpoint, masked

    def write_managed_notification_secret(
        conn: sqlite3.Connection,
        selected_project_id: str,
        channel_id: str,
        webhook_url: str,
        actor: str,
        timestamp: str,
    ) -> str:
        name = "{}-webhook".format(channel_id.lower())
        secret_ref = "secret://notification/{}".format(name)
        encrypted = api.state.secret_cipher.encrypt(webhook_url)
        current = conn.execute(
            "SELECT * FROM secrets WHERE project_id = ? AND ref = ?",
            (selected_project_id, secret_ref),
        ).fetchone()
        if current:
            version = int(current["version"]) + 1
            secret_id = str(current["id"])
            conn.execute(
                "UPDATE secrets SET encrypted_value = ?,version = ?,status = '启用',expires_at = NULL,rotated_at = ? WHERE id = ?",
                (encrypted, version, timestamp, secret_id),
            )
            action = "rotate"
        else:
            version = 1
            secret_id = make_id("SEC")
            conn.execute(
                """INSERT INTO secrets
                   (id,project_id,ref,namespace,name,description,encrypted_value,version,status,expires_at,last_used_at,created_by,created_at,rotated_at)
                   VALUES (?,?,?,?,?,?,?,1,'启用',NULL,NULL,?,?,?)""",
                (
                    secret_id, selected_project_id, secret_ref, "notification", name,
                    "通知渠道自动托管 Webhook，包含机器人令牌", encrypted, actor, timestamp, timestamp,
                ),
            )
            action = "create"
        conn.execute(
            "INSERT INTO secret_versions (secret_id,project_id,version,encrypted_value,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,NULL)",
            (secret_id, selected_project_id, version, encrypted, actor, timestamp),
        )
        audit(conn, action, "secret", secret_id, {"ref": secret_ref, "version": version, "managed_by": "notification_channel"})
        return secret_ref

    def disable_managed_notification_secret(
        conn: sqlite3.Connection,
        selected_project_id: str,
        channel_id: str,
        secret_ref: str,
        timestamp: str,
    ) -> None:
        if secret_ref != "secret://notification/{}-webhook".format(channel_id.lower()):
            return
        row = conn.execute(
            "SELECT id,status FROM secrets WHERE project_id = ? AND ref = ?",
            (selected_project_id, secret_ref),
        ).fetchone()
        if row and row["status"] != "已停用":
            conn.execute("UPDATE secrets SET status = '已停用',rotated_at = ? WHERE id = ?", (timestamp, row["id"]))
            audit(conn, "disable", "secret", str(row["id"]), {"ref": secret_ref, "managed_by": "notification_channel"})

    def validate_work_order_endpoint(value: str, label: str = "工单接口地址") -> str:
        endpoint = value.strip()
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise HTTPException(status_code=422, detail="{}必须是有效的 HTTP(S) 地址".format(label))
        if parsed.username or parsed.password:
            raise HTTPException(status_code=422, detail="{}不能包含 URL 用户名或密码，请使用鉴权配置".format(label))
        if parsed.fragment:
            raise HTTPException(status_code=422, detail="{}不能包含 # 片段".format(label))
        return endpoint

    def write_managed_work_order_secret(
        conn: sqlite3.Connection,
        selected_project_id: str,
        connector_id: str,
        credential: str,
        actor: str,
        timestamp: str,
    ) -> str:
        name = "{}-credential".format(connector_id.lower())
        secret_ref = "secret://work-order/{}".format(name)
        encrypted = api.state.secret_cipher.encrypt(credential)
        current = conn.execute(
            "SELECT * FROM secrets WHERE project_id = ? AND ref = ?",
            (selected_project_id, secret_ref),
        ).fetchone()
        if current:
            version = int(current["version"]) + 1
            secret_id = str(current["id"])
            conn.execute(
                "UPDATE secrets SET encrypted_value = ?,version = ?,status = '启用',expires_at = NULL,rotated_at = ? WHERE id = ?",
                (encrypted, version, timestamp, secret_id),
            )
            action = "rotate"
        else:
            version = 1
            secret_id = make_id("SEC")
            conn.execute(
                """INSERT INTO secrets
                   (id,project_id,ref,namespace,name,description,encrypted_value,version,status,expires_at,last_used_at,created_by,created_at,rotated_at)
                   VALUES (?,?,?,?,?,?,?,1,'启用',NULL,NULL,?,?,?)""",
                (
                    secret_id, selected_project_id, secret_ref, "work-order", name,
                    "外部工单连接器自动托管鉴权凭据", encrypted, actor, timestamp, timestamp,
                ),
            )
            action = "create"
        conn.execute(
            "INSERT INTO secret_versions (secret_id,project_id,version,encrypted_value,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,NULL)",
            (secret_id, selected_project_id, version, encrypted, actor, timestamp),
        )
        audit(conn, action, "secret", secret_id, {"ref": secret_ref, "version": version, "managed_by": "work_order_connector"})
        return secret_ref

    def disable_managed_work_order_secret(
        conn: sqlite3.Connection,
        selected_project_id: str,
        connector_id: str,
        secret_ref: str,
        timestamp: str,
    ) -> None:
        if secret_ref != "secret://work-order/{}-credential".format(connector_id.lower()):
            return
        row = conn.execute(
            "SELECT id,status FROM secrets WHERE project_id = ? AND ref = ?",
            (selected_project_id, secret_ref),
        ).fetchone()
        if row and row["status"] != "已停用":
            conn.execute("UPDATE secrets SET status = '已停用',rotated_at = ? WHERE id = ?", (timestamp, row["id"]))
            audit(conn, "disable", "secret", str(row["id"]), {"ref": secret_ref, "managed_by": "work_order_connector"})

    def work_order_connector_with_stats(conn: sqlite3.Connection, row: Dict[str, Any]) -> Dict[str, Any]:
        item = parse_work_order_connector(row)
        counts = {
            str(stat["status"]): int(stat["count"])
            for stat in conn.execute(
                "SELECT status,COUNT(*) AS count FROM work_order_syncs WHERE project_id = ? AND connector_id = ? GROUP BY status",
                (item["project_id"], item["id"]),
            ).fetchall()
        }
        item["stats"] = {
            "pending": counts.get("pending", 0) + counts.get("sending", 0),
            "retrying": counts.get("retrying", 0),
            "delivered": counts.get("delivered", 0),
            "failed": counts.get("failed", 0),
            "cancelled": counts.get("cancelled", 0),
        }
        return item

    def notification_channel_with_stats(conn: sqlite3.Connection, row: Dict[str, Any], since: str) -> Dict[str, Any]:
        item = parse_notification_channel(row)
        counts = {
            str(stat["status"]): int(stat["count"])
            for stat in conn.execute(
                """SELECT status,COUNT(*) AS count FROM notification_deliveries
                   WHERE project_id = ? AND channel_id = ? AND created_at >= ? GROUP BY status""",
                (item["project_id"], item["id"], since),
            ).fetchall()
        }
        delivered = counts.get("delivered", 0)
        failed = counts.get("failed", 0)
        item["delivery_stats"] = {
            "window_hours": 24,
            "delivered": delivered,
            "failed": failed,
            "pending": counts.get("pending", 0) + counts.get("sending", 0),
            "retrying": counts.get("retrying", 0),
            "delivery_rate": round(delivered * 100 / max(1, delivered + failed), 1) if delivered or failed else None,
        }
        return item

    @api.get("/api/notification-channels")
    def list_notification_channels(request: Request) -> Dict[str, Any]:
        since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec="seconds")
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM notification_channels WHERE project_id = ? AND deleted_at IS NULL ORDER BY status DESC,updated_at DESC",
                (project_id(request),),
            ).fetchall())
            items = [notification_channel_with_stats(conn, row, since) for row in rows]
            summary_rows = conn.execute(
                """SELECT status,COUNT(*) AS count FROM notification_deliveries
                   WHERE project_id = ? AND created_at >= ? GROUP BY status""",
                (project_id(request), since),
            ).fetchall()
        counts = {str(row["status"]): int(row["count"]) for row in summary_rows}
        delivered = counts.get("delivered", 0)
        failed = counts.get("failed", 0)
        return {
            "items": items,
            "total": len(items),
            "summary": {
                "window_hours": 24,
                "enabled_channels": sum(1 for item in items if item["enabled"]),
                "delivered": delivered,
                "failed": failed,
                "pending": counts.get("pending", 0) + counts.get("sending", 0),
                "retrying": counts.get("retrying", 0),
                "delivery_rate": round(delivered * 100 / max(1, delivered + failed), 1) if delivered or failed else None,
            },
        }

    @api.post("/api/notification-channels", status_code=201)
    def create_notification_channel(payload: NotificationChannelCreate, request: Request) -> Dict[str, Any]:
        values = payload.model_dump()
        webhook_url, endpoint_masked = validate_notification_webhook_url(str(values.pop("webhook_url")))
        channel_id = make_id("NTFC")
        timestamp = now_iso()
        selected_project_id = project_id(request)
        status = "启用" if values.pop("enabled") else "已停用"
        notification_types = normalize_notification_types(values.pop("notification_types"))
        with connection(db(request)) as conn:
            secret_ref = write_managed_notification_secret(
                conn, selected_project_id, channel_id, webhook_url, request.state.user["name"], timestamp,
            )
            conn.execute(
                """INSERT INTO notification_channels
                   (id,project_id,name,provider,secret_ref,endpoint_masked,status,min_severity,notification_types_json,
                    max_attempts,timeout_seconds,config_json,last_tested_at,last_test_status,last_error,created_by,created_at,updated_at,deleted_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,'{}',NULL,'','',?,?,?,NULL)""",
                (
                    channel_id, selected_project_id, values["name"], values["provider"], secret_ref, endpoint_masked,
                    status, values["min_severity"], json.dumps(notification_types, ensure_ascii=False),
                    values["max_attempts"], values["timeout_seconds"], request.state.user["name"], timestamp, timestamp,
                ),
            )
            audit(conn, "create", "notification_channel", channel_id, {
                "name": values["name"], "provider": values["provider"], "endpoint_masked": endpoint_masked,
                "status": status, "min_severity": values["min_severity"], "notification_types": notification_types,
            })
            row = row_or_404(conn, "notification_channels", channel_id)
        return parse_notification_channel(row)

    @api.get("/api/notification-channels/{channel_id}")
    def get_notification_channel(channel_id: str, request: Request) -> Dict[str, Any]:
        since = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec="seconds")
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM notification_channels WHERE id = ? AND project_id = ? AND deleted_at IS NULL",
                (channel_id, project_id(request)),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="通知渠道不存在")
            item = notification_channel_with_stats(conn, dict(row), since)
        return item

    @api.put("/api/notification-channels/{channel_id}")
    def update_notification_channel(channel_id: str, payload: NotificationChannelUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_unset=True)
        selected_project_id = project_id(request)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            current_row = conn.execute(
                "SELECT * FROM notification_channels WHERE id = ? AND project_id = ? AND deleted_at IS NULL",
                (channel_id, selected_project_id),
            ).fetchone()
            if not current_row:
                raise HTTPException(status_code=404, detail="通知渠道不存在")
            current = dict(current_row)
            secret_ref = str(current["secret_ref"])
            endpoint_masked = str(current["endpoint_masked"])
            if "webhook_url" in changes:
                webhook_url, endpoint_masked = validate_notification_webhook_url(str(changes.pop("webhook_url")))
                secret_ref = write_managed_notification_secret(
                    conn, selected_project_id, channel_id, webhook_url, request.state.user["name"], timestamp,
                )
            enabled = bool(changes.pop("enabled")) if "enabled" in changes else current["status"] == "启用"
            status = "启用" if enabled else "已停用"
            if enabled and not secret_ref:
                raise HTTPException(status_code=422, detail="启用通知渠道前必须填写机器人 Webhook")
            notification_types = normalize_notification_types(changes.pop("notification_types")) if "notification_types" in changes else normalize_notification_types(json.loads(current["notification_types_json"] or "[]"))
            values = {
                "name": changes.get("name", current["name"]),
                "provider": changes.get("provider", current["provider"]),
                "min_severity": changes.get("min_severity", current["min_severity"]),
                "max_attempts": changes.get("max_attempts", current["max_attempts"]),
                "timeout_seconds": changes.get("timeout_seconds", current["timeout_seconds"]),
            }
            conn.execute(
                """UPDATE notification_channels SET name = ?,provider = ?,secret_ref = ?,endpoint_masked = ?,status = ?,
                   min_severity = ?,notification_types_json = ?,max_attempts = ?,timeout_seconds = ?,updated_at = ? WHERE id = ?""",
                (
                    values["name"], values["provider"], secret_ref, endpoint_masked, status, values["min_severity"],
                    json.dumps(notification_types, ensure_ascii=False), values["max_attempts"], values["timeout_seconds"], timestamp, channel_id,
                ),
            )
            if not enabled:
                conn.execute(
                    """UPDATE notification_deliveries SET status = 'cancelled',next_attempt_at = NULL,lease_owner = '',lease_expires_at = NULL,
                       error = '通知渠道已停用',updated_at = ? WHERE channel_id = ? AND status IN ('pending','retrying','sending')""",
                    (timestamp, channel_id),
                )
            audit(conn, "update", "notification_channel", channel_id, {
                "name": values["name"], "provider": values["provider"], "endpoint_masked": endpoint_masked,
                "status": status, "min_severity": values["min_severity"], "notification_types": notification_types,
            })
            row = row_or_404(conn, "notification_channels", channel_id)
        return parse_notification_channel(row)

    @api.delete("/api/notification-channels/{channel_id}")
    def delete_notification_channel(channel_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM notification_channels WHERE id = ? AND project_id = ? AND deleted_at IS NULL",
                (channel_id, selected_project_id),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="通知渠道不存在")
            conn.execute(
                "UPDATE notification_channels SET status = '已删除',deleted_at = ?,updated_at = ? WHERE id = ?",
                (timestamp, timestamp, channel_id),
            )
            conn.execute(
                """UPDATE notification_deliveries SET status = 'cancelled',next_attempt_at = NULL,lease_owner = '',lease_expires_at = NULL,
                   error = '通知渠道已删除',updated_at = ? WHERE channel_id = ? AND status IN ('pending','retrying','sending')""",
                (timestamp, channel_id),
            )
            disable_managed_notification_secret(conn, selected_project_id, channel_id, str(row["secret_ref"]), timestamp)
            audit(conn, "soft_delete", "notification_channel", channel_id, {
                "name": row["name"], "provider": row["provider"], "endpoint_masked": row["endpoint_masked"],
            })
        return {"deleted": True, "id": channel_id, "deleted_at": timestamp}

    @api.post("/api/notification-channels/{channel_id}/test")
    def test_notification_channel(channel_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            channel = conn.execute(
                "SELECT * FROM notification_channels WHERE id = ? AND project_id = ? AND deleted_at IS NULL",
                (channel_id, selected_project_id),
            ).fetchone()
            if not channel:
                raise HTTPException(status_code=404, detail="通知渠道不存在")
            if channel["status"] != "启用":
                raise HTTPException(status_code=409, detail="请先启用通知渠道再发送测试")
            delivery_id = make_id("NTFD")
            conn.execute(
                """INSERT INTO notification_deliveries
                   (id,project_id,notification_id,channel_id,recipient_user_id,notification_type,title,message,severity,
                    entity_type,entity_id,status,attempt_count,max_attempts,next_attempt_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,'通道测试','通知渠道连通性测试','如果您收到这条消息，说明外部通知投递链路可用。','信息',
                           'notification_channel',?,'pending',0,?,?,?,?)""",
                (
                    delivery_id, selected_project_id, "", channel_id, request.state.user["id"], channel_id,
                    int(channel["max_attempts"] or 3), timestamp, timestamp, timestamp,
                ),
            )
            audit(conn, "test_requested", "notification_channel", channel_id, {"delivery_id": delivery_id})
        return deliver_notification_once(db(request), api.state.secret_cipher, delivery_id, "api-test:{}".format(request.state.user["id"]))

    @api.get("/api/notification-deliveries")
    def list_notification_deliveries(
        request: Request,
        status: str = "",
        channel_id: str = "",
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Dict[str, Any]:
        clauses = ["d.project_id = ?"]
        params: List[Any] = [project_id(request)]
        if status:
            if status not in NOTIFICATION_DELIVERY_LABELS:
                raise HTTPException(status_code=422, detail="不支持的投递状态")
            clauses.append("d.status = ?")
            params.append(status)
        if channel_id:
            clauses.append("d.channel_id = ?")
            params.append(channel_id)
        where = " AND ".join(clauses)
        with connection(db(request)) as conn:
            total = int(conn.execute(
                "SELECT COUNT(*) FROM notification_deliveries d WHERE {}".format(where), params,
            ).fetchone()[0])
            rows = rows_to_dict(conn.execute(
                """SELECT d.*,c.name AS channel_name,c.provider,c.endpoint_masked
                   FROM notification_deliveries d JOIN notification_channels c ON c.id = d.channel_id
                   WHERE {} ORDER BY d.created_at DESC LIMIT ?""".format(where),
                (*params, limit),
            ).fetchall())
        return {"items": [parse_notification_delivery(row) for row in rows], "total": total}

    @api.get("/api/notification-deliveries/{delivery_id}")
    def get_notification_delivery(delivery_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            row = conn.execute(
                """SELECT d.*,c.name AS channel_name,c.provider,c.endpoint_masked
                   FROM notification_deliveries d JOIN notification_channels c ON c.id = d.channel_id
                   WHERE d.id = ? AND d.project_id = ?""",
                (delivery_id, project_id(request)),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="通知投递记录不存在")
        return parse_notification_delivery(dict(row))

    @api.post("/api/notification-deliveries/{delivery_id}/retry")
    def retry_notification_delivery(delivery_id: str, request: Request) -> Dict[str, Any]:
        timestamp = now_iso()
        with connection(db(request)) as conn:
            row = conn.execute(
                """SELECT d.*,c.status AS channel_status,c.deleted_at,c.max_attempts AS channel_max_attempts
                   FROM notification_deliveries d JOIN notification_channels c ON c.id = d.channel_id
                   WHERE d.id = ? AND d.project_id = ?""",
                (delivery_id, project_id(request)),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="通知投递记录不存在")
            if row["channel_status"] != "启用" or row["deleted_at"]:
                raise HTTPException(status_code=409, detail="关联通知渠道未启用，不能重试")
            if row["status"] == "delivered":
                raise HTTPException(status_code=409, detail="该通知已经送达，无需重试")
            conn.execute(
                """UPDATE notification_deliveries SET status = 'pending',attempt_count = 0,max_attempts = ?,next_attempt_at = ?,
                   last_attempt_at = NULL,lease_owner = '',lease_expires_at = NULL,http_status = NULL,response_excerpt = '',
                   error = '',sent_at = NULL,updated_at = ? WHERE id = ?""",
                (int(row["channel_max_attempts"] or 3), timestamp, timestamp, delivery_id),
            )
            audit(conn, "manual_retry", "notification_delivery", delivery_id, {"channel_id": row["channel_id"]})
        return deliver_notification_once(db(request), api.state.secret_cipher, delivery_id, "api-retry:{}".format(request.state.user["id"]))

    @api.get("/api/work-order-connectors")
    def list_work_order_connectors(request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM work_order_connectors WHERE project_id = ? AND deleted_at IS NULL ORDER BY status DESC,updated_at DESC",
                (selected_project_id,),
            ).fetchall())
            items = [work_order_connector_with_stats(conn, row) for row in rows]
            stats_rows = conn.execute(
                "SELECT status,COUNT(*) AS count FROM work_order_syncs WHERE project_id = ? GROUP BY status",
                (selected_project_id,),
            ).fetchall()
        counts = {str(row["status"]): int(row["count"]) for row in stats_rows}
        return {
            "items": items,
            "total": len(items),
            "summary": {
                "enabled_connectors": sum(1 for item in items if item["enabled"]),
                "pending": counts.get("pending", 0) + counts.get("sending", 0),
                "retrying": counts.get("retrying", 0),
                "delivered": counts.get("delivered", 0),
                "failed": counts.get("failed", 0),
            },
        }

    @api.post("/api/work-order-connectors", status_code=201)
    def create_work_order_connector(payload: WorkOrderConnectorCreate, request: Request) -> Dict[str, Any]:
        values = payload.model_dump()
        endpoint = validate_work_order_endpoint(str(values["endpoint"]))
        update_url_template = str(values["update_url_template"] or "").strip()
        if update_url_template:
            validate_work_order_endpoint(update_url_template, "更新接口模板")
            if "{ticket_id}" not in update_url_template:
                raise HTTPException(status_code=422, detail="更新接口模板必须包含 {ticket_id} 占位符")
        credential = str(values.pop("credential") or "")
        auth_mode = str(values["auth_mode"])
        if auth_mode != "none" and not credential:
            raise HTTPException(status_code=422, detail="所选鉴权方式必须填写凭据")
        if auth_mode == "basic" and not str(values["username"]).strip():
            raise HTTPException(status_code=422, detail="Basic 鉴权必须填写用户名")
        connector_id = make_id("WOC")
        timestamp = now_iso()
        selected_project_id = project_id(request)
        status = "启用" if values.pop("enabled") else "已停用"
        with connection(db(request)) as conn:
            secret_ref = ""
            if auth_mode != "none":
                secret_ref = write_managed_work_order_secret(
                    conn, selected_project_id, connector_id, credential, request.state.user["name"], timestamp,
                )
            conn.execute(
                """INSERT INTO work_order_connectors
                   (id,project_id,name,provider,endpoint,secret_ref,auth_mode,username,header_name,create_method,update_method,
                    update_url_template,ticket_id_field,ticket_url_field,status,max_attempts,timeout_seconds,last_tested_at,
                    last_test_status,last_error,created_by,created_at,updated_at,deleted_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, ?,?,NULL,'','',?,?,?,NULL)""",
                (
                    connector_id, selected_project_id, values["name"], values["provider"], endpoint, secret_ref,
                    auth_mode, values["username"].strip(), values["header_name"], values["create_method"],
                    values["update_method"], update_url_template, values["ticket_id_field"], values["ticket_url_field"],
                    status, values["max_attempts"], values["timeout_seconds"], request.state.user["name"], timestamp, timestamp,
                ),
            )
            audit(conn, "create", "work_order_connector", connector_id, {
                "name": values["name"], "provider": values["provider"], "endpoint": endpoint,
                "auth_mode": auth_mode, "status": status, "credential_managed": bool(secret_ref),
            })
            row = row_or_404(conn, "work_order_connectors", connector_id)
            item = work_order_connector_with_stats(conn, row)
        return item

    @api.get("/api/work-order-connectors/{connector_id}")
    def get_work_order_connector(connector_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM work_order_connectors WHERE id = ? AND project_id = ? AND deleted_at IS NULL",
                (connector_id, project_id(request)),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="工单连接器不存在")
            item = work_order_connector_with_stats(conn, dict(row))
        return item

    @api.put("/api/work-order-connectors/{connector_id}")
    def update_work_order_connector(connector_id: str, payload: WorkOrderConnectorUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_unset=True)
        selected_project_id = project_id(request)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            current_row = conn.execute(
                "SELECT * FROM work_order_connectors WHERE id = ? AND project_id = ? AND deleted_at IS NULL",
                (connector_id, selected_project_id),
            ).fetchone()
            if not current_row:
                raise HTTPException(status_code=404, detail="工单连接器不存在")
            current = dict(current_row)
            endpoint = validate_work_order_endpoint(str(changes.get("endpoint", current["endpoint"])))
            update_url_template = str(changes.get("update_url_template", current["update_url_template"]) or "").strip()
            if update_url_template:
                validate_work_order_endpoint(update_url_template, "更新接口模板")
                if "{ticket_id}" not in update_url_template:
                    raise HTTPException(status_code=422, detail="更新接口模板必须包含 {ticket_id} 占位符")
            auth_mode = str(changes.get("auth_mode", current["auth_mode"]))
            username = str(changes.get("username", current["username"]) or "").strip()
            if auth_mode == "basic" and not username:
                raise HTTPException(status_code=422, detail="Basic 鉴权必须填写用户名")
            secret_ref = str(current["secret_ref"] or "")
            credential = changes.pop("credential", None)
            clear_credential = bool(changes.pop("clear_credential", False))
            if auth_mode == "none" or clear_credential:
                disable_managed_work_order_secret(conn, selected_project_id, connector_id, secret_ref, timestamp)
                secret_ref = ""
            if credential and auth_mode != "none":
                secret_ref = write_managed_work_order_secret(
                    conn, selected_project_id, connector_id, str(credential), request.state.user["name"], timestamp,
                )
            enabled = bool(changes.get("enabled")) if "enabled" in changes else current["status"] == "启用"
            if enabled and auth_mode != "none" and not secret_ref:
                raise HTTPException(status_code=422, detail="启用连接器前必须填写鉴权凭据")
            status = "启用" if enabled else "已停用"
            values = {
                "name": changes.get("name", current["name"]),
                "header_name": changes.get("header_name", current["header_name"]),
                "create_method": changes.get("create_method", current["create_method"]),
                "update_method": changes.get("update_method", current["update_method"]),
                "ticket_id_field": changes.get("ticket_id_field", current["ticket_id_field"]),
                "ticket_url_field": changes.get("ticket_url_field", current["ticket_url_field"]),
                "max_attempts": changes.get("max_attempts", current["max_attempts"]),
                "timeout_seconds": changes.get("timeout_seconds", current["timeout_seconds"]),
            }
            conn.execute(
                """UPDATE work_order_connectors SET name = ?,endpoint = ?,secret_ref = ?,auth_mode = ?,username = ?,
                   header_name = ?,create_method = ?,update_method = ?,update_url_template = ?,ticket_id_field = ?,
                   ticket_url_field = ?,status = ?,max_attempts = ?,timeout_seconds = ?,updated_at = ? WHERE id = ?""",
                (
                    values["name"], endpoint, secret_ref, auth_mode, username, values["header_name"], values["create_method"],
                    values["update_method"], update_url_template, values["ticket_id_field"], values["ticket_url_field"],
                    status, values["max_attempts"], values["timeout_seconds"], timestamp, connector_id,
                ),
            )
            if not enabled:
                conn.execute(
                    """UPDATE work_order_syncs SET status = 'cancelled',next_attempt_at = NULL,lease_owner = '',lease_expires_at = NULL,
                       error = '工单连接器已停用',updated_at = ? WHERE connector_id = ? AND status IN ('pending','retrying','sending')""",
                    (timestamp, connector_id),
                )
            audit(conn, "update", "work_order_connector", connector_id, {
                "name": values["name"], "endpoint": endpoint, "auth_mode": auth_mode,
                "status": status, "credential_managed": bool(secret_ref),
            })
            item = work_order_connector_with_stats(conn, row_or_404(conn, "work_order_connectors", connector_id))
        return item

    @api.delete("/api/work-order-connectors/{connector_id}")
    def delete_work_order_connector(connector_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM work_order_connectors WHERE id = ? AND project_id = ? AND deleted_at IS NULL",
                (connector_id, selected_project_id),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="工单连接器不存在")
            conn.execute(
                "UPDATE work_order_connectors SET status = '已删除',deleted_at = ?,updated_at = ? WHERE id = ?",
                (timestamp, timestamp, connector_id),
            )
            conn.execute(
                """UPDATE work_order_syncs SET status = 'cancelled',next_attempt_at = NULL,lease_owner = '',lease_expires_at = NULL,
                   error = '工单连接器已删除',updated_at = ? WHERE connector_id = ? AND status IN ('pending','retrying','sending')""",
                (timestamp, connector_id),
            )
            disable_managed_work_order_secret(conn, selected_project_id, connector_id, str(row["secret_ref"] or ""), timestamp)
            audit(conn, "soft_delete", "work_order_connector", connector_id, {
                "name": row["name"], "provider": row["provider"], "endpoint": row["endpoint"],
            })
        return {"deleted": True, "id": connector_id, "deleted_at": timestamp}

    @api.post("/api/work-order-connectors/{connector_id}/test")
    def test_work_order_connector(connector_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        timestamp = now_iso()
        test_id = "TEST-{}".format(uuid.uuid4().hex[:8].upper())
        with connection(db(request)) as conn:
            connector = conn.execute(
                "SELECT * FROM work_order_connectors WHERE id = ? AND project_id = ? AND deleted_at IS NULL",
                (connector_id, selected_project_id),
            ).fetchone()
            if not connector:
                raise HTTPException(status_code=404, detail="工单连接器不存在")
            if connector["status"] != "启用":
                raise HTTPException(status_code=409, detail="请先启用工单连接器再测试")
            sync_id = make_id("WOS")
            payload_value = {
                "source": "cv-operations-platform", "operation": "test", "test": True,
                "internal_work_order_id": test_id, "title": "CV运营管理平台工单连接测试",
                "detail": "该工单用于验证建单地址、鉴权和返回字段映射，验证后可在外部系统删除。",
                "requested_by": request.state.user["name"], "requested_at": timestamp,
            }
            conn.execute(
                """INSERT INTO work_order_syncs
                   (id,project_id,event_id,connector_id,internal_work_order_id,operation,operation_key,payload_json,
                    remote_ticket_id,remote_ticket_url,status,attempt_count,max_attempts,next_attempt_at,created_at,updated_at)
                   VALUES (?,?,NULL,?,?, 'test',?,?,'','','pending',0,?,?,?,?)""",
                (
                    sync_id, selected_project_id, connector_id, test_id, "test:{}".format(test_id),
                    json.dumps(payload_value, ensure_ascii=False), int(connector["max_attempts"] or 3), timestamp, timestamp, timestamp,
                ),
            )
            audit(conn, "test_requested", "work_order_connector", connector_id, {"sync_id": sync_id, "test_id": test_id})
        return deliver_work_order_sync_once(
            db(request), api.state.secret_cipher, sync_id, "api-test:{}".format(request.state.user["id"]),
        )

    @api.get("/api/work-order-syncs")
    def list_work_order_syncs(
        request: Request,
        status: str = "",
        connector_id: str = "",
        event_id: str = "",
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Dict[str, Any]:
        clauses = ["s.project_id = ?"]
        params: List[Any] = [project_id(request)]
        if status:
            if status not in WORK_ORDER_SYNC_LABELS:
                raise HTTPException(status_code=422, detail="不支持的工单同步状态")
            clauses.append("s.status = ?")
            params.append(status)
        if connector_id:
            clauses.append("s.connector_id = ?")
            params.append(connector_id)
        if event_id:
            clauses.append("s.event_id = ?")
            params.append(event_id)
        where = " AND ".join(clauses)
        with connection(db(request)) as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM work_order_syncs s WHERE {}".format(where), params).fetchone()[0])
            rows = rows_to_dict(conn.execute(
                """SELECT s.*,c.name AS connector_name,c.provider FROM work_order_syncs s
                   JOIN work_order_connectors c ON c.id = s.connector_id
                   WHERE {} ORDER BY s.created_at DESC,s.rowid DESC LIMIT ?""".format(where),
                (*params, limit),
            ).fetchall())
        return {"items": [parse_work_order_sync(row) for row in rows], "total": total}

    @api.get("/api/work-order-syncs/{sync_id}")
    def get_work_order_sync(sync_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            row = conn.execute(
                """SELECT s.*,c.name AS connector_name,c.provider FROM work_order_syncs s
                   JOIN work_order_connectors c ON c.id = s.connector_id WHERE s.id = ? AND s.project_id = ?""",
                (sync_id, project_id(request)),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="工单同步记录不存在")
        return parse_work_order_sync(dict(row))

    @api.post("/api/work-order-syncs/{sync_id}/retry")
    def retry_work_order_sync(sync_id: str, request: Request) -> Dict[str, Any]:
        timestamp = now_iso()
        with connection(db(request)) as conn:
            row = conn.execute(
                """SELECT s.*,c.status AS connector_status,c.deleted_at,c.max_attempts AS connector_max_attempts
                   FROM work_order_syncs s JOIN work_order_connectors c ON c.id = s.connector_id
                   WHERE s.id = ? AND s.project_id = ?""",
                (sync_id, project_id(request)),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="工单同步记录不存在")
            if row["connector_status"] != "启用" or row["deleted_at"]:
                raise HTTPException(status_code=409, detail="关联工单连接器未启用，不能重试")
            if row["status"] == "delivered":
                raise HTTPException(status_code=409, detail="该工单状态已经同步，无需重试")
            conn.execute(
                """UPDATE work_order_syncs SET status = 'pending',attempt_count = 0,max_attempts = ?,next_attempt_at = ?,
                   last_attempt_at = NULL,lease_owner = '',lease_expires_at = NULL,http_status = NULL,response_excerpt = '',
                   error = '',sent_at = NULL,updated_at = ? WHERE id = ?""",
                (int(row["connector_max_attempts"] or 3), timestamp, timestamp, sync_id),
            )
            audit(conn, "manual_retry", "work_order_sync", sync_id, {
                "connector_id": row["connector_id"], "event_id": row["event_id"], "operation": row["operation"],
            })
        return deliver_work_order_sync_once(
            db(request), api.state.secret_cipher, sync_id, "api-retry:{}".format(request.state.user["id"]),
        )

    @api.get("/api/notifications")
    def list_notifications(request: Request, limit: int = Query(default=30, ge=1, le=100)) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM notifications WHERE project_id = ? AND user_id = ? ORDER BY read_at IS NULL DESC, created_at DESC LIMIT ?",
                (project_id(request), request.state.user["id"], limit),
            ).fetchall())
            unread = conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE project_id = ? AND user_id = ? AND read_at IS NULL",
                (project_id(request), request.state.user["id"]),
            ).fetchone()[0]
        return {"items": rows, "total": len(rows), "unread": unread}

    @api.post("/api/notifications/read-all")
    def read_all_notifications(request: Request) -> Dict[str, Any]:
        timestamp = now_iso()
        with connection(db(request)) as conn:
            updated = conn.execute(
                "UPDATE notifications SET read_at = ? WHERE project_id = ? AND user_id = ? AND read_at IS NULL",
                (timestamp, project_id(request), request.state.user["id"]),
            ).rowcount
            audit(conn, "read_all", "notification", request.state.user["id"], {"count": updated})
        return {"updated": updated, "read_at": timestamp}

    @api.post("/api/notifications/{notification_id}/read")
    def read_notification(notification_id: str, request: Request) -> Dict[str, Any]:
        timestamp = now_iso()
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM notifications WHERE id = ? AND project_id = ? AND user_id = ?",
                (notification_id, project_id(request), request.state.user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="通知不存在")
            conn.execute("UPDATE notifications SET read_at = COALESCE(read_at, ?) WHERE id = ?", (timestamp, notification_id))
            item = row_or_404(conn, "notifications", notification_id)
        return item

    @api.get("/api/video-devices")
    def list_video_devices(request: Request, q: str = "", status: str = "") -> Dict[str, Any]:
        clauses = ["d.project_id = ?"]
        params: List[Any] = [project_id(request)]
        scope = camera_scope(request)
        if scope is not None:
            clauses.append("EXISTS (SELECT 1 FROM cameras scoped_camera WHERE scoped_camera.device_id = d.id AND scoped_camera.project_id = d.project_id AND scoped_camera.id IN ({}))".format(",".join(["?"] * len(scope))))
            params.extend(scope)
        if q:
            clauses.append("(d.name LIKE ? OR d.device_code LIKE ? OR d.ip_address LIKE ?)")
            params.extend(["%{}%".format(q)] * 3)
        if status:
            clauses.append("d.status = ?")
            params.append(status)
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                """SELECT d.*, COUNT(c.id) AS channel_count
                   FROM video_devices d LEFT JOIN cameras c ON c.device_id = d.id AND c.project_id = d.project_id
                   WHERE {} GROUP BY d.id ORDER BY d.updated_at DESC""".format(" AND ".join(clauses)),
                params,
            ).fetchall())
        return {"items": [parse_video_device(item) for item in rows], "total": len(rows)}

    @api.post("/api/video-devices", status_code=201)
    def create_video_device(payload: VideoDeviceCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("DEV")
        values = payload.model_dump()
        config = values.pop("config")
        timestamp = now_iso()
        with connection(db(request)) as conn:
            if values["gb_platform_id"]:
                scoped_row_or_404(conn, "gb_platforms", values["gb_platform_id"], project_id(request))
            if conn.execute("SELECT 1 FROM video_devices WHERE project_id = ? AND device_code = ?", (project_id(request), values["device_code"])).fetchone():
                raise HTTPException(status_code=409, detail="设备编码已存在")
            conn.execute(
                """INSERT INTO video_devices
                   (id,project_id,gb_platform_id,device_code,name,device_type,manufacturer,model,firmware,ip_address,port,transport,status,registered_at,last_heartbeat_at,config_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (entity_id, project_id(request), values["gb_platform_id"], values["device_code"], values["name"], values["device_type"], values["manufacturer"], values["model"], values["firmware"], values["ip_address"], values["port"], values["transport"], values["status"], timestamp if values["status"] in ["在线", "已注册"] else None, timestamp if values["status"] in ["在线", "已注册"] else None, json.dumps(config, ensure_ascii=False), timestamp, timestamp),
            )
            audit(conn, "create", "video_device", entity_id, {"device_code": values["device_code"], "gb_platform_id": values["gb_platform_id"]})
            item = scoped_row_or_404(conn, "video_devices", entity_id, project_id(request))
        result = parse_video_device(item)
        result["channel_count"] = 0
        return result

    @api.patch("/api/video-devices/{device_id}")
    def update_video_device(device_id: str, payload: VideoDeviceUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "video_devices", device_id, project_id(request))
            if changes.get("gb_platform_id"):
                scoped_row_or_404(conn, "gb_platforms", str(changes["gb_platform_id"]), project_id(request))
            if "device_code" in changes and conn.execute("SELECT 1 FROM video_devices WHERE project_id = ? AND device_code = ? AND id != ?", (project_id(request), changes["device_code"], device_id)).fetchone():
                raise HTTPException(status_code=409, detail="设备编码已存在")
            update_fields(conn, "video_devices", device_id, changes, ["gb_platform_id", "device_code", "name", "device_type", "manufacturer", "model", "firmware", "ip_address", "port", "transport", "status", "config"], ["config"])
            audit(conn, "update", "video_device", device_id, changes)
            item = scoped_row_or_404(conn, "video_devices", device_id, project_id(request))
            channel_count = conn.execute("SELECT COUNT(*) FROM cameras WHERE project_id = ? AND device_id = ?", (project_id(request), device_id)).fetchone()[0]
        result = parse_video_device(item)
        result["channel_count"] = int(channel_count)
        return result

    @api.get("/api/video-devices/{device_id}/channels")
    def list_video_device_channels(device_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "video_devices", device_id, project_id(request))
            clauses = ["project_id = ?", "device_id = ?"]
            params: List[Any] = [project_id(request), device_id]
            scope = camera_scope(request)
            if scope is not None:
                clauses.append("id IN ({})".format(",".join(["?"] * len(scope))))
                params.extend(scope)
            items = rows_to_dict(conn.execute("SELECT * FROM cameras WHERE {} ORDER BY created_at".format(" AND ".join(clauses)), params).fetchall())
        return {"items": [parse_camera(item) for item in items], "total": len(items)}

    @api.delete("/api/video-devices/{device_id}")
    def delete_video_device(device_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "video_devices", device_id, project_id(request))
            channel_count = conn.execute("SELECT COUNT(*) FROM cameras WHERE project_id = ? AND device_id = ?", (project_id(request), device_id)).fetchone()[0]
            if channel_count:
                raise HTTPException(status_code=409, detail="设备仍有视频通道，请先删除通道")
            conn.execute("DELETE FROM video_devices WHERE id = ?", (device_id,))
            audit(conn, "delete", "video_device", device_id)
        return {"deleted": True, "id": device_id}

    @api.get("/api/cameras")
    def list_cameras(request: Request, q: str = "", status: str = "", group: str = "") -> Dict[str, Any]:
        clauses: List[str] = ["project_id = ?"]
        params: List[Any] = [project_id(request)]
        scope = camera_scope(request)
        if scope is not None:
            clauses.append("id IN ({})".format(",".join(["?"] * len(scope))))
            params.extend(scope)
        if q:
            clauses.append("(name LIKE ? OR id LIKE ? OR location LIKE ?)")
            params.extend(["%{}%".format(q)] * 3)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if group:
            clauses.append("group_name = ?")
            params.append(group)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM cameras{} ORDER BY created_at".format(where), params).fetchall())
        return {"items": [parse_camera(item) for item in items], "total": len(items)}

    @api.post("/api/cameras", status_code=201)
    def create_camera(payload: CameraCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("CAM")
        timestamp = now_iso()
        values = payload.model_dump()
        algorithms = values.pop("algorithms")
        with connection(db(request)) as conn:
            if values["device_id"]:
                device = scoped_row_or_404(conn, "video_devices", values["device_id"], project_id(request))
                values["device_code"] = values["device_code"] or str(device["device_code"])
                values["gb_platform_id"] = values["gb_platform_id"] or str(device["gb_platform_id"])
            else:
                values["device_id"] = make_id("DEV")
                values["device_code"] = values["device_code"] or entity_id
                conn.execute(
                    """INSERT INTO video_devices
                       (id,project_id,gb_platform_id,device_code,name,device_type,status,registered_at,last_heartbeat_at,config_json,created_at,updated_at)
                       VALUES (?,?,?,?,?,'单通道设备',?,?,?,'{"auto_created":true}',?,?)""",
                    (values["device_id"], project_id(request), values["gb_platform_id"], values["device_code"], values["name"], values["status"], timestamp if values["status"] == "在线" else None, timestamp if values["status"] == "在线" else None, timestamp, timestamp),
                )
            values["channel_code"] = values["channel_code"] or values["device_code"]
            if conn.execute("SELECT 1 FROM cameras WHERE project_id = ? AND channel_code = ?", (project_id(request), values["channel_code"])).fetchone():
                raise HTTPException(status_code=409, detail="视频通道编码已存在")
            conn.execute(
                """INSERT INTO cameras (id,project_id,device_id,gb_platform_id,device_code,channel_code,name,group_name,status,quality,stream,fps,protocol,stream_uri,location,owner,sensitivity,algorithms_json,algorithm_running,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (entity_id, project_id(request), values["device_id"], values["gb_platform_id"], values["device_code"], values["channel_code"], values["name"], values["group_name"], values["status"], values["quality"], values["stream"], values["fps"], values["protocol"], values["stream_uri"], values["location"], values["owner"], values["sensitivity"], json.dumps(algorithms, ensure_ascii=False), 1, timestamp, timestamp),
            )
            conn.execute(
                "INSERT INTO camera_stream_states (camera_id,project_id,desired_state,state,source_uri,updated_at) VALUES (?,?,'stopped','stopped',?,?)",
                (entity_id, project_id(request), values["stream_uri"], timestamp),
            )
            audit(conn, "create", "camera", entity_id, values)
            item = scoped_row_or_404(conn, "cameras", entity_id, project_id(request))
        return parse_camera(item)

    @api.patch("/api/cameras/{camera_id}")
    def update_camera(camera_id: str, payload: CameraUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        with connection(db(request)) as conn:
            accessible_camera(conn, request, camera_id)
            if changes.get("device_id"):
                device = scoped_row_or_404(conn, "video_devices", str(changes["device_id"]), project_id(request))
                changes["device_code"] = changes.get("device_code") or str(device["device_code"])
                changes["gb_platform_id"] = changes.get("gb_platform_id") or str(device["gb_platform_id"])
            if changes.get("channel_code") and conn.execute("SELECT 1 FROM cameras WHERE project_id = ? AND channel_code = ? AND id != ?", (project_id(request), changes["channel_code"], camera_id)).fetchone():
                raise HTTPException(status_code=409, detail="视频通道编码已存在")
            update_fields(conn, "cameras", camera_id, changes, ["device_id", "gb_platform_id", "device_code", "channel_code", "name", "group_name", "status", "quality", "stream", "fps", "protocol", "stream_uri", "location", "owner", "sensitivity", "algorithms"], ["algorithms"])
            audit(conn, "update", "camera", camera_id, changes)
            item = scoped_row_or_404(conn, "cameras", camera_id, project_id(request))
            runtime_state = conn.execute("SELECT desired_state FROM camera_stream_states WHERE camera_id = ?", (camera_id,)).fetchone()
        if "stream_uri" in changes and runtime_state and runtime_state["desired_state"] == "running":
            if not item["stream_uri"]:
                api.state.video_runtime.stop(camera_id)
            else:
                api.state.video_runtime.start(camera_id, project_id(request), item["stream_uri"])
        return parse_camera(item)

    @api.post("/api/cameras/{camera_id}/algorithm-state")
    def set_camera_algorithm_state(camera_id: str, payload: AlgorithmState, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            accessible_camera(conn, request, camera_id)
            conn.execute("UPDATE cameras SET algorithm_running = ?, updated_at = ? WHERE id = ?", (int(payload.running), now_iso(), camera_id))
            audit(conn, "start_algorithms" if payload.running else "stop_algorithms", "camera", camera_id)
            item = scoped_row_or_404(conn, "cameras", camera_id, project_id(request))
        return parse_camera(item)

    @api.get("/api/cameras/{camera_id}/stream")
    def get_camera_stream_state(camera_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            return camera_stream_state(conn, request, camera_id)

    @api.get("/api/cameras/{camera_id}/stream/sessions")
    def list_camera_stream_sessions(camera_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            accessible_camera(conn, request, camera_id)
            items = rows_to_dict(conn.execute(
                """SELECT * FROM gb_play_sessions WHERE camera_id = ? AND project_id = ?
                   ORDER BY created_at DESC LIMIT 50""",
                (camera_id, project_id(request)),
            ).fetchall())
        return {"items": [parse_gb_play_session(item) for item in items], "total": len(items)}

    @api.post("/api/cameras/{camera_id}/stream/start")
    def start_camera_stream(camera_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            camera = accessible_camera(conn, request, camera_id)
            platform = parse_gb_platform(scoped_row_or_404(conn, "gb_platforms", str(camera["gb_platform_id"]), project_id(request))) if camera.get("gb_platform_id") else None
            current = camera_stream_state(conn, request, camera_id)
            if (
                current.get("desired_state") == "running"
                and current.get("state") in {"connecting", "streaming", "reconnecting"}
                and str(current.get("source_uri") or "").strip()
            ):
                return current
        source_uri = str(camera.get("stream_uri", "")).strip()
        session_id = make_id("PLAY")
        gateway_stream_id = ""
        playback_mode = "direct_stream"
        if camera.get("protocol") == "GB28181" and platform:
            requested_at = now_iso()
            ttl_seconds = max(15, min(int(platform.get("config", {}).get("play_session_ttl_seconds", 120)), 3600))
            expires_at = future_timestamp(datetime.fromisoformat(requested_at), ttl_seconds)
            with connection(db(request)) as conn:
                conn.execute(
                    """INSERT INTO gb_play_sessions
                       (id,project_id,camera_id,gb_platform_id,device_code,channel_code,state,invite_requested_at,
                        session_ttl_seconds,expires_at,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,'invite_requested',?,?,?,?,?)""",
                    (
                        session_id, project_id(request), camera_id, platform["id"],
                        camera.get("device_code", ""), camera.get("channel_code", ""), requested_at,
                        ttl_seconds, expires_at, requested_at, requested_at,
                    ),
                )
            try:
                play_result = call_gb_gateway(platform, "play", lambda ref: gb_secret_resolver(request, ref), {
                    "session_id": session_id,
                    "device_code": camera.get("device_code", ""),
                    "channel_code": camera.get("channel_code", ""),
                })
            except ValueError as exc:
                error = str(exc)[:500]
                failed_at = now_iso()
                with connection(db(request)) as conn:
                    conn.execute(
                        """UPDATE gb_play_sessions SET state = 'invite_failed', stopped_at = ?, stop_reason = 'invite_failed',
                           error = ?, port_released = 1, updated_at = ? WHERE id = ?""",
                        (failed_at, error, failed_at, session_id),
                    )
                    audit(conn, "invite_failed", "gb_play_session", session_id, {"camera_id": camera_id, "error": error})
                raise HTTPException(status_code=502, detail=error)
            source_uri = str(play_result.get("play_url") or play_result.get("stream_uri") or play_result.get("url") or "").strip()
            gateway_stream_id = str(play_result.get("stream_id") or play_result.get("media_id") or "")
            playback_mode = "gb28181_gateway"
            succeeded_at = now_iso()
            rtp_first_packet_at = str(play_result.get("rtp_first_packet_at") or "") or (succeeded_at if play_result.get("rtp_received") is True else None)
            with connection(db(request)) as conn:
                conn.execute(
                    """UPDATE gb_play_sessions SET state = 'waiting_media', invite_succeeded_at = ?,
                       rtp_first_packet_at = ?, last_activity_at = ?, gateway_stream_id = ?, source_uri = ?,
                       rtp_port = ?, gateway_result_json = ?, updated_at = ? WHERE id = ?""",
                    (
                        succeeded_at, rtp_first_packet_at, rtp_first_packet_at or succeeded_at,
                        gateway_stream_id, source_uri, int(play_result.get("rtp_port") or 0),
                        json.dumps(play_result, ensure_ascii=False), succeeded_at, session_id,
                    ),
                )
            if not source_uri:
                failed_at = now_iso()
                with connection(db(request)) as conn:
                    conn.execute(
                        """UPDATE gb_play_sessions SET state = 'failed', stopped_at = ?, stop_reason = 'missing_play_url',
                           error = '媒体网关未返回可解码的播放地址', updated_at = ? WHERE id = ?""",
                        (failed_at, failed_at, session_id),
                    )
                raise HTTPException(status_code=502, detail="媒体网关未返回可解码的 play_url/stream_uri")
        if not source_uri:
            detail = "GB28181点位需要配置平台下发的RTSP/HTTP播放地址" if camera.get("protocol") == "GB28181" else "请先配置可解码的视频流地址"
            raise HTTPException(status_code=409, detail=detail)
        if urlparse(source_uri).scheme.lower() == "gb28181":
            raise HTTPException(status_code=422, detail="gb28181:// 是控制面地址，拉流需要填写平台下发的RTSP/HTTP播放地址")
        if playback_mode == "direct_stream" and is_local_file_source(source_uri):
            playback_mode = "local_recording"
        api.state.video_runtime.start(camera_id, project_id(request), source_uri)
        with connection(db(request)) as conn:
            timestamp = now_iso()
            conn.execute(
                "UPDATE camera_stream_states SET session_id = ?, playback_mode = ?, gateway_stream_id = ?, source_uri = ?, requested_at = ?, updated_at = ? WHERE camera_id = ? AND project_id = ?",
                (session_id, playback_mode, gateway_stream_id, source_uri, timestamp, timestamp, camera_id, project_id(request)),
            )
            audit(conn, "request_playback", "camera", camera_id, {"protocol": camera.get("protocol"), "session_id": session_id, "device_code": camera.get("device_code"), "channel_code": camera.get("channel_code"), "playback_mode": playback_mode})
            return camera_stream_state(conn, request, camera_id)

    @api.post("/api/cameras/{camera_id}/stream/stop")
    def stop_camera_stream(camera_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            camera = accessible_camera(conn, request, camera_id)
            current = camera_stream_state(conn, request, camera_id)
            platform = parse_gb_platform(scoped_row_or_404(conn, "gb_platforms", str(camera["gb_platform_id"]), project_id(request))) if camera.get("gb_platform_id") else None
        gateway_stop_error = ""
        if current.get("playback_mode") == "gb28181_gateway" and platform and platform.get("config", {}).get("stop_play_path"):
            try:
                call_gb_gateway(platform, "stop_play", lambda ref: gb_secret_resolver(request, ref), {
                    "session_id": current.get("session_id", ""),
                    "stream_id": current.get("gateway_stream_id", ""),
                    "device_code": camera.get("device_code", ""),
                    "channel_code": camera.get("channel_code", ""),
                })
            except ValueError as exc:
                gateway_stop_error = str(exc)[:500]
        api.state.video_runtime.stop(camera_id)
        with connection(db(request)) as conn:
            stopped_at = now_iso()
            if current.get("session_id"):
                conn.execute(
                    """UPDATE gb_play_sessions SET state = 'stopped', stopped_at = ?, stop_reason = 'user_stop',
                       error = ?, port_released = 1, updated_at = ? WHERE id = ? AND project_id = ?""",
                    (stopped_at, gateway_stop_error, stopped_at, current.get("session_id", ""), project_id(request)),
                )
            conn.execute(
                "UPDATE camera_stream_states SET session_id = '', playback_mode = 'stopped', gateway_stream_id = '', last_error = ?, updated_at = ? WHERE camera_id = ? AND project_id = ?",
                (gateway_stop_error, stopped_at, camera_id, project_id(request)),
            )
            audit(conn, "stop_playback", "camera", camera_id, {"session_id": current.get("session_id", ""), "gateway_stop_error": gateway_stop_error})
            stopped_state = camera_stream_state(conn, request, camera_id)
        if gateway_stop_error:
            raise HTTPException(status_code=502, detail="本地拉流已停止，但媒体网关停止点播失败：{}".format(gateway_stop_error))
        return stopped_state

    @api.get("/api/cameras/{camera_id}/stream/snapshot")
    def get_camera_stream_snapshot(camera_id: str, request: Request) -> Response:
        with connection(db(request)) as conn:
            camera_stream_state(conn, request, camera_id)
        payload = api.state.video_runtime.snapshot(camera_id)
        if not payload:
            raise HTTPException(status_code=409, detail="视频流尚未产生可用帧")
        return Response(content=payload, media_type="image/jpeg", headers={"Cache-Control": "no-store, max-age=0"})

    @api.get("/api/cameras/{camera_id}/stream/file")
    def get_camera_stream_file(camera_id: str, request: Request) -> FileResponse:
        with connection(db(request)) as conn:
            state = camera_stream_state(conn, request, camera_id)
        if state["desired_state"] != "running" or state.get("playback_mode") != "local_recording":
            raise HTTPException(status_code=409, detail="仅正在播放的本地录像通道支持原生视频地址")
        target = Path(str(state.get("source_uri") or ""))
        media_types = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".ogv": "video/ogg", ".ogg": "video/ogg"}
        media_type = media_types.get(target.suffix.lower())
        if not media_type:
            raise HTTPException(status_code=422, detail="该录像格式不支持浏览器原生播放，系统将使用兼容播放器")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="录像文件不存在")
        return FileResponse(
            str(target),
            media_type=media_type,
            headers={"Cache-Control": "private, no-store", "Accept-Ranges": "bytes"},
        )

    @api.get("/api/cameras/{camera_id}/stream/mjpeg")
    def get_camera_stream_mjpeg(
        camera_id: str,
        request: Request,
        fps: float = Query(default=12.0, ge=1.0, le=15.0),
    ) -> StreamingResponse:
        with connection(db(request)) as conn:
            state = camera_stream_state(conn, request, camera_id)
        if state["desired_state"] != "running":
            raise HTTPException(status_code=409, detail="请先请求播放视频流")
        return StreamingResponse(
            api.state.video_runtime.mjpeg_frames(camera_id, fps),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @api.delete("/api/cameras/{camera_id}")
    def delete_camera(camera_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            camera = accessible_camera(conn, request, camera_id)
            referenced = conn.execute("SELECT COUNT(*) FROM events WHERE project_id = ? AND camera_id = ?", (project_id(request), camera_id)).fetchone()[0]
            if referenced:
                raise HTTPException(status_code=409, detail="点位已被事件引用，不能删除")
            acceptance_count = int(conn.execute(
                "SELECT COUNT(*) FROM gb_acceptance_runs WHERE project_id = ? AND camera_id = ?",
                (project_id(request), camera_id),
            ).fetchone()[0])
            if acceptance_count:
                raise HTTPException(status_code=409, detail="点位已有国标验收证据，不能删除；请保留验收血缘")
            api.state.video_runtime.stop(camera_id)
            conn.execute("DELETE FROM cameras WHERE id = ?", (camera_id,))
            if camera.get("device_id"):
                device = conn.execute("SELECT * FROM video_devices WHERE id = ? AND project_id = ?", (camera["device_id"], project_id(request))).fetchone()
                remaining = conn.execute("SELECT COUNT(*) FROM cameras WHERE project_id = ? AND device_id = ?", (project_id(request), camera["device_id"])).fetchone()[0]
                if device and not remaining:
                    config = json.loads(device["config_json"] or "{}")
                    if config.get("auto_created"):
                        conn.execute("DELETE FROM video_devices WHERE id = ?", (camera["device_id"],))
            audit(conn, "delete", "camera", camera_id)
        return {"deleted": True, "id": camera_id}

    def normalize_gateway_auth(
        requested_mode: str,
        config: Dict[str, Any],
        has_credential: bool,
    ) -> Tuple[str, str, str]:
        mode = str(requested_mode or config.get("gateway_auth_mode", "auto")).strip().lower()
        if mode == "auto":
            mode = "bearer" if has_credential else "none"
        if mode not in {"none", "bearer", "basic", "query"}:
            raise HTTPException(status_code=422, detail="网关鉴权仅支持无需鉴权、Bearer、HTTP Basic 或URL参数")
        username = str(config.get("gateway_auth_username", "")).strip()
        parameter = str(config.get("gateway_auth_param", "access_token")).strip() or "access_token"
        if not all(character.isalnum() or character in "_.-" for character in parameter):
            raise HTTPException(status_code=422, detail="URL鉴权参数名只能包含字母、数字、点、下划线或短横线")
        if mode == "basic" and not username:
            raise HTTPException(status_code=422, detail="HTTP Basic 鉴权必须填写网关用户名")
        return mode, username, parameter

    def write_managed_gb_secret(
        conn: sqlite3.Connection,
        selected_project_id: str,
        platform_id: str,
        purpose: str,
        value: str,
        actor: str,
        timestamp: str,
    ) -> str:
        name = "{}-{}".format(platform_id.lower(), purpose)
        secret_ref = "secret://video/{}".format(name)
        encrypted = api.state.secret_cipher.encrypt(value)
        current = conn.execute(
            "SELECT * FROM secrets WHERE project_id = ? AND ref = ?",
            (selected_project_id, secret_ref),
        ).fetchone()
        if current:
            version = int(current["version"]) + 1
            conn.execute(
                "UPDATE secrets SET encrypted_value = ?, version = ?, status = '启用', expires_at = NULL, rotated_at = ? WHERE id = ?",
                (encrypted, version, timestamp, current["id"]),
            )
            secret_id = str(current["id"])
            action = "rotate"
        else:
            version = 1
            secret_id = make_id("SEC")
            conn.execute(
                """INSERT INTO secrets
                   (id,project_id,ref,namespace,name,description,encrypted_value,version,status,expires_at,last_used_at,created_by,created_at,rotated_at)
                   VALUES (?,?,?,?,?,?,?,1,'启用',NULL,NULL,?,?,?)""",
                (secret_id, selected_project_id, secret_ref, "video", name, "GB28181平台自动托管凭据", encrypted, actor, timestamp, timestamp),
            )
            action = "create"
        conn.execute(
            "INSERT INTO secret_versions (secret_id,project_id,version,encrypted_value,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,NULL)",
            (secret_id, selected_project_id, version, encrypted, actor, timestamp),
        )
        audit(conn, action, "secret", secret_id, {"ref": secret_ref, "version": version, "managed_by": "gb_platform"})
        return secret_ref

    def disable_managed_gb_secret(
        conn: sqlite3.Connection,
        selected_project_id: str,
        platform_id: str,
        secret_ref: str,
        timestamp: str,
    ) -> None:
        managed_prefix = "secret://video/{}-".format(platform_id.lower())
        if not secret_ref.startswith(managed_prefix):
            return
        current = conn.execute(
            "SELECT id,status FROM secrets WHERE project_id = ? AND ref = ?",
            (selected_project_id, secret_ref),
        ).fetchone()
        if current and current["status"] != "已停用":
            conn.execute("UPDATE secrets SET status = '已停用', rotated_at = ? WHERE id = ?", (timestamp, current["id"]))
            audit(conn, "disable", "secret", str(current["id"]), {"ref": secret_ref, "managed_by": "gb_platform"})

    def gb_platform_with_acceptance(conn: sqlite3.Connection, row: Dict[str, Any]) -> Dict[str, Any]:
        item = parse_gb_platform(dict(row))
        latest = conn.execute(
            """SELECT * FROM gb_acceptance_runs
               WHERE project_id = ? AND gb_platform_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (item["project_id"], item["id"]),
        ).fetchone()
        item["latest_acceptance"] = parse_gb_acceptance_run(dict(latest)) if latest else None
        return item

    @api.get("/api/gb-platforms")
    def list_gb_platforms(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute(
                "SELECT * FROM gb_platforms WHERE project_id = ? ORDER BY updated_at DESC",
                (project_id(request),),
            ).fetchall())
            parsed = [gb_platform_with_acceptance(conn, item) for item in items]
        return {"items": parsed, "total": len(parsed)}

    @api.post("/api/gb-platforms", status_code=201)
    def create_gb_platform(payload: GbPlatformCreate, request: Request) -> Dict[str, Any]:
        values = payload.model_dump()
        sip_password = str(values.pop("sip_password", ""))
        gateway_credential = str(values.pop("gateway_credential", ""))
        requested_auth_mode = str(values.pop("gateway_auth_mode", "auto"))
        gateway_auth_username = str(values.pop("gateway_auth_username", "")).strip()
        gateway_auth_param = str(values.pop("gateway_auth_param", "access_token")).strip() or "access_token"
        config = dict(values.get("config") or {})
        config["gateway_auth_username"] = gateway_auth_username
        config["gateway_auth_param"] = gateway_auth_param
        auth_mode, gateway_auth_username, gateway_auth_param = normalize_gateway_auth(
            requested_auth_mode,
            config,
            bool(gateway_credential or values.get("gateway_secret_ref")),
        )
        config["gateway_auth_mode"] = auth_mode
        config["gateway_auth_username"] = gateway_auth_username
        config["gateway_auth_param"] = gateway_auth_param
        values["config"] = config
        if values["direction"] not in ["upstream", "downstream"]:
            raise HTTPException(status_code=422, detail="direction 仅支持 upstream 或 downstream")
        values["transport"] = values["transport"].upper()
        if values["transport"] not in ["UDP", "TCP", "TLS"]:
            raise HTTPException(status_code=422, detail="SIP 传输仅支持 UDP、TCP 或 TLS")
        if values["rtp_port_min"] > values["rtp_port_max"]:
            raise HTTPException(status_code=422, detail="RTP 端口范围无效")
        if values["gateway_base_url"] and urlparse(values["gateway_base_url"]).scheme not in ["http", "https"]:
            raise HTTPException(status_code=422, detail="媒体网关地址必须使用 http 或 https")
        if auth_mode != "none" and not gateway_credential and not values.get("gateway_secret_ref"):
            raise HTTPException(status_code=422, detail="所选网关鉴权方式需要填写凭据")
        if auth_mode == "none":
            values["gateway_secret_ref"] = ""
        entity_id = make_id("GBP")
        timestamp = now_iso()
        with connection(db(request)) as conn:
            if sip_password:
                values["secret_ref"] = write_managed_gb_secret(
                    conn, project_id(request), entity_id, "sip", sip_password, request.state.user["name"], timestamp,
                )
            if gateway_credential and auth_mode != "none":
                values["gateway_secret_ref"] = write_managed_gb_secret(
                    conn, project_id(request), entity_id, "gateway", gateway_credential, request.state.user["name"], timestamp,
                )
            conn.execute(
                """INSERT INTO gb_platforms
                   (id,project_id,name,direction,local_sip_id,local_domain,local_ip,local_port,remote_sip_id,remote_domain,remote_host,remote_port,transport,username,secret_ref,register_expires,heartbeat_interval,catalog_subscribe,media_gateway_type,gateway_base_url,gateway_secret_ref,media_ip,rtp_port_min,rtp_port_max,status,registered_at,last_heartbeat_at,channel_count,last_error,config_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (entity_id, project_id(request), values["name"], values["direction"], values["local_sip_id"], values["local_domain"], values["local_ip"], values["local_port"], values["remote_sip_id"], values["remote_domain"], values["remote_host"], values["remote_port"], values["transport"], values["username"], values["secret_ref"], values["register_expires"], values["heartbeat_interval"], int(values["catalog_subscribe"]), values["media_gateway_type"], values["gateway_base_url"], values["gateway_secret_ref"], values["media_ip"], values["rtp_port_min"], values["rtp_port_max"], "待测试", None, None, 0, "", json.dumps(values["config"], ensure_ascii=False), timestamp, timestamp),
            )
            audit(conn, "create", "gb_platform", entity_id, {"direction": values["direction"], "remote_sip_id": values["remote_sip_id"], "gateway": values["media_gateway_type"]})
            item = scoped_row_or_404(conn, "gb_platforms", entity_id, project_id(request))
        return parse_gb_platform(item)

    @api.get("/api/gb-platforms/{platform_id}")
    def get_gb_platform(platform_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            item = scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request))
            parsed = gb_platform_with_acceptance(conn, item)
        return parsed

    @api.patch("/api/gb-platforms/{platform_id}")
    def update_gb_platform(platform_id: str, payload: GbPlatformUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        sip_password = changes.pop("sip_password", None)
        clear_sip_password = bool(changes.pop("clear_sip_password", False))
        gateway_credential = changes.pop("gateway_credential", None)
        clear_gateway_credential = bool(changes.pop("clear_gateway_credential", False))
        requested_auth_mode = changes.pop("gateway_auth_mode", None)
        requested_auth_username = changes.pop("gateway_auth_username", None)
        requested_auth_param = changes.pop("gateway_auth_param", None)
        if changes.get("direction") not in [None, "upstream", "downstream"]:
            raise HTTPException(status_code=422, detail="direction 仅支持 upstream 或 downstream")
        if "transport" in changes:
            changes["transport"] = changes["transport"].upper()
            if changes["transport"] not in ["UDP", "TCP", "TLS"]:
                raise HTTPException(status_code=422, detail="SIP 传输仅支持 UDP、TCP 或 TLS")
        if "catalog_subscribe" in changes:
            changes["catalog_subscribe"] = int(changes["catalog_subscribe"])
        changes["status"] = "待测试"
        changes["last_error"] = ""
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request))
            current_config = json.loads(current.get("config_json") or "{}")
            config = dict(changes.get("config") or current_config)
            if requested_auth_username is not None:
                config["gateway_auth_username"] = str(requested_auth_username).strip()
            if requested_auth_param is not None:
                config["gateway_auth_param"] = str(requested_auth_param).strip() or "access_token"
            configured_mode = requested_auth_mode
            if configured_mode is None and "gateway_auth_mode" in config:
                configured_mode = str(config["gateway_auth_mode"])
            effective_gateway_ref = str(changes.get("gateway_secret_ref", current.get("gateway_secret_ref", "")))
            if clear_gateway_credential:
                disable_managed_gb_secret(conn, project_id(request), platform_id, effective_gateway_ref, now_iso())
                effective_gateway_ref = ""
            if gateway_credential:
                effective_gateway_ref = write_managed_gb_secret(
                    conn, project_id(request), platform_id, "gateway", str(gateway_credential), request.state.user["name"], now_iso(),
                )
            auth_mode, auth_username, auth_param = normalize_gateway_auth(
                str(configured_mode or "auto"), config, bool(effective_gateway_ref),
            )
            if auth_mode == "none":
                disable_managed_gb_secret(conn, project_id(request), platform_id, effective_gateway_ref, now_iso())
                effective_gateway_ref = ""
            elif not effective_gateway_ref:
                raise HTTPException(status_code=422, detail="所选网关鉴权方式需要填写凭据，已有凭据不会在页面回显")
            config["gateway_auth_mode"] = auth_mode
            config["gateway_auth_username"] = auth_username
            config["gateway_auth_param"] = auth_param
            changes["config"] = config
            changes["gateway_secret_ref"] = effective_gateway_ref
            effective_sip_ref = str(changes.get("secret_ref", current.get("secret_ref", "")))
            if clear_sip_password:
                disable_managed_gb_secret(conn, project_id(request), platform_id, effective_sip_ref, now_iso())
                effective_sip_ref = ""
            if sip_password:
                effective_sip_ref = write_managed_gb_secret(
                    conn, project_id(request), platform_id, "sip", str(sip_password), request.state.user["name"], now_iso(),
                )
            changes["secret_ref"] = effective_sip_ref
            port_min = int(changes.get("rtp_port_min", current["rtp_port_min"]))
            port_max = int(changes.get("rtp_port_max", current["rtp_port_max"]))
            if port_min > port_max:
                raise HTTPException(status_code=422, detail="RTP 端口范围无效")
            gateway_base_url = str(changes.get("gateway_base_url", current.get("gateway_base_url", "")))
            if gateway_base_url and urlparse(gateway_base_url).scheme not in ["http", "https"]:
                raise HTTPException(status_code=422, detail="媒体网关地址必须使用 http 或 https")
            update_fields(conn, "gb_platforms", platform_id, changes, [
                "name", "direction", "local_sip_id", "local_domain", "local_ip", "local_port",
                "remote_sip_id", "remote_domain", "remote_host", "remote_port", "transport", "username",
                "secret_ref", "register_expires", "heartbeat_interval", "catalog_subscribe", "media_gateway_type",
                "gateway_base_url", "gateway_secret_ref", "media_ip", "rtp_port_min", "rtp_port_max", "config",
                "status", "last_error",
            ], ["config"])
            audit(conn, "update", "gb_platform", platform_id, {key: value for key, value in changes.items() if "secret" not in key})
            item = scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request))
        return parse_gb_platform(item)

    def gb_secret_resolver(request: Request, secret_ref: str) -> Optional[str]:
        with connection(db(request)) as secret_conn:
            return resolve_secret_value(secret_conn, project_id(request), secret_ref)

    @api.post("/api/gb-platforms/{platform_id}/test")
    def test_gb_platform(platform_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            platform = parse_gb_platform(scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request)))
        if not platform["gateway_base_url"]:
            raise HTTPException(status_code=409, detail="请先配置 WVP-GB28181 或自定义 SIP 网关地址")
        probe_config = dict(platform["config"])
        probe_config["health_url"] = probe_config.get("health_url", platform["gateway_base_url"])
        probe = probe_integration({
            "endpoint": platform["gateway_base_url"],
            "provider": platform["media_gateway_type"],
            "secret_ref": platform["gateway_secret_ref"],
            "config": probe_config,
        }, lambda ref: gb_secret_resolver(request, ref))
        timestamp = now_iso()
        status = "网关可达" if probe["connected"] else "连接失败"
        with connection(db(request)) as conn:
            conn.execute(
                """UPDATE gb_platforms SET status = ?, gateway_state = ?, gateway_checked_at = ?,
                   last_error = ?, updated_at = ? WHERE id = ?""",
                (status, "reachable" if probe["connected"] else "unreachable", timestamp, probe["error"], timestamp, platform_id),
            )
            audit(conn, "test", "gb_platform", platform_id, probe)
            item = parse_gb_platform(scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request)))
        item["probe"] = probe
        return item

    def execute_gb_action(platform_id: str, request: Request, action: str) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            platform = parse_gb_platform(scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request)))
        try:
            result = call_gb_gateway(platform, action, lambda ref: gb_secret_resolver(request, ref))
        except ValueError as exc:
            error = str(exc)[:500]
            status = "目录同步失败" if action == "catalog" else "心跳失败" if action == "heartbeat" else "注册失败" if action == "register" else "注销失败"
            with connection(db(request)) as conn:
                timestamp = now_iso()
                if action == "catalog":
                    conn.execute(
                        "UPDATE gb_platforms SET status = ?, catalog_state = 'failed', catalog_error = ?, last_error = ?, updated_at = ? WHERE id = ?",
                        (status, error, error, timestamp, platform_id),
                    )
                elif action == "heartbeat":
                    conn.execute(
                        "UPDATE gb_platforms SET status = ?, heartbeat_state = 'failed', last_error = ?, updated_at = ? WHERE id = ?",
                        (status, error, timestamp, platform_id),
                    )
                else:
                    conn.execute(
                        "UPDATE gb_platforms SET status = ?, registration_state = 'failed', last_error = ?, updated_at = ? WHERE id = ?",
                        (status, error, timestamp, platform_id),
                    )
                audit(conn, "{}_failed".format(action), "gb_platform", platform_id, {"error": error})
            raise HTTPException(status_code=502, detail=error)
        timestamp = now_iso()
        if action == "catalog":
            raw_collection = result.get("items") or result.get("devices") or result.get("DeviceList") or []
            collection: List[Dict[str, Any]] = []
            if isinstance(raw_collection, list):
                for entry in raw_collection:
                    if not isinstance(entry, dict):
                        continue
                    nested_channels = entry.get("channels") or entry.get("ChannelList") or []
                    if isinstance(nested_channels, list) and nested_channels:
                        for channel in nested_channels:
                            if isinstance(channel, dict):
                                collection.append({**entry, **channel, "channels": None, "ChannelList": None})
                    else:
                        collection.append(entry)
            count = int(result.get("total") or result.get("count") or (len(collection) if isinstance(collection, list) else platform["channel_count"]))
            catalog_status = "已注册" if platform.get("registration_state") == "registered" else "目录已同步"
            fields = (catalog_status, "synced", timestamp, count, "", "", timestamp, platform_id)
            sql = "UPDATE gb_platforms SET status = ?, catalog_state = ?, catalog_synced_at = ?, channel_count = ?, catalog_error = ?, last_error = ?, updated_at = ? WHERE id = ?"
        elif action == "register":
            registered = bool(result.get("registered", True))
            deadline = future_timestamp(datetime.fromisoformat(timestamp), max(15, int(platform.get("heartbeat_interval") or 60) * 3)) if registered else None
            fields = ("等待心跳" if registered else "注册中", "registered" if registered else "registering", timestamp if registered else None, "waiting" if registered else "unknown", deadline, "", timestamp, platform_id)
            sql = "UPDATE gb_platforms SET status = ?, registration_state = ?, registered_at = ?, heartbeat_state = ?, heartbeat_deadline_at = ?, last_error = ?, updated_at = ? WHERE id = ?"
        elif action == "heartbeat":
            registered = bool(result.get("registered", True))
            deadline = future_timestamp(datetime.fromisoformat(timestamp), max(15, int(platform.get("heartbeat_interval") or 60) * 3)) if registered else None
            fields = ("已注册" if registered else "注册中", "registered" if registered else "registering", "healthy" if registered else "unknown", timestamp if registered else None, deadline, "", timestamp, platform_id)
            sql = "UPDATE gb_platforms SET status = ?, registration_state = ?, heartbeat_state = ?, last_heartbeat_at = ?, heartbeat_deadline_at = ?, last_error = ?, updated_at = ? WHERE id = ?"
        else:
            fields = ("已注销", "unregistered", None, "unknown", None, "", timestamp, platform_id)
            sql = "UPDATE gb_platforms SET status = ?, registration_state = ?, registered_at = ?, heartbeat_state = ?, heartbeat_deadline_at = ?, last_error = ?, updated_at = ? WHERE id = ?"
        with connection(db(request)) as conn:
            if action == "catalog":
                for entry in collection:
                    device_code = str(entry.get("device_code") or entry.get("parent_id") or entry.get("ParentID") or entry.get("DeviceID") or entry.get("id") or "").strip()
                    channel_code = str(entry.get("channel_code") or entry.get("ChannelID") or entry.get("id") or entry.get("DeviceID") or "").strip()
                    if not device_code or not channel_code:
                        continue
                    device_name = str(entry.get("device_name") or entry.get("parent_name") or entry.get("Name") or device_code)
                    channel_name = str(entry.get("channel_name") or entry.get("name") or entry.get("Name") or channel_code)
                    catalog_status = gb_catalog_item_status(entry)
                    device_row = conn.execute("SELECT id FROM video_devices WHERE project_id = ? AND device_code = ?", (project_id(request), device_code)).fetchone()
                    device_id = str(device_row["id"]) if device_row else make_id("DEV")
                    if device_row:
                        conn.execute("UPDATE video_devices SET gb_platform_id = ?, name = ?, status = ?, updated_at = ? WHERE id = ?", (platform_id, device_name, catalog_status, timestamp, device_id))
                    else:
                        conn.execute(
                            """INSERT INTO video_devices
                               (id,project_id,gb_platform_id,device_code,name,device_type,manufacturer,model,ip_address,port,transport,status,registered_at,last_heartbeat_at,config_json,created_at,updated_at)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (device_id, project_id(request), platform_id, device_code, device_name, str(entry.get("device_type") or "GB28181设备"), str(entry.get("manufacturer") or entry.get("Manufacturer") or ""), str(entry.get("model") or entry.get("Model") or ""), str(entry.get("ip_address") or entry.get("IPAddress") or ""), int(entry.get("port") or entry.get("Port") or 0), str(entry.get("transport") or platform["transport"]), catalog_status, None, None, json.dumps({"catalog": entry}, ensure_ascii=False), timestamp, timestamp),
                        )
                    camera_row = conn.execute("SELECT id FROM cameras WHERE project_id = ? AND channel_code = ?", (project_id(request), channel_code)).fetchone()
                    stream_uri = str(entry.get("play_url") or entry.get("stream_uri") or entry.get("url") or "")
                    if camera_row:
                        conn.execute("UPDATE cameras SET device_id = ?, gb_platform_id = ?, device_code = ?, name = ?, status = ?, protocol = 'GB28181', stream_uri = CASE WHEN ? != '' THEN ? ELSE stream_uri END, updated_at = ? WHERE id = ?", (device_id, platform_id, device_code, channel_name, catalog_status, stream_uri, stream_uri, timestamp, camera_row["id"]))
                    else:
                        camera_id = make_id("CAM")
                        conn.execute(
                            """INSERT INTO cameras
                               (id,project_id,device_id,gb_platform_id,device_code,channel_code,name,group_name,status,quality,stream,fps,protocol,stream_uri,location,owner,sensitivity,algorithms_json,algorithm_running,created_at,updated_at)
                               VALUES (?,?,?,?,?,?,?,?,?,'待检测','未知',0,'GB28181',?,?,?,'内部','[]',0,?,?)""",
                            (camera_id, project_id(request), device_id, platform_id, device_code, channel_code, channel_name, platform["name"], catalog_status, stream_uri, str(entry.get("location") or entry.get("Address") or ""), platform["name"], timestamp, timestamp),
                        )
                        conn.execute("INSERT INTO camera_stream_states (camera_id,project_id,desired_state,state,source_uri,updated_at) VALUES (?,?,'stopped','stopped',?,?)", (camera_id, project_id(request), stream_uri, timestamp))
            conn.execute(sql, fields)
            if action == "heartbeat" and registered:
                conn.execute(
                    "UPDATE video_devices SET status = '在线', updated_at = ? WHERE project_id = ? AND gb_platform_id = ? AND status = '平台离线'",
                    (timestamp, project_id(request), platform_id),
                )
                conn.execute(
                    "UPDATE cameras SET status = '在线', updated_at = ? WHERE project_id = ? AND gb_platform_id = ? AND status = '平台离线'",
                    (timestamp, project_id(request), platform_id),
                )
            audit(conn, action, "gb_platform", platform_id, {"gateway_result": result})
            item = parse_gb_platform(scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request)))
        item["gateway_result"] = result
        return item

    @api.post("/api/gb-platforms/{platform_id}/register")
    def register_gb_platform(platform_id: str, request: Request) -> Dict[str, Any]:
        return execute_gb_action(platform_id, request, "register")

    @api.post("/api/gb-platforms/{platform_id}/unregister")
    def unregister_gb_platform(platform_id: str, request: Request) -> Dict[str, Any]:
        return execute_gb_action(platform_id, request, "unregister")

    @api.post("/api/gb-platforms/{platform_id}/heartbeat")
    def heartbeat_gb_platform(platform_id: str, request: Request) -> Dict[str, Any]:
        return execute_gb_action(platform_id, request, "heartbeat")

    @api.post("/api/gb-platforms/{platform_id}/sync-catalog")
    def sync_gb_catalog(platform_id: str, request: Request) -> Dict[str, Any]:
        return execute_gb_action(platform_id, request, "catalog")

    @api.get("/api/gb-platforms/{platform_id}/acceptance-runs")
    def list_gb_acceptance_runs(platform_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request))
            rows = rows_to_dict(conn.execute(
                """SELECT * FROM gb_acceptance_runs
                   WHERE project_id = ? AND gb_platform_id = ?
                   ORDER BY created_at DESC LIMIT 50""",
                (project_id(request), platform_id),
            ).fetchall())
        return {"items": [parse_gb_acceptance_run(row) for row in rows], "total": len(rows)}

    @api.post("/api/gb-platforms/{platform_id}/acceptance-runs", status_code=201)
    def run_gb_acceptance(
        platform_id: str,
        payload: GbAcceptanceRunRequest,
        request: Request,
    ) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            platform = gb_platform_with_acceptance(
                conn, scoped_row_or_404(conn, "gb_platforms", platform_id, selected_project_id),
            )
        run_id = make_id("GBACC")
        started_at = now_iso()
        steps: List[Dict[str, Any]] = []
        context: Dict[str, Any] = {"camera_id": payload.camera_id, "session_id": ""}
        evidence: Dict[str, Any] = {
            "platform": {
                "id": platform_id,
                "name": platform["name"],
                "direction": platform["direction"],
                "local_sip_id": platform["local_sip_id"],
                "remote_sip_id": platform["remote_sip_id"],
                "remote_host": platform["remote_host"],
                "remote_port": platform["remote_port"],
                "transport": platform["transport"],
                "gateway": platform["media_gateway_type"],
            },
            "timeout_seconds": payload.timeout_seconds,
        }
        required_steps = [
            ("gateway", "媒体网关可达"),
            ("register", "SIP注册成功"),
            ("heartbeat", "心跳健康"),
            ("catalog", "目录同步有通道"),
            ("invite", "INVITE点播成功"),
            ("media", "真实媒体首帧"),
            ("stop", "停止点播并释放"),
        ]
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO gb_acceptance_runs
                   (id,project_id,gb_platform_id,camera_id,status,technical_passed,production_accepted,
                    steps_json,evidence_json,error,created_by,started_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id, selected_project_id, platform_id, payload.camera_id or None, "执行中", 0, 0,
                    "[]", json.dumps(evidence, ensure_ascii=False), "", request.state.user["name"],
                    started_at, started_at, started_at,
                ),
            )
            audit(conn, "start", "gb_acceptance_run", run_id, {"platform_id": platform_id, "camera_id": payload.camera_id})

        def execute_step(
            key: str,
            label: str,
            operation: Callable[[], Tuple[str, Dict[str, Any]]],
        ) -> None:
            step_started = time.perf_counter()
            try:
                detail, step_evidence = operation()
            except Exception as exc:
                detail = str(exc.detail if isinstance(exc, HTTPException) else exc)[:500]
                steps.append({
                    "key": key, "label": label, "status": "failed", "detail": detail,
                    "duration_ms": round((time.perf_counter() - step_started) * 1000, 2), "evidence": {},
                })
                raise RuntimeError(detail) from exc
            steps.append({
                "key": key, "label": label, "status": "passed", "detail": detail,
                "duration_ms": round((time.perf_counter() - step_started) * 1000, 2),
                "evidence": step_evidence,
            })

        def gateway_operation() -> Tuple[str, Dict[str, Any]]:
            result = test_gb_platform(platform_id, request)
            probe = dict(result.get("probe") or {})
            if not probe.get("connected"):
                raise RuntimeError(str(probe.get("error") or "媒体网关连接失败"))
            return "网关健康检查成功", {"latency_ms": probe.get("latency_ms"), "checked_at": result.get("gateway_checked_at")}

        def register_operation() -> Tuple[str, Dict[str, Any]]:
            result = execute_gb_action(platform_id, request, "register")
            if result.get("registration_state") != "registered":
                raise RuntimeError("网关未确认SIP注册成功")
            return "SIP平台注册成功", {"registered_at": result.get("registered_at"), "state": result.get("registration_state")}

        def heartbeat_operation() -> Tuple[str, Dict[str, Any]]:
            result = execute_gb_action(platform_id, request, "heartbeat")
            if result.get("heartbeat_state") != "healthy":
                raise RuntimeError("心跳状态未达到healthy")
            return "连续性心跳检查成功", {"last_heartbeat_at": result.get("last_heartbeat_at"), "deadline_at": result.get("heartbeat_deadline_at")}

        def catalog_operation() -> Tuple[str, Dict[str, Any]]:
            result = execute_gb_action(platform_id, request, "catalog")
            channel_count = int(result.get("channel_count") or 0)
            if result.get("catalog_state") != "synced" or channel_count < 1:
                raise RuntimeError("目录同步没有返回可验收的视频通道")
            return "目录同步成功，共{}路通道".format(channel_count), {"channel_count": channel_count, "synced_at": result.get("catalog_synced_at")}

        def select_acceptance_camera() -> Dict[str, Any]:
            with connection(db(request)) as conn:
                if context["camera_id"]:
                    camera = accessible_camera(conn, request, str(context["camera_id"]))
                    if str(camera.get("gb_platform_id") or "") != platform_id:
                        raise RuntimeError("所选视频通道不属于当前国标平台")
                    return camera
                row = conn.execute(
                    """SELECT * FROM cameras WHERE project_id = ? AND gb_platform_id = ?
                       ORDER BY CASE status WHEN '在线' THEN 0 ELSE 1 END, updated_at DESC LIMIT 1""",
                    (selected_project_id, platform_id),
                ).fetchone()
                if not row:
                    raise RuntimeError("目录同步后仍没有可点播的视频通道")
                return dict(row)

        def invite_operation() -> Tuple[str, Dict[str, Any]]:
            camera = select_acceptance_camera()
            context["camera_id"] = str(camera["id"])
            context["camera"] = camera
            state = start_camera_stream(str(camera["id"]), request)
            context["stream_started"] = True
            context["session_id"] = str(state.get("session_id") or "")
            if state.get("playback_mode") != "gb28181_gateway" or not context["session_id"]:
                raise RuntimeError("点播没有建立GB28181网关会话")
            return "INVITE已提交并获得播放会话", {
                "camera_id": camera["id"], "device_code": camera.get("device_code"),
                "channel_code": camera.get("channel_code"), "session_id": context["session_id"],
            }

        def media_operation() -> Tuple[str, Dict[str, Any]]:
            deadline = time.monotonic() + payload.timeout_seconds
            latest_state: Dict[str, Any] = {}
            while time.monotonic() < deadline:
                with connection(db(request)) as conn:
                    latest_state = camera_stream_state(conn, request, str(context["camera_id"]))
                if int(latest_state.get("frames_read") or 0) > 0 and latest_state.get("last_frame_at"):
                    break
                time.sleep(0.2)
            if int(latest_state.get("frames_read") or 0) < 1 or not latest_state.get("last_frame_at"):
                raise RuntimeError(str(latest_state.get("last_error") or "等待真实媒体首帧超时"))
            context["stream_state"] = latest_state
            return "已解码真实媒体首帧", {
                "frames_read": latest_state.get("frames_read"), "last_frame_at": latest_state.get("last_frame_at"),
                "width": latest_state.get("width"), "height": latest_state.get("height"),
                "input_fps": latest_state.get("input_fps"), "first_frame_latency_ms": latest_state.get("first_frame_latency_ms"),
            }

        def stop_operation() -> Tuple[str, Dict[str, Any]]:
            stopped = stop_camera_stream(str(context["camera_id"]), request)
            with connection(db(request)) as conn:
                session = conn.execute(
                    "SELECT * FROM gb_play_sessions WHERE id = ? AND project_id = ?",
                    (context["session_id"], selected_project_id),
                ).fetchone()
            parsed_session = parse_gb_play_session(dict(session)) if session else {}
            if stopped.get("playback_mode") != "stopped" or (parsed_session and not parsed_session.get("port_released")):
                raise RuntimeError("点播已停止但媒体端口没有确认释放")
            context["session"] = parsed_session
            return "点播停止且媒体端口已释放", {
                "session_id": context["session_id"], "state": parsed_session.get("state"),
                "stopped_at": parsed_session.get("stopped_at"), "port_released": parsed_session.get("port_released"),
            }

        technical_error = ""
        try:
            execute_step("gateway", "媒体网关可达", gateway_operation)
            execute_step("register", "SIP注册成功", register_operation)
            execute_step("heartbeat", "心跳健康", heartbeat_operation)
            execute_step("catalog", "目录同步有通道", catalog_operation)
            execute_step("invite", "INVITE点播成功", invite_operation)
            execute_step("media", "真实媒体首帧", media_operation)
        except RuntimeError as exc:
            technical_error = str(exc)[:500]
        finally:
            if context.get("stream_started"):
                try:
                    execute_step("stop", "停止点播并释放", stop_operation)
                except RuntimeError as exc:
                    technical_error = technical_error or str(exc)[:500]

        step_by_key = {str(step["key"]): step for step in steps}
        steps = [
            step_by_key.get(key, {"key": key, "label": label, "status": "skipped", "detail": "前序步骤未通过", "duration_ms": 0, "evidence": {}})
            for key, label in required_steps
        ]
        technical_passed = all(step["status"] == "passed" for step in steps)
        completed_at = now_iso()
        evidence["camera"] = {
            "id": context.get("camera_id", ""),
            "device_code": (context.get("camera") or {}).get("device_code", ""),
            "channel_code": (context.get("camera") or {}).get("channel_code", ""),
        }
        evidence["play_session"] = context.get("session", {})
        with connection(db(request)) as conn:
            conn.execute(
                """UPDATE gb_acceptance_runs SET camera_id = ?,status = ?,technical_passed = ?,
                   steps_json = ?,evidence_json = ?,error = ?,completed_at = ?,updated_at = ? WHERE id = ?""",
                (
                    context.get("camera_id") or None, "技术验收通过" if technical_passed else "验收失败",
                    int(technical_passed), json.dumps(steps, ensure_ascii=False), json.dumps(evidence, ensure_ascii=False),
                    "" if technical_passed else technical_error or "国标技术验收未通过", completed_at, completed_at, run_id,
                ),
            )
            audit(conn, "complete", "gb_acceptance_run", run_id, {
                "platform_id": platform_id, "technical_passed": technical_passed,
                "camera_id": context.get("camera_id", ""), "failed_step": next((step["key"] for step in steps if step["status"] == "failed"), ""),
            })
            row = conn.execute("SELECT * FROM gb_acceptance_runs WHERE id = ?", (run_id,)).fetchone()
        return parse_gb_acceptance_run(dict(row))

    @api.post("/api/gb-platforms/{platform_id}/acceptance-runs/{run_id}/external-confirmation")
    def confirm_gb_acceptance(
        platform_id: str,
        run_id: str,
        payload: GbAcceptanceConfirmation,
        request: Request,
    ) -> Dict[str, Any]:
        if not payload.catalog_visible or not payload.playback_verified:
            raise HTTPException(status_code=422, detail="必须由上级平台确认目录可见且能够点播，才能通过生产验收")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "gb_platforms", platform_id, selected_project_id)
            row = conn.execute(
                "SELECT * FROM gb_acceptance_runs WHERE id = ? AND project_id = ? AND gb_platform_id = ?",
                (run_id, selected_project_id, platform_id),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="国标验收记录不存在")
            current = parse_gb_acceptance_run(dict(row))
            if not current["technical_passed"]:
                raise HTTPException(status_code=409, detail="技术验收未通过，不能提交上级平台确认")
            if current["production_accepted"]:
                return current
            timestamp = now_iso()
            conn.execute(
                """UPDATE gb_acceptance_runs SET status = '生产验收通过',production_accepted = 1,
                   external_operator = ?,external_ticket = ?,external_catalog_confirmed = 1,
                   external_playback_confirmed = 1,external_note = ?,confirmed_at = ?,confirmed_by = ?,updated_at = ?
                   WHERE id = ?""",
                (
                    payload.external_operator.strip(), payload.external_ticket.strip(), payload.note.strip(),
                    timestamp, request.state.user["name"], timestamp, run_id,
                ),
            )
            audit(conn, "external_confirm", "gb_acceptance_run", run_id, {
                "platform_id": platform_id, "external_operator": payload.external_operator.strip(),
                "external_ticket": payload.external_ticket.strip(), "catalog_visible": True, "playback_verified": True,
            })
            updated = conn.execute("SELECT * FROM gb_acceptance_runs WHERE id = ?", (run_id,)).fetchone()
        return parse_gb_acceptance_run(dict(updated))

    @api.delete("/api/gb-platforms/{platform_id}")
    def delete_gb_platform(platform_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "gb_platforms", platform_id, project_id(request))
            acceptance_count = int(conn.execute(
                "SELECT COUNT(*) FROM gb_acceptance_runs WHERE project_id = ? AND gb_platform_id = ?",
                (project_id(request), platform_id),
            ).fetchone()[0])
            if acceptance_count:
                raise HTTPException(status_code=409, detail="国标平台已有验收证据，不能删除；请保留验收血缘")
            device_count = int(conn.execute("SELECT COUNT(*) FROM video_devices WHERE project_id = ? AND gb_platform_id = ?", (project_id(request), platform_id)).fetchone()[0])
            camera_count = int(conn.execute("SELECT COUNT(*) FROM cameras WHERE project_id = ? AND gb_platform_id = ?", (project_id(request), platform_id)).fetchone()[0])
            if device_count or camera_count:
                raise HTTPException(status_code=409, detail="国标平台仍关联设备或视频通道，请先解除关联")
            conn.execute("DELETE FROM gb_platforms WHERE id = ?", (platform_id,))
            audit(conn, "delete", "gb_platform", platform_id)
        return {"deleted": True, "id": platform_id}

    @api.get("/api/capture-policies")
    def list_capture_policies(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM capture_policies WHERE project_id = ? ORDER BY updated_at DESC", (project_id(request),)).fetchall())
            parsed = [effective_capture_policy(conn, request, parse_policy(item)) for item in items]
        return {"items": parsed, "total": len(items)}

    @api.get("/api/capture-policies/{policy_id}/versions")
    def list_capture_policy_versions(policy_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM capture_policy_versions WHERE policy_id = ? AND project_id = ? ORDER BY version DESC",
                (policy_id, project_id(request)),
            ).fetchall())
        for item in rows:
            parse_json_fields(item, ["snapshot_json"])
            item["snapshot"] = item.pop("snapshot_json") or {}
        return {"items": rows, "total": len(rows)}

    @api.post("/api/capture-policies", status_code=201)
    def create_capture_policy(payload: CapturePolicyCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("FCP")
        timestamp = now_iso()
        values = payload.model_dump()
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO capture_policies (id,project_id,name,version,status,trigger_type,scope,scope_count,fps,confidence_min,confidence_max,representative_rule,quality_filter,dedup,privacy_mask,output_target,total_saved,config_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (entity_id, project_id(request), values["name"], 1, "草稿", values["trigger_type"], values["scope"], values["scope_count"], values["fps"], values["confidence_min"], values["confidence_max"], values["representative_rule"], int(values["quality_filter"]), int(values["dedup"]), int(values["privacy_mask"]), values["output_target"], 0, json.dumps(values["config"], ensure_ascii=False), timestamp, timestamp),
            )
            audit(conn, "create", "capture_policy", entity_id, values)
            item = effective_capture_policy(conn, request, parse_policy(scoped_row_or_404(conn, "capture_policies", entity_id, project_id(request))))
        return item

    @api.patch("/api/capture-policies/{policy_id}")
    def update_capture_policy(policy_id: str, payload: CapturePolicyUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        for key in ["quality_filter", "dedup", "privacy_mask"]:
            if key in changes:
                changes[key] = int(changes[key])
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))
            if current["status"] == "已发布":
                changes["status"] = "草稿"
            update_fields(conn, "capture_policies", policy_id, changes, ["name", "status", "trigger_type", "scope", "scope_count", "fps", "confidence_min", "confidence_max", "representative_rule", "quality_filter", "dedup", "privacy_mask", "output_target", "config"], ["config"])
            audit(conn, "update", "capture_policy", policy_id, changes)
            item = effective_capture_policy(conn, request, parse_policy(scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))))
        return item

    @api.delete("/api/capture-policies/{policy_id}")
    def delete_capture_policy(policy_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "capture_policies", policy_id, selected_project_id)
            workflow_references = int(conn.execute(
                "SELECT COUNT(*) FROM workflows WHERE project_id = ? AND definition_json LIKE ?",
                (selected_project_id, "%{}%".format(policy_id)),
            ).fetchone()[0])
            if workflow_references:
                raise HTTPException(status_code=409, detail="截帧策略已被工作流引用，请先解除节点绑定")
            run_ids = [str(row[0]) for row in conn.execute("SELECT id FROM capture_runs WHERE policy_id = ?", (policy_id,)).fetchall()]
            conn.execute("DELETE FROM capture_runs WHERE policy_id = ?", (policy_id,))
            conn.execute("DELETE FROM capture_policy_versions WHERE policy_id = ?", (policy_id,))
            conn.execute("DELETE FROM capture_policies WHERE id = ?", (policy_id,))
            audit(conn, "delete", "capture_policy", policy_id, {"name": current["name"], "run_count": len(run_ids)})
        for run_id in run_ids:
            shutil.rmtree(Path(api.state.storage_root) / "captures" / run_id, ignore_errors=True)
            for upload_path in (Path(api.state.storage_root) / "uploads").glob("{}.*".format(run_id)):
                upload_path.unlink(missing_ok=True)
        return {"deleted": True, "id": policy_id, "run_count": len(run_ids)}

    @api.post("/api/capture-policies/{policy_id}/publish")
    def publish_capture_policy(policy_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = effective_capture_policy(conn, request, parse_policy(scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))))
            if current["status"] == "已发布":
                raise HTTPException(status_code=409, detail="当前策略没有未发布变更")
            config_hash = capture_policy_hash(current)
            real_run = conn.execute(
                """SELECT id FROM capture_runs WHERE policy_id = ? AND status = '已完成' AND execution_mode IN ('historical_video','live_stream') AND config_hash = ?
                   ORDER BY completed_at DESC LIMIT 1""",
                (policy_id, config_hash),
            ).fetchone()
            if not real_run:
                raise HTTPException(status_code=409, detail="发布前必须使用当前配置完成一次真实历史视频或实时流测试")
            maximum = conn.execute("SELECT COALESCE(MAX(version),0) FROM capture_policy_versions WHERE policy_id = ?", (policy_id,)).fetchone()[0]
            new_version = int(maximum) + 1
            timestamp = now_iso()
            snapshot = capture_policy_snapshot(current)
            conn.execute(
                """INSERT INTO capture_policy_versions (policy_id,project_id,version,status,snapshot_json,config_hash,source_version,created_by,created_at,published_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (policy_id, project_id(request), new_version, "已发布", json.dumps(snapshot, ensure_ascii=False), config_hash, None, request.state.user["name"], timestamp, timestamp),
            )
            conn.execute("UPDATE capture_policies SET version = ?, status = '已发布', updated_at = ? WHERE id = ?", (new_version, timestamp, policy_id))
            audit(conn, "publish", "capture_policy", policy_id, {"version": new_version})
            item = effective_capture_policy(conn, request, parse_policy(scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))))
        return item

    @api.post("/api/capture-policies/{policy_id}/rollback")
    def rollback_capture_policy(policy_id: str, payload: CapturePolicyRollback, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = parse_policy(scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request)))
            source = conn.execute("SELECT * FROM capture_policy_versions WHERE policy_id = ? AND project_id = ? AND version = ?", (policy_id, project_id(request), payload.version)).fetchone()
            if not source:
                raise HTTPException(status_code=404, detail="截帧策略版本不存在")
            snapshot = json.loads(source["snapshot_json"])
            maximum = conn.execute("SELECT COALESCE(MAX(version),0) FROM capture_policy_versions WHERE policy_id = ?", (policy_id,)).fetchone()[0]
            restored_version = int(maximum) + 1
            timestamp = now_iso()
            snapshot_text = json.dumps(snapshot, ensure_ascii=False)
            config_hash = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            conn.execute(
                """INSERT INTO capture_policy_versions (policy_id,project_id,version,status,snapshot_json,config_hash,source_version,created_by,created_at,published_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (policy_id, project_id(request), restored_version, "已发布", snapshot_text, config_hash, payload.version, request.state.user["name"], timestamp, timestamp),
            )
            conn.execute(
                """UPDATE capture_policies SET name=?,version=?,status='已发布',trigger_type=?,scope=?,scope_count=?,fps=?,confidence_min=?,confidence_max=?,representative_rule=?,quality_filter=?,dedup=?,privacy_mask=?,output_target=?,config_json=?,updated_at=? WHERE id=?""",
                (snapshot["name"], restored_version, snapshot["trigger_type"], snapshot["scope"], snapshot["scope_count"], snapshot["fps"], snapshot["confidence_min"], snapshot["confidence_max"], snapshot["representative_rule"], int(snapshot["quality_filter"]), int(snapshot["dedup"]), int(snapshot["privacy_mask"]), snapshot["output_target"], json.dumps(snapshot.get("config", {}), ensure_ascii=False), timestamp, policy_id),
            )
            audit(conn, "rollback", "capture_policy", policy_id, {"from_version": current["version"], "source_version": payload.version, "restored_as": restored_version})
            result = effective_capture_policy(conn, request, parse_policy(scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))))
        result["rolled_back_from"] = payload.version
        return result

    @api.post("/api/capture-policies/{policy_id}/test-run", status_code=201)
    def run_capture_policy(policy_id: str, payload: CaptureRunRequest, request: Request) -> Dict[str, Any]:
        run_id = make_id("CAPRUN")
        with connection(db(request)) as conn:
            policy = effective_capture_policy(conn, request, parse_policy(scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))))
            if not payload.source_id.strip():
                raise HTTPException(status_code=422, detail="请选择已接入的真实视频点位")
            accessible_camera(conn, request, payload.source_id)
            candidate_rate = capture_candidate_rate(policy)
            matched = max(1, min(240, int(round(payload.seconds * candidate_rate * 0.4))))
            quality_filtered = round(matched * 0.33) if policy["quality_filter"] else 0
            after_quality = matched - quality_filtered
            deduped = round(after_quality * 0.75) if policy["dedup"] else 0
            kept = max(1, after_quality - deduped)
            estimate_hourly = round(policy["scope_count"] * candidate_rate * 3600 * 0.018)
            estimate_daily_gb = round(estimate_hourly * 0.00019 * 24, 2)
            preview: List[Dict[str, Any]] = []
            started = now_iso()
            conn.execute(
                """INSERT INTO capture_runs (id,policy_id,status,source_id,execution_mode,config_hash,matched,quality_filtered,deduped,kept,estimate_hourly,estimate_daily_gb,preview_json,started_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, policy_id, "估算完成", payload.source_id, "estimate", capture_policy_hash(policy), matched, quality_filtered, deduped, kept, estimate_hourly, estimate_daily_gb, json.dumps(preview, ensure_ascii=False), started, now_iso()),
            )
            audit(conn, "test_run", "capture_policy", policy_id, {"run_id": run_id, "kept": kept})
            item = dict(conn.execute("SELECT * FROM capture_runs WHERE id = ?", (run_id,)).fetchone())
        parse_json_fields(item, ["preview_json"])
        item["preview"] = item.pop("preview_json")
        return item

    @api.get("/api/capture-policies/{policy_id}/runs")
    def list_capture_runs(policy_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))
            items = rows_to_dict(conn.execute("SELECT * FROM capture_runs WHERE policy_id = ? ORDER BY started_at DESC", (policy_id,)).fetchall())
        for item in items:
            parse_json_fields(item, ["preview_json"])
            item["preview"] = item.pop("preview_json")
        return {"items": items, "total": len(items)}

    @api.post("/api/capture-policies/{policy_id}/preview-run", status_code=201)
    def preview_capture_policy(policy_id: str, payload: CapturePreviewRequest, request: Request) -> Dict[str, Any]:
        guard_storage_write(request, "capture_preview")
        try:
            import cv2
        except Exception as exc:
            raise HTTPException(status_code=503, detail="OpenCV不可用：{}".format(exc))
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            stored_policy = effective_capture_policy(conn, request, parse_policy(scoped_row_or_404(conn, "capture_policies", policy_id, selected_project_id)))
            camera = parse_camera(accessible_camera(conn, request, payload.source_id))
            platform = parse_gb_platform(scoped_row_or_404(conn, "gb_platforms", str(camera["gb_platform_id"]), selected_project_id)) if camera.get("gb_platform_id") else None
        policy = {
            **stored_policy,
            "trigger_type": payload.trigger_type,
            "fps": payload.fps,
            "quality_filter": payload.quality_filter,
            "dedup": payload.dedup,
            "privacy_mask": payload.privacy_mask,
            "config": {**(stored_policy.get("config", {}) or {}), **payload.config},
        }
        trigger_type = normalized_capture_trigger(policy)
        if trigger_type not in REAL_CAPTURE_TRIGGERS:
            raise HTTPException(status_code=422, detail="{}需要先绑定可用的模型推理或事件执行器".format(trigger_type))

        run_id = make_id("CAPRUN")
        session_id = make_id("PLAY")
        source_uri = str(camera.get("stream_uri", "")).strip()
        playback_mode = "direct_stream"
        gateway_playback: Optional[Dict[str, Any]] = None
        if camera.get("protocol") == "GB28181" and platform:
            try:
                play_result = call_gb_gateway(platform, "play", lambda ref: gb_secret_resolver(request, ref), {
                    "session_id": session_id,
                    "device_code": camera.get("device_code", ""),
                    "channel_code": camera.get("channel_code", ""),
                })
            except ValueError as exc:
                raise HTTPException(status_code=502, detail="截帧测试请求国标点播失败：{}".format(str(exc)[:400]))
            source_uri = str(play_result.get("play_url") or play_result.get("stream_uri") or play_result.get("url") or "").strip()
            playback_mode = "gb28181_gateway"
            gateway_playback = {
                "platform": platform,
                "stream_id": str(play_result.get("stream_id") or play_result.get("media_id") or ""),
                "device_code": camera.get("device_code", ""),
                "channel_code": camera.get("channel_code", ""),
            }
        if not source_uri:
            raise HTTPException(status_code=409, detail="该点位没有可解码播放地址；国标点位需先确认媒体网关可以点播")
        if urlparse(source_uri).scheme.lower() == "gb28181":
            raise HTTPException(status_code=422, detail="gb28181:// 是控制地址，截帧测试需要网关返回 RTSP/HTTP 播放地址")
        if is_local_file_source(source_uri):
            playback_mode = "local_recording"
            capture = cv2.VideoCapture(source_uri)
        else:
            try:
                capture = cv2.VideoCapture(
                    source_uri,
                    cv2.CAP_FFMPEG,
                    [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000],
                )
            except (AttributeError, TypeError):
                capture = cv2.VideoCapture(source_uri)
        if not capture.isOpened():
            capture.release()
            raise HTTPException(status_code=422, detail="点位视频无法解码，请先在视频资源页确认能够播放")

        output_dir = Path(request.app.state.storage_root) / "captures" / run_id
        gateway_stop_error = ""
        try:
            sampling = sample_video_capture(
                capture,
                output_dir,
                run_id,
                policy_id,
                policy,
                "camera://{}".format(camera["id"]),
                camera_id=camera["id"],
                max_kept=120,
                max_duration_seconds=payload.seconds,
                include_rejected_previews=True,
                max_candidate_previews=24,
            )
        finally:
            if gateway_playback and platform and platform.get("config", {}).get("stop_play_path"):
                try:
                    call_gb_gateway(platform, "stop_play", lambda ref: gb_secret_resolver(request, ref), {
                        "session_id": session_id,
                        "stream_id": gateway_playback["stream_id"],
                        "device_code": gateway_playback["device_code"],
                        "channel_code": gateway_playback["channel_code"],
                    })
                except ValueError as exc:
                    gateway_stop_error = str(exc)[:400]

        metadata = sampling["metadata"]
        (output_dir / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        estimate_hourly = round(policy["scope_count"] * capture_candidate_rate(policy) * 3600 * 0.018)
        estimate_daily_gb = round(estimate_hourly * 0.00019 * 24, 2)
        started = now_iso()
        preview = sampling["candidate_previews"][:24]
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO capture_runs (id,policy_id,status,source_id,execution_mode,config_hash,matched,quality_filtered,deduped,kept,estimate_hourly,estimate_daily_gb,preview_json,started_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, policy_id, "测试完成", camera["id"], "capture_preview", capture_policy_hash(policy), sampling["sampled"], sampling["quality_filtered"], sampling["deduped"], sampling["kept"], estimate_hourly, estimate_daily_gb, json.dumps(preview, ensure_ascii=False), started, now_iso()),
            )
            audit(conn, "preview_capture", "capture_policy", policy_id, {"run_id": run_id, "camera_id": camera["id"], "seconds": payload.seconds, "kept": sampling["kept"], "playback_mode": playback_mode})
        return {
            "id": run_id,
            "policy_id": policy_id,
            "status": "测试完成",
            "execution_mode": "capture_preview",
            "source_id": camera["id"],
            "source_name": camera["name"],
            "playback_mode": playback_mode,
            "matched": sampling["sampled"],
            "quality_filtered": sampling["quality_filtered"],
            "deduped": sampling["deduped"],
            "kept": sampling["kept"],
            "estimate_hourly": estimate_hourly,
            "estimate_daily_gb": estimate_daily_gb,
            "source_fps": sampling["source_fps"],
            "target_fps": sampling["target_fps"],
            "actual_fps": sampling["actual_fps"],
            "tested_seconds": sampling["tested_seconds"],
            "decoded_frames": sampling["decoded_frames"],
            "average_interval_ms": sampling["average_interval_ms"],
            "preview": preview,
            "metadata_uri": "/captures/{}/metadata.json".format(run_id),
            "gateway_stop_error": gateway_stop_error,
            "dataset_result": None,
        }

    @api.post("/api/capture-policies/{policy_id}/extract-video", status_code=201)
    async def extract_video(
        policy_id: str,
        request: Request,
        file: UploadFile = File(...),
        camera_id: str = Form(default=""),
        workflow_version_id: str = Form(default=""),
    ) -> Dict[str, Any]:
        guard_storage_write(request, "capture_upload")
        try:
            import cv2
        except Exception as exc:
            raise HTTPException(status_code=503, detail="OpenCV不可用：{}".format(exc))
        suffix = Path(file.filename or "video.mp4").suffix.lower()
        if suffix not in [".mp4", ".avi", ".mov", ".mkv", ".webm"]:
            raise HTTPException(status_code=422, detail="仅支持 mp4/avi/mov/mkv/webm 视频")
        with connection(db(request)) as conn:
            policy = effective_capture_policy(conn, request, parse_policy(scoped_row_or_404(conn, "capture_policies", policy_id, project_id(request))))
            if camera_id:
                accessible_camera(conn, request, camera_id)
        trigger_type = normalized_capture_trigger(policy)
        if trigger_type not in REAL_CAPTURE_TRIGGERS:
            raise HTTPException(status_code=422, detail="{}需要先绑定可用的模型推理或事件执行器".format(trigger_type))
        run_id = make_id("CAPRUN")
        safe_name = "{}{}".format(run_id, suffix)
        upload_path = Path(request.app.state.storage_root) / "uploads" / safe_name
        total_bytes = 0
        with upload_path.open("wb") as handle:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > 1024 * 1024 * 1024:
                    handle.close()
                    upload_path.unlink(missing_ok=True)
                    raise HTTPException(status_code=413, detail="视频文件不能超过1GB")
                handle.write(chunk)
        output_dir = Path(request.app.state.storage_root) / "captures" / run_id
        output_dir.mkdir(parents=True, exist_ok=True)
        capture = cv2.VideoCapture(str(upload_path))
        if not capture.isOpened():
            raise HTTPException(status_code=422, detail="视频无法解码")
        sampling = sample_video_capture(
            capture,
            output_dir,
            run_id,
            policy_id,
            policy,
            "upload://{}".format(file.filename or safe_name),
            camera_id=camera_id,
            workflow_version_id=workflow_version_id,
            max_kept=500,
        )
        sampled = int(sampling["sampled"])
        quality_filtered = int(sampling["quality_filtered"])
        deduped = int(sampling["deduped"])
        kept = int(sampling["kept"])
        metadata = sampling["metadata"]
        if kept == 0:
            raise HTTPException(status_code=422, detail="没有帧通过当前质量和去重规则")
        (output_dir / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        estimate_hourly = round(policy["scope_count"] * capture_candidate_rate(policy) * 3600 * 0.018)
        estimate_daily_gb = round(estimate_hourly * 0.00019 * 24, 2)
        dataset_result: Optional[Dict[str, Any]] = None
        with connection(db(request)) as conn:
            started = now_iso()
            conn.execute(
                """INSERT INTO capture_runs (id,policy_id,status,source_id,execution_mode,config_hash,matched,quality_filtered,deduped,kept,estimate_hourly,estimate_daily_gb,preview_json,started_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, policy_id, "已完成", file.filename or safe_name, "historical_video", capture_policy_hash(policy), sampled, quality_filtered, deduped, kept, estimate_hourly, estimate_daily_gb, json.dumps(metadata[:4], ensure_ascii=False), started, now_iso()),
            )
            conn.execute("UPDATE capture_policies SET total_saved = total_saved + ?, updated_at = ? WHERE id = ?", (kept, now_iso(), policy_id))
            target_dataset_id = str(policy.get("config", {}).get("dataset_id", "")).strip()
            if target_dataset_id:
                dataset = scoped_row_or_404(conn, "datasets", target_dataset_id, project_id(request))
                next_dataset_version = int(dataset["version"]) + 1
                dataset_dir = Path(request.app.state.storage_root) / "dataset_artifacts" / target_dataset_id / "v{}".format(next_dataset_version) / "files" / "captures" / run_id
                dataset_dir.mkdir(parents=True, exist_ok=True)
                sample_rows = []
                for frame_metadata in metadata:
                    source_path = output_dir / Path(frame_metadata["uri"]).name
                    destination = dataset_dir / source_path.name
                    shutil.copy2(str(source_path), str(destination))
                    relative_uri = destination.relative_to(Path(request.app.state.storage_root) / "dataset_artifacts" / target_dataset_id).as_posix()
                    sample_rows.append((make_id("SMP"), project_id(request), target_dataset_id, next_dataset_version, "image", relative_uri, frame_metadata["sha256"], "", "unassigned", "capture_policy:{}".format(policy_id), json.dumps(frame_metadata, ensure_ascii=False), started))
                conn.executemany(
                    """INSERT INTO dataset_samples (id,project_id,dataset_id,version,media_type,uri,sha256,label_uri,split,source,metadata_json,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    sample_rows,
                )
                total_samples = int(dataset["sample_count"]) + kept
                lineage = {"parent_version": dataset["version"], "source": "capture_policy", "policy_id": policy_id, "policy_version": policy["version"], "capture_run_id": run_id, "added_samples": kept}
                manifest = {"images": kept, "videos": 0, "added_samples": kept, "total_samples": total_samples, "source": "video_frame_capture", "sha256_tracked": True}
                conn.execute(
                    """INSERT INTO dataset_versions (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (target_dataset_id, project_id(request), next_dataset_version, "待质检", total_samples, dataset["quality_score"], "dataset://{}/v{}".format(target_dataset_id, next_dataset_version), json.dumps(manifest, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False), "{}", 1, request.state.user["name"], started),
                )
                conn.execute("UPDATE datasets SET version = ?, sample_count = ?, status = '待质检', lineage_json = ?, updated_at = ? WHERE id = ?", (next_dataset_version, total_samples, json.dumps(lineage, ensure_ascii=False), started, target_dataset_id))
                dataset_result = {"dataset_id": target_dataset_id, "version": next_dataset_version, "added_samples": kept}
            audit(conn, "extract_video", "capture_policy", policy_id, {"run_id": run_id, "file": file.filename, "kept": kept, "bytes": total_bytes})
        return {
            "id": run_id,
            "policy_id": policy_id,
            "status": "已完成",
            "execution_mode": "historical_video",
            "source_id": file.filename,
            "matched": sampled,
            "quality_filtered": quality_filtered,
            "deduped": deduped,
            "kept": kept,
            "estimate_hourly": estimate_hourly,
            "estimate_daily_gb": estimate_daily_gb,
            "source_fps": sampling["source_fps"],
            "target_fps": sampling["target_fps"],
            "actual_fps": sampling["actual_fps"],
            "tested_seconds": sampling["tested_seconds"],
            "decoded_frames": sampling["decoded_frames"],
            "average_interval_ms": sampling["average_interval_ms"],
            "preview": metadata[:4],
            "metadata_uri": "/captures/{}/metadata.json".format(run_id),
            "dataset_result": dataset_result,
        }

    @api.get("/api/datasets")
    def list_datasets(request: Request, q: str = "") -> Dict[str, Any]:
        sql = "SELECT * FROM datasets WHERE project_id = ?"
        params: List[Any] = [project_id(request)]
        if q:
            sql += " AND (name LIKE ? OR id LIKE ?)"
            params.extend(["%{}%".format(q), "%{}%".format(q)])
        sql += " ORDER BY updated_at DESC"
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute(sql, params).fetchall())
        return {"items": [parse_dataset(item) for item in items], "total": len(items)}

    @api.get("/api/datasets/{dataset_id}/versions")
    def list_dataset_versions(dataset_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM dataset_versions WHERE dataset_id = ? AND project_id = ? ORDER BY version DESC",
                (dataset_id, project_id(request)),
            ).fetchall())
        return {"items": [parse_dataset_version(item) for item in rows], "total": len(rows)}

    @api.get("/api/datasets/{dataset_id}/samples")
    def list_dataset_samples(
        dataset_id: str,
        request: Request,
        version: Optional[int] = None,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        review_status: Optional[str] = Query(default=None, pattern=r"^(pending|approved|rejected)$"),
    ) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            selected_project_id = project_id(request)
            current = scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id)
            target_version = int(version or current["version"])
            version_exists = conn.execute("SELECT 1 FROM dataset_versions WHERE dataset_id = ? AND project_id = ? AND version = ?", (dataset_id, selected_project_id, target_version)).fetchone()
            if not version_exists:
                raise HTTPException(status_code=404, detail="数据集版本不存在")
            review_cte = """
                WITH ranked_annotations AS (
                    SELECT sample_id, metadata_json,
                           ROW_NUMBER() OVER (
                               PARTITION BY sample_id
                               ORDER BY version DESC, created_at DESC, id DESC
                           ) AS row_number
                    FROM dataset_sample_annotations
                    WHERE dataset_id = ? AND project_id = ? AND version <= ?
                )
                    SELECT samples.id, samples.metadata_json,
                           annotations.sample_id AS annotation_sample_id,
                           annotations.metadata_json AS annotation_metadata_json
                    FROM dataset_samples AS samples
                    LEFT JOIN ranked_annotations AS annotations
                      ON annotations.sample_id = samples.id AND annotations.row_number = 1
                    WHERE samples.dataset_id = ? AND samples.project_id = ? AND samples.version <= ?
                    ORDER BY samples.created_at DESC, samples.id DESC
            """
            review_params = (
                dataset_id, selected_project_id, target_version,
                dataset_id, selected_project_id, target_version,
            )
            review_counts = {"all": 0, "pending": 0, "approved": 0, "rejected": 0}
            filtered_sample_ids: List[str] = []
            for review_row in conn.execute(review_cte, review_params).fetchall():
                sample_review_row = {"metadata_json": review_row["metadata_json"]}
                annotation_review_row = None
                if review_row["annotation_sample_id"] is not None:
                    annotation_review_row = {"metadata_json": review_row["annotation_metadata_json"]}
                status = dataset_sample_review(sample_review_row, annotation_review_row)["status"]
                review_counts[status] += 1
                review_counts["all"] += 1
                if review_status is None or status == review_status:
                    filtered_sample_ids.append(str(review_row["id"]))
            total = len(filtered_sample_ids)
            split_rows = conn.execute(
                """SELECT split, COUNT(*) AS count FROM dataset_samples
                   WHERE dataset_id = ? AND project_id = ? AND version <= ? GROUP BY split""",
                (dataset_id, selected_project_id, target_version),
            ).fetchall()
            page_ids = filtered_sample_ids[(page - 1) * page_size:page * page_size]
            rows: List[Dict[str, Any]] = []
            if page_ids:
                placeholders = ",".join("?" for _ in page_ids)
                page_rows = rows_to_dict(conn.execute(
                    "SELECT * FROM dataset_samples WHERE dataset_id = ? AND project_id = ? AND id IN ({})".format(placeholders),
                    [dataset_id, selected_project_id, *page_ids],
                ).fetchall())
                rows_by_id = {str(row["id"]): row for row in page_rows}
                rows = [rows_by_id[sample_id] for sample_id in page_ids if sample_id in rows_by_id]
            for row in rows:
                override = effective_sample_annotation(
                    conn, dataset_id, selected_project_id, str(row["id"]), target_version, str(row.get("label_uri", "")),
                )
                row["label_uri"] = str(override.get("label_uri", ""))
                row["annotation_version"] = override.get("version")
                row["review"] = dataset_sample_review(row, override if override.get("version") is not None else None)
        labels_payload = json.loads(current.get("labels_json") or "{}")
        label_names = list(labels_payload.keys()) if isinstance(labels_payload, dict) else []
        items = [parse_dataset_sample(item) for item in rows]
        storage_root = Path(request.app.state.storage_root)
        for item in items:
            content_path = resolve_dataset_artifact_path(storage_root, dataset_id, str(item.get("uri", "")))
            item["content_state"] = "available" if content_path else "missing" if item.get("uri") else "not_recorded"
            item["content_uri"] = "/api/datasets/{}/samples/{}/content".format(dataset_id, item["id"]) if content_path else ""
            label_path = resolve_dataset_artifact_path(storage_root, dataset_id, str(item.get("label_uri", "")))
            item["label_state"] = "available" if label_path else "missing" if item.get("label_uri") else "not_recorded"
            item["label_content_uri"] = "/api/datasets/{}/samples/{}/label?version={}".format(dataset_id, item["id"], target_version) if label_path else ""
            item["annotation"] = load_sample_annotation(storage_root, dataset_id, item, label_names)
        return {
            "items": items, "total": total, "page": page, "page_size": page_size, "version": target_version,
            "split_counts": {str(row["split"]): int(row["count"]) for row in split_rows},
            "review_filter": review_status or "all", "review_counts": review_counts,
        }

    @api.get("/api/datasets/{dataset_id}/samples/{sample_id}/content")
    def get_dataset_sample_content(dataset_id: str, sample_id: str, request: Request) -> FileResponse:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
            row = conn.execute("SELECT * FROM dataset_samples WHERE id = ? AND dataset_id = ? AND project_id = ?", (sample_id, dataset_id, project_id(request))).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="样本不存在")
        relative = Path(str(row["uri"]))
        target = (Path(request.app.state.storage_root) / "dataset_artifacts" / dataset_id / relative).resolve()
        root = (Path(request.app.state.storage_root) / "dataset_artifacts" / dataset_id).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=400, detail="样本路径无效")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="样本文件不存在")
        return FileResponse(str(target), filename=target.name)

    @api.get("/api/datasets/{dataset_id}/samples/{sample_id}/label")
    def get_dataset_sample_label(dataset_id: str, sample_id: str, request: Request, version: Optional[int] = None) -> FileResponse:
        with connection(db(request)) as conn:
            selected_project_id = project_id(request)
            current = scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id)
            target_version = int(version or current["version"])
            version_exists = conn.execute(
                "SELECT 1 FROM dataset_versions WHERE dataset_id = ? AND project_id = ? AND version = ?",
                (dataset_id, selected_project_id, target_version),
            ).fetchone()
            if not version_exists:
                raise HTTPException(status_code=404, detail="数据集版本不存在")
            row = conn.execute(
                "SELECT version,label_uri FROM dataset_samples WHERE id = ? AND dataset_id = ? AND project_id = ?",
                (sample_id, dataset_id, selected_project_id),
            ).fetchone()
            if not row or int(row["version"]) > target_version:
                raise HTTPException(status_code=404, detail="当前版本不存在该样本")
            override = effective_sample_annotation(
                conn, dataset_id, selected_project_id, sample_id, target_version, str(row["label_uri"]),
            )
            label_uri = str(override.get("label_uri", ""))
        if not label_uri:
            raise HTTPException(status_code=404, detail="样本标注不存在")
        root = (Path(request.app.state.storage_root) / "dataset_artifacts" / dataset_id).resolve()
        target = (root / label_uri).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=400, detail="标注路径无效")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="样本标注文件不存在")
        return FileResponse(str(target), filename=target.name)

    @api.put("/api/datasets/{dataset_id}/samples/{sample_id}/annotation")
    def save_dataset_sample_annotation(dataset_id: str, sample_id: str, payload: DatasetSampleAnnotationUpdate, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        storage_root = Path(request.app.state.storage_root)
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id)
            sample_row = conn.execute(
                "SELECT * FROM dataset_samples WHERE id = ? AND dataset_id = ? AND project_id = ?",
                (sample_id, dataset_id, selected_project_id),
            ).fetchone()
            if not sample_row:
                raise HTTPException(status_code=404, detail="样本不存在")
            if str(sample_row["media_type"]) != "image":
                raise HTTPException(status_code=422, detail="当前仅支持对图片样本进行画框标注")
            if payload.source_version is not None:
                source_exists = conn.execute(
                    "SELECT 1 FROM dataset_versions WHERE dataset_id = ? AND project_id = ? AND version = ?",
                    (dataset_id, selected_project_id, payload.source_version),
                ).fetchone()
                if not source_exists or int(sample_row["version"]) > payload.source_version:
                    raise HTTPException(status_code=409, detail="标注来源版本已失效，请重新打开样本")
                if payload.source_version != int(current["version"]):
                    raise HTTPException(status_code=409, detail="数据集已有新版本，请重新打开最新版本后再保存标注")

            updates_boxes = payload.boxes is not None
            updates_multimodal = payload.prompt is not None or payload.response is not None
            if not updates_boxes and not updates_multimodal:
                raise HTTPException(status_code=422, detail="请至少提交画框或图文标注中的一项")
            if updates_multimodal and (payload.prompt is None or payload.response is None):
                raise HTTPException(status_code=422, detail="图文标注必须同时提供图片问题和标准答案")
            if isinstance(payload.response, str) and not payload.response.strip():
                raise HTTPException(status_code=422, detail="图文标注的标准答案不能为空")

            sample = parse_dataset_sample(dict(sample_row))
            current_annotation = effective_sample_annotation(
                conn, dataset_id, selected_project_id, sample_id, int(current["version"]), str(sample_row["label_uri"]),
            )
            sample["label_uri"] = str(current_annotation.get("label_uri", ""))
            labels_payload = json.loads(current.get("labels_json") or "{}")
            ordered_labels = list(labels_payload.keys()) if isinstance(labels_payload, dict) else []
            existing_annotation = load_sample_annotation(storage_root, dataset_id, sample, ordered_labels)

            detections: List[Dict[str, Any]] = []
            source_boxes = [box.model_dump() for box in payload.boxes] if payload.boxes is not None else existing_annotation.get("boxes", [])
            for values in source_boxes:
                label = str(values["label"]).strip()
                if label not in ordered_labels:
                    ordered_labels.append(label)
                x, y, width, height = [float(value) for value in values["bbox"]]
                if bool(values.get("normalized")):
                    x, width = x * payload.image_width, width * payload.image_width
                    y, height = y * payload.image_height, height * payload.image_height
                if x < 0 or y < 0 or x + width > payload.image_width + 0.5 or y + height > payload.image_height + 0.5:
                    raise HTTPException(status_code=422, detail="标注框超出图片边界")
                detections.append({
                    "class_id": ordered_labels.index(label),
                    "label": label,
                    "bbox": [round(x, 4), round(y, 4), round(width, 4), round(height, 4)],
                    "normalized": False,
                })

            prompt = str(payload.prompt).strip() if payload.prompt is not None else str(existing_annotation.get("prompt", "")).strip()
            response: Any = payload.response if payload.response is not None else existing_annotation.get("response", "")
            if payload.response is None and isinstance(response, str) and response.strip():
                try:
                    response = json.loads(response)
                except json.JSONDecodeError:
                    response = response.strip()

            next_version = int(current["version"]) + 1
            timestamp = now_iso()
            relative_label = "v{}/annotations/{}.json".format(next_version, sample_id)
            annotation_root = (storage_root / "dataset_artifacts" / dataset_id).resolve()
            annotation_target = (annotation_root / relative_label).resolve()
            try:
                annotation_target.relative_to(annotation_root)
            except ValueError:
                raise HTTPException(status_code=400, detail="标注文件路径无效")
            annotation_target.parent.mkdir(parents=True, exist_ok=True)
            annotation_document = {
                "image": str(parse_dataset_sample(dict(sample_row))["metadata"].get("filename", sample_id)),
                "width": payload.image_width,
                "height": payload.image_height,
                "detections": detections,
                "negative_sample": not detections,
                "prompt": prompt,
                "response": response,
                "source_version": payload.source_version or int(current["version"]),
                "created_at": timestamp,
            }
            annotation_target.write_text(json.dumps(annotation_document, ensure_ascii=False, indent=2), encoding="utf-8")
            conn.execute(
                """INSERT INTO dataset_sample_annotations
                   (id,project_id,dataset_id,sample_id,version,label_uri,format,metadata_json,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    make_id("ANN"), selected_project_id, dataset_id, sample_id, next_version, relative_label, "multimodal" if prompt else "json",
                    json.dumps({
                        "box_count": len(detections), "image_width": payload.image_width, "image_height": payload.image_height,
                        "has_prompt": bool(prompt), "response_type": type(response).__name__ if prompt else "",
                    }, ensure_ascii=False),
                    request.state.user["name"], timestamp,
                ),
            )

            label_counts = {name: 0 for name in ordered_labels}
            active_samples = rows_to_dict(conn.execute(
                "SELECT * FROM dataset_samples WHERE dataset_id = ? AND project_id = ? AND version <= ?",
                (dataset_id, selected_project_id, next_version),
            ).fetchall())
            for active_row in active_samples:
                override = effective_sample_annotation(
                    conn, dataset_id, selected_project_id, str(active_row["id"]), next_version, str(active_row.get("label_uri", "")),
                )
                active_row["label_uri"] = str(override.get("label_uri", ""))
                active_sample = parse_dataset_sample(active_row)
                parsed = load_sample_annotation(storage_root, dataset_id, active_sample, ordered_labels)
                for parsed_box in parsed.get("boxes", []):
                    parsed_label = str(parsed_box.get("label", "object"))
                    if parsed_label not in label_counts:
                        label_counts[parsed_label] = 0
                    label_counts[parsed_label] += 1

            sample_count = int(current["sample_count"])
            manifest = {
                "sample_count": sample_count,
                "annotation_updates": 1,
                "changed_sample_id": sample_id,
                "box_count": len(detections),
                "multimodal_updated": updates_multimodal,
            }
            lineage = {
                "parent_version": int(current["version"]),
                "source_version": payload.source_version or int(current["version"]),
                "source": "平台内置图文标注" if updates_multimodal and not updates_boxes else "平台内置画框与图文标注" if updates_multimodal else "平台内置画框标注",
                "changed_sample_id": sample_id,
            }
            quality_report = {
                "detail_available": True, "manual_annotation_updates": 1,
                "multimodal_annotation_updates": 1 if updates_multimodal else 0, "pending_inspection": True,
            }
            conn.execute(
                """INSERT INTO dataset_versions
                   (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    dataset_id, selected_project_id, next_version, "待质检", sample_count, float(current["quality_score"]),
                    "dataset_artifacts/{}/v{}".format(dataset_id, next_version), json.dumps(manifest, ensure_ascii=False),
                    json.dumps(lineage, ensure_ascii=False), json.dumps(quality_report, ensure_ascii=False), 1,
                    request.state.user["name"], timestamp,
                ),
            )
            conn.execute(
                "UPDATE datasets SET version = ?, status = '待质检', labels_json = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                (next_version, json.dumps(label_counts, ensure_ascii=False), timestamp, dataset_id, selected_project_id),
            )
            audit(conn, "annotate", "dataset_sample", sample_id, {
                "dataset_id": dataset_id, "version": next_version, "box_count": len(detections),
                "updated_boxes": updates_boxes, "updated_multimodal": updates_multimodal,
            })
            dataset = parse_dataset(scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id))
            version_row = dict(conn.execute(
                "SELECT * FROM dataset_versions WHERE dataset_id = ? AND project_id = ? AND version = ?",
                (dataset_id, selected_project_id, next_version),
            ).fetchone())
        return {"dataset": dataset, "version": parse_dataset_version(version_row), "sample_id": sample_id, "annotation": annotation_document}

    @api.post("/api/datasets/{dataset_id}/reviews")
    def review_dataset_samples(dataset_id: str, payload: DatasetSampleReviewRequest, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        storage_root = Path(request.app.state.storage_root)
        sample_ids = list(dict.fromkeys(payload.sample_ids))
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id)
            current_version = int(current["version"])
            if payload.source_version is not None and payload.source_version != current_version:
                raise HTTPException(status_code=409, detail="数据集版本已变化，请重新打开样本后复核")
            placeholders = ",".join("?" for _ in sample_ids)
            sample_rows = rows_to_dict(conn.execute(
                """SELECT * FROM dataset_samples
                   WHERE dataset_id = ? AND project_id = ? AND version <= ? AND id IN ({})""".format(placeholders),
                [dataset_id, selected_project_id, current_version, *sample_ids],
            ).fetchall())
            if len(sample_rows) != len(sample_ids):
                raise HTTPException(status_code=404, detail="部分待复核样本不存在或不属于当前数据集版本")

            labels_payload = json.loads(current.get("labels_json") or "{}")
            label_names = list(labels_payload.keys()) if isinstance(labels_payload, dict) else []
            review_inputs: List[Tuple[Dict[str, Any], Dict[str, Any], str]] = []
            for sample in sample_rows:
                if str(sample.get("media_type", "")) != "image":
                    raise HTTPException(status_code=422, detail="当前仅支持复核图片样本")
                override = effective_sample_annotation(
                    conn, dataset_id, selected_project_id, str(sample["id"]), current_version, str(sample.get("label_uri", "")),
                )
                label_uri = str(override.get("label_uri", ""))
                parsed_sample = parse_dataset_sample(dict(sample))
                parsed_sample["label_uri"] = label_uri
                annotation = load_sample_annotation(storage_root, dataset_id, parsed_sample, label_names)
                has_truth = bool(label_uri or (annotation.get("prompt") and annotation.get("response")))
                if payload.decision == "approved" and not has_truth:
                    raise HTTPException(
                        status_code=422,
                        detail="样本 {} 没有框标注、负样本标注或图文答案，不能复核通过".format(sample["id"]),
                    )
                review_inputs.append((sample, override, label_uri))

            next_version = current_version + 1
            timestamp = now_iso()
            reviewer_id = str(request.state.user["id"])
            reviewer_name = str(request.state.user["name"])
            annotation_rows = []
            for sample, override, label_uri in review_inputs:
                try:
                    annotation_metadata = json.loads(override.get("metadata_json") or "{}")
                except (TypeError, json.JSONDecodeError):
                    annotation_metadata = {}
                annotation_metadata.update({
                    "review_status": payload.decision,
                    "review_note": payload.note.strip(),
                    "reviewer_id": reviewer_id,
                    "reviewer_name": reviewer_name,
                    "reviewed_at": timestamp,
                })
                annotation_rows.append((
                    make_id("ANN"), selected_project_id, dataset_id, str(sample["id"]), next_version,
                    label_uri, str(override.get("format") or "metadata"), json.dumps(annotation_metadata, ensure_ascii=False),
                    reviewer_name, timestamp,
                ))
            conn.executemany(
                """INSERT INTO dataset_sample_annotations
                   (id,project_id,dataset_id,sample_id,version,label_uri,format,metadata_json,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                annotation_rows,
            )
            decision_label = "复核通过" if payload.decision == "approved" else "复核退回"
            manifest = {
                "sample_count": int(current["sample_count"]),
                "reviewed_samples": len(sample_ids),
                "review_decision": payload.decision,
                "sample_ids": sample_ids,
            }
            lineage = {
                "parent_version": current_version,
                "source": "平台人工复核",
                "review_decision": payload.decision,
                "reviewer_id": reviewer_id,
                "sample_ids": sample_ids,
            }
            quality_report = {
                "detail_available": True,
                "reviewed_samples": len(sample_ids),
                "review_decision": payload.decision,
                "pending_inspection": True,
            }
            conn.execute(
                """INSERT INTO dataset_versions
                   (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    dataset_id, selected_project_id, next_version, "复核中", int(current["sample_count"]), float(current["quality_score"]),
                    "dataset_artifacts/{}/v{}".format(dataset_id, next_version), json.dumps(manifest, ensure_ascii=False),
                    json.dumps(lineage, ensure_ascii=False), json.dumps(quality_report, ensure_ascii=False), 1, reviewer_name, timestamp,
                ),
            )
            conn.execute(
                "UPDATE datasets SET version = ?, status = '复核中', updated_at = ? WHERE id = ? AND project_id = ?",
                (next_version, timestamp, dataset_id, selected_project_id),
            )
            audit(conn, "review", "dataset_samples", dataset_id, {
                "version": next_version, "decision": payload.decision, "sample_ids": sample_ids, "note": payload.note.strip(),
            })
            dataset = parse_dataset(scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id))
            version_row = dict(conn.execute(
                "SELECT * FROM dataset_versions WHERE dataset_id = ? AND project_id = ? AND version = ?",
                (dataset_id, selected_project_id, next_version),
            ).fetchone())
        return {
            "dataset": dataset,
            "version": parse_dataset_version(version_row),
            "reviewed_count": len(sample_ids),
            "decision": payload.decision,
            "decision_label": decision_label,
        }

    @api.post("/api/datasets", status_code=201)
    def create_dataset(payload: DatasetCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("DS")
        timestamp = now_iso()
        values = payload.model_dump()
        with connection(db(request)) as conn:
            conn.execute(
                "INSERT INTO datasets (id,project_id,name,version,sample_count,task_type,quality_score,status,description,labels_json,lineage_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (entity_id, project_id(request), values["name"], 1, 0, values["task_type"], 0, "空数据集", values["description"], json.dumps(values["labels"], ensure_ascii=False), "{}", timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO dataset_versions (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (entity_id, project_id(request), 1, "空数据集", 0, 0, "", json.dumps({"empty": True}, ensure_ascii=False), "{}", "{}", 1, request.state.user["name"], timestamp),
            )
            audit(conn, "create", "dataset", entity_id, values)
            item = scoped_row_or_404(conn, "datasets", entity_id, project_id(request))
        return parse_dataset(item)

    @api.patch("/api/datasets/{dataset_id}")
    def update_dataset(dataset_id: str, payload: DatasetUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
            update_fields(conn, "datasets", dataset_id, changes, ["name", "status", "description", "labels"], ["labels"])
            audit(conn, "update", "dataset", dataset_id, changes)
            item = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
        return parse_dataset(item)

    @api.delete("/api/datasets/{dataset_id}")
    def delete_dataset(dataset_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id)
            training_count = int(conn.execute(
                "SELECT COUNT(*) FROM training_jobs WHERE project_id = ? AND dataset_id = ?",
                (selected_project_id, dataset_id),
            ).fetchone()[0])
            evaluation_count = int(conn.execute(
                "SELECT COUNT(*) FROM evaluations WHERE project_id = ? AND config_json LIKE ?",
                (selected_project_id, '%"dataset_id": "{}"%'.format(dataset_id)),
            ).fetchone()[0])
            annotation_count = int(conn.execute(
                "SELECT COUNT(*) FROM annotation_tasks WHERE project_id = ? AND dataset_id = ?",
                (selected_project_id, dataset_id),
            ).fetchone()[0])
            feedback_count = int(conn.execute(
                "SELECT COUNT(*) FROM evaluation_samples WHERE project_id = ? AND feedback_dataset_id = ?",
                (selected_project_id, dataset_id),
            ).fetchone()[0])
            if training_count or evaluation_count or annotation_count or feedback_count:
                raise HTTPException(
                    status_code=409,
                    detail="数据集已被训练、评测、失败样本回流或标注任务引用，必须保留来源证据",
                )
            conn.execute("DELETE FROM dataset_sample_annotations WHERE dataset_id = ? AND project_id = ?", (dataset_id, selected_project_id))
            conn.execute("DELETE FROM dataset_samples WHERE dataset_id = ? AND project_id = ?", (dataset_id, selected_project_id))
            conn.execute("DELETE FROM dataset_versions WHERE dataset_id = ? AND project_id = ?", (dataset_id, selected_project_id))
            conn.execute("DELETE FROM datasets WHERE id = ? AND project_id = ?", (dataset_id, selected_project_id))
            audit(conn, "delete", "dataset", dataset_id)
        shutil.rmtree(Path(api.state.storage_root) / "dataset_artifacts" / dataset_id, ignore_errors=True)
        return {"deleted": True, "id": dataset_id}

    @api.post("/api/datasets/{dataset_id}/versions")
    def create_dataset_version(dataset_id: str, payload: DatasetVersionRequest, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
            new_version = int(current["version"]) + 1
            new_count = int(current["sample_count"]) + payload.added_samples
            status = "可训练" if new_count else "空数据集"
            lineage = {"parent_version": current["version"], "source": payload.source, "added_samples": payload.added_samples}
            timestamp = now_iso()
            conn.execute("UPDATE datasets SET version = ?, sample_count = ?, status = ?, lineage_json = ?, updated_at = ? WHERE id = ?", (new_version, new_count, status, json.dumps(lineage, ensure_ascii=False), timestamp, dataset_id))
            conn.execute(
                """INSERT INTO dataset_versions (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (dataset_id, project_id(request), new_version, status, new_count, current["quality_score"], "", json.dumps({"manual_count_only": True, "added_samples": payload.added_samples}, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False), "{}", 1, request.state.user["name"], timestamp),
            )
            audit(conn, "new_version", "dataset", dataset_id, lineage)
            item = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
        return parse_dataset(item)

    @api.get("/api/datasets/{dataset_id}/preflight")
    def get_dataset_preflight(dataset_id: str, request: Request, compare_dataset_id: str = "") -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id)
            return dataset_preflight_report(
                conn,
                Path(request.app.state.storage_root),
                current,
                selected_project_id,
                compare_dataset_id=compare_dataset_id.strip(),
            )

    @api.post("/api/datasets/{dataset_id}/reconcile-count")
    def reconcile_dataset_count(dataset_id: str, payload: DatasetCountReconcileRequest, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        storage_root = Path(request.app.state.storage_root)
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id)
            current_version = int(current["version"])
            current_declared = int(current["sample_count"] or 0)
            if payload.source_version != current_version:
                raise HTTPException(status_code=409, detail="数据集版本已变化，请刷新预检后再校准")
            report = dataset_preflight_report(conn, storage_root, current, selected_project_id)
            analyzed_samples = int(report["analyzed_samples"])
            if (
                payload.expected_declared_samples != current_declared
                or payload.expected_analyzed_samples != analyzed_samples
            ):
                raise HTTPException(status_code=409, detail="数据集数量已变化，请刷新预检后再校准")
            if current_declared == analyzed_samples:
                raise HTTPException(status_code=409, detail="登记样本数与可追踪明细已经一致，无需校准")
            if analyzed_samples <= 0:
                raise HTTPException(status_code=409, detail="没有可追踪明细，不能把登记数量直接校准为0；请先恢复或重新导入样本")

            next_version = current_version + 1
            timestamp = now_iso()
            reviewer_name = str(request.state.user["name"])
            lineage = {
                "parent_version": current_version,
                "source": "平台数量治理",
                "declared_samples_before": current_declared,
                "declared_samples_after": analyzed_samples,
                "note": payload.note.strip(),
            }
            reconciled = dict(current)
            reconciled["version"] = next_version
            reconciled["sample_count"] = analyzed_samples
            reconciled_report = dataset_preflight_report(conn, storage_root, reconciled, selected_project_id)
            manifest = {
                "count_reconciliation": True,
                "declared_samples_before": current_declared,
                "declared_samples_after": analyzed_samples,
                "traceable_samples": analyzed_samples,
            }
            conn.execute(
                "UPDATE datasets SET version = ?, sample_count = ?, status = '待质检', lineage_json = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                (next_version, analyzed_samples, json.dumps(lineage, ensure_ascii=False), timestamp, dataset_id, selected_project_id),
            )
            conn.execute(
                """INSERT INTO dataset_versions
                   (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    dataset_id, selected_project_id, next_version, "待质检", analyzed_samples, float(current["quality_score"]),
                    "dataset_artifacts/{}/v{}".format(dataset_id, next_version), json.dumps(manifest, ensure_ascii=False),
                    json.dumps(lineage, ensure_ascii=False), json.dumps(reconciled_report, ensure_ascii=False), 1, reviewer_name, timestamp,
                ),
            )
            audit(conn, "reconcile_count", "dataset", dataset_id, {
                "version": next_version,
                "declared_samples_before": current_declared,
                "declared_samples_after": analyzed_samples,
                "note": payload.note.strip(),
            })
            dataset = parse_dataset(scoped_row_or_404(conn, "datasets", dataset_id, selected_project_id))
            version_row = dict(conn.execute(
                "SELECT * FROM dataset_versions WHERE dataset_id = ? AND project_id = ? AND version = ?",
                (dataset_id, selected_project_id, next_version),
            ).fetchone())
        return {
            "dataset": dataset,
            "version": parse_dataset_version(version_row),
            "preflight": reconciled_report,
        }

    @api.post("/api/datasets/{dataset_id}/inspect")
    def inspect_dataset(dataset_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
            report = dataset_preflight_report(
                conn,
                Path(request.app.state.storage_root),
                current,
                project_id(request),
                inspect_images=True,
            )
            denominator = max(int(report["image_quality_analyzed_samples"]), 1)
            deductions = (
                float(report["duplicate_rate"])
                + float(report["low_quality_rate"])
                + float(report["missing_label_rate"])
                + float(report["leakage_rate"])
                + int(report["corrupt_count"]) / denominator * 100
            )
            score = round(max(0, 100 - deductions), 1) if report["detail_available"] else float(current["quality_score"])
            status = "可训练" if score >= 90 and report["can_train"] else "待治理"
            timestamp = now_iso()
            conn.execute("UPDATE datasets SET quality_score = ?, status = ?, updated_at = ? WHERE id = ?", (score, status, timestamp, dataset_id))
            conn.execute(
                "UPDATE dataset_versions SET quality_score = ?, status = ?, quality_report_json = ? WHERE dataset_id = ? AND project_id = ? AND version = ?",
                (score, status, json.dumps(report, ensure_ascii=False), dataset_id, project_id(request), current["version"]),
            )
            audit(conn, "inspect", "dataset", dataset_id, report)
            item = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
        return {"dataset": parse_dataset(item), "report": report}

    @api.post("/api/datasets/{dataset_id}/import-archive")
    async def import_dataset_archive(dataset_id: str, request: Request, file: UploadFile = File(...)) -> Dict[str, Any]:
        guard_storage_write(request, "dataset_import")
        raise HTTPException(
            status_code=409,
            detail="ZIP导入必须先执行类别与标注预检，请使用 /import-archive/preview",
        )
        if Path(file.filename or "").suffix.lower() != ".zip":
            raise HTTPException(status_code=422, detail="数据集导入仅支持ZIP压缩包")
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
        next_version = int(current["version"]) + 1
        target_dir = Path(request.app.state.storage_root) / "dataset_artifacts" / dataset_id / "v{}".format(next_version)
        target_dir.mkdir(parents=True, exist_ok=True)
        archive_path = target_dir / "source.zip"
        total_bytes = 0
        with archive_path.open("wb") as handle:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > 5 * 1024 * 1024 * 1024:
                    handle.close()
                    archive_path.unlink(missing_ok=True)
                    raise HTTPException(status_code=413, detail="数据集压缩包不能超过5GB")
                handle.write(chunk)
        extract_dir = target_dir / "files"
        extract_dir.mkdir(exist_ok=True)
        try:
            with zipfile.ZipFile(str(archive_path)) as archive:
                safe_members = []
                for member in archive.infolist():
                    resolved = (extract_dir / member.filename).resolve()
                    try:
                        resolved.relative_to(extract_dir.resolve())
                    except ValueError:
                        raise HTTPException(status_code=422, detail="ZIP包含不安全路径")
                    safe_members.append(member)
                archive.extractall(str(extract_dir), members=safe_members)
        except zipfile.BadZipFile:
            raise HTTPException(status_code=422, detail="ZIP文件损坏或格式不正确")
        image_extensions = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
        video_extensions = {".mp4", ".avi", ".mov", ".mkv", ".webm"}
        label_extensions = {".txt", ".json", ".xml"}
        images = videos = labels = 0
        assets = [asset for asset in extract_dir.rglob("*") if asset.is_file()]
        label_by_stem: Dict[str, Path] = {}
        for asset in assets:
            suffix = asset.suffix.lower()
            if suffix in label_extensions:
                labels += 1
                label_by_stem.setdefault(asset.stem, asset)
        sample_records: List[Dict[str, Any]] = []
        for asset in assets:
            suffix = asset.suffix.lower()
            media_type = "image" if suffix in image_extensions else "video" if suffix in video_extensions else ""
            if not media_type:
                continue
            images += int(media_type == "image")
            videos += int(media_type == "video")
            digest = hashlib.sha256()
            with asset.open("rb") as source:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
            relative_asset = asset.relative_to(extract_dir)
            parts = {part.lower() for part in relative_asset.parts}
            split = "train" if "train" in parts else "val" if "val" in parts or "valid" in parts else "test" if "test" in parts else "unassigned"
            label_asset = label_by_stem.get(asset.stem)
            stored_uri = (Path("v{}".format(next_version)) / "files" / relative_asset).as_posix()
            label_uri = (Path("v{}".format(next_version)) / "files" / label_asset.relative_to(extract_dir)).as_posix() if label_asset else ""
            sample_records.append({
                "id": make_id("SMP"), "media_type": media_type, "uri": stored_uri,
                "sha256": digest.hexdigest(), "label_uri": label_uri, "split": split,
                "metadata": {"filename": asset.name, "size_bytes": asset.stat().st_size, "added_in_version": next_version},
            })
        sample_count = images + videos
        if sample_count == 0:
            raise HTTPException(status_code=422, detail="压缩包中没有可识别的图片或视频样本")
        lineage = {"parent_version": current["version"], "source": file.filename, "images": images, "videos": videos, "labels": labels, "archive_bytes": total_bytes}
        manifest = {"format": "ZIP", "images": images, "videos": videos, "labels": labels, "added_samples": sample_count, "total_samples": int(current["sample_count"]) + sample_count, "sha256_tracked": True}
        with connection(db(request)) as conn:
            timestamp = now_iso()
            conn.execute("UPDATE datasets SET version = ?, sample_count = sample_count + ?, status = '待质检', lineage_json = ?, updated_at = ? WHERE id = ?", (next_version, sample_count, json.dumps(lineage, ensure_ascii=False), timestamp, dataset_id))
            conn.execute(
                """INSERT INTO dataset_versions (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (dataset_id, project_id(request), next_version, "待质检", manifest["total_samples"], current["quality_score"], "dataset://{}/v{}".format(dataset_id, next_version), json.dumps(manifest, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False), "{}", 1, request.state.user["name"], timestamp),
            )
            conn.executemany(
                """INSERT INTO dataset_samples (id,project_id,dataset_id,version,media_type,uri,sha256,label_uri,split,source,metadata_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                [(entry["id"], project_id(request), dataset_id, next_version, entry["media_type"], entry["uri"], entry["sha256"], entry["label_uri"], entry["split"], file.filename or "ZIP导入", json.dumps(entry["metadata"], ensure_ascii=False), timestamp) for entry in sample_records],
            )
            audit(conn, "import_archive", "dataset", dataset_id, lineage)
            item = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
            version_row = dict(conn.execute("SELECT * FROM dataset_versions WHERE dataset_id = ? AND version = ?", (dataset_id, next_version)).fetchone())
        return {"dataset": parse_dataset(item), "version": parse_dataset_version(version_row), "imported": lineage}

    @api.post("/api/datasets/{dataset_id}/import-files")
    async def import_dataset_files(
        dataset_id: str,
        request: Request,
        images: List[UploadFile] = File(...),
        annotations: List[UploadFile] = File(default=[]),
        split: str = Form(default="train"),
        class_names: str = Form(default=""),
        allow_unlabeled: bool = Form(default=False),
    ) -> Dict[str, Any]:
        guard_storage_write(request, "dataset_import")
        image_extensions = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
        annotation_extensions = {".txt", ".json", ".jsonl", ".xml"}
        if split not in {"train", "val", "test", "unassigned"}:
            raise HTTPException(status_code=422, detail="数据切分仅支持 train、val、test 或 unassigned")
        if not images:
            raise HTTPException(status_code=422, detail="请至少选择一张图片")
        if len(images) > 1000:
            raise HTTPException(status_code=413, detail="单次最多导入1000张图片")

        image_uploads: Dict[str, UploadFile] = {}
        image_names: Dict[str, str] = {}
        for image in images:
            filename = Path(image.filename or "").name
            suffix = Path(filename).suffix.lower()
            stem = Path(filename).stem.casefold()
            if not filename or suffix not in image_extensions:
                raise HTTPException(status_code=422, detail="不支持的图片文件：{}".format(filename or "未命名文件"))
            if stem in image_uploads:
                raise HTTPException(status_code=422, detail="图片主文件名重复，无法配对标注：{}".format(Path(filename).stem))
            image_uploads[stem] = image
            image_names[stem] = filename

        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
        existing_labels_payload = json.loads(current.get("labels_json") or "{}")
        existing_labels = existing_labels_payload if isinstance(existing_labels_payload, dict) else {}
        existing_label_names = [str(value) for value in existing_labels.keys()]
        supplied_label_names = [
            value.strip() for value in class_names.replace("，", ",").replace("\n", ",").split(",") if value.strip()
        ]
        if existing_label_names and supplied_label_names and supplied_label_names[:len(existing_label_names)] != existing_label_names:
            raise HTTPException(status_code=422, detail="类别名称顺序必须与当前数据集一致：{}".format(", ".join(existing_label_names)))
        resolved_label_names = supplied_label_names or existing_label_names

        annotation_uploads = annotations
        annotation_bytes: List[Tuple[str, bytes]] = []
        annotation_total_bytes = 0
        for annotation_file in annotation_uploads:
            filename = Path(annotation_file.filename or "").name
            suffix = Path(filename).suffix.lower()
            if not filename or suffix not in annotation_extensions:
                raise HTTPException(status_code=422, detail="不支持的标注文件：{}".format(filename or "未命名文件"))
            payload = await annotation_file.read()
            annotation_total_bytes += len(payload)
            if annotation_total_bytes > 64 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="标注文件总大小不能超过64MB")
            annotation_bytes.append((filename, payload))

        paired_annotations: Dict[str, Dict[str, Any]] = {}
        orphan_annotations: List[str] = []
        format_counts: Dict[str, int] = {}

        def register_annotation(stem: str, filename: str, payload: bytes, format_name: str) -> None:
            normalized_stem = stem.casefold()
            if normalized_stem not in image_uploads:
                orphan_annotations.append(filename)
                return
            if normalized_stem in paired_annotations:
                raise HTTPException(status_code=422, detail="图片 {} 匹配到多个标注文件".format(image_names[normalized_stem]))
            paired_annotations[normalized_stem] = {"filename": filename, "payload": payload, "format": format_name}
            format_counts[format_name] = format_counts.get(format_name, 0) + 1

        for annotation_filename, raw_payload in annotation_bytes:
            suffix = Path(annotation_filename).suffix.lower()
            if suffix in {".txt", ".xml"}:
                register_annotation(Path(annotation_filename).stem, annotation_filename, raw_payload, "yolo" if suffix == ".txt" else "voc")
                continue
            try:
                text_payload = raw_payload.decode("utf-8-sig")
                if suffix == ".jsonl":
                    rows = [json.loads(line) for line in text_payload.splitlines() if line.strip()]
                    for index, row in enumerate(rows):
                        if not isinstance(row, dict):
                            continue
                        media_name = str(row.get("image", row.get("image_path", row.get("file_name", row.get("filename", "")))))
                        if not media_name:
                            continue
                        generated_name = "{}.json".format(Path(media_name).stem)
                        register_annotation(Path(media_name).stem, generated_name, json.dumps(row, ensure_ascii=False).encode("utf-8"), "multimodal")
                    continue
                payload = json.loads(text_payload)
            except (UnicodeDecodeError, json.JSONDecodeError) as reason:
                raise HTTPException(status_code=422, detail="标注文件 {} 无法解析：{}".format(annotation_filename, reason))

            if isinstance(payload, dict) and isinstance(payload.get("images"), list) and isinstance(payload.get("annotations"), list):
                categories = {
                    int(item.get("id")): str(item.get("name", item.get("id")))
                    for item in payload.get("categories", []) if isinstance(item, dict) and str(item.get("id", "")).lstrip("-").isdigit()
                }
                annotations_by_image: Dict[int, List[Dict[str, Any]]] = {}
                for item in payload["annotations"]:
                    if not isinstance(item, dict) or not isinstance(item.get("bbox"), list):
                        continue
                    image_id = int(item.get("image_id", -1))
                    category_id = int(item.get("category_id", -1))
                    annotations_by_image.setdefault(image_id, []).append({
                        "class_id": category_id,
                        "label": categories.get(category_id, str(category_id)),
                        "bbox": [float(value) for value in item["bbox"][:4]],
                    })
                for image_item in payload["images"]:
                    if not isinstance(image_item, dict):
                        continue
                    media_name = str(image_item.get("file_name", ""))
                    if not media_name:
                        continue
                    generated = {
                        "image": media_name,
                        "width": image_item.get("width"),
                        "height": image_item.get("height"),
                        "detections": annotations_by_image.get(int(image_item.get("id", -1)), []),
                    }
                    register_annotation(
                        Path(media_name).stem,
                        "{}.json".format(Path(media_name).stem),
                        json.dumps(generated, ensure_ascii=False).encode("utf-8"),
                        "coco",
                    )
                continue

            if not isinstance(payload, dict):
                raise HTTPException(status_code=422, detail="JSON标注 {} 必须是对象、COCO数据集或JSONL记录".format(annotation_filename))
            media_name = str(payload.get("imagePath", payload.get("image", payload.get("file_name", payload.get("filename", "")))))
            annotation_stem = Path(media_name).stem if media_name else Path(annotation_filename).stem
            format_name = "labelme" if isinstance(payload.get("shapes"), list) else "multimodal" if any(key in payload for key in ("prompt", "question", "response", "answer")) else "json"
            register_annotation(annotation_stem, annotation_filename, raw_payload, format_name)

        unmatched_images = [image_names[stem] for stem in image_uploads if stem not in paired_annotations]
        if unmatched_images and not allow_unlabeled:
            preview = "、".join(unmatched_images[:8])
            suffix = " 等{}张".format(len(unmatched_images)) if len(unmatched_images) > 8 else ""
            raise HTTPException(status_code=422, detail="{}{}没有匹配标注；请补齐同名标注或开启允许未标注图片".format(preview, suffix))

        yolo_class_ids: Set[int] = set()
        for annotation in paired_annotations.values():
            if annotation["format"] != "yolo":
                continue
            for line in annotation["payload"].decode("utf-8-sig", errors="replace").splitlines():
                parts = line.strip().split()
                if len(parts) >= 5:
                    try:
                        yolo_class_ids.add(int(float(parts[0])))
                    except ValueError:
                        raise HTTPException(status_code=422, detail="YOLO标注 {} 含无效类别ID".format(annotation["filename"]))
        if yolo_class_ids and max(yolo_class_ids) >= len(resolved_label_names):
            raise HTTPException(
                status_code=422,
                detail="YOLO标注使用类别ID 0-{}，请按ID顺序填写至少{}个类别名称".format(max(yolo_class_ids), max(yolo_class_ids) + 1),
            )

        label_counts: Dict[str, int] = {}
        for annotation in paired_annotations.values():
            try:
                if annotation["format"] == "yolo":
                    for line in annotation["payload"].decode("utf-8-sig", errors="replace").splitlines():
                        parts = line.strip().split()
                        if len(parts) >= 5:
                            class_id = int(float(parts[0]))
                            label = resolved_label_names[class_id]
                            label_counts[label] = label_counts.get(label, 0) + 1
                elif annotation["format"] == "voc":
                    root_node = ET.fromstring(annotation["payload"].decode("utf-8-sig", errors="replace"))
                    for object_node in root_node.findall(".//object"):
                        label = str(object_node.findtext("name") or "object")
                        label_counts[label] = label_counts.get(label, 0) + 1
                else:
                    payload = json.loads(annotation["payload"].decode("utf-8-sig"))
                    for item in payload.get("detections", []) if isinstance(payload.get("detections"), list) else []:
                        if isinstance(item, dict):
                            label = str(item.get("label", item.get("name", item.get("category_id", "object"))))
                            label_counts[label] = label_counts.get(label, 0) + 1
                    for shape in payload.get("shapes", []) if isinstance(payload.get("shapes"), list) else []:
                        if isinstance(shape, dict):
                            label = str(shape.get("label", shape.get("name", "object")))
                            label_counts[label] = label_counts.get(label, 0) + 1
            except (UnicodeDecodeError, json.JSONDecodeError, ET.ParseError, ValueError) as reason:
                raise HTTPException(status_code=422, detail="标注文件 {} 内容无效：{}".format(annotation["filename"], reason))

        next_version = int(current["version"]) + 1
        target_dir = Path(request.app.state.storage_root) / "dataset_artifacts" / dataset_id / "v{}".format(next_version)
        files_dir = target_dir / "files"
        image_dir = files_dir / "images"
        label_dir = files_dir / "labels"
        image_dir.mkdir(parents=True, exist_ok=True)
        label_dir.mkdir(parents=True, exist_ok=True)
        total_bytes = 0
        sample_records: List[Dict[str, Any]] = []
        try:
            for stem, image in image_uploads.items():
                filename = image_names[stem]
                target = image_dir / filename
                digest = hashlib.sha256()
                size_bytes = 0
                with target.open("wb") as handle:
                    while True:
                        chunk = await image.read(1024 * 1024)
                        if not chunk:
                            break
                        size_bytes += len(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > 2 * 1024 * 1024 * 1024:
                            raise HTTPException(status_code=413, detail="单次图片导入总大小不能超过2GB")
                        digest.update(chunk)
                        handle.write(chunk)
                if not size_bytes:
                    raise HTTPException(status_code=422, detail="图片文件为空：{}".format(filename))
                annotation = paired_annotations.get(stem)
                label_uri = ""
                annotation_format = "none"
                if annotation:
                    label_filename = "{}{}".format(Path(filename).stem, Path(annotation["filename"]).suffix.lower() or ".json")
                    label_target = label_dir / label_filename
                    label_target.write_bytes(annotation["payload"])
                    label_uri = (Path("v{}".format(next_version)) / "files" / "labels" / label_filename).as_posix()
                    annotation_format = annotation["format"]
                sample_records.append({
                    "id": make_id("SMP"),
                    "uri": (Path("v{}".format(next_version)) / "files" / "images" / filename).as_posix(),
                    "sha256": digest.hexdigest(),
                    "label_uri": label_uri,
                    "split": split,
                    "metadata": {
                        "filename": filename,
                        "size_bytes": size_bytes,
                        "added_in_version": next_version,
                        "annotation_format": annotation_format,
                    },
                })
        except Exception:
            shutil.rmtree(target_dir, ignore_errors=True)
            raise

        ordered_label_counts: Dict[str, int] = {}
        for label in resolved_label_names:
            ordered_label_counts[label] = int(existing_labels.get(label, 0)) + label_counts.get(label, 0)
        for label, count in existing_labels.items():
            ordered_label_counts.setdefault(str(label), int(count))
        for label, count in label_counts.items():
            ordered_label_counts.setdefault(label, count)
        lineage = {
            "parent_version": current["version"],
            "source": "直接上传图片与标注",
            "images": len(sample_records),
            "annotations": len(annotation_uploads),
            "matched": len(paired_annotations),
            "unmatched_images": unmatched_images,
            "orphan_annotations": orphan_annotations,
            "split": split,
            "format_counts": format_counts,
            "bytes": total_bytes + annotation_total_bytes,
        }
        manifest = {
            "format": "DIRECT_UPLOAD",
            "images": len(sample_records),
            "labels": len(paired_annotations),
            "added_samples": len(sample_records),
            "total_samples": int(current["sample_count"]) + len(sample_records),
            "sha256_tracked": True,
            "format_counts": format_counts,
        }
        with connection(db(request)) as conn:
            timestamp = now_iso()
            conn.execute(
                "UPDATE datasets SET version = ?, sample_count = sample_count + ?, status = '待质检', labels_json = ?, lineage_json = ?, updated_at = ? WHERE id = ?",
                (next_version, len(sample_records), json.dumps(ordered_label_counts, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False), timestamp, dataset_id),
            )
            conn.execute(
                """INSERT INTO dataset_versions (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (dataset_id, project_id(request), next_version, "待质检", manifest["total_samples"], current["quality_score"], "dataset://{}/v{}".format(dataset_id, next_version), json.dumps(manifest, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False), "{}", 1, request.state.user["name"], timestamp),
            )
            conn.executemany(
                """INSERT INTO dataset_samples (id,project_id,dataset_id,version,media_type,uri,sha256,label_uri,split,source,metadata_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    (entry["id"], project_id(request), dataset_id, next_version, "image", entry["uri"], entry["sha256"], entry["label_uri"], entry["split"], "直接上传", json.dumps(entry["metadata"], ensure_ascii=False), timestamp)
                    for entry in sample_records
                ],
            )
            audit(conn, "import_files", "dataset", dataset_id, lineage)
            item = scoped_row_or_404(conn, "datasets", dataset_id, project_id(request))
            version_row = dict(conn.execute("SELECT * FROM dataset_versions WHERE dataset_id = ? AND project_id = ? AND version = ?", (dataset_id, project_id(request), next_version)).fetchone())
        return {
            "dataset": parse_dataset(item),
            "version": parse_dataset_version(version_row),
            "imported": lineage,
        }

    @api.get("/api/annotation-tasks")
    def list_annotation_tasks(request: Request, dataset_id: str = "") -> Dict[str, Any]:
        clauses = ["at.project_id = ?"]
        params: List[Any] = [project_id(request)]
        if dataset_id:
            clauses.append("at.dataset_id = ?")
            params.append(dataset_id)
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                """SELECT at.*, d.name AS dataset_name, i.name AS integration_name
                   FROM annotation_tasks at
                   JOIN datasets d ON d.id = at.dataset_id
                   JOIN integrations i ON i.id = at.integration_id
                   WHERE {} ORDER BY at.created_at DESC""".format(" AND ".join(clauses)),
                params,
            ).fetchall())
        return {"items": [parse_annotation_task(item) for item in rows], "total": len(rows)}

    @api.get("/api/annotation-services")
    def list_annotation_services(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                """SELECT id,project_id,name,provider,endpoint,status,config_json,last_tested_at,latency_ms,last_error,updated_at
                   FROM integrations WHERE project_id = ? AND kind = '标注服务' ORDER BY name""",
                (project_id(request),),
            ).fetchall())
        for item in rows:
            parse_json_fields(item, ["config_json"])
            item["config"] = item.pop("config_json") or {}
        return {"items": rows, "total": len(rows)}

    @api.get("/api/annotation-tasks/{task_id}")
    def get_annotation_task(task_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            row = conn.execute(
                """SELECT at.*, d.name AS dataset_name, i.name AS integration_name
                   FROM annotation_tasks at
                   JOIN datasets d ON d.id = at.dataset_id
                   JOIN integrations i ON i.id = at.integration_id
                   WHERE at.id = ? AND at.project_id = ?""",
                (task_id, project_id(request)),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="标注任务不存在")
        return parse_annotation_task(dict(row))

    @api.patch("/api/annotation-tasks/{task_id}")
    def update_annotation_task(task_id: str, payload: AnnotationTaskUpdate, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        values = payload.model_dump()
        with connection(db(request)) as conn:
            task = parse_annotation_task(scoped_row_or_404(conn, "annotation_tasks", task_id, selected_project_id))
            if task["status"] == "已取消":
                raise HTTPException(status_code=409, detail="已取消的标注任务不能编辑")
            integration = scoped_row_or_404(conn, "integrations", task["integration_id"], selected_project_id)
            parse_json_fields(integration, ["config_json"])
            integration["config"] = integration.pop("config_json") or {}
            secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None
        try:
            api.state.annotation_executor.update_task(
                integration, task["external_id"], values["name"], values["instructions"], secret,
            )
        except AnnotationExecutionError as exc:
            error = str(exc)[:500]
            with connection(db(request)) as conn:
                audit(conn, "update_failed", "annotation_task", task_id, {"provider": task["provider"], "error": error})
            raise HTTPException(status_code=502, detail=error)
        config = dict(task["config"])
        config["instructions"] = values["instructions"]
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                "UPDATE annotation_tasks SET name = ?, config_json = ?, error = '', updated_at = ? WHERE id = ? AND project_id = ?",
                (values["name"], json.dumps(config, ensure_ascii=False), timestamp, task_id, selected_project_id),
            )
            audit(conn, "update", "annotation_task", task_id, {"name": values["name"], "remote_updated": bool(task["external_id"])})
            item = scoped_row_or_404(conn, "annotation_tasks", task_id, selected_project_id)
        return parse_annotation_task(item)

    @api.post("/api/annotation-tasks", status_code=201)
    def create_annotation_task(payload: AnnotationTaskCreate, request: Request) -> Dict[str, Any]:
        values = payload.model_dump()
        selected_project_id = project_id(request)
        entity_id = make_id("ANN")
        timestamp = now_iso()
        with connection(db(request)) as conn:
            dataset = parse_dataset(scoped_row_or_404(conn, "datasets", values["dataset_id"], selected_project_id))
            integration = scoped_row_or_404(conn, "integrations", values["integration_id"], selected_project_id)
            parse_json_fields(integration, ["config_json"])
            integration["config"] = integration.pop("config_json") or {}
            if integration["kind"] != "标注服务" or integration["provider"] not in ["Label Studio", "CVAT"]:
                raise HTTPException(status_code=422, detail="请选择 Label Studio 或 CVAT 标注服务接入")
            rows = rows_to_dict(conn.execute(
                """SELECT * FROM dataset_samples WHERE dataset_id = ? AND project_id = ? AND version <= ?
                   ORDER BY created_at LIMIT ?""",
                (dataset["id"], selected_project_id, dataset["version"], values["sample_limit"]),
            ).fetchall())
            if not rows:
                raise HTTPException(status_code=409, detail="所选数据集没有可下发的样本明细")
            samples: List[Dict[str, Any]] = []
            sample_ids: List[str] = []
            for row in rows:
                sample = parse_dataset_sample(row)
                sample["dataset_id"] = dataset["id"]
                sample["path"] = str(dataset_artifacts_root / dataset["id"] / sample["uri"])
                sample["content_uri"] = "/api/datasets/{}/samples/{}/content".format(dataset["id"], sample["id"])
                sample["source_url"] = str(sample["metadata"].get("source_url", ""))
                samples.append(sample)
                sample_ids.append(sample["id"])
            labels = [label.strip() for label in values["labels"] if label.strip()] or list(dataset["labels"].keys()) or ["object"]
            config = {
                "sample_ids": sample_ids,
                "labels": labels,
                "instructions": values["instructions"],
                "dataset_version": dataset["version"],
            }
            conn.execute(
                """INSERT INTO annotation_tasks
                   (id,project_id,dataset_id,integration_id,provider,external_id,name,status,progress,item_count,annotated_count,remote_url,config_json,error,created_by,last_synced_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,'',?,'创建中',0,?,0,'',?,'',?,NULL,?,?)""",
                (entity_id, selected_project_id, dataset["id"], integration["id"], integration["provider"], values["name"], len(samples), json.dumps(config, ensure_ascii=False), request.state.user["name"], timestamp, timestamp),
            )
            secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None

        try:
            outcome = api.state.annotation_executor.create_task(integration, values["name"], samples, labels, values["instructions"], secret)
        except AnnotationExecutionError as exc:
            error = str(exc)[:500]
            with connection(db(request)) as conn:
                conn.execute("UPDATE annotation_tasks SET status = '失败', error = ?, updated_at = ? WHERE id = ?", (error, now_iso(), entity_id))
                audit(conn, "create_failed", "annotation_task", entity_id, {"provider": integration["provider"], "error": error})
            raise HTTPException(status_code=502, detail=error)

        with connection(db(request)) as conn:
            conn.execute(
                """UPDATE annotation_tasks SET external_id = ?, status = ?, item_count = ?, annotated_count = ?, remote_url = ?, error = '', updated_at = ? WHERE id = ?""",
                (outcome["external_id"], outcome["status"], outcome["item_count"], outcome["annotated_count"], outcome["remote_url"], now_iso(), entity_id),
            )
            audit(conn, "create", "annotation_task", entity_id, {"provider": integration["provider"], "external_id": outcome["external_id"], "dataset_id": dataset["id"], "items": len(samples)})
            item = scoped_row_or_404(conn, "annotation_tasks", entity_id, selected_project_id)
        return parse_annotation_task(item)

    @api.post("/api/annotation-tasks/{task_id}/sync")
    def sync_annotation_task(task_id: str, payload: AnnotationTaskSync, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            task = parse_annotation_task(scoped_row_or_404(conn, "annotation_tasks", task_id, selected_project_id))
            if payload.import_annotations and task["status"] == "已回流":
                return task
            integration = scoped_row_or_404(conn, "integrations", task["integration_id"], selected_project_id)
            parse_json_fields(integration, ["config_json"])
            integration["config"] = integration.pop("config_json") or {}
            secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None
        try:
            outcome = api.state.annotation_executor.sync_task(
                integration, task["external_id"], list(task["config"].get("sample_ids", [])), secret, payload.import_annotations,
            )
        except AnnotationExecutionError as exc:
            error = str(exc)[:500]
            with connection(db(request)) as conn:
                conn.execute("UPDATE annotation_tasks SET status = '同步失败', error = ?, last_synced_at = ?, updated_at = ? WHERE id = ?", (error, now_iso(), now_iso(), task_id))
                audit(conn, "sync_failed", "annotation_task", task_id, {"error": error})
            raise HTTPException(status_code=502, detail=error)

        annotations = outcome.pop("annotations", [])
        imported = 0
        dataset_version: Optional[int] = None
        timestamp = now_iso()
        with connection(db(request)) as conn:
            dataset = scoped_row_or_404(conn, "datasets", task["dataset_id"], selected_project_id)
            if payload.import_annotations and annotations:
                next_version = int(dataset["version"]) + 1
                label_dir = dataset_artifacts_root / task["dataset_id"] / "v{}".format(next_version) / "labels" / task_id
                label_dir.mkdir(parents=True, exist_ok=True)
                allowed_sample_ids = set(task["config"].get("sample_ids", []))
                for annotation in annotations:
                    sample_id = str(annotation.get("sample_id", ""))
                    if sample_id not in allowed_sample_ids:
                        continue
                    sample_row = conn.execute(
                        "SELECT * FROM dataset_samples WHERE id = ? AND dataset_id = ? AND project_id = ?",
                        (sample_id, task["dataset_id"], selected_project_id),
                    ).fetchone()
                    if not sample_row:
                        continue
                    target = label_dir / "{}.json".format(sample_id)
                    target.write_text(json.dumps(annotation.get("payload", {}), ensure_ascii=False, indent=2), encoding="utf-8")
                    relative_label = target.relative_to(dataset_artifacts_root / task["dataset_id"]).as_posix()
                    conn.execute("UPDATE dataset_samples SET label_uri = ? WHERE id = ?", (relative_label, sample_id))
                    imported += 1
                if imported:
                    dataset_version = next_version
                    lineage = {"parent_version": dataset["version"], "source": "annotation_service", "annotation_task_id": task_id, "provider": task["provider"], "external_id": task["external_id"], "labeled_samples": imported}
                    manifest = {"total_samples": dataset["sample_count"], "labeled_samples": imported, "annotation_task_id": task_id, "provider": task["provider"]}
                    conn.execute(
                        """INSERT INTO dataset_versions (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (task["dataset_id"], selected_project_id, next_version, "待质检", dataset["sample_count"], dataset["quality_score"], "dataset://{}/v{}".format(task["dataset_id"], next_version), json.dumps(manifest, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False), "{}", 1, request.state.user["name"], timestamp),
                    )
                    conn.execute("UPDATE datasets SET version = ?, status = '待质检', lineage_json = ?, updated_at = ? WHERE id = ?", (next_version, json.dumps(lineage, ensure_ascii=False), timestamp, task["dataset_id"]))
            status = "已回流" if imported else outcome["status"]
            conn.execute(
                """UPDATE annotation_tasks SET status = ?, progress = ?, item_count = ?, annotated_count = ?, error = '', last_synced_at = ?, updated_at = ? WHERE id = ?""",
                (status, outcome["progress"], outcome["item_count"], outcome["annotated_count"], timestamp, timestamp, task_id),
            )
            audit(conn, "sync", "annotation_task", task_id, {"status": status, "progress": outcome["progress"], "imported": imported, "dataset_version": dataset_version})
            item = scoped_row_or_404(conn, "annotation_tasks", task_id, selected_project_id)
        result = parse_annotation_task(item)
        result["imported_annotations"] = imported
        result["dataset_version"] = dataset_version
        return result

    @api.post("/api/annotation-tasks/{task_id}/cancel")
    def cancel_annotation_task(task_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            task = parse_annotation_task(scoped_row_or_404(conn, "annotation_tasks", task_id, selected_project_id))
            if task["status"] == "已取消":
                return task
            if task["status"] == "已回流":
                raise HTTPException(status_code=409, detail="标注已经回流到数据集，不能删除远端任务；请保留血缘证据")
            integration = scoped_row_or_404(conn, "integrations", task["integration_id"], selected_project_id)
            parse_json_fields(integration, ["config_json"])
            integration["config"] = integration.pop("config_json") or {}
            secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None
        try:
            api.state.annotation_executor.delete_task(integration, task["external_id"], secret)
        except AnnotationExecutionError as exc:
            error = str(exc)[:500]
            with connection(db(request)) as conn:
                audit(conn, "cancel_failed", "annotation_task", task_id, {"provider": task["provider"], "error": error})
            raise HTTPException(status_code=502, detail=error)
        config = dict(task["config"])
        if task["remote_url"]:
            config["cancelled_remote_url"] = task["remote_url"]
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                "UPDATE annotation_tasks SET status = '已取消', remote_url = '', config_json = ?, error = '', updated_at = ? WHERE id = ? AND project_id = ?",
                (json.dumps(config, ensure_ascii=False), timestamp, task_id, selected_project_id),
            )
            audit(conn, "cancel", "annotation_task", task_id, {"provider": task["provider"], "external_id": task["external_id"], "remote_deleted": bool(task["external_id"])})
            item = scoped_row_or_404(conn, "annotation_tasks", task_id, selected_project_id)
        return parse_annotation_task(item)

    @api.delete("/api/annotation-tasks/{task_id}", status_code=204)
    def delete_annotation_task(task_id: str, request: Request) -> Response:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            task = parse_annotation_task(scoped_row_or_404(conn, "annotation_tasks", task_id, selected_project_id))
            locally_deletable_failure = task["status"] == "失败" and not task["external_id"]
            if task["status"] != "已取消" and not locally_deletable_failure:
                raise HTTPException(status_code=409, detail="请先取消远端标注任务；已回流任务必须保留血缘证据")
            conn.execute("DELETE FROM annotation_tasks WHERE id = ? AND project_id = ?", (task_id, selected_project_id))
            audit(conn, "delete", "annotation_task", task_id, {
                "name": task["name"], "provider": task["provider"], "external_id": task["external_id"], "status": task["status"],
            })
        return Response(status_code=204)

    @api.get("/api/model-families")
    def list_model_families(request: Request, q: str = "") -> Dict[str, Any]:
        params: List[Any] = [project_id(request)]
        where = "mf.project_id = ?"
        if q:
            where += " AND (mf.name LIKE ? OR mf.id LIKE ? OR mf.type LIKE ?)"
            params.extend(["%{}%".format(q)] * 3)
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                """SELECT mf.*, COUNT(m.id) AS version_count,
                          COALESCE(MAX(m.updated_at), mf.updated_at) AS latest_version_at
                   FROM model_families mf
                   LEFT JOIN models m ON m.family_id = mf.id AND m.deleted_at IS NULL
                   WHERE {} GROUP BY mf.id ORDER BY latest_version_at DESC""".format(where),
                params,
            ).fetchall())
        return {"items": [parse_model_family(item) for item in rows], "total": len(rows)}

    @api.post("/api/model-families", status_code=201)
    def create_model_family(payload: ModelFamilyCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("MF")
        timestamp = now_iso()
        values = payload.model_dump()
        try:
            with connection(db(request)) as conn:
                conn.execute(
                    """INSERT INTO model_families (id,project_id,name,type,owner,description,tags_json,status,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (entity_id, project_id(request), values["name"], values["type"], values["owner"], values["description"], json.dumps(values["tags"], ensure_ascii=False), "启用", timestamp, timestamp),
                )
                audit(conn, "create", "model_family", entity_id, values)
                item = scoped_row_or_404(conn, "model_families", entity_id, project_id(request))
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="当前项目已存在同名模型")
        return parse_model_family(item)

    @api.get("/api/model-families/{family_id}/versions")
    def list_model_versions(family_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "model_families", family_id, project_id(request))
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM models WHERE family_id = ? AND project_id = ? AND deleted_at IS NULL ORDER BY created_at DESC",
                (family_id, project_id(request)),
            ).fetchall())
            parsed = [parse_model(item) for item in rows]
            attach_model_health(conn, parsed, project_id(request))
        return {"items": parsed, "total": len(rows)}

    @api.post("/api/model-families/{family_id}/versions", status_code=201)
    def create_model_version(family_id: str, payload: ModelVersionCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("MODEL")
        timestamp = now_iso()
        values = payload.model_dump()
        try:
            with connection(db(request)) as conn:
                family = scoped_row_or_404(conn, "model_families", family_id, project_id(request))
                conn.execute(
                    """INSERT INTO models (id,project_id,family_id,name,type,version,format,score,latency_ms,references_count,status,artifact_uri,owner,metadata_json,model_card_json,input_schema_json,output_schema_json,runtime_json,lineage_json,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (entity_id, project_id(request), family_id, family["name"], family["type"], values["version"], values["format"], 0, 0, 0, "已注册", values["artifact_uri"], family["owner"], json.dumps(values["metadata"], ensure_ascii=False), json.dumps(values["model_card"], ensure_ascii=False), json.dumps(values["input_schema"], ensure_ascii=False), json.dumps(values["output_schema"], ensure_ascii=False), json.dumps(values["runtime"], ensure_ascii=False), json.dumps(values["lineage"], ensure_ascii=False), timestamp, timestamp),
                )
                conn.execute("UPDATE model_families SET updated_at = ? WHERE id = ?", (timestamp, family_id))
                audit(conn, "register_version", "model", entity_id, {"family_id": family_id, "version": values["version"]})
                item = scoped_row_or_404(conn, "models", entity_id, project_id(request))
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="该模型版本已存在")
        return parse_model(item)

    @api.get("/api/models")
    def list_models(request: Request, q: str = "", type: str = Query(default="")) -> Dict[str, Any]:
        clauses: List[str] = ["project_id = ?", "deleted_at IS NULL"]
        params: List[Any] = [project_id(request)]
        if q:
            clauses.append("(name LIKE ? OR id LIKE ?)")
            params.extend(["%{}%".format(q)] * 2)
        if type:
            clauses.append("type = ?")
            params.append(type)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM models{} ORDER BY updated_at DESC".format(where), params).fetchall())
            parsed = [parse_model(item) for item in items]
            attach_model_references(conn, parsed, project_id(request))
            attach_model_health(conn, parsed, project_id(request))
        return {"items": parsed, "total": len(parsed)}

    @api.post("/api/models", status_code=201)
    def create_model(payload: ModelCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("MODEL")
        timestamp = now_iso()
        values = payload.model_dump()
        try:
            with connection(db(request)) as conn:
                family_id = values["family_id"]
                if family_id:
                    family = scoped_row_or_404(conn, "model_families", family_id, project_id(request))
                    if family["name"] != values["name"] or family["type"] != values["type"]:
                        raise HTTPException(status_code=422, detail="版本名称和类型必须与模型家族一致")
                else:
                    existing_family = conn.execute(
                        "SELECT * FROM model_families WHERE project_id = ? AND name = ?",
                        (project_id(request), values["name"]),
                    ).fetchone()
                    if existing_family:
                        family_id = str(existing_family["id"])
                    else:
                        family_id = make_id("MF")
                        conn.execute(
                            """INSERT INTO model_families (id,project_id,name,type,owner,description,tags_json,status,created_at,updated_at)
                               VALUES (?,?,?,?,?,?,?,?,?,?)""",
                            (family_id, project_id(request), values["name"], values["type"], values["owner"], str(values["model_card"].get("summary", "")), "[]", "启用", timestamp, timestamp),
                        )
                conn.execute(
                    """INSERT INTO models (id,project_id,family_id,name,type,version,format,score,latency_ms,references_count,status,artifact_uri,owner,metadata_json,model_card_json,input_schema_json,output_schema_json,runtime_json,lineage_json,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (entity_id, project_id(request), family_id, values["name"], values["type"], values["version"], values["format"], values["score"], values["latency_ms"], 0, values["status"], values["artifact_uri"], values["owner"], json.dumps(values["metadata"], ensure_ascii=False), json.dumps(values["model_card"], ensure_ascii=False), json.dumps(values["input_schema"], ensure_ascii=False), json.dumps(values["output_schema"], ensure_ascii=False), json.dumps(values["runtime"], ensure_ascii=False), json.dumps(values["lineage"], ensure_ascii=False), timestamp, timestamp),
                )
                conn.execute("UPDATE model_families SET updated_at = ? WHERE id = ?", (timestamp, family_id))
                audit(conn, "register", "model", entity_id, {**values, "family_id": family_id})
                item = scoped_row_or_404(conn, "models", entity_id, project_id(request))
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="该模型版本已存在")
        return parse_model(item)

    @api.post("/api/models/upload", status_code=201)
    async def upload_model(
        request: Request,
        file: UploadFile = File(...),
        name: str = Form(...),
        type: str = Form(...),
        version: str = Form(...),
        format: str = Form(...),
        runtime_json: str = Form(default="{}"),
        metadata_json: str = Form(default="{}"),
        card_payload: str = Form(default="{}", alias="model_card_json"),
        input_schema_json: str = Form(default="{}"),
        output_schema_json: str = Form(default="{}"),
    ) -> Dict[str, Any]:
        guard_storage_write(request, "model_upload")
        parsed_payloads: Dict[str, Dict[str, Any]] = {}
        for field_name, raw_value in [
            ("runtime_json", runtime_json),
            ("metadata_json", metadata_json),
            ("model_card_json", card_payload),
            ("input_schema_json", input_schema_json),
            ("output_schema_json", output_schema_json),
        ]:
            try:
                parsed = json.loads(raw_value or "{}")
            except json.JSONDecodeError:
                raise HTTPException(status_code=422, detail="{} 不是有效JSON".format(field_name))
            if not isinstance(parsed, dict):
                raise HTTPException(status_code=422, detail="{} 必须是JSON对象".format(field_name))
            parsed_payloads[field_name] = parsed
        allowed_extensions = {".pt", ".pth", ".onnx", ".engine", ".xml", ".bin", ".tflite", ".gguf", ".safetensors", ".zip"}
        original_name = Path(file.filename or "model.bin").name
        suffix = Path(original_name).suffix.lower()
        if suffix not in allowed_extensions:
            raise HTTPException(status_code=422, detail="不支持的模型文件格式")
        entity_id = make_id("MODEL")
        target_dir = Path(request.app.state.storage_root) / "model_artifacts" / entity_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / original_name
        digest = hashlib.sha256()
        total_bytes = 0
        with target_path.open("wb") as handle:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > 10 * 1024 * 1024 * 1024:
                    handle.close()
                    target_path.unlink(missing_ok=True)
                    raise HTTPException(status_code=413, detail="模型文件不能超过10GB")
                digest.update(chunk)
                handle.write(chunk)
        metadata = {**parsed_payloads["metadata_json"], "filename": original_name, "size_bytes": total_bytes, "sha256": digest.hexdigest(), "uploaded": True}
        runtime = dict(parsed_payloads["runtime_json"])
        normalized_format = format.strip().lower().replace("-", "").replace("_", "")
        if normalized_format == "onnx":
            runtime.setdefault("executor", "onnx")
        elif normalized_format == "torchscript":
            runtime.setdefault("executor", "torchscript")
            runtime.setdefault("conversion_required", False)
        elif normalized_format == "tensorrt" or suffix == ".engine":
            runtime.setdefault("executor", "tensorrt")
            runtime.setdefault("conversion_required", False)
            runtime.setdefault("deployment_required", True)
            runtime.setdefault("deployment_target", "Triton")
            runtime.setdefault("runnable", False)
            runtime.setdefault("runtime_note", "TensorRT Engine 需要部署到 Triton 或已安装 TensorRT 的运行适配器后才能在线推理")
        elif suffix in {".pt", ".pth"}:
            if api.state.inference_executor.supports_ultralytics():
                runtime.update({
                    "executor": "ultralytics",
                    "conversion_required": False,
                    "conversion_available": True,
                    "deployment_required": False,
                    "runnable": True,
                    "runtime_note": "本机已安装PyTorch与Ultralytics，可直接推理；ONNX导出仅用于跨平台部署或性能优化",
                })
            else:
                runtime.update({
                    "executor": "ultralytics",
                    "conversion_required": True,
                    "conversion_available": True,
                    "runnable": False,
                    "runtime_note": "当前节点未安装PyTorch与Ultralytics；安装运行环境或导出ONNX后可推理",
                })
        status = "待评测" if normalized_format == "torchscript" or suffix not in {".pt", ".pth"} or api.state.inference_executor.supports_ultralytics() else "已登记待转换"
        timestamp = now_iso()
        try:
            with connection(db(request)) as conn:
                family_row = conn.execute("SELECT * FROM model_families WHERE project_id = ? AND name = ?", (project_id(request), name)).fetchone()
                family_id = str(family_row["id"]) if family_row else make_id("MF")
                if not family_row:
                    conn.execute(
                        """INSERT INTO model_families (id,project_id,name,type,owner,description,tags_json,status,created_at,updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (family_id, project_id(request), name, type, request.state.user["org"], "本地上传模型", "[]", "启用", timestamp, timestamp),
                    )
                conn.execute(
                    """INSERT INTO models (id,project_id,family_id,name,type,version,format,score,latency_ms,references_count,status,artifact_uri,owner,metadata_json,model_card_json,input_schema_json,output_schema_json,runtime_json,lineage_json,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (entity_id, project_id(request), family_id, name, type, version, format, 0, 0, 0, status, str(target_path), request.state.user["org"], json.dumps(metadata, ensure_ascii=False), json.dumps(parsed_payloads["model_card_json"], ensure_ascii=False), json.dumps(parsed_payloads["input_schema_json"], ensure_ascii=False), json.dumps(parsed_payloads["output_schema_json"], ensure_ascii=False), json.dumps(runtime, ensure_ascii=False), "{}", timestamp, timestamp),
                )
                conn.execute("UPDATE model_families SET updated_at = ? WHERE id = ?", (timestamp, family_id))
                audit(conn, "upload", "model", entity_id, {**metadata, "family_id": family_id})
                item = scoped_row_or_404(conn, "models", entity_id, project_id(request))
        except sqlite3.IntegrityError:
            target_path.unlink(missing_ok=True)
            raise HTTPException(status_code=409, detail="该模型版本已存在")
        return parse_model(item)

    @api.post("/api/models/{model_id}/convert", status_code=201)
    async def convert_model(model_id: str, payload: ModelConversionRequest, request: Request) -> Dict[str, Any]:
        guard_storage_write(request, "model_upload")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            current = parse_model(scoped_row_or_404(conn, "models", model_id, selected_project_id))
            existing_versions = {str(row["version"]) for row in conn.execute(
                "SELECT version FROM models WHERE family_id = ? AND project_id = ? AND deleted_at IS NULL",
                (current["family_id"], selected_project_id),
            ).fetchall()}
        source_path = Path(str(current.get("artifact_uri", ""))).resolve()
        if source_path.suffix.lower() not in {".pt", ".pth"} or not source_path.is_file():
            raise HTTPException(status_code=422, detail="自动转换只接受平台已上传且文件仍存在的 Ultralytics YOLO .pt/.pth 产物")
        if payload.target_format != "ONNX":
            raise HTTPException(status_code=422, detail="当前自动转换仅支持 ONNX")

        converted_id = make_id("MODEL")
        artifact_root = (Path(request.app.state.storage_root) / "model_artifacts").resolve()
        target_dir = (artifact_root / converted_id).resolve()
        try:
            target_dir.relative_to(artifact_root)
        except ValueError:
            raise HTTPException(status_code=400, detail="模型产物目录无效")
        target_dir.mkdir(parents=True, exist_ok=False)
        working_source = target_dir / source_path.name
        shutil.copy2(str(source_path), str(working_source))

        def export_onnx() -> Path:
            from ultralytics import YOLO

            exported = YOLO(str(working_source)).export(
                format="onnx",
                imgsz=payload.input_size,
                opset=payload.opset,
                dynamic=payload.dynamic,
                simplify=False,
                device="cpu",
            )
            return Path(str(exported)).resolve()

        try:
            exported_path = await run_in_threadpool(export_onnx)
            if not exported_path.is_file() or exported_path.suffix.lower() != ".onnx":
                raise ValueError("转换器未生成有效 ONNX 文件")
            target_path = target_dir / "{}.onnx".format(source_path.stem)
            if exported_path != target_path.resolve():
                shutil.copy2(str(exported_path), str(target_path))
            import onnx
            import onnxruntime as ort

            graph = onnx.load(str(target_path))
            onnx.checker.check_model(graph)
            session = ort.InferenceSession(str(target_path), providers=["CPUExecutionProvider"])
            graph_inputs = session.get_inputs()
            if not graph_inputs:
                raise ValueError("ONNX 图没有输入节点")
            input_name = str(graph_inputs[0].name)
            input_shape = [value if isinstance(value, int) else str(value) for value in graph_inputs[0].shape]
        except Exception as exc:
            shutil.rmtree(target_dir, ignore_errors=True)
            raise HTTPException(status_code=422, detail="模型转换失败：{}".format(str(exc)[:600]))
        finally:
            working_source.unlink(missing_ok=True)

        base_version = "{}-onnx".format(current["version"])
        converted_version = base_version
        sequence = 2
        while converted_version in existing_versions:
            converted_version = "{}.{}".format(base_version, sequence)
            sequence += 1
        digest = hashlib.sha256(target_path.read_bytes()).hexdigest()
        metadata = {
            **(current.get("metadata", {}) or {}),
            "filename": target_path.name,
            "size_bytes": target_path.stat().st_size,
            "sha256": digest,
            "converted": True,
            "conversion": {
                "source_model_id": model_id,
                "source_format": current["format"],
                "target_format": "ONNX",
                "input_size": payload.input_size,
                "opset": payload.opset,
                "dynamic": payload.dynamic,
                "validated_with": ["onnx.checker", "onnxruntime"],
                "input_name": input_name,
                "input_shape": input_shape,
            },
        }
        runtime = {
            **(current.get("runtime", {}) or {}),
            "executor": "onnx",
            "input_size": [payload.input_size, payload.input_size],
            "input_name": input_name,
            "conversion_required": False,
            "deployment_required": False,
            "runnable": True,
            "runtime_note": "ONNX 已转换并通过结构与运行时加载校验，下一步使用真实数据评测",
        }
        input_schema = {**(current.get("input_schema", {}) or {}), "shape": [1, 3, payload.input_size, payload.input_size]}
        lineage = {
            **(current.get("lineage", {}) or {}),
            "parent_model_version": model_id,
            "conversion": metadata["conversion"],
        }
        timestamp = now_iso()
        try:
            with connection(db(request)) as conn:
                conn.execute(
                    """INSERT INTO models (id,project_id,family_id,name,type,version,format,score,latency_ms,references_count,status,artifact_uri,owner,metadata_json,model_card_json,input_schema_json,output_schema_json,runtime_json,lineage_json,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (converted_id, selected_project_id, current["family_id"], current["name"], current["type"], converted_version, "ONNX", 0, 0, 0, "待评测", str(target_path), current["owner"], json.dumps(metadata, ensure_ascii=False), json.dumps(current.get("model_card", {}), ensure_ascii=False), json.dumps(input_schema, ensure_ascii=False), json.dumps(current.get("output_schema", {}), ensure_ascii=False), json.dumps(runtime, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False), timestamp, timestamp),
                )
                conn.execute("UPDATE model_families SET updated_at = ? WHERE id = ?", (timestamp, current["family_id"]))
                audit(conn, "convert", "model", converted_id, {"source_model_id": model_id, "target_format": "ONNX", "version": converted_version, "sha256": digest})
                item = parse_model(scoped_row_or_404(conn, "models", converted_id, selected_project_id))
        except sqlite3.IntegrityError:
            shutil.rmtree(target_dir, ignore_errors=True)
            raise HTTPException(status_code=409, detail="转换目标版本已存在")
        return item

    @api.get("/api/models/{model_id}")
    def get_model(model_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            item = scoped_row_or_404(conn, "models", model_id, project_id(request))
            if item.get("deleted_at"):
                raise HTTPException(status_code=404, detail="模型版本已删除")
            parsed = parse_model(item)
            attach_model_references(conn, [parsed], project_id(request))
            attach_model_health(conn, [parsed], project_id(request))
        return parsed

    @api.post("/api/models/{model_id}/infer", status_code=201)
    async def infer_model(
        model_id: str,
        request: Request,
        file: UploadFile = File(...),
        prompt: str = Form(default=""),
        parameters_json: str = Form(default="{}"),
    ) -> Dict[str, Any]:
        guard_storage_write(request, "model_inference")
        image_bytes = await file.read(20 * 1024 * 1024 + 1)
        if not image_bytes:
            raise HTTPException(status_code=422, detail="请选择图片文件")
        if len(image_bytes) > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="单张测试图片不能超过20MB")
        try:
            parameters = json.loads(parameters_json or "{}")
        except json.JSONDecodeError:
            raise HTTPException(status_code=422, detail="parameters_json 不是有效JSON")
        if not isinstance(parameters, dict):
            raise HTTPException(status_code=422, detail="parameters_json 必须是JSON对象")
        run_id = make_id("INFER")
        timestamp = now_iso()
        with connection(db(request)) as conn:
            model = parse_model(scoped_row_or_404(conn, "models", model_id, project_id(request)))
            if model.get("deleted_at"):
                raise HTTPException(status_code=404, detail="模型版本已删除")
            runtime = dict(model.get("runtime") or {})
            integration_id = str(runtime.get("integration_id", ""))
            if integration_id:
                integration = scoped_row_or_404(conn, "integrations", integration_id, project_id(request))
                runtime.setdefault("endpoint", integration["endpoint"])
                runtime.setdefault("secret_ref", integration["secret_ref"])
                runtime.setdefault("provider", integration["provider"])
            model["runtime"] = runtime
            if runtime.get("runnable") is False or runtime.get("conversion_required") or runtime.get("deployment_required"):
                raise HTTPException(status_code=409, detail=str(runtime.get("runtime_note") or "当前模型运行时未就绪，暂不能执行图片测试"))
            executor_kind = api.state.inference_executor.executor_kind(model)
            input_sha256 = hashlib.sha256(image_bytes).hexdigest()
            conn.execute(
                """INSERT INTO model_inference_runs
                   (id,project_id,model_id,status,executor,input_sha256,prompt,output_json,latency_ms,error,created_by,created_at,completed_at)
                   VALUES (?,?,?,'running',?,?,?,'{}',0,'',?,?,NULL)""",
                (run_id, project_id(request), model_id, executor_kind, input_sha256, prompt[:4000], request.state.user["name"], timestamp),
            )

        def inference_secret_resolver(secret_ref: str) -> Optional[str]:
            with connection(db(request)) as secret_conn:
                return resolve_secret_value(secret_conn, project_id(request), secret_ref)

        try:
            execution = await run_in_threadpool(api.state.inference_executor.infer, model, image_bytes, prompt, parameters, inference_secret_resolver)
            artifacts = await run_in_threadpool(render_inference_artifacts, Path(request.app.state.storage_root), run_id, image_bytes, execution)
            execution.update(artifacts)
            schema_valid, schema_errors = validate_model_output_contract(execution.get("result"), model.get("output_schema") or {})
            execution["schema_validation"] = {
                "state": "unknown" if schema_valid is None else "valid" if schema_valid else "invalid",
                "errors": schema_errors,
            }
            serialized = json.dumps(execution, ensure_ascii=False)
            if len(serialized.encode("utf-8")) > 2 * 1024 * 1024:
                execution = {"executor": execution["executor"], "latency_ms": execution["latency_ms"], **artifacts, "result": {"truncated": True, "preview": serialized[:20000]}}
                serialized = json.dumps(execution, ensure_ascii=False)
            completed_at = now_iso()
            with connection(db(request)) as conn:
                conn.execute(
                    """UPDATE model_inference_runs SET status = 'completed', output_json = ?, latency_ms = ?,
                       schema_valid = ?, schema_errors_json = ?, completed_at = ? WHERE id = ?""",
                    (serialized, execution["latency_ms"], -1 if schema_valid is None else int(schema_valid), json.dumps(schema_errors, ensure_ascii=False), completed_at, run_id),
                )
                conn.execute("UPDATE models SET latency_ms = ?, updated_at = ? WHERE id = ?", (execution["latency_ms"], completed_at, model_id))
                audit(conn, "infer", "model", model_id, {"run_id": run_id, "executor": execution["executor"], "input_sha256": input_sha256, "latency_ms": execution["latency_ms"]})
        except InferenceExecutionError as exc:
            completed_at = now_iso()
            with connection(db(request)) as conn:
                conn.execute("UPDATE model_inference_runs SET status = 'failed', error = ?, completed_at = ? WHERE id = ?", (str(exc)[:500], completed_at, run_id))
                audit(conn, "infer_failed", "model", model_id, {"run_id": run_id, "executor": executor_kind, "error": str(exc)[:200]})
            raise HTTPException(status_code=502, detail=str(exc))
        return {"id": run_id, "model_id": model_id, "status": "completed", "input_sha256": input_sha256, **execution, "created_at": timestamp, "completed_at": completed_at}

    @api.get("/api/model-inference-runs/{run_id}/artifacts/{artifact_kind}")
    def get_model_inference_artifact(run_id: str, artifact_kind: str, request: Request) -> FileResponse:
        filenames = {"input": "input.jpg", "annotated": "annotated.jpg"}
        if artifact_kind not in filenames:
            raise HTTPException(status_code=404, detail="识别图片产物不存在")
        with connection(db(request)) as conn:
            row = conn.execute("SELECT id FROM model_inference_runs WHERE id = ? AND project_id = ?", (run_id, project_id(request))).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="推理记录不存在")
        root = (Path(request.app.state.storage_root) / "inference_artifacts").resolve()
        target = (root / run_id / filenames[artifact_kind]).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=400, detail="识别图片路径无效")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="识别图片产物不存在")
        return FileResponse(str(target), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})

    @api.get("/api/models/{model_id}/inference-runs")
    def list_model_inference_runs(model_id: str, request: Request, limit: int = Query(default=50, ge=1, le=200)) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "models", model_id, project_id(request))
            rows = rows_to_dict(conn.execute(
                """SELECT id,project_id,model_id,status,executor,input_sha256,prompt,output_json,latency_ms,
                          schema_valid,schema_errors_json,error,created_by,created_at,completed_at
                   FROM model_inference_runs WHERE model_id = ? AND project_id = ? ORDER BY created_at DESC LIMIT ?""",
                (model_id, project_id(request), limit),
            ).fetchall())
        for item in rows:
            item["output"] = json.loads(item.pop("output_json") or "{}")
            item["schema_state"] = "unknown" if int(item["schema_valid"]) < 0 else "valid" if int(item["schema_valid"]) == 1 else "invalid"
            item["schema_errors"] = json.loads(item.pop("schema_errors_json") or "[]")
        return {"items": rows, "total": len(rows)}

    @api.get("/api/models/{model_id}/operations")
    def get_model_operations(model_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "models", model_id, selected_project_id)
            if current.get("deleted_at"):
                raise HTTPException(status_code=404, detail="模型版本已删除")
            return build_model_operations(conn, selected_project_id, model_id)

    @api.patch("/api/models/{model_id}")
    def update_model(model_id: str, payload: ModelUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        if "status" in changes:
            raise HTTPException(status_code=422, detail="模型状态必须通过生命周期动作变更")
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "models", model_id, project_id(request))
            next_name = str(changes.get("name", current["name"]))
            next_version = str(changes.get("version", current["version"]))
            if conn.execute(
                "SELECT 1 FROM models WHERE project_id = ? AND name = ? AND version = ? AND id != ? AND deleted_at IS NULL",
                (project_id(request), next_name, next_version, model_id),
            ).fetchone():
                raise HTTPException(status_code=409, detail="同名模型版本已存在")
            update_fields(conn, "models", model_id, changes, ["name", "type", "version", "format", "owner", "score", "latency_ms", "artifact_uri", "metadata", "model_card", "input_schema", "output_schema", "runtime", "lineage"], ["metadata", "model_card", "input_schema", "output_schema", "runtime", "lineage"])
            audit(conn, "update", "model", model_id, changes)
            item = scoped_row_or_404(conn, "models", model_id, project_id(request))
        return parse_model(item)

    @api.post("/api/models/{model_id}/actions")
    def model_action(model_id: str, payload: ModelAction, request: Request) -> Dict[str, Any]:
        transitions = {
            "submit_evaluation": ({"草稿", "已注册", "待评测"}, "待评测"),
            "submit_approval": ({"评测通过", "已通过", "灰度中"}, "待审批"),
            "deprecate": ({"已发布", "生产中", "灰度中"}, "已弃用"),
            "archive": ({"已弃用"}, "已归档"),
            "restore": ({"已归档"}, "已弃用"),
        }
        if payload.action == "approve_publish":
            raise HTTPException(status_code=409, detail="发布必须通过独立审批记录完成，不能直接修改模型状态")
        if payload.action == "evaluation_pass":
            raise HTTPException(status_code=409, detail="不能人工标记评测通过；请在测评中心执行生产门禁任务")
        if payload.action not in transitions:
            raise HTTPException(status_code=400, detail="不支持的模型生命周期动作")
        allowed_states, target = transitions[payload.action]
        with connection(db(request)) as conn:
            current = parse_model(scoped_row_or_404(conn, "models", model_id, project_id(request)))
            if current["status"] not in allowed_states:
                raise HTTPException(status_code=409, detail="状态 {} 不允许执行 {}".format(current["status"], payload.action))
            if payload.action == "submit_approval":
                if not payload.evaluation_id:
                    raise HTTPException(status_code=422, detail="生产发布申请必须选择同一模型的生产门禁评测报告")
                pending = conn.execute(
                    "SELECT id FROM release_approvals WHERE project_id = ? AND entity_type = 'model' AND entity_id = ? AND status = '待审批'",
                    (project_id(request), model_id),
                ).fetchone()
                if pending:
                    raise HTTPException(status_code=409, detail="该模型已有待处理的发布审批 {}".format(pending["id"]))
                evaluation = parse_evaluation(scoped_row_or_404(conn, "evaluations", payload.evaluation_id, project_id(request)))
                binding = (evaluation.get("report") or {}).get("bindings", {})
                if evaluation.get("data_origin", "real") != "real":
                    raise HTTPException(status_code=409, detail="演示评测不能用于生产发布审批，请执行真实生产门禁")
                gate_summary = (evaluation.get("report") or {}).get("gate_summary", {})
                if str(binding.get("model_id", "")) != model_id:
                    raise HTTPException(status_code=409, detail="评测报告未绑定当前模型")
                if evaluation["status"] != "通过" or not gate_summary.get("release_eligible"):
                    raise HTTPException(status_code=409, detail="只有生产门禁全部通过的评测报告才能用于发布审批")
                if not current.get("output_schema"):
                    raise HTTPException(status_code=409, detail="生产发布前必须定义输出Schema")
                runtime = current.get("runtime") or {}
                if runtime.get("runnable") is False or runtime.get("conversion_required") or runtime.get("deployment_required"):
                    raise HTTPException(status_code=409, detail="当前模型运行时尚不可调用，请先完成运行环境或部署")
                latest_schema = conn.execute(
                    """SELECT schema_valid,schema_errors_json FROM model_inference_runs
                       WHERE project_id = ? AND model_id = ? AND status = 'completed'
                       ORDER BY created_at DESC LIMIT 1""",
                    (project_id(request), model_id),
                ).fetchone()
                if latest_schema and int(latest_schema["schema_valid"]) == 0:
                    raise HTTPException(status_code=409, detail="最近一次模型调用返回不符合输出Schema，请先修复接口契约")
                approval_id = make_id("APR")
                timestamp = now_iso()
                conn.execute(
                    """INSERT INTO release_approvals
                       (id,project_id,entity_type,entity_id,entity_name,entity_version,evaluation_id,status,requested_by_id,requested_by_name,request_note,requested_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,'待审批',?,?,?,?,?)""",
                    (approval_id, project_id(request), "model", model_id, current["name"], current["version"], payload.evaluation_id, request.state.user["id"], request.state.user["name"], payload.note, timestamp, timestamp),
                )
                audit(conn, "request_release_approval", "release_approval", approval_id, {"model_id": model_id, "evaluation_id": payload.evaluation_id, "requester_id": request.state.user["id"]})
                reviewers = conn.execute("SELECT id FROM users WHERE role = '平台管理员' AND status = '启用' AND id != ?", (request.state.user["id"],)).fetchall()
                for reviewer in reviewers:
                    insert_user_notification(
                        conn, project_id(request), str(reviewer["id"]), "审批", "生产发布审批待处理",
                        "{} {} 由 {} 提交生产发布审批".format(current["name"], current["version"], request.state.user["name"]),
                        "中", "release_approval", approval_id, timestamp,
                    )
            conn.execute("UPDATE models SET status = ?, updated_at = ? WHERE id = ?", (target, now_iso(), model_id))
            audit(conn, payload.action, "model", model_id, {"from": current["status"], "to": target, "note": payload.note})
            item = scoped_row_or_404(conn, "models", model_id, project_id(request))
        return parse_model(item)

    @api.get("/api/release-approvals")
    def list_release_approvals(request: Request, status: str = "", entity_id: str = "") -> Dict[str, Any]:
        clauses = ["ra.project_id = ?"]
        params: List[Any] = [project_id(request)]
        if status:
            clauses.append("ra.status = ?")
            params.append(status)
        if entity_id:
            clauses.append("ra.entity_id = ?")
            params.append(entity_id)
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                """SELECT ra.*, m.status AS entity_status
                   FROM release_approvals ra LEFT JOIN models m ON m.id = ra.entity_id AND ra.entity_type = 'model'
                   WHERE {} ORDER BY CASE ra.status WHEN '待审批' THEN 0 ELSE 1 END, ra.requested_at DESC""".format(" AND ".join(clauses)),
                params,
            ).fetchall())
        return {"items": rows, "total": len(rows)}

    @api.post("/api/release-approvals/{approval_id}/decision")
    def decide_release_approval(approval_id: str, payload: ApprovalDecision, request: Request) -> Dict[str, Any]:
        if payload.decision not in {"approve", "reject"}:
            raise HTTPException(status_code=422, detail="审批决定只能是 approve 或 reject")
        if request.state.effective_role != "平台管理员":
            raise HTTPException(status_code=403, detail="只有平台管理员可以执行生产发布审批")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            approval = scoped_row_or_404(conn, "release_approvals", approval_id, selected_project_id)
            if approval["status"] != "待审批":
                raise HTTPException(status_code=409, detail="该审批已处理，不能重复决策")
            if approval["requested_by_id"] == request.state.user["id"]:
                raise HTTPException(status_code=409, detail="申请人不能审批自己的生产发布申请")
            model = parse_model(scoped_row_or_404(conn, "models", approval["entity_id"], selected_project_id))
            if model["status"] != "待审批":
                raise HTTPException(status_code=409, detail="模型当前状态 {} 与审批记录不一致".format(model["status"]))
            if payload.decision == "approve":
                if not approval["evaluation_id"]:
                    raise HTTPException(status_code=409, detail="审批记录缺少生产门禁评测报告，不能批准")
                evaluation = parse_evaluation(scoped_row_or_404(conn, "evaluations", approval["evaluation_id"], selected_project_id))
                report = evaluation.get("report") or {}
                if (
                    evaluation.get("data_origin", "real") != "real"
                    or evaluation["status"] != "通过"
                    or str((report.get("bindings") or {}).get("model_id", "")) != model["id"]
                    or not bool((report.get("gate_summary") or {}).get("release_eligible"))
                ):
                    raise HTTPException(status_code=409, detail="绑定的生产门禁评测已失效或不属于当前模型")
                latest_schema = conn.execute(
                    """SELECT schema_valid FROM model_inference_runs WHERE project_id = ? AND model_id = ? AND status = 'completed'
                       ORDER BY created_at DESC LIMIT 1""",
                    (selected_project_id, model["id"]),
                ).fetchone()
                if latest_schema and int(latest_schema["schema_valid"]) == 0:
                    raise HTTPException(status_code=409, detail="最近一次调用的返回Schema校验失败，不能批准生产发布")
                missing = [field for field in ["intended_use", "limitations"] if not model["model_card"].get(field)]
                if not model["artifact_uri"]:
                    missing.append("artifact_uri")
                if missing:
                    raise HTTPException(status_code=409, detail="发布前必须补齐：{}".format("、".join(missing)))
                approval_status, model_status, action = "已通过", "已发布", "approve_release"
            else:
                if not payload.note.strip():
                    raise HTTPException(status_code=422, detail="驳回时必须填写审批意见")
                approval_status, model_status, action = "已驳回", "评测通过", "reject_release"
            timestamp = now_iso()
            conn.execute(
                """UPDATE release_approvals SET status = ?, reviewer_id = ?, reviewer_name = ?, review_note = ?, reviewed_at = ?, updated_at = ? WHERE id = ?""",
                (approval_status, request.state.user["id"], request.state.user["name"], payload.note.strip(), timestamp, timestamp, approval_id),
            )
            conn.execute("UPDATE models SET status = ?, updated_at = ? WHERE id = ?", (model_status, timestamp, model["id"]))
            insert_user_notification(
                conn, selected_project_id, str(approval["requested_by_id"]), "审批",
                "生产发布审批{}".format("已通过" if payload.decision == "approve" else "已驳回"),
                "{} {}：{}".format(model["name"], model["version"], payload.note.strip() or "审批通过"),
                "信息" if payload.decision == "approve" else "中", "release_approval", approval_id, timestamp,
            )
            audit(conn, action, "release_approval", approval_id, {"model_id": model["id"], "from": "待审批", "to": model_status, "reviewer_id": request.state.user["id"], "note": payload.note.strip()})
            result = scoped_row_or_404(conn, "release_approvals", approval_id, selected_project_id)
            result["entity_status"] = model_status
        return result

    @api.delete("/api/models/{model_id}")
    def delete_model(model_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "models", model_id, project_id(request))
            references = model_reference_details(conn, project_id(request), model_id)
            if references:
                preview = "；".join("{} {} {}".format(item["kind"], item["name"], item["detail"]).strip() for item in references[:3])
                raise HTTPException(status_code=409, detail="模型版本仍被 {} 处引用，不能删除：{}".format(len(references), preview))
            if current["status"] in ["生产中", "已发布", "灰度中"]:
                raise HTTPException(status_code=409, detail="生产或灰度版本必须先弃用")
            deleted_at = now_iso()
            conn.execute("UPDATE models SET deleted_at = ?, status = '已归档', updated_at = ? WHERE id = ?", (deleted_at, deleted_at, model_id))
            audit(conn, "soft_delete", "model", model_id)
        return {"deleted": True, "id": model_id, "deleted_at": deleted_at}

    @api.get("/api/training-services")
    def list_training_services(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                """SELECT id,project_id,name,provider,endpoint,status,config_json,last_tested_at,latency_ms,last_error,updated_at
                   FROM integrations WHERE project_id = ? AND kind = '训练编排' ORDER BY name""",
                (project_id(request),),
            ).fetchall())
        for item in rows:
            parse_json_fields(item, ["config_json"])
            item["config"] = item.pop("config_json") or {}
        return {"items": rows, "total": len(rows)}

    @api.get("/api/training-environments")
    def list_training_environments(request: Request) -> Dict[str, Any]:
        items = api.state.training_environments.inspect()
        return {"items": items, "total": len(items)}

    @api.post("/api/training-environments/{environment_id}/check")
    def check_training_environment(environment_id: str, request: Request) -> Dict[str, Any]:
        items = api.state.training_environments.inspect(environment_id, force=True)
        if not items:
            raise HTTPException(status_code=404, detail="训练环境不存在")
        return items[0]

    @api.get("/api/training-jobs")
    def list_training_jobs(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM training_jobs WHERE project_id = ? ORDER BY created_at DESC", (project_id(request),)).fetchall())
        return {"items": [attach_training_runtime(parse_training(item)) for item in items], "total": len(items)}

    def attach_training_runtime(item: Dict[str, Any]) -> Dict[str, Any]:
        if not item.get("integration_id"):
            item.update(api.state.local_training_manager.runtime_snapshot(item))
        else:
            item.setdefault("phase", "")
            item.setdefault("checkpoint", {"available": False, "resume_available": False})
            item.setdefault("sample_predictions", [])
        return item

    @api.post("/api/training-jobs", status_code=201)
    def create_training_job(payload: TrainingJobCreate, request: Request) -> Dict[str, Any]:
        guard_storage_write(request, "training")
        entity_id = make_id("EXP")
        timestamp = now_iso()
        values = payload.model_dump()
        selected_project_id = project_id(request)
        if not values["model_id"] or not values["dataset_id"]:
            raise HTTPException(status_code=422, detail="训练任务必须绑定可追踪的基础模型版本和数据集版本")
        if values["integration_id"] and values["environment_id"]:
            raise HTTPException(status_code=422, detail="训练编排服务与本地训练环境只能选择一个")
        with connection(db(request)) as conn:
            model_name = values["model"]
            dataset_name = values["dataset"]
            executor = "本地队列"
            model = parse_model(scoped_row_or_404(conn, "models", values["model_id"], selected_project_id))
            model_name = "{} {}".format(model["name"], model["version"])
            dataset = parse_dataset(scoped_row_or_404(conn, "datasets", values["dataset_id"], selected_project_id))
            dataset_name = "{} v{}".format(dataset["name"], dataset["version"])
            training_config = dict(values["config"])
            if values["integration_id"]:
                integration = scoped_row_or_404(conn, "integrations", values["integration_id"], selected_project_id)
                if integration["kind"] != "训练编排":
                    raise HTTPException(status_code=422, detail="请选择训练编排类型的接入")
                executor = integration["provider"]
            elif not values["environment_id"]:
                raise HTTPException(status_code=422, detail="本地训练任务必须选择训练环境")
            if values["environment_id"]:
                environment = next((item for item in api.state.training_environments.catalog() if item["id"] == values["environment_id"]), None)
                if not environment:
                    raise HTTPException(status_code=422, detail="训练环境不存在")
                requested_trainer = str(training_config.get("trainer") or environment["kind"]).strip().lower()
                if requested_trainer != environment["kind"]:
                    raise HTTPException(status_code=422, detail="训练模板与所选环境不匹配")
                contract_issues = local_training_contract_issues(requested_trainer, model, dataset)
                if contract_issues:
                    raise HTTPException(status_code=422, detail="；".join(contract_issues))
                training_config["environment_id"] = values["environment_id"]
                training_config["trainer"] = environment["kind"]
                executor = environment["name"]
            conn.execute(
                """INSERT INTO training_jobs
                   (id,project_id,name,model,dataset,progress,gpu,duration,status,config_json,model_id,dataset_id,integration_id,executor,external_id,run_url,metrics_json,artifacts_json,error,created_by,started_at,completed_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,0,?,'—','排队中',?,?,?,?,?,'','','{}','[]','',?,NULL,NULL,?,?)""",
                (entity_id, selected_project_id, values["name"], model_name, dataset_name, values["gpu"], json.dumps(training_config, ensure_ascii=False), values["model_id"], values["dataset_id"], values["integration_id"], executor, request.state.user["name"], timestamp, timestamp),
            )
            audit(conn, "create", "training_job", entity_id, {**values, "executor": executor})
            item = scoped_row_or_404(conn, "training_jobs", entity_id, selected_project_id)
        return attach_training_runtime(parse_training(item))

    @api.post("/api/training-jobs/{job_id}/actions")
    def training_job_action(job_id: str, payload: JobAction, request: Request) -> Dict[str, Any]:
        if payload.action not in {"start", "resume", "stop", "complete", "retry"}:
            raise HTTPException(status_code=400, detail="不支持的训练任务动作")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            job = parse_training(scoped_row_or_404(conn, "training_jobs", job_id, selected_project_id))
            integration = None
            secret = None
            model = parse_model(scoped_row_or_404(conn, "models", job["model_id"], selected_project_id)) if job["model_id"] else None
            dataset = parse_dataset(scoped_row_or_404(conn, "datasets", job["dataset_id"], selected_project_id)) if job["dataset_id"] else None
            if job["integration_id"]:
                integration = scoped_row_or_404(conn, "integrations", job["integration_id"], selected_project_id)
                parse_json_fields(integration, ["config_json"])
                integration["config"] = integration.pop("config_json") or {}
                secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None

        if payload.action in {"start", "resume"}:
            resuming = payload.action == "resume"
            guard_storage_write(request, "training")
            if resuming and job["status"] not in {"已停止", "失败", "已暂停"}:
                raise HTTPException(status_code=409, detail="只有已停止、失败或暂停的任务才能从检查点继续")
            if not resuming and job["status"] in ["训练中", "已完成"]:
                raise HTTPException(status_code=409, detail="当前训练任务不能重复启动")
            if not job.get("dataset_id"):
                raise HTTPException(status_code=422, detail="训练任务没有绑定可追踪的数据集版本")
            with connection(db(request)) as conn:
                dataset_row = scoped_row_or_404(conn, "datasets", str(job["dataset_id"]), selected_project_id)
                if not integration:
                    environment_id = str((job.get("config") or {}).get("environment_id", ""))
                    environment = next((item for item in api.state.training_environments.catalog() if item["id"] == environment_id), None)
                    if not environment:
                        raise HTTPException(status_code=422, detail="训练任务绑定的本地环境不存在")
                    trainer = str((job.get("config") or {}).get("trainer", "")).strip().lower()
                    if trainer != environment["kind"]:
                        raise HTTPException(status_code=422, detail="训练模板与所选环境不匹配")
                    contract_issues = local_training_contract_issues(trainer, model or {}, parse_dataset(dict(dataset_row)))
                    if contract_issues:
                        audit(conn, "start_blocked", "training_job", job_id, {"contract_issues": contract_issues})
                        raise HTTPException(status_code=422, detail="训练契约不匹配：{}".format("；".join(contract_issues)))
                preflight = dataset_preflight_report(
                    conn,
                    Path(request.app.state.storage_root),
                    dataset_row,
                    selected_project_id,
                )
                if preflight["blocking_issues"]:
                    audit(conn, "start_blocked", "training_job", job_id, {"data_preflight": preflight})
                    raise HTTPException(
                        status_code=422,
                        detail="训练数据体检未通过：{}".format("；".join(preflight["blocking_issues"][:4])),
                    )
                training_config = dict(job.get("config") or {})
                if str(training_config.get("recipe", "")) != "quick":
                    split_counts = preflight.get("split_counts") if isinstance(preflight.get("split_counts"), dict) else {}
                    if not split_counts.get("train") or not (split_counts.get("val") or split_counts.get("validation")):
                        detail = "标准训练必须同时准备 train 与 val/validation 分组"
                        audit(conn, "start_blocked", "training_job", job_id, {"split_counts": split_counts, "detail": detail})
                        raise HTTPException(status_code=422, detail=detail)
                training_config["data_preflight"] = preflight
                if resuming:
                    if integration:
                        checkpoint_artifact = next((
                            artifact for artifact in reversed(job.get("artifacts") or [])
                            if isinstance(artifact, dict) and any(token in str(artifact.get("name", "")).lower() for token in ("checkpoint", "last", "resume"))
                        ), None)
                        checkpoint_uri = ""
                        if checkpoint_artifact:
                            checkpoint_uri = str(checkpoint_artifact.get("uri", "") or (checkpoint_artifact.get("s3") or {}).get("key", ""))
                        if not checkpoint_uri:
                            raise HTTPException(status_code=409, detail="外部训练任务没有返回可恢复检查点；请先在训练编排服务输出 checkpoint 或 last 产物")
                        resume_checkpoint = {"available": True, "name": str(checkpoint_artifact.get("name", "checkpoint")), "uri": checkpoint_uri}
                    else:
                        resume_checkpoint = api.state.local_training_manager.runtime_snapshot(job).get("checkpoint", {})
                        if not resume_checkpoint.get("resume_available"):
                            raise HTTPException(status_code=409, detail="当前任务没有可恢复检查点，请选择从头重新训练")
                    training_config["resume_count"] = int(training_config.get("resume_count", 0) or 0) + 1
                    training_config["resume_checkpoint"] = resume_checkpoint
                conn.execute(
                    "UPDATE training_jobs SET config_json = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                    (json.dumps(training_config, ensure_ascii=False), now_iso(), job_id, selected_project_id),
                )
                job["config"] = training_config
            try:
                outcome = api.state.training_executor.submit(integration, job, model, dataset, secret) if integration else api.state.local_training_manager.submit(job, model, dataset, resume=resuming)
            except (TrainingExecutionError, LocalTrainingError) as exc:
                error = str(exc)[:500]
                with connection(db(request)) as conn:
                    conn.execute("UPDATE training_jobs SET status = '失败', error = ?, updated_at = ? WHERE id = ?", (error, now_iso(), job_id))
                    audit(conn, "resume_failed" if resuming else "start_failed", "training_job", job_id, {"error": error})
                raise HTTPException(status_code=502, detail=error)
            timestamp = now_iso()
            with connection(db(request)) as conn:
                if resuming:
                    conn.execute(
                        """UPDATE training_jobs SET status = ?, executor = ?, external_id = ?, run_url = ?, error = '', started_at = COALESCE(started_at, ?), completed_at = NULL, updated_at = ? WHERE id = ?""",
                        (outcome["status"], outcome["executor"], outcome["external_id"], outcome["run_url"], timestamp, timestamp, job_id),
                    )
                else:
                    conn.execute(
                        """UPDATE training_jobs SET status = ?, progress = 0, executor = ?, external_id = ?, run_url = ?, error = '', started_at = ?, completed_at = NULL, updated_at = ? WHERE id = ?""",
                        (outcome["status"], outcome["executor"], outcome["external_id"], outcome["run_url"], timestamp, timestamp, job_id),
                    )
                audit(conn, "resume" if resuming else "start", "training_job", job_id, {"executor": outcome["executor"], "external_id": outcome["external_id"], "resumed_from": outcome.get("resumed_from", "")})
                item = scoped_row_or_404(conn, "training_jobs", job_id, selected_project_id)
            return attach_training_runtime(parse_training(item))

        if payload.action == "stop" and integration and job["external_id"]:
            try:
                api.state.training_executor.cancel(integration, job["external_id"], secret)
            except TrainingExecutionError as exc:
                raise HTTPException(status_code=502, detail=str(exc))
        elif payload.action == "stop" and not integration:
            if not api.state.local_training_manager.cancel(job_id):
                for _ in range(20):
                    time.sleep(0.05)
                    with connection(db(request)) as conn:
                        current = parse_training(scoped_row_or_404(conn, "training_jobs", job_id, selected_project_id))
                    if current["status"] != "训练中":
                        return attach_training_runtime(current)
                raise HTTPException(status_code=409, detail="训练进程已结束，后台正在汇总最终状态，请刷新后重试")

        state_by_action = {"start": ("训练中", 1), "stop": ("已停止", None), "complete": ("已完成", 100), "retry": ("排队中", 0)}
        status, progress = state_by_action[payload.action]
        timestamp = now_iso()
        with connection(db(request)) as conn:
            if payload.action == "retry":
                conn.execute("UPDATE training_jobs SET status = ?, progress = 0, external_id = '', run_url = '', metrics_json = '{}', artifacts_json = '[]', error = '', started_at = NULL, completed_at = NULL, updated_at = ? WHERE id = ?", (status, timestamp, job_id))
            elif progress is None:
                conn.execute("UPDATE training_jobs SET status = ?, completed_at = ?, updated_at = ? WHERE id = ?", (status, timestamp, timestamp, job_id))
            else:
                conn.execute("UPDATE training_jobs SET status = ?, progress = ?, started_at = COALESCE(started_at, ?), completed_at = CASE WHEN ? = '已完成' THEN ? ELSE completed_at END, updated_at = ? WHERE id = ?", (status, progress, timestamp, status, timestamp, timestamp, job_id))
            audit(conn, payload.action, "training_job", job_id)
            item = scoped_row_or_404(conn, "training_jobs", job_id, selected_project_id)
        return attach_training_runtime(parse_training(item))

    @api.post("/api/training-jobs/{job_id}/sync")
    def sync_training_job(job_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            job = parse_training(scoped_row_or_404(conn, "training_jobs", job_id, selected_project_id))
            if not job["integration_id"]:
                if not job["external_id"]:
                    raise HTTPException(status_code=409, detail="本地训练任务尚未启动")
                return attach_training_runtime(job)
            if not job["external_id"]:
                raise HTTPException(status_code=409, detail="训练任务没有可同步的外部运行")
            integration = scoped_row_or_404(conn, "integrations", job["integration_id"], selected_project_id)
            parse_json_fields(integration, ["config_json"])
            integration["config"] = integration.pop("config_json") or {}
            secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None
        try:
            outcome = api.state.training_executor.sync(integration, job["external_id"], secret)
        except TrainingExecutionError as exc:
            error = str(exc)[:500]
            with connection(db(request)) as conn:
                conn.execute("UPDATE training_jobs SET error = ?, updated_at = ? WHERE id = ?", (error, now_iso(), job_id))
                audit(conn, "sync_failed", "training_job", job_id, {"error": error})
            raise HTTPException(status_code=502, detail=error)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                """UPDATE training_jobs SET status = ?, progress = ?, duration = ?, metrics_json = ?, artifacts_json = ?, error = ?, started_at = COALESCE(?, started_at), completed_at = COALESCE(?, completed_at), updated_at = ? WHERE id = ?""",
                (outcome["status"], outcome["progress"], outcome["duration"], json.dumps(outcome["metrics"], ensure_ascii=False), json.dumps(outcome["artifacts"], ensure_ascii=False), outcome["error"][:500], outcome.get("started_at"), outcome.get("completed_at"), timestamp, job_id),
            )
            audit(conn, "sync", "training_job", job_id, {"status": outcome["status"], "progress": outcome["progress"], "metrics": list(outcome["metrics"].keys()), "artifacts": len(outcome["artifacts"])})
            item = scoped_row_or_404(conn, "training_jobs", job_id, selected_project_id)
        return attach_training_runtime(parse_training(item))

    @api.get("/api/training-jobs/{job_id}/logs")
    def training_job_logs(job_id: str, request: Request, tail: int = Query(default=400, ge=20, le=5000)) -> Response:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "training_jobs", job_id, project_id(request))
        path = api.state.local_training_manager.log_path(job_id)
        if not path.is_file():
            return Response(content="训练日志尚未生成", media_type="text/plain; charset=utf-8")
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return Response(content="\n".join(lines[-tail:]), media_type="text/plain; charset=utf-8")

    @api.get("/api/training-jobs/{job_id}/previews/{preview_id}")
    def training_job_preview(job_id: str, preview_id: str, request: Request, kind: str = Query(default="annotated")) -> FileResponse:
        if kind not in {"source", "annotated"}:
            raise HTTPException(status_code=422, detail="训练预览仅支持 source 或 annotated")
        with connection(db(request)) as conn:
            job = parse_training(scoped_row_or_404(conn, "training_jobs", job_id, project_id(request)))
        if job.get("integration_id"):
            raise HTTPException(status_code=404, detail="外部训练预览应由编排服务提供")
        try:
            target = api.state.local_training_manager.resolve_preview(job_id, preview_id, kind)
        except LocalTrainingError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(target)

    @api.post("/api/training-jobs/{job_id}/register-model", status_code=201)
    def register_training_model(job_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            job = parse_training(scoped_row_or_404(conn, "training_jobs", job_id, selected_project_id))
            if job["status"] != "已完成":
                raise HTTPException(status_code=409, detail="只有已完成的训练任务才能登记模型产物")
            existing = None
            for candidate_row in conn.execute(
                "SELECT * FROM models WHERE project_id = ? AND deleted_at IS NULL",
                (selected_project_id,),
            ).fetchall():
                candidate = parse_model(dict(candidate_row))
                if str((candidate.get("lineage") or {}).get("training_job_id", "")) == job_id:
                    existing = candidate
                    break
            if existing:
                return existing
            base = parse_model(scoped_row_or_404(conn, "models", job["model_id"], selected_project_id))

        config = job.get("config") if isinstance(job.get("config"), dict) else {}
        trainer = str(config.get("trainer", ""))
        artifacts = job.get("artifacts") if isinstance(job.get("artifacts"), list) else []
        preferred_names = ["best.pt", "last.pt"] if trainer == "yolo" else ["adapter_model.safetensors"]
        artifact = next((item for name in preferred_names for item in artifacts if str(item.get("name", "")) == name), None)
        if not artifact:
            raise HTTPException(status_code=422, detail="训练结果中没有可登记的主模型产物")
        raw_uri = str(artifact.get("uri", "")).strip()
        target = Path(raw_uri).resolve()
        run_root = (Path(request.app.state.storage_root) / "training_runs" / job_id).resolve()
        try:
            target.relative_to(run_root)
        except ValueError:
            raise HTTPException(status_code=422, detail="训练产物路径不在当前任务目录内")
        if not target.is_file():
            raise HTTPException(status_code=422, detail="训练主模型产物文件不存在")

        artifact_uri = str(target if trainer == "yolo" else target.parent)
        runtime = dict(base.get("runtime") if isinstance(base.get("runtime"), dict) else {})
        if trainer == "yolo":
            runtime.update({
                "executor": "pytorch-package", "runnable": True,
                "class_names": config.get("class_names", []),
            })
            model_format = "PT"
        elif trainer == "multimodal":
            runtime.update({
                "executor": "transformers_lora", "runnable": True,
                "base_model": str(config.get("base_model", "")),
                "adapter_uri": artifact_uri,
                "default_prompt": str(config.get("prompt", "")),
            })
            model_format = "Transformers LoRA"
        else:
            raise HTTPException(status_code=422, detail="当前训练类型不支持登记模型产物")

        entity_id = make_id("MODEL")
        timestamp = now_iso()
        version = "train-{}".format(job_id.rsplit("-", 1)[-1].lower())
        metadata = dict(base.get("metadata") if isinstance(base.get("metadata"), dict) else {})
        metadata.update({"training_job_id": job_id, "training_recipe": config.get("recipe", "custom"), "quality_state": "待独立评测"})
        model_card = dict(base.get("model_card") if isinstance(base.get("model_card"), dict) else {})
        model_card.update({
            "summary": "由训练任务 {} 生成；训练完成仅代表产物生成，尚未通过独立评测。".format(job["name"]),
            "training_job_id": job_id,
            "training_dataset_id": job["dataset_id"],
        })
        lineage = dict(base.get("lineage") if isinstance(base.get("lineage"), dict) else {})
        lineage.update({"training_job_id": job_id, "base_model_id": job["model_id"], "dataset_id": job["dataset_id"]})
        try:
            with connection(db(request)) as conn:
                conn.execute(
                    """INSERT INTO models (id,project_id,family_id,name,type,version,format,score,latency_ms,references_count,status,artifact_uri,owner,metadata_json,model_card_json,input_schema_json,output_schema_json,runtime_json,lineage_json,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (entity_id, selected_project_id, base["family_id"], base["name"], base["type"], version, model_format, 0, 0, 0, "待评测", artifact_uri, base["owner"], json.dumps(metadata, ensure_ascii=False), json.dumps(model_card, ensure_ascii=False), json.dumps(base.get("input_schema", {}), ensure_ascii=False), json.dumps(base.get("output_schema", {}), ensure_ascii=False), json.dumps(runtime, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False), timestamp, timestamp),
                )
                conn.execute("UPDATE model_families SET updated_at = ? WHERE id = ?", (timestamp, base["family_id"]))
                audit(conn, "register_training_artifact", "model", entity_id, {"training_job_id": job_id, "dataset_id": job["dataset_id"], "artifact_uri": artifact_uri})
                item = scoped_row_or_404(conn, "models", entity_id, selected_project_id)
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="该训练任务对应的模型版本已存在")
        return parse_model(item)

    @api.delete("/api/training-jobs/{job_id}")
    def delete_training_job(job_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            item = scoped_row_or_404(conn, "training_jobs", job_id, selected_project_id)
            if item["status"] in {"训练中", "排队中"}:
                raise HTTPException(status_code=409, detail="运行中或排队中的训练任务不能删除，请先停止任务")
            registered_models = []
            for candidate_row in conn.execute(
                "SELECT * FROM models WHERE project_id = ? AND deleted_at IS NULL",
                (selected_project_id,),
            ).fetchall():
                candidate = parse_model(dict(candidate_row))
                if str((candidate.get("lineage") or {}).get("training_job_id", "")) == job_id:
                    registered_models.append("{} {}".format(candidate["name"], candidate["version"]))
            if registered_models:
                raise HTTPException(status_code=409, detail="训练产物已登记为模型 {}，删除任务会破坏模型文件，已阻止删除".format("、".join(registered_models)))
            conn.execute("DELETE FROM training_jobs WHERE id = ? AND project_id = ?", (job_id, selected_project_id))
            audit(conn, "delete", "training_job", job_id)
        shutil.rmtree(Path(api.state.storage_root) / "training_runs" / job_id, ignore_errors=True)
        return {"deleted": True, "id": job_id}

    @api.get("/api/workflows")
    def list_workflows(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM workflows WHERE project_id = ? ORDER BY updated_at DESC", (project_id(request),)).fetchall())
        return {"items": [parse_workflow(item) for item in items], "total": len(items)}

    @api.post("/api/workflows", status_code=201)
    def create_workflow(payload: WorkflowCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("WF")
        timestamp = now_iso()
        definition = payload.definition if isinstance(payload.definition, dict) else {"nodes": [], "edges": []}
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO workflows (id,project_id,name,draft_version,published_version,status,definition_json,created_at,updated_at)
                   VALUES (?,?,?,1,0,'草稿',?,?,?)""",
                (entity_id, project_id(request), payload.name.strip(), json.dumps(definition, ensure_ascii=False), timestamp, timestamp),
            )
            audit(conn, "create", "workflow", entity_id, {"name": payload.name, "node_count": len(definition.get("nodes", [])) if isinstance(definition.get("nodes"), list) else 0})
            item = scoped_row_or_404(conn, "workflows", entity_id, project_id(request))
        return parse_workflow(item)

    @api.get("/api/workflows/{workflow_id}")
    def get_workflow(workflow_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            item = scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
        return parse_workflow(item)

    @api.get("/api/workflows/{workflow_id}/versions")
    def list_workflow_versions(workflow_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM workflow_versions WHERE workflow_id = ? AND project_id = ? ORDER BY version DESC",
                (workflow_id, project_id(request)),
            ).fetchall())
        for item in rows:
            parse_json_fields(item, ["definition_json", "validation_json"])
            item["definition"] = item.pop("definition_json") or {}
            item["validation"] = item.pop("validation_json") or {}
        return {"items": rows, "total": len(rows)}

    @api.get("/api/workflows/{workflow_id}/versions/{version}")
    def get_workflow_version(workflow_id: str, version: int, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
            row = conn.execute(
                "SELECT * FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ?",
                (workflow_id, project_id(request), version),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="工作流版本不存在")
        item = dict(row)
        parse_json_fields(item, ["definition_json", "validation_json"])
        item["definition"] = item.pop("definition_json") or {}
        item["validation"] = item.pop("validation_json") or {}
        return item

    @api.get("/api/workflows/{workflow_id}/test-cases")
    def list_workflow_test_cases(workflow_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, selected_project_id)
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM workflow_test_cases WHERE workflow_id = ? AND project_id = ? ORDER BY updated_at DESC",
                (workflow_id, selected_project_id),
            ).fetchall())
        return {"items": [parse_workflow_test_case(item) for item in rows], "total": len(rows)}

    def validated_workflow_test_case(
        conn: sqlite3.Connection,
        workflow_id: str,
        selected_project_id: str,
        payload: WorkflowTestCasePayload,
    ) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
        mode = payload.mode.strip()
        if mode not in {"replay", "dry_run"}:
            raise HTTPException(status_code=422, detail="测试用例仅支持真实视频回放或控制面模拟")
        input_payload = dict(payload.input or {})
        expected = dict(payload.expected or {})
        if len(json.dumps(input_payload, ensure_ascii=False)) > 65536 or len(json.dumps(expected, ensure_ascii=False)) > 32768:
            raise HTTPException(status_code=422, detail="测试用例参数过大，请只保存可复用的运行参数和断言")
        if mode == "replay":
            camera_id = str(input_payload.get("camera_id", "")).strip()
            if not camera_id:
                raise HTTPException(status_code=422, detail="真实视频回放测试用例必须绑定视频点位")
            scoped_row_or_404(conn, "cameras", camera_id, selected_project_id)
            input_payload["camera_id"] = camera_id
            input_payload["observation_seconds"] = max(1, min(300, int(input_payload.get("observation_seconds", 10) or 10)))
            input_payload["persist_events"] = bool(input_payload.get("persist_events", False))
        else:
            input_payload["frame_count"] = max(1, min(100000, int(input_payload.get("frame_count", 300) or 300)))
            input_payload["candidate_events"] = max(0, min(10000, int(input_payload.get("candidate_events", 3) or 0)))
        expected["require_success"] = bool(expected.get("require_success", True))
        expected["min_candidate_events"] = max(0, int(expected.get("min_candidate_events", 0) or 0))
        return mode, input_payload, expected

    @api.post("/api/workflows/{workflow_id}/test-cases", status_code=201)
    def create_workflow_test_case(workflow_id: str, payload: WorkflowTestCasePayload, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        timestamp = now_iso()
        entity_id = make_id("WFTC")
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, selected_project_id)
            mode, input_payload, expected = validated_workflow_test_case(conn, workflow_id, selected_project_id, payload)
            try:
                conn.execute(
                    """INSERT INTO workflow_test_cases
                       (id,project_id,workflow_id,name,mode,input_json,expected_json,created_by,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (entity_id, selected_project_id, workflow_id, payload.name.strip(), mode,
                     json.dumps(input_payload, ensure_ascii=False), json.dumps(expected, ensure_ascii=False),
                     request.state.user["name"], timestamp, timestamp),
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=409, detail="同一工作流内测试用例名称不能重复") from exc
            audit(conn, "create", "workflow_test_case", entity_id, {"workflow_id": workflow_id, "mode": mode})
            item = dict(conn.execute("SELECT * FROM workflow_test_cases WHERE id = ?", (entity_id,)).fetchone())
        return parse_workflow_test_case(item)

    @api.put("/api/workflows/{workflow_id}/test-cases/{case_id}")
    def update_workflow_test_case(workflow_id: str, case_id: str, payload: WorkflowTestCasePayload, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, selected_project_id)
            current = conn.execute(
                "SELECT * FROM workflow_test_cases WHERE id = ? AND workflow_id = ? AND project_id = ?",
                (case_id, workflow_id, selected_project_id),
            ).fetchone()
            if not current:
                raise HTTPException(status_code=404, detail="工作流测试用例不存在")
            mode, input_payload, expected = validated_workflow_test_case(conn, workflow_id, selected_project_id, payload)
            try:
                conn.execute(
                    """UPDATE workflow_test_cases SET name = ?, mode = ?, input_json = ?, expected_json = ?, updated_at = ?
                       WHERE id = ? AND workflow_id = ? AND project_id = ?""",
                    (payload.name.strip(), mode, json.dumps(input_payload, ensure_ascii=False),
                     json.dumps(expected, ensure_ascii=False), now_iso(), case_id, workflow_id, selected_project_id),
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=409, detail="同一工作流内测试用例名称不能重复") from exc
            audit(conn, "update", "workflow_test_case", case_id, {"workflow_id": workflow_id, "mode": mode})
            item = dict(conn.execute("SELECT * FROM workflow_test_cases WHERE id = ?", (case_id,)).fetchone())
        return parse_workflow_test_case(item)

    @api.delete("/api/workflows/{workflow_id}/test-cases/{case_id}")
    def delete_workflow_test_case(workflow_id: str, case_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, selected_project_id)
            current = conn.execute(
                "SELECT id FROM workflow_test_cases WHERE id = ? AND workflow_id = ? AND project_id = ?",
                (case_id, workflow_id, selected_project_id),
            ).fetchone()
            if not current:
                raise HTTPException(status_code=404, detail="工作流测试用例不存在")
            conn.execute("DELETE FROM workflow_test_cases WHERE id = ?", (case_id,))
            audit(conn, "delete", "workflow_test_case", case_id, {"workflow_id": workflow_id})
        return {"deleted": True, "id": case_id}

    @api.put("/api/workflows/{workflow_id}")
    def save_workflow(workflow_id: str, payload: WorkflowSave, request: Request) -> Dict[str, Any]:
        validation = validate_workflow_definition(payload.definition)
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
            name = payload.name or current["name"]
            canonical_definition = json.dumps(payload.definition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            try:
                current_definition = json.dumps(json.loads(current["definition_json"] or "{}"), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError, json.JSONDecodeError):
                current_definition = ""
            changed = name != current["name"] or canonical_definition != current_definition
            if changed:
                conn.execute("UPDATE workflows SET name = ?, definition_json = ?, status = '草稿', updated_at = ? WHERE id = ?", (name, json.dumps(payload.definition, ensure_ascii=False), now_iso(), workflow_id))
                audit(conn, "save", "workflow", workflow_id, {"node_count": validation["node_count"], "valid": validation["valid"], "error_count": len(validation["errors"])})
            item = scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
        result = parse_workflow(item)
        result["validation"] = validation
        result["changed"] = changed
        return result

    @api.delete("/api/workflows/{workflow_id}")
    def delete_workflow(workflow_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
            deployment_references = int(conn.execute(
                "SELECT COUNT(*) FROM deployments WHERE project_id = ? AND workflow_id = ?",
                (project_id(request), workflow_id),
            ).fetchone()[0])
            if deployment_references:
                raise HTTPException(status_code=409, detail="工作流已被部署引用，请先下线并删除关联部署")
            task_references = int(conn.execute(
                "SELECT COUNT(*) FROM alarm_tasks WHERE project_id = ? AND workflow_id = ?",
                (project_id(request), workflow_id),
            ).fetchone()[0])
            if task_references:
                raise HTTPException(status_code=409, detail="工作流已被 {} 个告警任务引用，请先迁移或删除关联任务".format(task_references))
            run_ids = [row[0] for row in conn.execute("SELECT id FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)).fetchall()]
            for run_id in run_ids:
                conn.execute("DELETE FROM workflow_run_nodes WHERE run_id = ?", (run_id,))
            conn.execute("DELETE FROM workflow_runs WHERE workflow_id = ?", (workflow_id,))
            conn.execute("DELETE FROM workflow_test_cases WHERE workflow_id = ?", (workflow_id,))
            conn.execute("DELETE FROM workflow_versions WHERE workflow_id = ?", (workflow_id,))
            conn.execute("DELETE FROM workflows WHERE id = ?", (workflow_id,))
            audit(conn, "delete", "workflow", workflow_id)
        return {"deleted": True, "id": workflow_id}

    @api.post("/api/workflows/{workflow_id}/validate")
    def validate_workflow(workflow_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = parse_workflow(scoped_row_or_404(conn, "workflows", workflow_id, project_id(request)))
            validation = validate_workflow_definition(current["definition"])
            audit(conn, "validate", "workflow", workflow_id, {"valid": validation["valid"], "error_count": len(validation["errors"]), "warning_count": len(validation["warnings"])})
        return validation

    @api.post("/api/workflows/{workflow_id}/publish")
    def publish_workflow(workflow_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = parse_workflow(scoped_row_or_404(conn, "workflows", workflow_id, project_id(request)))
            if current["status"] == "已发布":
                raise HTTPException(status_code=409, detail="当前草稿没有变更，无需重复发布")
            validation = validate_workflow_definition(current["definition"])
            if not validation["valid"]:
                raise HTTPException(status_code=409, detail="发布校验失败：{}".format("；".join(error["message"] for error in validation["errors"][:3])))
            published = int(current["draft_version"])
            timestamp = now_iso()
            conn.execute(
                """INSERT INTO workflow_versions (workflow_id,project_id,version,status,definition_json,validation_json,source_version,created_by,created_at,published_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (workflow_id, project_id(request), published, "已发布", json.dumps(current["definition"], ensure_ascii=False), json.dumps(validation, ensure_ascii=False), None, request.state.user["name"], timestamp, timestamp),
            )
            conn.execute("UPDATE workflows SET published_version = ?, draft_version = ?, status = '已发布', updated_at = ? WHERE id = ?", (published, published + 1, timestamp, workflow_id))
            audit(conn, "publish", "workflow", workflow_id, {"version": published, "validation": {"warnings": len(validation["warnings"])}})
            item = scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
        return parse_workflow(item)

    @api.post("/api/workflows/{workflow_id}/rollback")
    def rollback_workflow(workflow_id: str, payload: WorkflowRollback, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = parse_workflow(scoped_row_or_404(conn, "workflows", workflow_id, project_id(request)))
            source = conn.execute(
                "SELECT * FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ?",
                (workflow_id, project_id(request), payload.version),
            ).fetchone()
            if not source:
                raise HTTPException(status_code=404, detail="回滚目标版本不存在")
            definition = json.loads(source["definition_json"])
            validation = validate_workflow_definition(definition)
            if not validation["valid"]:
                raise HTTPException(status_code=409, detail="历史版本未通过当前校验规则，不能回滚")
            restored_version = int(current["draft_version"])
            timestamp = now_iso()
            conn.execute(
                """INSERT INTO workflow_versions (workflow_id,project_id,version,status,definition_json,validation_json,source_version,created_by,created_at,published_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (workflow_id, project_id(request), restored_version, "已发布", json.dumps(definition, ensure_ascii=False), json.dumps(validation, ensure_ascii=False), payload.version, request.state.user["name"], timestamp, timestamp),
            )
            conn.execute(
                """UPDATE workflows SET definition_json = ?, published_version = ?, draft_version = ?, status = '已发布', updated_at = ? WHERE id = ?""",
                (json.dumps(definition, ensure_ascii=False), restored_version, restored_version + 1, timestamp, workflow_id),
            )
            audit(conn, "rollback", "workflow", workflow_id, {"from_version": current["published_version"], "source_version": payload.version, "restored_as": restored_version})
            item = scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
        result = parse_workflow(item)
        result["rolled_back_from"] = payload.version
        return result

    @api.post("/api/workflows/{workflow_id}/runs", status_code=201)
    def run_workflow(workflow_id: str, request: Request, payload: Optional[WorkflowRunRequest] = None) -> Dict[str, Any]:
        run_id = make_id("WFRUN")
        run_payload = payload or WorkflowRunRequest()
        if run_payload.mode not in ["dry_run", "replay"]:
            raise HTTPException(status_code=422, detail="当前控制面仅接受 dry_run 或 replay；真实流运行请先创建部署")
        artifact_storage_snapshot = guard_storage_write(request, "alarm_evidence", essential=True)
        storage_state = str(artifact_storage_snapshot.get("state", "healthy"))
        artifact_limit_per_node = 1 if run_payload.mode == "replay" and storage_state in {"severe", "critical"} else 4
        selected_project_id = project_id(request)
        source: Dict[str, Any] = {}
        models: Dict[str, Dict[str, Any]] = {}
        gateway_playback: Optional[Dict[str, Any]] = None
        reused_gateway_playback = False
        workflow_playback_session_id = ""
        with connection(db(request)) as conn:
            current = parse_workflow(scoped_row_or_404(conn, "workflows", workflow_id, selected_project_id))
            use_draft = bool(run_payload.input.get("use_draft", False))
            requested_version = int(run_payload.input.get("workflow_version", 0) or 0)
            task_id = str(run_payload.input.get("task_id", "")).strip()
            idempotency_key = str(run_payload.input.get("idempotency_key", "")).strip()[:160]
            task_trigger = str(run_payload.input.get("task_trigger", "")).strip()[:32]
            retry_group_key = str(run_payload.input.get("retry_group_key", "")).strip()[:120]
            attempt_number = max(1, min(6, int(run_payload.input.get("attempt_number", 1) or 1)))
            attempt_limit = max(attempt_number, min(6, int(run_payload.input.get("attempt_limit", 1) or 1)))
            is_final_attempt = 1 if bool(run_payload.input.get("is_final_attempt", True)) else 0
            if task_id and (use_draft or requested_version < 1):
                raise HTTPException(status_code=409, detail="生产告警任务必须绑定已发布的不可变工作流版本")
            if task_id and idempotency_key:
                existing_run = conn.execute(
                    """SELECT * FROM workflow_runs WHERE project_id = ? AND task_id = ? AND idempotency_key = ?
                       ORDER BY started_at DESC LIMIT 1""",
                    (selected_project_id, task_id, idempotency_key),
                ).fetchone()
                if existing_run:
                    return parse_workflow_run(dict(existing_run))
            if requested_version > 0:
                version_row = conn.execute(
                    "SELECT definition_json FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ? AND status = '已发布'",
                    (workflow_id, selected_project_id, requested_version),
                ).fetchone()
                if not version_row:
                    raise HTTPException(status_code=409, detail="工作流发布版本 v{} 不存在，任务已阻断".format(requested_version))
                version = requested_version
                definition = json.loads(version_row["definition_json"])
                use_draft = False
            elif use_draft or int(current.get("published_version", 0) or 0) < 1:
                version = int(current["draft_version"])
                definition = current["definition"]
                use_draft = True
            else:
                version = int(current["published_version"])
                version_row = conn.execute(
                    "SELECT definition_json FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ? AND status = '已发布'",
                    (workflow_id, selected_project_id, version),
                ).fetchone()
                if not version_row:
                    raise HTTPException(status_code=409, detail="工作流当前发布版本缺少不可变快照")
                definition = json.loads(version_row["definition_json"])
            validation = validate_workflow_definition(definition)
            if not validation["valid"]:
                raise HTTPException(status_code=409, detail="试运行前校验失败：{}".format(validation["errors"][0]["message"]))

            raw_data_by_id: Dict[str, Dict[str, Any]] = {}
            for index, raw_node in enumerate(definition.get("nodes", [])):
                if isinstance(raw_node, str):
                    raw_data_by_id[raw_node] = {}
                elif isinstance(raw_node, dict):
                    node_id = str(raw_node.get("id", "node-{}".format(index)))
                    raw_data = raw_node.get("data") if isinstance(raw_node.get("data"), dict) else raw_node
                    raw_data_by_id[node_id] = dict(raw_data)

            if run_payload.mode == "replay":
                source_node = next((node for node in validation["nodes"] if node["kind"] == "source"), None)
                source_data = raw_data_by_id.get(source_node["id"], {}) if source_node else {}
                source_config = source_data.get("config") if isinstance(source_data.get("config"), dict) else {}
                source_meta = str(source_data.get("meta", ""))
                camera_id = str(
                    run_payload.input.get("camera_id")
                    or source_config.get("camera_id")
                    or source_data.get("cameraId")
                    or (source_meta if source_meta.startswith("CAM-") else "")
                )
                if camera_id:
                    camera_row = conn.execute(
                        "SELECT * FROM cameras WHERE id = ? AND project_id = ?",
                        (camera_id, selected_project_id),
                    ).fetchone()
                    if not camera_row:
                        raise HTTPException(status_code=404, detail="回放点位不存在或不属于当前项目")
                    source = parse_camera(dict(camera_row))
                    if source.get("gb_platform_id"):
                        runtime_row = conn.execute(
                            """SELECT desired_state,state,source_uri,playback_mode,session_id,gateway_stream_id
                               FROM camera_stream_states WHERE camera_id = ? AND project_id = ?""",
                            (camera_id, selected_project_id),
                        ).fetchone()
                        runtime_source = str(runtime_row["source_uri"] or "").strip() if runtime_row else ""
                        if (
                            runtime_row
                            and runtime_row["desired_state"] == "running"
                            and runtime_row["state"] in {"connecting", "streaming", "reconnecting"}
                            and runtime_source
                        ):
                            source["stream_uri"] = runtime_source
                            reused_gateway_playback = True
                            workflow_playback_session_id = str(runtime_row["session_id"] or "")
                        elif not str(source.get("stream_uri", "")).strip():
                            platform = parse_gb_platform(scoped_row_or_404(conn, "gb_platforms", str(source["gb_platform_id"]), selected_project_id))
                            playback_session_id = make_id("PLAY")
                            try:
                                play_result = call_gb_gateway(platform, "play", lambda ref: resolve_secret_value(conn, selected_project_id, ref), {
                                    "session_id": playback_session_id,
                                    "device_code": source.get("device_code", ""),
                                    "channel_code": source.get("channel_code", ""),
                                })
                            except ValueError as exc:
                                raise HTTPException(status_code=502, detail="工作流请求国标点播失败：{}".format(str(exc)[:400]))
                            dynamic_source_uri = str(play_result.get("play_url") or play_result.get("stream_uri") or play_result.get("url") or "").strip()
                            if not dynamic_source_uri:
                                raise HTTPException(status_code=502, detail="工作流点播时媒体网关未返回可解码地址")
                            source["stream_uri"] = dynamic_source_uri
                            workflow_playback_session_id = playback_session_id
                            gateway_playback = {
                                "platform": platform,
                                "session_id": playback_session_id,
                                "stream_id": str(play_result.get("stream_id") or play_result.get("media_id") or ""),
                                "device_code": source.get("device_code", ""),
                                "channel_code": source.get("channel_code", ""),
                            }
                    if str(run_payload.input.get("source_mode", "replay")) == "snapshot":
                        source["snapshot"] = api.state.video_runtime.snapshot(camera_id)

                candidate_models = [parse_model(dict(row)) for row in conn.execute(
                    "SELECT * FROM models WHERE project_id = ? AND deleted_at IS NULL ORDER BY updated_at DESC",
                    (selected_project_id,),
                ).fetchall()]
                bindings = run_payload.input.get("model_bindings") if isinstance(run_payload.input.get("model_bindings"), dict) else {}
                for node in validation["nodes"]:
                    if node["kind"] not in ["model", "ai"] or "跟踪" in node["title"]:
                        continue
                    node_data = raw_data_by_id.get(node["id"], {})
                    node_config = node_data.get("config") if isinstance(node_data.get("config"), dict) else {}
                    if str(node_config.get("operation", "")).lower() == "track":
                        continue
                    binding = str(
                        bindings.get(node["id"])
                        or node_config.get("model_id")
                        or node_data.get("modelId")
                        or node_data.get("meta")
                        or ""
                    ).strip()
                    if not binding:
                        continue
                    binding_lower = binding.lower()
                    ranked: List[Tuple[int, Dict[str, Any]]] = []
                    for candidate in candidate_models:
                        score = 0
                        if candidate["id"].lower() == binding_lower:
                            score += 100
                        if candidate["name"].lower() in binding_lower or binding_lower in candidate["name"].lower():
                            score += 20
                        if candidate["version"].lower() in binding_lower:
                            score += 10
                        if score:
                            ranked.append((score, candidate))
                    if not ranked:
                        continue
                    model = max(ranked, key=lambda entry: entry[0])[1]
                    runtime = dict(model.get("runtime") or {})
                    integration_id = str(runtime.get("integration_id", ""))
                    if integration_id:
                        integration = conn.execute(
                            "SELECT * FROM integrations WHERE id = ? AND project_id = ?",
                            (integration_id, selected_project_id),
                        ).fetchone()
                        if integration:
                            runtime.setdefault("endpoint", integration["endpoint"])
                            runtime.setdefault("secret_ref", integration["secret_ref"])
                            runtime.setdefault("provider", integration["provider"])
                    model["runtime"] = runtime
                    models[node["id"]] = model

            started = now_iso()
            conn.execute(
                """INSERT INTO workflow_runs
                   (id,project_id,workflow_id,task_id,idempotency_key,task_trigger,retry_group_key,attempt_number,attempt_limit,is_final_attempt,version,status,execution_mode,
                    processed_frames,candidate_events,duration_ms,definition_snapshot_json,summary_json,error,started_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, selected_project_id, workflow_id, task_id, idempotency_key, task_trigger,
                 retry_group_key, attempt_number, attempt_limit, is_final_attempt, version,
                 "运行中", run_payload.mode, 0, 0, 0, json.dumps(definition, ensure_ascii=False), "{}", "", started, None),
            )

        def workflow_secret_resolver(secret_ref: str) -> Optional[str]:
            with connection(db(request)) as secret_conn:
                return resolve_secret_value(secret_conn, selected_project_id, secret_ref)

        status = "已完成"
        error = ""
        try:
            execution = api.state.workflow_executor.execute(
                definition,
                validation,
                run_payload.mode,
                run_payload.input,
                source,
                models,
                workflow_secret_resolver,
            )
            traces = execution.traces
            processed_frames = execution.processed_frames
            candidate_events = execution.candidate_events
            summary = execution.summary
            output_events = execution.events
        except WorkflowExecutionError as exc:
            status = "失败"
            error = str(exc)[:500]
            traces = exc.traces
            processed_frames = exc.processed_frames
            candidate_events = exc.candidate_events
            output_events = exc.events
            summary = {
                "node_count": validation["node_count"],
                "edge_count": validation["edge_count"],
                "trace_complete": False,
                "real_media_decoded": processed_frames > 0,
                "failed_node": traces[-1]["node_id"] if traces else "",
            }
        except Exception as exc:
            status = "失败"
            error = "工作流运行时异常：{}".format(str(exc)[:400])
            traces = []
            processed_frames = 0
            candidate_events = 0
            output_events = []
            summary = {
                "node_count": validation["node_count"],
                "edge_count": validation["edge_count"],
                "trace_complete": False,
                "real_media_decoded": False,
                "failed_node": "",
            }
        finally:
            if reused_gateway_playback:
                summary.setdefault("source", {})["playback_mode"] = "gb28181_gateway"
                summary["source"]["session_reused"] = True
                summary["source"]["session_id"] = workflow_playback_session_id
            elif gateway_playback:
                summary.setdefault("source", {})["playback_mode"] = "gb28181_gateway"
                summary["source"]["session_reused"] = False
                summary["source"]["session_id"] = workflow_playback_session_id
                try:
                    call_gb_gateway(gateway_playback["platform"], "stop_play", workflow_secret_resolver, {
                        "session_id": gateway_playback["session_id"],
                        "stream_id": gateway_playback["stream_id"],
                        "device_code": gateway_playback["device_code"],
                        "channel_code": gateway_playback["channel_code"],
                    })
                except ValueError as exc:
                    summary["playback_stop_warning"] = str(exc)[:300]

        workflow_artifact_uris = persist_workflow_trace_artifacts(
            Path(request.app.state.storage_root),
            run_id,
            traces,
            max_artifacts_per_node=artifact_limit_per_node,
        )
        artifact_records = [
            artifact
            for trace in traces
            for artifact in trace.get("output_summary", {}).get("artifacts", [])
            if isinstance(artifact, dict)
        ]
        artifact_hashes = {str(artifact.get("content_sha256", "")) for artifact in artifact_records if artifact.get("content_sha256")}
        summary["artifact_count"] = len(workflow_artifact_uris)
        summary["artifact_unique_count"] = len(artifact_hashes)
        summary["artifact_deduplicated_count"] = sum(1 for artifact in artifact_records if artifact.get("deduplicated"))
        summary["artifact_retention_mode"] = "space_saving" if artifact_limit_per_node == 1 else "full"
        summary["artifact_limit_per_node"] = artifact_limit_per_node
        summary["storage_state"] = storage_state
        summary["primary_evidence_uri"] = workflow_artifact_uris[-1] if workflow_artifact_uris else ""
        persisted_events = 0
        created_events = 0
        merged_events = 0
        suppressed_events = 0
        completed_at = now_iso()
        with connection(db(request)) as conn:
            for trace in traces:
                conn.execute(
                    """INSERT INTO workflow_run_nodes (run_id,node_id,node_title,status,input_summary_json,output_summary_json,duration_ms,error,started_at,completed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        run_id, trace["node_id"], trace["node_title"], trace["status"],
                        json.dumps(trace["input_summary"], ensure_ascii=False),
                        json.dumps(trace["output_summary"], ensure_ascii=False),
                        trace["duration_ms"], trace["error"], trace["started_at"], trace["completed_at"],
                    ),
                )
            if status == "已完成" and bool(run_payload.input.get("persist_events", False)):
                task_config: Dict[str, Any] = {}
                if task_id:
                    task_row = conn.execute(
                        "SELECT config_json FROM alarm_tasks WHERE id = ? AND project_id = ?",
                        (task_id, selected_project_id),
                    ).fetchone()
                    if not task_row:
                        raise HTTPException(status_code=409, detail="告警任务不存在或不属于当前管理空间")
                    try:
                        task_config = json.loads(str(task_row["config_json"] or "{}"))
                    except json.JSONDecodeError:
                        task_config = {}
                task_rule = alarm_rule_snapshot(task_config)
                merge_window_seconds = int(task_rule["incident_merge_window_seconds"])
                sla_minutes = int(task_rule["alert_sla_minutes"])
                for event in output_events[:100]:
                    confidence = max(0.0, min(1.0, float(event.get("confidence", 0))))
                    model_id = str(event.get("model_id", ""))
                    model = next((item for item in models.values() if item["id"] == model_id), None)
                    model_version = "{} {}".format(model["name"], model["version"]) if model else model_id or "工作流内置节点"
                    level = "高" if confidence >= 0.8 else "中" if confidence >= 0.5 else "低"
                    camera_id = str(source.get("id", "") or run_payload.input.get("camera_id", ""))
                    incident_key = event_incident_key(camera_id, event)
                    event_result_json = json.dumps(event.get("result", {}), ensure_ascii=False)[:12000]
                    suppression_state = "normal"
                    suppression_reason = ""
                    if task_id and bool(task_rule["is_silenced"]):
                        suppression_state = "silenced"
                        suppression_reason = str(task_rule["silence_reason"] or "任务已临时静默")
                    elif task_id:
                        alert_cutoff = (
                            datetime.fromisoformat(completed_at)
                            - timedelta(seconds=int(task_rule["alert_window_seconds"]))
                        ).isoformat(timespec="seconds")
                        delivered_count = int(conn.execute(
                            """SELECT COUNT(*) FROM event_occurrences
                               WHERE project_id = ? AND task_id = ? AND detected_at >= ? AND suppression_state = 'normal'""",
                            (selected_project_id, task_id, alert_cutoff),
                        ).fetchone()[0])
                        if delivered_count >= int(task_rule["max_alerts_per_window"]):
                            suppression_state = "rate_limited"
                            suppression_reason = "{} 秒内已投递 {} 条，达到规则上限 {} 条".format(
                                task_rule["alert_window_seconds"], delivered_count, task_rule["max_alerts_per_window"],
                            )
                    existing = conn.execute(
                        """SELECT * FROM events WHERE project_id = ? AND incident_key = ?
                           AND task_id = ?
                           AND state IN ('待研判','待派单','待接单','处置中','待复核')
                           ORDER BY last_detected_at DESC LIMIT 1""",
                        (selected_project_id, incident_key, task_id),
                    ).fetchone()
                    merge_into = None
                    if existing and existing["last_detected_at"]:
                        try:
                            age_seconds = (datetime.fromisoformat(completed_at) - datetime.fromisoformat(str(existing["last_detected_at"]))).total_seconds()
                            if 0 <= age_seconds <= merge_window_seconds:
                                merge_into = dict(existing)
                        except ValueError:
                            merge_into = None
                    if merge_into:
                        event_id = str(merge_into["id"])
                        next_confidence = max(float(merge_into["confidence"] or 0), confidence)
                        next_level = "高" if next_confidence >= 0.8 else "中" if next_confidence >= 0.5 else "低"
                        existing_suppression = str(merge_into.get("suppression_state") or "normal")
                        if suppression_state == "normal":
                            next_suppression = "normal"
                            next_suppression_reason = ""
                            next_suppressed_at = None
                            next_sla_deadline = merge_into.get("sla_deadline_at") or (
                                datetime.fromisoformat(completed_at) + timedelta(minutes=sla_minutes)
                            ).isoformat(timespec="seconds")
                        elif existing_suppression == "normal":
                            next_suppression = "normal"
                            next_suppression_reason = str(merge_into.get("suppression_reason") or "")
                            next_suppressed_at = merge_into.get("suppressed_at")
                            next_sla_deadline = merge_into.get("sla_deadline_at")
                        else:
                            next_suppression = suppression_state
                            next_suppression_reason = suppression_reason
                            next_suppressed_at = completed_at
                            next_sla_deadline = merge_into.get("sla_deadline_at")
                        conn.execute(
                            """UPDATE events SET confidence = ?, level = ?, occurrence_count = occurrence_count + 1,
                               last_detected_at = ?, last_run_id = ?, vlm_result = ?, evidence_uri = ?, signal_state = 'active',
                               recovered_at = NULL, suppression_state = ?, suppression_reason = ?, suppressed_at = ?,
                               sla_deadline_at = ?, model_id = ?, model_version = ?, updated_at = ? WHERE id = ?""",
                            (next_confidence, next_level, completed_at, run_id, event_result_json, summary["primary_evidence_uri"],
                             next_suppression, next_suppression_reason, next_suppressed_at, next_sla_deadline,
                             model_id, model_version, completed_at, event_id),
                        )
                        merged_events += 1
                    else:
                        event_id = make_id("EV")
                        sla_deadline_at = (
                            datetime.fromisoformat(completed_at) + timedelta(minutes=sla_minutes)
                        ).isoformat(timespec="seconds") if suppression_state == "normal" else None
                        conn.execute(
                            """INSERT INTO events
                               (id,project_id,type,place,camera_id,detected_at,confidence,level,state,model_id,model_version,workflow_version,
                                vlm_result,work_order_id,feedback_dataset_id,evidence_uri,incident_key,occurrence_count,
                                first_detected_at,last_detected_at,last_run_id,task_id,signal_state,suppression_state,
                                suppression_reason,suppressed_at,sla_deadline_at,created_at,updated_at)
                               VALUES ({})""".format(",".join(["?"] * 29)),
                            (
                                event_id, selected_project_id, str(event.get("event_type", "工作流事件")),
                                str(source.get("location") or source.get("name") or "回放视频"), camera_id, completed_at,
                                confidence, level, "待研判", model_id, model_version, "{} v{}".format(workflow_id, version),
                                event_result_json, "", "", summary["primary_evidence_uri"], incident_key, 1,
                                completed_at, completed_at, run_id, task_id, "active", suppression_state,
                                suppression_reason, completed_at if suppression_state != "normal" else None,
                                sla_deadline_at, completed_at, completed_at,
                            ),
                        )
                        created_events += 1
                    conn.execute(
                        """INSERT INTO event_occurrences
                           (id,project_id,event_id,run_id,task_id,detected_at,confidence,model_id,model_version,workflow_version,evidence_uri,
                            result_json,suppression_state,suppression_reason,created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (make_id("EVOCC"), selected_project_id, event_id, run_id, task_id, completed_at, confidence, model_id, model_version,
                         "{} v{}".format(workflow_id, version), summary["primary_evidence_uri"], event_result_json,
                         suppression_state, suppression_reason, completed_at),
                    )
                    if suppression_state != "normal":
                        suppressed_events += 1
                    persisted_events += 1
            summary["events_persisted"] = persisted_events
            summary["events_created"] = created_events
            summary["events_merged"] = merged_events
            summary["alerts_suppressed"] = suppressed_events
            summary["workflow_version_source"] = "draft" if use_draft else "published"
            duration_ms = max(0, round(sum(float(trace.get("duration_ms", 0) or 0) for trace in traces)))
            summary["duration_ms"] = duration_ms
            conn.execute(
                """UPDATE workflow_runs SET status = ?, processed_frames = ?, candidate_events = ?, duration_ms = ?,
                   summary_json = ?, error = ?, completed_at = ? WHERE id = ?""",
                (status, processed_frames, candidate_events, duration_ms, json.dumps(summary, ensure_ascii=False), error, completed_at, run_id),
            )
            audit(conn, "run", "workflow", workflow_id, {
                "run_id": run_id, "version": version, "mode": run_payload.mode,
                "status": status, "trace_nodes": len(traces), "processed_frames": processed_frames,
                "candidate_events": candidate_events, "events_persisted": persisted_events,
                "event_model_ids": sorted({str(event.get("model_id", "")) for event in output_events if event.get("model_id")}),
            })
            item = dict(conn.execute("SELECT * FROM workflow_runs WHERE id = ?", (run_id,)).fetchone())
        return parse_workflow_run(item)
    @api.get("/api/workflows/{workflow_id}/runs")
    def list_workflow_runs(
        workflow_id: str,
        request: Request,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=100),
    ) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
            total = int(conn.execute(
                "SELECT COUNT(*) FROM workflow_runs WHERE workflow_id = ? AND project_id = ?",
                (workflow_id, project_id(request)),
            ).fetchone()[0])
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM workflow_runs WHERE workflow_id = ? AND project_id = ? ORDER BY started_at DESC LIMIT ? OFFSET ?",
                (workflow_id, project_id(request), page_size, (page - 1) * page_size),
            ).fetchall())
        for item in rows:
            parse_json_fields(item, ["definition_snapshot_json", "summary_json"])
            item["definition_snapshot"] = item.pop("definition_snapshot_json") or {}
            item["summary"] = item.pop("summary_json") or {}
        return {
            "items": rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": math.ceil(total / page_size) if total else 0,
        }

    @api.get("/api/workflows/{workflow_id}/runs/{run_id}/nodes")
    def list_workflow_run_nodes(workflow_id: str, run_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "workflows", workflow_id, project_id(request))
            run = conn.execute(
                "SELECT 1 FROM workflow_runs WHERE id = ? AND workflow_id = ? AND project_id = ?",
                (run_id, workflow_id, project_id(request)),
            ).fetchone()
            if not run:
                raise HTTPException(status_code=404, detail="工作流运行记录不存在")
            rows = rows_to_dict(conn.execute("SELECT * FROM workflow_run_nodes WHERE run_id = ? ORDER BY started_at, rowid", (run_id,)).fetchall())
        for item in rows:
            parse_json_fields(item, ["input_summary_json", "output_summary_json"])
            item["input_summary"] = item.pop("input_summary_json") or {}
            item["output_summary"] = item.pop("output_summary_json") or {}
        return {"items": rows, "total": len(rows)}

    @api.get("/api/deployment-services")
    def list_deployment_services(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                """SELECT id,project_id,name,provider,endpoint,status,config_json,last_tested_at,latency_ms,last_error,updated_at
                   FROM integrations WHERE project_id = ? AND kind = '部署编排' ORDER BY name""",
                (project_id(request),),
            ).fetchall())
        for item in rows:
            parse_json_fields(item, ["config_json"])
            item["config"] = item.pop("config_json") or {}
        return {"items": rows, "total": len(rows)}

    @api.get("/api/workflow-runs/{run_id}/artifacts/{node_id}/{artifact_index}")
    def get_workflow_run_artifact(run_id: str, node_id: str, artifact_index: int, request: Request) -> FileResponse:
        if artifact_index < 0 or artifact_index > 3:
            raise HTTPException(status_code=404, detail="工作流图片产物不存在")
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT 1 FROM workflow_runs WHERE id = ? AND project_id = ?",
                (run_id, project_id(request)),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="工作流运行记录不存在")
        node_key = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:16]
        root = (Path(request.app.state.storage_root) / "workflow_artifacts" / run_id).resolve()
        target = (root / "{}-{:02d}.jpg".format(node_key, artifact_index)).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=400, detail="工作流图片路径无效")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="工作流图片产物不存在")
        return FileResponse(str(target), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})

    def alarm_failure_is_retryable(detail: str) -> bool:
        normalized = detail.strip().lower()
        if not normalized:
            return False
        permanent_signals = (
            "未绑定已发布", "只能绑定已发布", "没有节点", "配置无效", "契约", "schema",
            "不支持", "不存在", "无权限", "permission", "forbidden", "unauthorized",
        )
        if any(signal in normalized for signal in permanent_signals):
            return False
        transient_signals = (
            "超时", "timeout", "timed out", "连接", "connection", "network", "断流", "媒体流", "视频流", "视频源", "拉流",
            "网关", "gateway", "temporarily", "临时", "reset", "refused", "unavailable",
            "服务不可用", "429", "502", "503", "504",
        )
        return any(signal in normalized for signal in transient_signals)

    def acceptance_check(
        key: str,
        label: str,
        passed: bool,
        detail: str,
        evidence: Optional[Dict[str, Any]] = None,
        required: bool = True,
    ) -> Dict[str, Any]:
        return {
            "key": key,
            "label": label,
            "status": "passed" if passed else "failed" if required else "warning",
            "detail": detail,
            "evidence": evidence or {},
        }

    def acceptance_bound_models(
        conn: sqlite3.Connection,
        definition: Dict[str, Any],
        selected_project_id: str,
    ) -> List[Dict[str, Any]]:
        validation = validate_workflow_definition(definition)
        raw_data_by_id: Dict[str, Dict[str, Any]] = {}
        for index, raw_node in enumerate(definition.get("nodes", [])):
            if isinstance(raw_node, str):
                raw_data_by_id[raw_node] = {}
            elif isinstance(raw_node, dict):
                node_id = str(raw_node.get("id", "node-{}".format(index)))
                raw_data = raw_node.get("data") if isinstance(raw_node.get("data"), dict) else raw_node
                raw_data_by_id[node_id] = dict(raw_data)
        candidates = [parse_model(dict(row)) for row in conn.execute(
            "SELECT * FROM models WHERE project_id = ? AND deleted_at IS NULL ORDER BY updated_at DESC",
            (selected_project_id,),
        ).fetchall()]
        attach_model_health(conn, candidates, selected_project_id)
        evidence: List[Dict[str, Any]] = []
        for node in validation["nodes"]:
            if node["kind"] not in {"model", "ai"} or "跟踪" in node["title"]:
                continue
            node_data = raw_data_by_id.get(node["id"], {})
            node_config = node_data.get("config") if isinstance(node_data.get("config"), dict) else {}
            if str(node_config.get("operation", "")).lower() == "track":
                continue
            binding = str(
                node_config.get("model_id")
                or node_data.get("modelId")
                or node_data.get("meta")
                or ""
            ).strip()
            binding_lower = binding.lower()
            ranked: List[Tuple[int, Dict[str, Any]]] = []
            for candidate in candidates:
                score = 0
                if binding_lower and candidate["id"].lower() == binding_lower:
                    score += 100
                if binding_lower and (candidate["name"].lower() in binding_lower or binding_lower in candidate["name"].lower()):
                    score += 20
                if binding_lower and candidate["version"].lower() in binding_lower:
                    score += 10
                if score:
                    ranked.append((score, candidate))
            model = max(ranked, key=lambda entry: entry[0])[1] if ranked else None
            health = dict(model.get("health") or {}) if model else {}
            measured_p95 = float(health.get("p95_latency_ms", 0) or 0)
            declared_latency = float(model.get("latency_ms", 0) or 0) if model else 0.0
            evidence.append({
                "node_id": node["id"],
                "node_title": node["title"],
                "binding": binding,
                "model_id": model.get("id", "") if model else "",
                "model_name": model.get("name", "") if model else "",
                "model_version": model.get("version", "") if model else "",
                "production_ready": bool(health.get("production_ready")),
                "production_approved": bool(health.get("production_approved")),
                "evaluation_passed": bool(health.get("evaluation_passed")),
                "callable_verified": bool(health.get("callable_verified")),
                "p95_latency_ms": round(measured_p95 or declared_latency, 2),
                "latency_source": "最近 100 次调用 P95" if measured_p95 else "模型登记/最近评测" if declared_latency else "无延迟证据",
                "inference_window": int(health.get("inference_window", 0) or 0),
            })
        return evidence

    def build_alarm_task_capacity_plan(
        conn: sqlite3.Connection,
        workflow_id: str,
        workflow_version: int,
        config: Dict[str, Any],
        min_interval_seconds: int,
        schedule_mode: str,
        selected_project_id: str,
    ) -> Dict[str, Any]:
        version_row = conn.execute(
            """SELECT definition_json FROM workflow_versions
               WHERE workflow_id = ? AND project_id = ? AND version = ? AND status = '已发布'""",
            (workflow_id, selected_project_id, workflow_version),
        ).fetchone()
        if not version_row:
            raise HTTPException(status_code=409, detail="吞吐预算只能基于存在的已发布工作流版本计算")
        definition = json.loads(version_row["definition_json"] or "{}")
        validation = validate_workflow_definition(definition)
        models = acceptance_bound_models(conn, definition, selected_project_id)

        observation_seconds = max(1.0, min(300.0, float(config.get("observation_seconds", 10) or 10)))
        capture_interval_seconds = max(0.1, min(3600.0, float(config.get("capture_interval_seconds", 1) or 1)))
        images_per_interval = max(1, min(60, int(config.get("images_per_interval", 1) or 1)))
        calculated_images = int(math.ceil(observation_seconds / capture_interval_seconds)) * images_per_interval
        expected_images = max(1, min(100, int(config.get("max_inference_frames", calculated_images) or calculated_images)))
        model_p95_ms = sum(float(model.get("p95_latency_ms", 0) or 0) for model in models)
        estimated_inference_seconds = expected_images * model_p95_ms / 1000.0
        estimated_total_seconds = observation_seconds + estimated_inference_seconds + 0.5
        schedule_seconds = max(5, int(min_interval_seconds or 60))
        utilization = estimated_total_seconds / schedule_seconds
        budget_seconds = schedule_seconds * 0.8
        headroom_seconds = schedule_seconds - estimated_total_seconds
        max_sustainable_images = None
        if model_p95_ms > 0:
            max_sustainable_images = max(0, int(math.floor(max(0.0, budget_seconds - observation_seconds - 0.5) * 1000.0 / model_p95_ms)))

        blocking_reasons: List[str] = []
        warnings: List[str] = []
        if schedule_mode not in {"continuous", "manual"}:
            blocking_reasons.append("任务模式必须是持续检测或手动执行")
        if not validation["valid"]:
            blocking_reasons.append("工作流发布快照未通过当前结构校验")
        if not models:
            blocking_reasons.append("工作流没有可用于告警判断的识别模型节点")
        unresolved = [model["node_title"] for model in models if not model.get("model_id")]
        if unresolved:
            blocking_reasons.append("识别节点未绑定可追踪模型：{}".format("、".join(unresolved[:3])))
        unknown_latency = [model["model_name"] or model["node_title"] for model in models if float(model.get("p95_latency_ms", 0) or 0) <= 0]
        if unknown_latency:
            blocking_reasons.append("模型缺少延迟证据：{}；请先在模型中心上传图片完成真实调用".format("、".join(unknown_latency[:3])))
        not_ready = [model["model_name"] or model["node_title"] for model in models if not model.get("production_ready")]
        if not_ready:
            blocking_reasons.append("模型尚未同时满足可调用、评测通过和生产审批：{}".format("、".join(not_ready[:3])))
        if schedule_mode == "continuous" and utilization > 1:
            blocking_reasons.append("预计每轮 {:.1f} 秒，超过 {} 秒运行周期".format(estimated_total_seconds, schedule_seconds))
        elif schedule_mode == "continuous" and utilization > 0.8:
            warnings.append("预计占用运行周期 {:.1f}%，安全余量不足 20%".format(utilization * 100))
        if expected_images >= 100 and calculated_images > 100:
            warnings.append("当前配置理论产生 {} 张图片，执行器单轮最多识别 100 张".format(calculated_images))

        if blocking_reasons:
            state = "blocked"
        elif utilization > 0.8:
            state = "warning"
        else:
            state = "safe"
        return {
            "can_enable": not blocking_reasons,
            "state": state,
            "workflow_id": workflow_id,
            "workflow_version": workflow_version,
            "schedule_mode": schedule_mode,
            "observation_seconds": round(observation_seconds, 2),
            "capture_interval_seconds": round(capture_interval_seconds, 2),
            "images_per_interval": images_per_interval,
            "expected_images": expected_images,
            "model_count": len(models),
            "model_p95_per_image_ms": round(model_p95_ms, 2),
            "estimated_inference_seconds": round(estimated_inference_seconds, 2),
            "estimated_total_seconds": round(estimated_total_seconds, 2),
            "min_interval_seconds": schedule_seconds,
            "schedule_utilization_percent": round(utilization * 100, 1),
            "headroom_seconds": round(headroom_seconds, 2),
            "max_sustainable_images": max_sustainable_images,
            "models": models,
            "blocking_reasons": blocking_reasons,
            "warnings": warnings,
            "calculated_at": now_iso(),
        }

    def capacity_snapshot(plan: Dict[str, Any]) -> Dict[str, Any]:
        return {
            key: plan.get(key)
            for key in (
                "state", "can_enable", "workflow_version", "expected_images", "model_count",
                "model_p95_per_image_ms", "estimated_inference_seconds", "estimated_total_seconds",
                "min_interval_seconds", "schedule_utilization_percent", "headroom_seconds",
                "max_sustainable_images", "blocking_reasons", "warnings", "calculated_at",
            )
        }

    def build_alarm_task_acceptance_preflight(
        conn: sqlite3.Connection,
        task: Dict[str, Any],
        camera: Dict[str, Any],
        mode: str,
    ) -> Dict[str, Any]:
        selected_project_id = str(task.get("project_id") or DEFAULT_PROJECT_ID)
        version = int(task.get("workflow_version", 0) or 0)
        version_row = conn.execute(
            "SELECT definition_json,published_at FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ? AND status = '已发布'",
            (task["workflow_id"], selected_project_id, version),
        ).fetchone()
        checks: List[Dict[str, Any]] = [acceptance_check(
            "workflow.published",
            "工作流版本已发布并固定",
            bool(version_row),
            "{} v{} 已发布，可按不可变版本执行".format(task.get("workflow_name") or task["workflow_id"], version) if version_row else "任务绑定的发布版本不存在",
            {"workflow_id": task["workflow_id"], "version": version},
        )]
        source_ready = bool(str(camera.get("stream_uri") or "").strip() or camera.get("gb_platform_id"))
        checks.append(acceptance_check(
            "camera.source",
            "视频点位具备可请求的视频源",
            source_ready,
            "{} / {} · {}".format(camera.get("device_code") or "无设备编码", camera.get("channel_code") or "无通道编码", camera.get("protocol") or "未知协议") if source_ready else "点位没有流地址，也没有绑定国标平台",
            {"camera_id": camera.get("id", ""), "protocol": camera.get("protocol", "")},
        ))
        definition = json.loads(version_row["definition_json"]) if version_row else {"nodes": [], "edges": []}
        models = acceptance_bound_models(conn, definition, selected_project_id) if version_row else []
        models_bound = bool(models) and all(item["model_id"] for item in models)
        checks.append(acceptance_check(
            "models.bound",
            "识别节点已绑定可追踪模型版本",
            models_bound,
            "已解析 {} 个识别节点".format(len(models)) if models_bound else "存在未绑定或无法解析的识别节点",
            {"models": models},
        ))
        production_ready = models_bound and all(item["production_ready"] for item in models)
        checks.append(acceptance_check(
            "models.production_ready",
            "模型已通过评测和生产审批",
            production_ready,
            "全部模型已具备调用、评测和审批证据" if production_ready else "至少一个模型尚未同时满足可调用、评测通过和生产审批",
            {"models": models},
            required=mode == "production",
        ))

        platform: Optional[Dict[str, Any]] = None
        stream_state: Optional[Dict[str, Any]] = None
        if mode == "production":
            is_gb = camera.get("protocol") == "GB28181" and bool(camera.get("gb_platform_id"))
            checks.append(acceptance_check(
                "gb.protocol",
                "点位来自真实国标平台",
                is_gb,
                "已绑定 GB28181 平台" if is_gb else "生产国标验收不能使用本地录像或普通 RTSP 点位",
                {"protocol": camera.get("protocol", ""), "gb_platform_id": camera.get("gb_platform_id", "")},
            ))
            if is_gb:
                platform_row = conn.execute(
                    "SELECT * FROM gb_platforms WHERE id = ? AND project_id = ?",
                    (camera["gb_platform_id"], selected_project_id),
                ).fetchone()
                platform = parse_gb_platform(dict(platform_row)) if platform_row else None
            health = platform.get("health", {}) if platform else {}
            registration = health.get("registration", {}) if isinstance(health, dict) else {}
            heartbeat = health.get("heartbeat", {}) if isinstance(health, dict) else {}
            catalog = health.get("catalog", {}) if isinstance(health, dict) else {}
            checks.extend([
                acceptance_check("gb.registration", "SIP 注册有效", registration.get("state") == "registered", "注册状态：{}".format(registration.get("state", "未配置")), dict(registration)),
                acceptance_check("gb.heartbeat", "心跳仍在有效期", heartbeat.get("state") == "healthy", "心跳状态：{}".format(heartbeat.get("state", "未知")), dict(heartbeat)),
                acceptance_check("gb.catalog", "目录已同步", catalog.get("state") == "synced" and int(catalog.get("channel_count", 0) or 0) > 0, "目录状态：{}，通道 {} 个".format(catalog.get("state", "未同步"), int(catalog.get("channel_count", 0) or 0)), dict(catalog)),
            ])
            state_row = conn.execute(
                "SELECT * FROM camera_stream_states WHERE camera_id = ? AND project_id = ?",
                (camera["id"], selected_project_id),
            ).fetchone()
            stream_state = dict(state_row) if state_row else None
            stream_idle = not stream_state or stream_state.get("desired_state") != "running"
            checks.append(acceptance_check(
                "gb.exclusive_session",
                "可建立独立点播会话",
                stream_idle,
                "点位当前未播放，可验证完整 INVITE 到停止释放" if stream_idle else "点位已有播放会话；请先停止播放再做生产验收",
                {"session_id": stream_state.get("session_id", "") if stream_state else "", "state": stream_state.get("state", "stopped") if stream_state else "stopped"},
            ))
        failed = [item for item in checks if item["status"] == "failed"]
        return {
            "mode": mode,
            "can_execute": not failed,
            "checks": checks,
            "failed_count": len(failed),
            "warning_count": len([item for item in checks if item["status"] == "warning"]),
            "models": models,
            "platform": platform or {},
        }

    def build_alarm_task_acceptance_report(
        run: Dict[str, Any],
        nodes: List[Dict[str, Any]],
        preflight: Dict[str, Any],
        expected_alarm: bool,
        acceptance_key: str,
        event_rows: List[Dict[str, Any]],
        session: Optional[Dict[str, Any]] = None,
        stream_state: Optional[Dict[str, Any]] = None,
        stop_error: str = "",
    ) -> Dict[str, Any]:
        summary = run.get("summary") if isinstance(run.get("summary"), dict) else {}
        checks = [dict(item) for item in preflight.get("checks", [])]
        run_completed = run.get("status") == "已完成" and not run.get("error")
        checks.extend([
            acceptance_check(
                "run.completed", "工作流完成执行", run_completed,
                "运行 {}，耗时 {} ms".format(run.get("status", "未知"), int(run.get("duration_ms", 0) or 0)) if run_completed else str(run.get("error") or "工作流未完成"),
                {"run_id": run.get("id", ""), "status": run.get("status", ""), "duration_ms": int(run.get("duration_ms", 0) or 0)},
            ),
            acceptance_check(
                "run.media", "视频已真实解码", bool(summary.get("real_media_decoded")) and int(run.get("processed_frames", 0) or 0) > 0,
                "解码 {} 帧".format(int(run.get("processed_frames", 0) or 0)),
                {"processed_frames": int(run.get("processed_frames", 0) or 0)},
            ),
            acceptance_check(
                "run.trace", "逐节点 Trace 完整", bool(summary.get("trace_complete")) and bool(nodes) and all(item.get("status") == "已完成" for item in nodes),
                "完成 {}/{} 个节点".format(len([item for item in nodes if item.get("status") == "已完成"]), len(nodes)),
                {"node_count": len(nodes)},
            ),
            acceptance_check(
                "run.capture", "截帧节点产生图片", int(summary.get("sampled_images", 0) or 0) > 0,
                "生成 {} 张截帧".format(int(summary.get("sampled_images", 0) or 0)),
                {"sampled_images": int(summary.get("sampled_images", 0) or 0)},
            ),
            acceptance_check(
                "run.inference", "模型完成图片识别", int(summary.get("inference_images", 0) or 0) > 0,
                "识别 {} 张图片".format(int(summary.get("inference_images", 0) or 0)),
                {"inference_images": int(summary.get("inference_images", 0) or 0)},
            ),
        ])
        candidate_events = int(run.get("candidate_events", 0) or 0)
        persisted_events = int(summary.get("events_persisted", 0) or 0)
        expectation_passed = candidate_events > 0 if expected_alarm else candidate_events == 0
        persistence_passed = persisted_events > 0 and bool(event_rows) if expected_alarm else persisted_events == 0 and not event_rows
        checks.extend([
            acceptance_check(
                "result.expectation", "识别结果符合预期", expectation_passed,
                "预期{}，实际候选告警 {} 个".format("识别到火情" if expected_alarm else "不产生火情告警", candidate_events),
                {"expected_alarm": expected_alarm, "candidate_events": candidate_events},
            ),
            acceptance_check(
                "result.persistence", "告警与事件写入符合预期", persistence_passed,
                "落库 occurrence {} 条，关联事件 {} 个".format(persisted_events, len({str(item.get("event_id", "")) for item in event_rows})),
                {"events_persisted": persisted_events, "event_ids": sorted({str(item.get("event_id", "")) for item in event_rows if item.get("event_id")})},
            ),
            acceptance_check(
                "result.evidence", "运行证据图片可追溯", int(summary.get("artifact_count", 0) or 0) > 0 and bool(summary.get("primary_evidence_uri")),
                "保存 {} 个图片证据".format(int(summary.get("artifact_count", 0) or 0)),
                {"artifact_count": int(summary.get("artifact_count", 0) or 0), "primary_evidence_uri": str(summary.get("primary_evidence_uri", ""))},
            ),
        ])

        timeline: List[Dict[str, Any]] = []
        if preflight.get("mode") == "production":
            platform = preflight.get("platform") if isinstance(preflight.get("platform"), dict) else {}
            session = session or {}
            stream_state = stream_state or {}
            effective_fps = float(stream_state.get("effective_fps", 0) or stream_state.get("input_fps", 0) or 0)
            timeline = [
                {"stage": "SIP 注册", "at": platform.get("registered_at"), "state": platform.get("registration_state", "unknown")},
                {"stage": "心跳", "at": platform.get("last_heartbeat_at"), "state": platform.get("heartbeat_state", "unknown")},
                {"stage": "目录同步", "at": platform.get("catalog_synced_at"), "state": platform.get("catalog_state", "unknown")},
                {"stage": "INVITE 请求", "at": session.get("invite_requested_at"), "state": "completed" if session.get("invite_requested_at") else "missing"},
                {"stage": "INVITE 成功", "at": session.get("invite_succeeded_at"), "state": "completed" if session.get("invite_succeeded_at") else "missing"},
                {"stage": "RTP 首包", "at": session.get("rtp_first_packet_at"), "state": "completed" if session.get("rtp_first_packet_at") else "missing"},
                {"stage": "解码首帧", "at": session.get("decode_first_frame_at"), "state": "completed" if session.get("decode_first_frame_at") else "missing"},
                {"stage": "停止点播", "at": session.get("stopped_at"), "state": "completed" if session.get("stopped_at") and session.get("port_released") and not stop_error else "failed"},
            ]
            checks.extend([
                acceptance_check("gb.session", "本次验收生成独立会话", bool(session.get("id")), "会话 {}".format(session.get("id") or "未生成"), {"session_id": session.get("id", "")}),
                acceptance_check("gb.invite", "INVITE 请求并成功", bool(session.get("invite_requested_at") and session.get("invite_succeeded_at")), "请求 {}，成功 {}".format(session.get("invite_requested_at") or "无", session.get("invite_succeeded_at") or "无")),
                acceptance_check("gb.rtp", "收到 RTP 首包", bool(session.get("rtp_first_packet_at")), "RTP 首包：{}".format(session.get("rtp_first_packet_at") or "网关未回报"), {"rtp_port": int(session.get("rtp_port", 0) or 0), "gateway_result": session.get("gateway_result", {})}),
                acceptance_check("gb.decode", "本次会话解码首帧", bool(session.get("decode_first_frame_at")), "解码首帧：{}".format(session.get("decode_first_frame_at") or "未产生")),
                acceptance_check("gb.fps", "视频达到可用帧率", effective_fps > 0, "实际 {:.2f} FPS".format(effective_fps), {"effective_fps": effective_fps, "frames_read": int(stream_state.get("frames_read", 0) or 0)}),
                acceptance_check("gb.stop", "停止点播并释放端口", bool(session.get("stopped_at") and session.get("port_released") and not stop_error), stop_error or "停止时间：{}，端口已释放".format(session.get("stopped_at") or "无"), {"stop_reason": session.get("stop_reason", ""), "port_released": bool(session.get("port_released"))}),
            ])

        failed = [item for item in checks if item["status"] == "failed"]
        warnings = [item for item in checks if item["status"] == "warning"]
        passed = [item for item in checks if item["status"] == "passed"]
        node_evidence = [{
            "node_id": item.get("node_id", ""),
            "node_title": item.get("node_title", ""),
            "status": item.get("status", ""),
            "input_records": int((item.get("input_summary") or {}).get("records", 0) or 0),
            "output_records": int((item.get("output_summary") or {}).get("records", 0) or 0),
            "artifact_count": len((item.get("output_summary") or {}).get("artifacts", [])) if isinstance((item.get("output_summary") or {}).get("artifacts"), list) else 0,
            "duration_ms": float(item.get("duration_ms", 0) or 0),
            "error": str(item.get("error", "")),
        } for item in nodes]
        return {
            "id": "ACC-{}".format(hashlib.sha256(acceptance_key.encode("utf-8")).hexdigest()[:8].upper()),
            "mode": preflight.get("mode", "functional"),
            "expected_alarm": expected_alarm,
            "idempotency_key": acceptance_key,
            "verdict": "通过" if not failed else "未通过",
            "passed_count": len(passed),
            "failed_count": len(failed),
            "warning_count": len(warnings),
            "checks": checks,
            "timeline": timeline,
            "nodes": node_evidence,
            "run_id": run.get("id", ""),
            "session_id": session.get("id", "") if session else "",
            "started_at": run.get("started_at"),
            "completed_at": run.get("completed_at"),
        }

    def execute_alarm_task_once(
        task: Dict[str, Any],
        trigger: str = "manual",
        idempotency_key: str = "",
    ) -> Dict[str, Any]:
        task_config = task.get("config") if isinstance(task.get("config"), dict) else {}
        workflow_version = int(task.get("workflow_version", 0) or 0)
        if workflow_version < 1:
            raise HTTPException(status_code=409, detail="告警任务未绑定已发布工作流版本，已阻止执行")
        normalized_key = (idempotency_key or "{}:{}".format(trigger, uuid.uuid4().hex)).strip()[:120]
        with connection(resolved_path) as conn:
            existing_final = conn.execute(
                """SELECT * FROM workflow_runs WHERE project_id = ? AND task_id = ? AND retry_group_key = ?
                   AND is_final_attempt = 1 AND completed_at IS NOT NULL ORDER BY started_at DESC LIMIT 1""",
                (str(task.get("project_id") or DEFAULT_PROJECT_ID), str(task.get("id") or ""), normalized_key),
            ).fetchone()
        if existing_final:
            return parse_workflow_run(dict(existing_final))

        observation_value = task_config.get("observation_seconds")
        run_input: Dict[str, Any] = {
            "camera_id": task["camera_id"],
            "persist_events": True,
            "use_draft": False,
            "workflow_version": workflow_version,
            "task_id": task.get("id", ""),
            "task_trigger": trigger,
            "retry_group_key": normalized_key,
            "incident_merge_window_seconds": max(30, min(86400, int(task_config.get("incident_merge_window_seconds", 300) or 300))),
        }
        if observation_value is not None:
            observation_seconds = max(1.0, min(300.0, float(observation_value or 10)))
            capture_interval_seconds = max(0.1, min(3600.0, float(task_config.get("capture_interval_seconds", 1) or 1)))
            images_per_interval = max(1, min(60, int(task_config.get("images_per_interval", 1) or 1)))
            expected_images = max(1, min(100, int(math.ceil(observation_seconds / capture_interval_seconds)) * images_per_interval))
            run_input.update({
                "observation_seconds": observation_seconds,
                "capture_interval_seconds": capture_interval_seconds,
                "images_per_interval": images_per_interval,
                "max_inference_frames": max(1, min(100, int(task_config.get("max_inference_frames", expected_images) or expected_images))),
            })
        else:
            run_input.update({
                "max_frames": int(task_config.get("max_frames", 30)),
                "max_inference_frames": int(task_config.get("max_inference_frames", 10)),
            })
        fake_request = SimpleNamespace(
            app=api,
            state=SimpleNamespace(
                project={"id": str(task.get("project_id") or DEFAULT_PROJECT_ID)},
                user={"name": task.get("created_by") or "告警任务调度器"},
            ),
        )
        max_retries = max(0, min(5, int(task_config.get("max_retries", 2) or 0)))
        max_attempts = max_retries + 1
        retry_base_seconds = max(1, min(60, int(task_config.get("retry_base_seconds", 2) or 2)))
        retry_max_seconds = max(retry_base_seconds, min(300, int(task_config.get("retry_max_seconds", 30) or 30)))
        attempts: List[Dict[str, Any]] = []
        final_result: Optional[Dict[str, Any]] = None
        final_exception: Optional[Exception] = None
        started_perf = time.perf_counter()

        for attempt_number in range(1, max_attempts + 1):
            attempt_key = "{}:attempt:{}".format(normalized_key, attempt_number)[:160]
            attempt_input = dict(run_input)
            attempt_input.update({
                "idempotency_key": attempt_key,
                "attempt_number": attempt_number,
                "attempt_limit": max_attempts,
                "is_final_attempt": True,
            })
            attempt_started = time.perf_counter()
            try:
                result = run_workflow(
                    str(task["workflow_id"]),
                    fake_request,
                    WorkflowRunRequest(mode="replay", input=attempt_input),
                )
                detail = str(result.get("error", ""))[:500]
                succeeded = result.get("status") == "已完成"
                attempt_duration_ms = max(0, int(result.get("duration_ms", 0) or round((time.perf_counter() - attempt_started) * 1000)))
                retryable = not succeeded and alarm_failure_is_retryable(detail)
                will_retry = retryable and attempt_number < max_attempts
                retry_delay_seconds = min(retry_max_seconds, retry_base_seconds * (2 ** (attempt_number - 1))) if will_retry else 0
                attempts.append({
                    "attempt": attempt_number,
                    "run_id": result.get("id", ""),
                    "status": result.get("status", ""),
                    "duration_ms": attempt_duration_ms,
                    "error": detail,
                    "retryable": retryable,
                    "retry_delay_seconds": retry_delay_seconds,
                })
                if will_retry:
                    attempt_summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
                    attempt_summary = dict(attempt_summary)
                    attempt_summary["retry"] = {
                        "group_key": normalized_key,
                        "attempts_made": attempt_number,
                        "max_attempts": max_attempts,
                        "retry_scheduled": True,
                        "next_delay_seconds": retry_delay_seconds,
                    }
                    with connection(resolved_path) as conn:
                        conn.execute(
                            "UPDATE workflow_runs SET is_final_attempt = 0, summary_json = ? WHERE id = ?",
                            (json.dumps(attempt_summary, ensure_ascii=False), result["id"]),
                        )
                    time.sleep(retry_delay_seconds)
                    continue
                final_result = result
                break
            except Exception as exc:
                detail_value = exc.detail if isinstance(exc, HTTPException) else str(exc)
                detail = str(detail_value)[:500]
                retryable = alarm_failure_is_retryable(detail)
                will_retry = retryable and attempt_number < max_attempts
                retry_delay_seconds = min(retry_max_seconds, retry_base_seconds * (2 ** (attempt_number - 1))) if will_retry else 0
                attempts.append({
                    "attempt": attempt_number,
                    "run_id": "",
                    "status": "失败",
                    "duration_ms": max(0, round((time.perf_counter() - attempt_started) * 1000)),
                    "error": detail,
                    "retryable": retryable,
                    "retry_delay_seconds": retry_delay_seconds,
                })
                if will_retry:
                    time.sleep(retry_delay_seconds)
                    continue
                final_exception = exc
                break

        timestamp = now_iso()
        duration_ms = max(0, round((time.perf_counter() - started_perf) * 1000))
        interval = max(5, int(task.get("min_interval_seconds", 60) or 60))
        should_schedule = task.get("status") == "已启用" and task.get("schedule_mode") == "continuous"
        succeeded = bool(final_result and final_result.get("status") == "已完成")
        detail = str(final_result.get("error", "") if final_result else (final_exception or "工作流执行失败"))[:500]
        recovered_signal_ids: List[str] = []
        task_rule = alarm_rule_snapshot(task_config)
        if succeeded and task.get("id"):
            recovery_cutoff = (
                datetime.fromisoformat(timestamp)
                - timedelta(seconds=int(task_rule["recovery_after_seconds"]))
            )
            with connection(resolved_path) as conn:
                active_events = rows_to_dict(conn.execute(
                    """SELECT id,last_detected_at FROM events
                       WHERE project_id = ? AND task_id = ? AND merged_into_event_id IS NULL
                       AND signal_state = 'active' AND state IN ('待研判','待派单','待接单','处置中','待复核')""",
                    (str(task.get("project_id") or DEFAULT_PROJECT_ID), str(task["id"])),
                ).fetchall())
                for active_event in active_events:
                    last_detected_at = parse_alarm_datetime(active_event.get("last_detected_at"))
                    if not last_detected_at or last_detected_at > recovery_cutoff:
                        continue
                    conn.execute(
                        "UPDATE events SET signal_state = 'recovered', recovered_at = ?, updated_at = ? WHERE id = ?",
                        (timestamp, timestamp, active_event["id"]),
                    )
                    recovered_signal_ids.append(str(active_event["id"]))
                    audit(conn, "signal_recovered", "event", str(active_event["id"]), {
                        "task_id": task["id"],
                        "recovery_after_seconds": task_rule["recovery_after_seconds"],
                        "last_detected_at": active_event.get("last_detected_at"),
                        "workflow_run_id": final_result.get("id", "") if final_result else "",
                    }, actor=task.get("created_by") or "告警任务调度器")

        if final_result:
            final_summary = final_result.get("summary") if isinstance(final_result.get("summary"), dict) else {}
            final_summary = dict(final_summary)
            final_summary["attempt_duration_ms"] = int(final_result.get("duration_ms", 0) or 0)
            final_summary["alert_rule"] = task_rule
            final_summary["signals_recovered"] = len(recovered_signal_ids)
            final_summary["recovered_event_ids"] = recovered_signal_ids
            final_summary["retry"] = {
                "group_key": normalized_key,
                "attempts_made": len(attempts),
                "max_attempts": max_attempts,
                "recovered": succeeded and len(attempts) > 1,
                "exhausted": not succeeded and len(attempts) >= max_attempts and bool(attempts[-1].get("retryable")),
                "attempts": attempts,
            }
            with connection(resolved_path) as conn:
                conn.execute(
                    """UPDATE workflow_runs SET retry_group_key = ?, attempt_number = ?, attempt_limit = ?,
                       is_final_attempt = 1, duration_ms = ?, summary_json = ? WHERE id = ?""",
                    (normalized_key, len(attempts), max_attempts, duration_ms,
                     json.dumps(final_summary, ensure_ascii=False), final_result["id"]),
                )
            final_result["retry_group_key"] = normalized_key
            final_result["attempt_number"] = len(attempts)
            final_result["attempt_limit"] = max_attempts
            final_result["is_final_attempt"] = True
            final_result["duration_ms"] = duration_ms
            final_result["summary"] = final_summary

        with connection(resolved_path) as conn:
            if succeeded and final_result:
                next_run_at = (datetime.now().astimezone() + timedelta(seconds=interval)).isoformat(timespec="seconds") if should_schedule else None
                conn.execute(
                    """UPDATE alarm_tasks SET last_run_id = ?, last_run_at = ?, last_error = '', last_run_status = '成功',
                       consecutive_failures = 0, last_duration_ms = ?, next_run_at = ?, lease_owner = '', lease_expires_at = NULL,
                       circuit_state = 'closed', circuit_open_until = NULL, circuit_reason = '', total_runs = total_runs + 1,
                       successful_runs = successful_runs + 1, last_success_at = ?, updated_at = ? WHERE id = ?""",
                    (final_result["id"], timestamp, duration_ms, next_run_at, timestamp, timestamp, task["id"]),
                )
            else:
                failures = int(task.get("consecutive_failures", 0) or 0) + 1
                threshold = max(1, min(20, int(task_config.get("max_consecutive_failures", 5) or 5)))
                recovery_seconds = max(60, min(86400, int(task_config.get("circuit_recovery_seconds", 900) or 900)))
                circuit_open = failures >= threshold or task.get("circuit_state") == "half_open"
                backoff_seconds = recovery_seconds if circuit_open else min(3600, interval * (2 ** min(5, failures)))
                next_run_at = (datetime.now().astimezone() + timedelta(seconds=backoff_seconds)).isoformat(timespec="seconds") if should_schedule else None
                last_run_id = str(final_result.get("id", "")) if final_result else ""
                conn.execute(
                    """UPDATE alarm_tasks SET last_run_id = CASE WHEN ? != '' THEN ? ELSE last_run_id END,
                       last_run_at = ?, last_error = ?, last_run_status = ?, consecutive_failures = ?,
                       last_duration_ms = ?, next_run_at = ?, lease_owner = '', lease_expires_at = NULL,
                       circuit_state = ?, circuit_open_until = ?, circuit_reason = ?, total_runs = total_runs + 1,
                       failed_runs = failed_runs + 1, last_failure_at = ?, updated_at = ? WHERE id = ?""",
                    (last_run_id, last_run_id, timestamp, detail or "工作流返回失败", "已熔断" if circuit_open else "失败",
                     failures, duration_ms, next_run_at, "open" if circuit_open else "closed",
                     next_run_at if circuit_open else None, detail or "工作流返回失败", timestamp, timestamp, task["id"]),
                )
            audit(conn, "run_succeeded" if succeeded else "run_failed", "alarm_task", str(task["id"]), {
                "workflow_run_id": final_result.get("id", "") if final_result else "",
                "trigger": trigger,
                "idempotency_key": normalized_key,
                "duration_ms": duration_ms,
                "candidate_events": final_result.get("candidate_events", 0) if final_result else 0,
                "status": final_result.get("status", "失败") if final_result else "失败",
                "attempts_made": len(attempts),
                "recovered_after_retry": succeeded and len(attempts) > 1,
                "attempts": attempts,
            }, actor=task.get("created_by") or "告警任务调度器")
        if final_result:
            return final_result
        if final_exception:
            raise final_exception
        raise RuntimeError(detail or "工作流执行失败")

    def claim_alarm_task(task_id: str, owner: str, require_enabled: bool = True) -> Optional[Dict[str, Any]]:
        timestamp = now_iso()
        lease_expires_at = (datetime.now().astimezone() + timedelta(minutes=20)).isoformat(timespec="seconds")
        with connection(resolved_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            status_clause = "AND status = '已启用'" if require_enabled else ""
            cursor = conn.execute(
                """UPDATE alarm_tasks SET lease_owner = ?, lease_expires_at = ?, last_run_status = '运行中',
                   circuit_state = CASE WHEN circuit_state = 'open' THEN 'half_open' ELSE circuit_state END, updated_at = ?
                   WHERE id = ? {} AND workflow_version > 0
                   AND (lease_owner = '' OR lease_expires_at IS NULL OR lease_expires_at <= ?)""".format(status_clause),
                (owner, lease_expires_at, timestamp, task_id, timestamp),
            )
            if cursor.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM alarm_tasks WHERE id = ?", (task_id,)).fetchone()
        return parse_alarm_task(dict(row)) if row else None

    def execute_scheduled_alarm_task(task: Dict[str, Any], idempotency_key: str) -> None:
        try:
            execute_alarm_task_once(task, trigger="scheduled", idempotency_key=idempotency_key)
        except Exception:
            pass
        finally:
            alarm_worker_semaphore.release()

    def execute_scheduled_notification_delivery(delivery_id: str) -> None:
        try:
            deliver_notification_once(
                resolved_path,
                api.state.secret_cipher,
                delivery_id,
                "{}:notification:{}".format(alarm_scheduler_id, delivery_id),
            )
        except Exception:
            pass
        finally:
            notification_worker_semaphore.release()

    def execute_scheduled_work_order_sync(sync_id: str) -> None:
        try:
            deliver_work_order_sync_once(
                resolved_path,
                api.state.secret_cipher,
                sync_id,
                "{}:work-order:{}".format(alarm_scheduler_id, sync_id),
            )
        except Exception:
            pass
        finally:
            work_order_worker_semaphore.release()

    def alarm_scheduler_loop() -> None:
        while not alarm_scheduler_stop.wait(3):
            try:
                process_event_sla_escalations(resolved_path)
                timestamp = now_iso()
                with connection(resolved_path) as conn:
                    delivery_rows = rows_to_dict(conn.execute(
                        """SELECT d.id FROM notification_deliveries d
                           JOIN notification_channels c ON c.id = d.channel_id
                           WHERE c.status = '启用' AND c.deleted_at IS NULL AND (
                             (d.status IN ('pending','retrying') AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?))
                             OR (d.status = 'sending' AND (d.lease_expires_at IS NULL OR d.lease_expires_at <= ?))
                           ) ORDER BY COALESCE(d.next_attempt_at,d.created_at),d.created_at LIMIT ?""",
                        (timestamp, timestamp, notification_worker_limit * 2),
                    ).fetchall())
                    work_order_rows = rows_to_dict(conn.execute(
                        """SELECT s.id FROM work_order_syncs s
                           JOIN work_order_connectors c ON c.id = s.connector_id
                           WHERE c.status = '启用' AND c.deleted_at IS NULL AND (
                             (s.status IN ('pending','retrying') AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= ?))
                             OR (s.status = 'sending' AND (s.lease_expires_at IS NULL OR s.lease_expires_at <= ?))
                           ) ORDER BY COALESCE(s.next_attempt_at,s.created_at),s.created_at LIMIT ?""",
                        (timestamp, timestamp, work_order_worker_limit * 2),
                    ).fetchall())
                    conn.execute(
                        """UPDATE alarm_tasks SET last_run_status = '已阻断', last_error = '告警任务未绑定已发布工作流版本',
                           next_run_at = NULL, updated_at = ?
                           WHERE project_id = ? AND status = '已启用' AND schedule_mode = 'continuous' AND workflow_version < 1""",
                        (timestamp, DEFAULT_PROJECT_ID),
                    )
                    rows = rows_to_dict(conn.execute(
                        """SELECT id,next_run_at,created_at,circuit_state,circuit_open_until FROM alarm_tasks WHERE project_id = ? AND status = '已启用'
                           AND schedule_mode = 'continuous' AND workflow_version > 0
                           AND (next_run_at IS NULL OR next_run_at <= ?)
                           AND (circuit_state != 'open' OR circuit_open_until IS NULL OR circuit_open_until <= ?)
                           AND (lease_owner = '' OR lease_expires_at IS NULL OR lease_expires_at <= ?)
                           ORDER BY COALESCE(next_run_at, created_at), updated_at LIMIT ?""",
                        (DEFAULT_PROJECT_ID, timestamp, timestamp, timestamp, alarm_worker_limit * 2),
                    ).fetchall())
                for delivery in delivery_rows:
                    if not notification_worker_semaphore.acquire(blocking=False):
                        break
                    threading.Thread(
                        target=execute_scheduled_notification_delivery,
                        args=(str(delivery["id"]),),
                        name="notification-delivery-{}".format(delivery["id"]),
                        daemon=True,
                    ).start()
                for work_order_sync in work_order_rows:
                    if not work_order_worker_semaphore.acquire(blocking=False):
                        break
                    threading.Thread(
                        target=execute_scheduled_work_order_sync,
                        args=(str(work_order_sync["id"]),),
                        name="work-order-sync-{}".format(work_order_sync["id"]),
                        daemon=True,
                    ).start()
                for raw in rows:
                    if not alarm_worker_semaphore.acquire(blocking=False):
                        break
                    owner = "{}:{}".format(alarm_scheduler_id, raw["id"])
                    task = claim_alarm_task(str(raw["id"]), owner)
                    if not task:
                        alarm_worker_semaphore.release()
                        continue
                    slot = str(raw.get("next_run_at") or raw.get("created_at") or timestamp)
                    idempotency_key = "scheduled:{}".format(hashlib.sha256("{}|{}".format(raw["id"], slot).encode("utf-8")).hexdigest()[:32])
                    threading.Thread(
                        target=execute_scheduled_alarm_task,
                        args=(task, idempotency_key),
                        name="alarm-task-{}".format(raw["id"]),
                        daemon=True,
                    ).start()
            except Exception:
                continue

    @api.get("/api/alarm-tasks")
    def list_alarm_tasks(request: Request, status: str = "") -> Dict[str, Any]:
        sql = """SELECT t.*,c.name AS camera_name,c.device_code,c.channel_code,c.status AS camera_status,
                        w.name AS workflow_name,w.status AS workflow_status,w.published_version
                 FROM alarm_tasks t JOIN cameras c ON c.id=t.camera_id JOIN workflows w ON w.id=t.workflow_id
                 WHERE t.project_id = ?"""
        params: List[Any] = [project_id(request)]
        scope = camera_scope(request)
        if scope is not None:
            sql += " AND t.camera_id IN ({})".format(",".join(["?"] * len(scope)))
            params.extend(scope)
        if status:
            sql += " AND t.status = ?"
            params.append(status)
        sql += " ORDER BY t.updated_at DESC"
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute(sql, params).fetchall())
            parsed_items = [parse_alarm_task(item) for item in items]
            attach_alarm_task_slo(conn, parsed_items, project_id(request))
        return {"items": parsed_items, "total": len(parsed_items)}

    @api.get("/api/alarm-tasks/{task_id}/runs")
    def list_alarm_task_runs(task_id: str, request: Request, limit: int = 20) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        page_size = max(1, min(100, limit))
        with connection(db(request)) as conn:
            task = scoped_row_or_404(conn, "alarm_tasks", task_id, selected_project_id)
            accessible_camera(conn, request, str(task["camera_id"]))
            total = conn.execute(
                "SELECT COUNT(*) FROM workflow_runs WHERE project_id = ? AND task_id = ? AND is_final_attempt = 1",
                (selected_project_id, task_id),
            ).fetchone()[0]
            rows = rows_to_dict(conn.execute(
                """SELECT * FROM workflow_runs WHERE project_id = ? AND task_id = ? AND is_final_attempt = 1
                   ORDER BY started_at DESC LIMIT ?""",
                (selected_project_id, task_id, page_size),
            ).fetchall())
        return {"items": [parse_workflow_run(row) for row in rows], "total": int(total)}

    @api.get("/api/alarm-tasks/{task_id}/acceptance/preflight")
    def get_alarm_task_acceptance_preflight(
        task_id: str,
        request: Request,
        mode: str = Query(default="functional"),
    ) -> Dict[str, Any]:
        if mode not in {"functional", "production"}:
            raise HTTPException(status_code=422, detail="验收模式必须是录像功能验收或真实国标验收")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            task_row = conn.execute(
                """SELECT t.*,w.name AS workflow_name FROM alarm_tasks t
                   JOIN workflows w ON w.id = t.workflow_id
                   WHERE t.id = ? AND t.project_id = ?""",
                (task_id, selected_project_id),
            ).fetchone()
            if not task_row:
                raise HTTPException(status_code=404, detail="告警任务不存在")
            task = parse_alarm_task(dict(task_row))
            camera = parse_camera(accessible_camera(conn, request, str(task["camera_id"])))
            preflight = build_alarm_task_acceptance_preflight(conn, task, camera, mode)
        preflight["task"] = {
            "id": task["id"], "name": task["name"], "workflow_id": task["workflow_id"],
            "workflow_version": task["workflow_version"], "camera_id": task["camera_id"],
        }
        preflight["camera"] = {
            "id": camera["id"], "name": camera["name"], "device_code": camera.get("device_code", ""),
            "channel_code": camera.get("channel_code", ""), "protocol": camera.get("protocol", ""),
        }
        return preflight

    @api.post("/api/alarm-tasks/{task_id}/acceptance")
    def run_alarm_task_acceptance(
        task_id: str,
        payload: AlarmTaskAcceptanceRequest,
        request: Request,
    ) -> Dict[str, Any]:
        if payload.mode not in {"functional", "production"}:
            raise HTTPException(status_code=422, detail="验收模式必须是录像功能验收或真实国标验收")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            task_row = conn.execute(
                """SELECT t.*,w.name AS workflow_name FROM alarm_tasks t
                   JOIN workflows w ON w.id = t.workflow_id
                   WHERE t.id = ? AND t.project_id = ?""",
                (task_id, selected_project_id),
            ).fetchone()
            if not task_row:
                raise HTTPException(status_code=404, detail="告警任务不存在")
            task = parse_alarm_task(dict(task_row))
            camera = parse_camera(accessible_camera(conn, request, str(task["camera_id"])))
            preflight = build_alarm_task_acceptance_preflight(conn, task, camera, payload.mode)
        failed_preflight = [item for item in preflight["checks"] if item["status"] == "failed"]
        if failed_preflight:
            raise HTTPException(
                status_code=409,
                detail="验收前置检查未通过：{}".format("；".join(item["label"] + "（" + item["detail"] + "）" for item in failed_preflight[:4])),
            )

        time_slot = datetime.now().astimezone().strftime("%Y%m%d%H%M")
        acceptance_key = payload.idempotency_key.strip() or "acceptance:{}:{}:{}:{}".format(
            task_id, payload.mode, "alarm" if payload.expected_alarm else "clear", time_slot,
        )
        acceptance_key = acceptance_key[:120]
        with connection(db(request)) as conn:
            existing_row = conn.execute(
                """SELECT * FROM workflow_runs WHERE project_id = ? AND task_id = ? AND retry_group_key = ?
                   AND is_final_attempt = 1 AND completed_at IS NOT NULL ORDER BY started_at DESC LIMIT 1""",
                (selected_project_id, task_id, acceptance_key),
            ).fetchone()
        if existing_row:
            existing = parse_workflow_run(dict(existing_row))
            report = existing.get("summary", {}).get("acceptance")
            if isinstance(report, dict):
                return {"task_id": task_id, "run": existing, "report": report, "reused": True}

        owner = "acceptance:{}:{}".format(request.state.user["id"], uuid.uuid4().hex[:8])
        claimed = claim_alarm_task(task_id, owner, require_enabled=False)
        if not claimed:
            raise HTTPException(status_code=409, detail="任务正在执行，不能同时发起验收")

        started_stream = False
        stopped_stream = False
        session_id = ""
        stop_error = ""
        stream_state_after: Dict[str, Any] = {}
        try:
            if payload.mode == "production":
                started_state = start_camera_stream(str(task["camera_id"]), request)
                started_stream = True
                session_id = str(started_state.get("session_id") or "")
            run = execute_alarm_task_once(claimed, trigger="acceptance", idempotency_key=acceptance_key)
            if payload.mode == "production":
                with connection(db(request)) as conn:
                    stream_state_after = camera_stream_state(conn, request, str(task["camera_id"]))
                try:
                    stop_camera_stream(str(task["camera_id"]), request)
                except HTTPException as exc:
                    stop_error = str(exc.detail)[:500]
                stopped_stream = True

            with connection(db(request)) as conn:
                node_rows = rows_to_dict(conn.execute(
                    "SELECT * FROM workflow_run_nodes WHERE run_id = ? ORDER BY started_at,rowid",
                    (run["id"],),
                ).fetchall())
                nodes: List[Dict[str, Any]] = []
                for item in node_rows:
                    parse_json_fields(item, ["input_summary_json", "output_summary_json"])
                    item["input_summary"] = item.pop("input_summary_json") or {}
                    item["output_summary"] = item.pop("output_summary_json") or {}
                    nodes.append(item)
                event_rows = rows_to_dict(conn.execute(
                    "SELECT id,event_id,confidence,evidence_uri,detected_at FROM event_occurrences WHERE project_id = ? AND run_id = ? ORDER BY detected_at",
                    (selected_project_id, run["id"]),
                ).fetchall())
                session_row = conn.execute(
                    "SELECT * FROM gb_play_sessions WHERE id = ? AND project_id = ? AND camera_id = ?",
                    (session_id, selected_project_id, task["camera_id"]),
                ).fetchone() if session_id else None
                session = parse_gb_play_session(dict(session_row)) if session_row else None
                report = build_alarm_task_acceptance_report(
                    run, nodes, preflight, payload.expected_alarm, acceptance_key,
                    event_rows, session=session, stream_state=stream_state_after, stop_error=stop_error,
                )
                summary = dict(run.get("summary") or {})
                summary["acceptance"] = report
                conn.execute(
                    "UPDATE workflow_runs SET summary_json = ? WHERE id = ? AND project_id = ?",
                    (json.dumps(summary, ensure_ascii=False), run["id"], selected_project_id),
                )
                audit(conn, "acceptance", "alarm_task", task_id, {
                    "acceptance_id": report["id"], "run_id": run["id"], "mode": payload.mode,
                    "expected_alarm": payload.expected_alarm, "verdict": report["verdict"],
                    "failed_count": report["failed_count"], "warning_count": report["warning_count"],
                    "idempotency_key": acceptance_key,
                })
            run["summary"] = summary
            return {"task_id": task_id, "run": run, "report": report, "reused": False}
        finally:
            if started_stream and not stopped_stream:
                try:
                    stop_camera_stream(str(task["camera_id"]), request)
                except Exception:
                    pass
            with connection(db(request)) as conn:
                conn.execute(
                    "UPDATE alarm_tasks SET lease_owner = '',lease_expires_at = NULL WHERE id = ? AND lease_owner = ?",
                    (task_id, owner),
                )

    @api.post("/api/alarm-tasks/capacity/preflight")
    def preview_alarm_task_capacity(payload: AlarmTaskCapacityRequest, request: Request) -> Dict[str, Any]:
        values = payload.model_dump()
        if values["schedule_mode"] not in {"continuous", "manual"}:
            raise HTTPException(status_code=422, detail="任务模式必须是持续检测或手动执行")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            workflow = scoped_row_or_404(conn, "workflows", values["workflow_id"], selected_project_id)
            workflow_version = int(values.get("workflow_version") or workflow.get("published_version", 0) or 0)
            return build_alarm_task_capacity_plan(
                conn, values["workflow_id"], workflow_version, values["config"],
                values["min_interval_seconds"], values["schedule_mode"], selected_project_id,
            )

    @api.post("/api/alarm-tasks", status_code=201)
    def create_alarm_task(payload: AlarmTaskCreate, request: Request) -> Dict[str, Any]:
        values = payload.model_dump()
        values["config"] = normalize_alarm_task_config(values.get("config") or {})
        if values["severity"] not in {"高", "中", "低"}:
            raise HTTPException(status_code=422, detail="告警等级必须是高、中或低")
        if values["schedule_mode"] not in {"continuous", "manual"}:
            raise HTTPException(status_code=422, detail="任务模式必须是持续检测或手动执行")
        if values["status"] not in {"已启用", "已停用"}:
            raise HTTPException(status_code=422, detail="任务状态必须是已启用或已停用")
        timestamp = now_iso()
        entity_id = make_id("ALMTASK")
        with connection(db(request)) as conn:
            accessible_camera(conn, request, values["camera_id"])
            workflow = scoped_row_or_404(conn, "workflows", values["workflow_id"], project_id(request))
            workflow_version = int(values.get("workflow_version") or workflow.get("published_version", 0) or 0)
            published = conn.execute(
                "SELECT 1 FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ? AND status = '已发布'",
                (values["workflow_id"], project_id(request), workflow_version),
            ).fetchone()
            if workflow_version < 1 or not published:
                raise HTTPException(status_code=409, detail="告警任务只能绑定已发布的工作流版本，请先发布工作流")
            capacity = build_alarm_task_capacity_plan(
                conn, values["workflow_id"], workflow_version, values["config"],
                values["min_interval_seconds"], values["schedule_mode"], project_id(request),
            )
            values["config"] = dict(values["config"])
            values["config"]["capacity_snapshot"] = capacity_snapshot(capacity)
            if values["status"] == "已启用" and values["schedule_mode"] == "continuous" and not capacity["can_enable"]:
                raise HTTPException(status_code=409, detail="任务不能启用：{}".format("；".join(capacity["blocking_reasons"][:3])))
            next_run_at = timestamp if values["status"] == "已启用" and values["schedule_mode"] == "continuous" else None
            conn.execute(
                """INSERT INTO alarm_tasks
                   (id,project_id,name,camera_id,workflow_id,workflow_version,severity,status,schedule_mode,min_interval_seconds,
                    config_json,last_run_id,last_error,next_run_at,created_by,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,'','',?,?,?,?)""",
                (entity_id, project_id(request), values["name"], values["camera_id"], values["workflow_id"], workflow_version,
                  values["severity"], values["status"], values["schedule_mode"], values["min_interval_seconds"],
                  json.dumps(values["config"], ensure_ascii=False), next_run_at, request.state.user["name"], timestamp, timestamp),
            )
            audit(conn, "create", "alarm_task", entity_id, values)
            item = scoped_row_or_404(conn, "alarm_tasks", entity_id, project_id(request))
        return parse_alarm_task(item)

    @api.patch("/api/alarm-tasks/{task_id}")
    def update_alarm_task(task_id: str, payload: AlarmTaskUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        if "status" in changes and changes["status"] not in {"已启用", "已停用"}:
            raise HTTPException(status_code=422, detail="任务状态必须是已启用或已停用")
        if "schedule_mode" in changes and changes["schedule_mode"] not in {"continuous", "manual"}:
            raise HTTPException(status_code=422, detail="任务模式必须是持续检测或手动执行")
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "alarm_tasks", task_id, project_id(request))
            accessible_camera(conn, request, str(current["camera_id"]))
            if "camera_id" in changes:
                accessible_camera(conn, request, str(changes["camera_id"]))
            target_workflow_id = str(changes.get("workflow_id") or current["workflow_id"])
            workflow = scoped_row_or_404(conn, "workflows", target_workflow_id, project_id(request))
            if "workflow_id" in changes and "workflow_version" not in changes:
                changes["workflow_version"] = int(workflow.get("published_version", 0) or 0)
            target_version = int(changes.get("workflow_version") or current["workflow_version"] or 0)
            published = conn.execute(
                "SELECT 1 FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ? AND status = '已发布'",
                (target_workflow_id, project_id(request), target_version),
            ).fetchone()
            if target_version < 1 or not published:
                raise HTTPException(status_code=409, detail="告警任务只能绑定存在的已发布工作流版本")
            try:
                current_config = json.loads(current["config_json"] or "{}")
            except json.JSONDecodeError:
                current_config = {}
            target_config = normalize_alarm_task_config(dict(changes.get("config") or current_config))
            target_status = str(changes.get("status") or current["status"])
            target_mode = str(changes.get("schedule_mode") or current["schedule_mode"])
            target_interval = int(changes.get("min_interval_seconds") or current["min_interval_seconds"] or 60)
            capacity = build_alarm_task_capacity_plan(
                conn, target_workflow_id, target_version, target_config,
                target_interval, target_mode, project_id(request),
            )
            target_config["capacity_snapshot"] = capacity_snapshot(capacity)
            changes["config"] = target_config
            if target_status == "已启用" and target_mode == "continuous" and not capacity["can_enable"]:
                raise HTTPException(status_code=409, detail="任务不能启用：{}".format("；".join(capacity["blocking_reasons"][:3])))
            if "config" in changes:
                changes["config_json"] = json.dumps(changes.pop("config"), ensure_ascii=False)
            next_status = str(changes.get("status") or current["status"])
            next_mode = str(changes.get("schedule_mode") or current["schedule_mode"])
            if next_status == "已启用" and next_mode == "continuous":
                changes["next_run_at"] = now_iso()
            elif next_status != "已启用" or next_mode != "continuous":
                changes["next_run_at"] = None
            allowed = {"name", "camera_id", "workflow_id", "workflow_version", "severity", "status", "schedule_mode", "min_interval_seconds", "config_json", "next_run_at"}
            assignments = ["{} = ?".format(key) for key in changes if key in allowed]
            params = [changes[key] for key in changes if key in allowed]
            if assignments:
                assignments.append("updated_at = ?")
                params.extend([now_iso(), task_id])
                conn.execute("UPDATE alarm_tasks SET {} WHERE id = ?".format(",".join(assignments)), params)
            audit(conn, "update", "alarm_task", task_id, changes)
            item = scoped_row_or_404(conn, "alarm_tasks", task_id, project_id(request))
        return parse_alarm_task(item)

    @api.post("/api/alarm-tasks/{task_id}/actions")
    def alarm_task_action(task_id: str, payload: AlarmTaskAction, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            task = parse_alarm_task(scoped_row_or_404(conn, "alarm_tasks", task_id, project_id(request)))
            accessible_camera(conn, request, str(task["camera_id"]))
        if payload.action in {"silence", "unsilence"}:
            if payload.action == "silence" and not payload.reason.strip():
                raise HTTPException(status_code=422, detail="临时静默必须填写原因，便于值班交接和审计")
            timestamp = now_iso()
            config = normalize_alarm_task_config(dict(task.get("config") or {}))
            if payload.action == "silence":
                duration_minutes = int(payload.duration_minutes or 30)
                config["silenced_until"] = (
                    datetime.now().astimezone() + timedelta(minutes=duration_minutes)
                ).isoformat(timespec="seconds")
                config["silence_reason"] = payload.reason.strip()
            else:
                duration_minutes = 0
                config["silenced_until"] = ""
                config["silence_reason"] = ""
            with connection(db(request)) as conn:
                conn.execute(
                    "UPDATE alarm_tasks SET config_json = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                    (json.dumps(config, ensure_ascii=False), timestamp, task_id, project_id(request)),
                )
                audit(conn, payload.action, "alarm_task", task_id, {
                    "duration_minutes": duration_minutes,
                    "reason": payload.reason.strip(),
                    "silenced_until": config["silenced_until"],
                })
                return parse_alarm_task(scoped_row_or_404(conn, "alarm_tasks", task_id, project_id(request)))
        if payload.action in {"enable", "disable"}:
            status = "已启用" if payload.action == "enable" else "已停用"
            with connection(db(request)) as conn:
                if payload.action == "enable":
                    published = conn.execute(
                        "SELECT 1 FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ? AND status = '已发布'",
                        (task["workflow_id"], project_id(request), int(task.get("workflow_version", 0) or 0)),
                    ).fetchone()
                    if not published:
                        raise HTTPException(status_code=409, detail="任务绑定的工作流版本未发布或已不存在，不能启用")
                    capacity = build_alarm_task_capacity_plan(
                        conn, str(task["workflow_id"]), int(task.get("workflow_version", 0) or 0),
                        dict(task.get("config") or {}), int(task.get("min_interval_seconds", 60) or 60),
                        str(task.get("schedule_mode") or "continuous"), project_id(request),
                    )
                    if not capacity["can_enable"]:
                        raise HTTPException(status_code=409, detail="任务不能启用：{}".format("；".join(capacity["blocking_reasons"][:3])))
                    config = dict(task.get("config") or {})
                    config["capacity_snapshot"] = capacity_snapshot(capacity)
                    conn.execute(
                        "UPDATE alarm_tasks SET config_json = ? WHERE id = ? AND project_id = ?",
                        (json.dumps(config, ensure_ascii=False), task_id, project_id(request)),
                    )
                next_run_at = now_iso() if payload.action == "enable" and task["schedule_mode"] == "continuous" else None
                conn.execute(
                    """UPDATE alarm_tasks SET status = ?, next_run_at = ?,
                       last_error = CASE WHEN ? = '已启用' THEN '' ELSE last_error END,
                       circuit_state = CASE WHEN ? = '已启用' THEN 'closed' ELSE circuit_state END,
                       circuit_open_until = CASE WHEN ? = '已启用' THEN NULL ELSE circuit_open_until END,
                       circuit_reason = CASE WHEN ? = '已启用' THEN '' ELSE circuit_reason END,
                       consecutive_failures = CASE WHEN ? = '已启用' THEN 0 ELSE consecutive_failures END,
                       updated_at = ? WHERE id = ?""",
                    (status, next_run_at, status, status, status, status, status, now_iso(), task_id),
                )
                audit(conn, payload.action, "alarm_task", task_id)
                return parse_alarm_task(scoped_row_or_404(conn, "alarm_tasks", task_id, project_id(request)))
        if payload.action == "run_once":
            claimed = claim_alarm_task(task_id, "manual:{}:{}".format(request.state.user["id"], uuid.uuid4().hex[:8]), require_enabled=False)
            if not claimed:
                raise HTTPException(status_code=409, detail="任务正在执行，不能重复运行")
            manual_key = "manual:{}".format(uuid.uuid4().hex)
            return {"task_id": task_id, "run": execute_alarm_task_once(claimed, trigger="manual", idempotency_key=manual_key)}
        if payload.action == "reset_circuit":
            timestamp = now_iso()
            next_run_at = timestamp if task["status"] == "已启用" and task["schedule_mode"] == "continuous" else None
            with connection(db(request)) as conn:
                conn.execute(
                    """UPDATE alarm_tasks SET circuit_state = 'closed', circuit_open_until = NULL, circuit_reason = '',
                       consecutive_failures = 0, last_error = '', last_run_status = '已恢复', next_run_at = ?,
                       lease_owner = '', lease_expires_at = NULL, updated_at = ? WHERE id = ?""",
                    (next_run_at, timestamp, task_id),
                )
                audit(conn, "reset_circuit", "alarm_task", task_id, {"next_run_at": next_run_at})
                return parse_alarm_task(scoped_row_or_404(conn, "alarm_tasks", task_id, project_id(request)))
        raise HTTPException(status_code=422, detail="不支持的告警任务动作")

    @api.delete("/api/alarm-tasks/{task_id}")
    def delete_alarm_task(task_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            task = scoped_row_or_404(conn, "alarm_tasks", task_id, project_id(request))
            accessible_camera(conn, request, str(task["camera_id"]))
            conn.execute("DELETE FROM alarm_tasks WHERE id = ?", (task_id,))
            audit(conn, "delete", "alarm_task", task_id)
        return {"deleted": True, "id": task_id}

    @api.get("/api/alarms/rules")
    def list_alarm_rules(request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        scope = camera_scope(request)
        task_clauses = ["t.project_id = ?"]
        task_params: List[Any] = [selected_project_id]
        if scope is not None:
            task_clauses.append("t.camera_id IN ({})".format(",".join(["?"] * len(scope))))
            task_params.extend(scope)
        cutoff = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec="seconds")
        timestamp = now_iso()
        with connection(db(request)) as conn:
            tasks = rows_to_dict(conn.execute(
                """SELECT t.*,c.name AS camera_name,c.device_code,c.channel_code
                   FROM alarm_tasks t LEFT JOIN cameras c ON c.id=t.camera_id
                   WHERE {} ORDER BY t.updated_at DESC""".format(" AND ".join(task_clauses)),
                task_params,
            ).fetchall())
            occurrence_rows = rows_to_dict(conn.execute(
                """SELECT o.task_id,o.suppression_state,COUNT(*) AS count
                   FROM event_occurrences o JOIN events e ON e.id=o.event_id
                   WHERE o.project_id = ? AND o.detected_at >= ? AND o.task_id != ''
                   {} GROUP BY o.task_id,o.suppression_state""".format(
                    "AND e.camera_id IN ({})".format(",".join(["?"] * len(scope))) if scope is not None else ""
                ), [selected_project_id, cutoff, *(scope or [])],
            ).fetchall())
            event_rows = rows_to_dict(conn.execute(
                """SELECT e.task_id,
                          SUM(CASE WHEN e.state IN ('待研判','待派单','待接单','处置中','待复核') AND e.suppression_state = 'normal' THEN 1 ELSE 0 END) AS open_events,
                          SUM(CASE WHEN e.signal_state = 'recovered' THEN 1 ELSE 0 END) AS recovered_events,
                          SUM(CASE WHEN e.suppression_state = 'normal' AND e.sla_deadline_at IS NOT NULL
                                   AND ((e.acknowledged_at IS NULL AND e.sla_deadline_at < ?) OR e.acknowledged_at > e.sla_deadline_at)
                              THEN 1 ELSE 0 END) AS breached_sla,
                          SUM(CASE WHEN e.created_at >= ? THEN 1 ELSE 0 END) AS new_incidents
                   FROM events e WHERE e.project_id = ? AND e.merged_into_event_id IS NULL AND e.task_id != ''
                   {} GROUP BY e.task_id""".format(
                    "AND e.camera_id IN ({})".format(",".join(["?"] * len(scope))) if scope is not None else ""
                ), [timestamp, cutoff, selected_project_id, *(scope or [])],
            ).fetchall())
        occurrence_counts: Dict[str, Dict[str, int]] = {}
        for row in occurrence_rows:
            occurrence_counts.setdefault(str(row["task_id"]), {})[str(row["suppression_state"])] = int(row["count"])
        event_counts = {str(row["task_id"]): row for row in event_rows}
        items: List[Dict[str, Any]] = []
        for raw_task in tasks:
            task = parse_alarm_task(raw_task)
            counts = occurrence_counts.get(str(task["id"]), {})
            raw_occurrences = sum(counts.values())
            delivered = int(counts.get("normal", 0))
            silenced = int(counts.get("silenced", 0))
            rate_limited = int(counts.get("rate_limited", 0))
            events = event_counts.get(str(task["id"]), {})
            task["effect_24h"] = {
                "raw_occurrences": raw_occurrences,
                "delivered": delivered,
                "suppressed": silenced + rate_limited,
                "silenced": silenced,
                "rate_limited": rate_limited,
                "new_incidents": int(events.get("new_incidents", 0) or 0),
                "open_events": int(events.get("open_events", 0) or 0),
                "recovered_events": int(events.get("recovered_events", 0) or 0),
                "breached_sla": int(events.get("breached_sla", 0) or 0),
                "suppression_rate": round((silenced + rate_limited) / raw_occurrences * 100, 1) if raw_occurrences else 0.0,
            }
            items.append(task)
        return {
            "items": items,
            "total": len(items),
            "summary": {
                "enabled_tasks": sum(1 for item in items if item["status"] == "已启用"),
                "silenced_tasks": sum(1 for item in items if item["rule"]["is_silenced"]),
                "raw_occurrences_24h": sum(item["effect_24h"]["raw_occurrences"] for item in items),
                "suppressed_24h": sum(item["effect_24h"]["suppressed"] for item in items),
            },
        }

    @api.get("/api/alarms")
    def list_alarms(
        request: Request,
        state: str = "",
        level: str = "",
        q: str = "",
        view: str = "all",
        limit: int = 100,
    ) -> Dict[str, Any]:
        if view not in {"all", "pending", "suppressed", "breached", "recovered", "closed"}:
            raise HTTPException(status_code=422, detail="不支持的告警视图")
        selected_project_id = project_id(request)
        scope = camera_scope(request)
        base_clauses = ["e.project_id = ?", "e.merged_into_event_id IS NULL"]
        base_params: List[Any] = [selected_project_id]
        if scope is not None:
            base_clauses.append("e.camera_id IN ({})".format(",".join(["?"] * len(scope))))
            base_params.extend(scope)
        clauses = list(base_clauses)
        params = list(base_params)
        timestamp = now_iso()
        if view == "pending":
            clauses.append("e.state IN ('待研判','待派单','待接单','处置中','待复核') AND e.suppression_state = 'normal'")
        elif view == "suppressed":
            clauses.append("e.suppression_state != 'normal'")
        elif view == "breached":
            clauses.append("e.suppression_state = 'normal' AND e.sla_deadline_at IS NOT NULL AND ((e.acknowledged_at IS NULL AND e.sla_deadline_at < ?) OR e.acknowledged_at > e.sla_deadline_at)")
            params.append(timestamp)
        elif view == "recovered":
            clauses.append("e.signal_state = 'recovered'")
        elif view == "closed":
            clauses.append("e.state = '已闭环'")
        if state:
            clauses.append("e.state = ?")
            params.append(state)
        if level:
            clauses.append("e.level = ?")
            params.append(level)
        if q:
            clauses.append("(e.type LIKE ? OR e.place LIKE ? OR e.camera_id LIKE ? OR e.id LIKE ? OR t.name LIKE ?)")
            params.extend(["%{}%".format(q)] * 5)
        page_size = max(20, min(limit, 500))
        where = " AND ".join(clauses)
        base_where = " AND ".join(base_clauses)
        cutoff = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec="seconds")
        with connection(db(request)) as conn:
            total = int(conn.execute(
                "SELECT COUNT(*) FROM events e LEFT JOIN alarm_tasks t ON t.id=e.task_id WHERE {}".format(where), params,
            ).fetchone()[0])
            overview = dict(conn.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN e.state IN ('待研判','待派单','待接单','处置中','待复核') AND e.suppression_state = 'normal' THEN 1 ELSE 0 END) AS pending,
                          SUM(CASE WHEN e.level = '高' AND e.suppression_state = 'normal' THEN 1 ELSE 0 END) AS high,
                          SUM(CASE WHEN e.suppression_state != 'normal' THEN 1 ELSE 0 END) AS suppressed,
                          SUM(CASE WHEN e.signal_state = 'recovered' THEN 1 ELSE 0 END) AS recovered,
                          SUM(CASE WHEN e.state = '已闭环' THEN 1 ELSE 0 END) AS closed,
                          SUM(CASE WHEN e.suppression_state = 'normal' AND e.sla_deadline_at IS NOT NULL
                                   AND ((e.acknowledged_at IS NULL AND e.sla_deadline_at < ?) OR e.acknowledged_at > e.sla_deadline_at)
                              THEN 1 ELSE 0 END) AS breached
                   FROM events e WHERE {}""".format(base_where), [timestamp, *base_params],
            ).fetchone())
            occurrence_overview = dict(conn.execute(
                """SELECT COUNT(*) AS raw_occurrences,
                          SUM(CASE WHEN o.suppression_state = 'normal' THEN 1 ELSE 0 END) AS delivered,
                          SUM(CASE WHEN o.suppression_state != 'normal' THEN 1 ELSE 0 END) AS suppressed
                   FROM event_occurrences o JOIN events e ON e.id=o.event_id
                   WHERE o.project_id = ? AND o.detected_at >= ? {}""".format(
                    "AND e.camera_id IN ({})".format(",".join(["?"] * len(scope))) if scope is not None else ""
                ), [selected_project_id, cutoff, *(scope or [])],
            ).fetchone())
            items = rows_to_dict(conn.execute(
                """SELECT e.*,c.name AS camera_name,c.device_code,c.channel_code,
                          t.name AS task_name,t.status AS task_status,t.config_json AS task_config_json
                   FROM events e LEFT JOIN cameras c ON c.id=e.camera_id
                   LEFT JOIN alarm_tasks t ON t.id=e.task_id
                   WHERE {} ORDER BY
                     CASE WHEN e.suppression_state = 'normal' AND e.acknowledged_at IS NULL AND e.sla_deadline_at < ? THEN 0 ELSE 1 END,
                     e.last_detected_at DESC LIMIT ?""".format(where), [*params, timestamp, page_size],
            ).fetchall())
            for item in items:
                try:
                    task_config = json.loads(str(item.pop("task_config_json", "") or "{}"))
                except json.JSONDecodeError:
                    task_config = {}
                item["task_rule"] = alarm_rule_snapshot(task_config) if item.get("task_id") else None
                enrich_event_runtime(item)
            attach_event_evidence_availability(items, Path(request.app.state.storage_root))
            attach_event_attachments(conn, items, selected_project_id, Path(request.app.state.storage_root))
            attach_event_timelines(conn, items, selected_project_id)
        raw_occurrences = int(occurrence_overview.get("raw_occurrences", 0) or 0)
        suppressed_occurrences = int(occurrence_overview.get("suppressed", 0) or 0)
        return {
            "items": items,
            "total": total,
            "summary": {
                "all": int(overview.get("total", 0) or 0),
                "pending": int(overview.get("pending", 0) or 0),
                "high": int(overview.get("high", 0) or 0),
                "suppressed": int(overview.get("suppressed", 0) or 0),
                "recovered": int(overview.get("recovered", 0) or 0),
                "breached": int(overview.get("breached", 0) or 0),
                "closed": int(overview.get("closed", 0) or 0),
                "raw_occurrences_24h": raw_occurrences,
                "delivered_24h": int(occurrence_overview.get("delivered", 0) or 0),
                "suppressed_24h": suppressed_occurrences,
                "suppression_rate_24h": round(suppressed_occurrences / raw_occurrences * 100, 1) if raw_occurrences else 0.0,
                "returned": len(items),
            },
        }

    @api.get("/api/deployments")
    def list_deployments(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM deployments WHERE project_id = ? ORDER BY updated_at DESC", (project_id(request),)).fetchall())
        return {"items": [parse_deployment(item) for item in items], "total": len(items)}

    def build_deployment_preflight(
        conn: sqlite3.Connection,
        selected_project_id: str,
        model_id: str = "",
        workflow_id: str = "",
        integration_id: str = "",
    ) -> Dict[str, Any]:
        checks: List[Dict[str, Any]] = []

        def add_check(key: str, label: str, passed: bool, detail: str, required: bool = True) -> None:
            checks.append({
                "key": key,
                "label": label,
                "passed": bool(passed),
                "detail": detail,
                "required": required,
            })

        mode = "managed" if integration_id else "plan"
        integration: Optional[Dict[str, Any]] = None
        if integration_id:
            integration = scoped_row_or_404(conn, "integrations", integration_id, selected_project_id)
            add_check(
                "orchestrator.kind",
                "接入类型为部署编排",
                integration["kind"] == "部署编排",
                "{} · {}".format(integration["name"], integration["kind"]),
            )
            add_check(
                "orchestrator.connected",
                "Kubernetes 编排已连通",
                integration["status"] == "已连接",
                "当前状态：{}；请先在系统管理完成连接测试".format(integration["status"]),
            )
        else:
            add_check(
                "orchestrator.connected",
                "Kubernetes 编排已连通",
                False,
                "未选择已连通的部署编排；当前只能保存上线计划，不会创建服务地址",
            )

        source_count = int(bool(model_id)) + int(bool(workflow_id))
        add_check(
            "source.selected",
            "部署对象唯一且可追踪",
            source_count == 1,
            "已选择模型版本" if model_id and not workflow_id else "已选择已发布工作流" if workflow_id and not model_id else "必须且只能选择一个模型版本或工作流",
        )
        source_valid = source_count == 1

        if model_id and not workflow_id:
            model = parse_model(scoped_row_or_404(conn, "models", model_id, selected_project_id))
            attach_model_health(conn, [model], selected_project_id)
            health = model.get("health") or {}
            archived = bool(model.get("deleted_at"))
            add_check("model.active", "模型版本未归档", not archived, "{} {} · {}".format(model["name"], model["version"], model["format"]))
            add_check("model.callable", "模型具备真实调用证据", bool(health.get("configured_callable") and health.get("callable_verified")), "已完成真实推理调用" if health.get("callable_verified") else "请先在模型中心上传图片并完成一次真实识别")
            add_check("model.reliability", "模型具备稳定调用证据", bool(health.get("reliability_ready")), "生产评测或近期调用成功率达到99%" if health.get("reliability_ready") else "近期{}次调用成功率{}%，未达到99%".format(int(health.get("inference_window", 0) or 0), float(health.get("success_rate", 0) or 0)))
            add_check("model.evaluation", "真实评测达到生产门禁", bool(health.get("evaluation_passed")), "真实评测已通过" if health.get("evaluation_passed") else "缺少可发布的真实评测报告")
            add_check("model.approval", "生产审批已通过", bool(health.get("production_approved")), "生产审批已通过" if health.get("production_approved") else "缺少已通过的模型生产审批")
            add_check("model.schema", "输出 JSON 契约有效", health.get("schema_state") != "invalid", "最近调用契约有效" if health.get("schema_state") == "valid" else "尚无输出契约证据，允许部署但建议补测" if health.get("schema_state") == "unknown" else "最近调用未通过输出契约校验")
            source_valid = source_valid and not archived
        elif workflow_id and not model_id:
            workflow = parse_workflow(scoped_row_or_404(conn, "workflows", workflow_id, selected_project_id))
            published_version = int(workflow.get("published_version", 0) or 0)
            add_check("workflow.published", "工作流已发布不可变版本", published_version > 0, "{} · v{}".format(workflow["name"], published_version) if published_version else "工作流仍是草稿，请先发布")
            version_row = conn.execute(
                "SELECT definition_json FROM workflow_versions WHERE workflow_id = ? AND project_id = ? AND version = ? AND status = '已发布'",
                (workflow_id, selected_project_id, published_version),
            ).fetchone() if published_version else None
            definition = json.loads(version_row["definition_json"] or "{}") if version_row else {"nodes": [], "edges": []}
            validation = validate_workflow_definition(definition)
            add_check("workflow.definition", "发布快照结构有效", bool(version_row and validation["valid"]), "节点 {} 个、连线 {} 条".format(validation["node_count"], validation["edge_count"]) if version_row and validation["valid"] else "发布快照不存在或结构校验未通过")
            models = acceptance_bound_models(conn, definition, selected_project_id) if version_row else []
            models_bound = bool(models) and all(item.get("model_id") for item in models)
            add_check("workflow.models_bound", "识别节点均绑定模型版本", models_bound, "已解析 {} 个识别模型节点".format(len(models)) if models_bound else "存在未绑定模型的识别节点，或工作流没有识别模型节点")
            models_ready = models_bound and all(item.get("production_ready") for item in models)
            blocked_models = [item.get("model_name") or item.get("node_title") for item in models if not item.get("production_ready")]
            add_check("workflow.models_ready", "全部模型通过生产准入", models_ready, "全部模型具备调用、评测和审批证据" if models_ready else "未通过：{}".format("、".join(blocked_models[:3])) if blocked_models else "没有可验证的生产模型")
            source_valid = source_valid and published_version > 0 and bool(version_row) and validation["valid"] and models_bound

        blocking_reasons = [item["detail"] for item in checks if item["required"] and not item["passed"]]
        source_blocking = [item for item in checks if item["key"] != "orchestrator.connected" and item["key"] != "orchestrator.kind" and item["required"] and not item["passed"]]
        return {
            "mode": mode,
            "can_deploy": mode == "managed" and not blocking_reasons,
            "can_save_plan": source_valid,
            "checks": checks,
            "blocking_reasons": blocking_reasons,
            "source_blocking_reasons": [item["detail"] for item in source_blocking],
            "model_id": model_id,
            "workflow_id": workflow_id,
            "integration_id": integration_id,
            "checked_at": now_iso(),
        }

    @api.get("/api/deployments/preflight")
    def deployment_preflight(
        request: Request,
        model_id: str = "",
        workflow_id: str = "",
        integration_id: str = "",
    ) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            return build_deployment_preflight(conn, project_id(request), model_id, workflow_id, integration_id)

    @api.get("/api/deployments/{deployment_id}")
    def get_deployment(deployment_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            return parse_deployment(scoped_row_or_404(conn, "deployments", deployment_id, project_id(request)))

    @api.post("/api/deployments", status_code=201)
    def create_deployment(payload: DeploymentCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("DEP")
        timestamp = now_iso()
        values = payload.model_dump()
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            model = parse_model(scoped_row_or_404(conn, "models", values["model_id"], selected_project_id)) if values["model_id"] else None
            workflow = parse_workflow(scoped_row_or_404(conn, "workflows", values["workflow_id"], selected_project_id)) if values["workflow_id"] else None
            if model and workflow:
                raise HTTPException(status_code=422, detail="部署只能绑定一个模型版本或一个工作流")
            if not model and not workflow:
                raise HTTPException(status_code=422, detail="上线计划必须绑定一个模型版本或已发布工作流")
            if values["integration_id"]:
                integration = scoped_row_or_404(conn, "integrations", values["integration_id"], selected_project_id)
                if integration["kind"] != "部署编排":
                    raise HTTPException(status_code=422, detail="请选择部署编排类型的接入")
                if integration["status"] != "已连接":
                    raise HTTPException(status_code=409, detail="部署编排尚未连通，请先在系统管理完成连接测试")
            if model and model.get("deleted_at"):
                raise HTTPException(status_code=409, detail="已归档模型不能部署")
            if workflow and int(workflow.get("published_version", 0)) < 1:
                raise HTTPException(status_code=409, detail="工作流尚未发布，不能部署")
            preflight = build_deployment_preflight(conn, selected_project_id, values["model_id"], values["workflow_id"], values["integration_id"])
            if values["integration_id"] and not preflight["can_deploy"]:
                raise HTTPException(status_code=409, detail="生产准入未通过：{}".format("；".join(preflight["blocking_reasons"][:4])))
            if not preflight["can_save_plan"]:
                raise HTTPException(status_code=409, detail="上线计划配置不完整：{}".format("；".join(preflight["source_blocking_reasons"][:4])))
            version = values["version"] or (model["version"] if model else "v{}".format(workflow["published_version"]) if workflow else "v1")
            kind = "工作流" if workflow else values["kind"]
            scale = values["scale"] or "{} 实例".format(values["replicas"])
            deployment_status = "待部署" if values["integration_id"] else "待接入"
            conn.execute(
                """INSERT INTO deployments
                   (id,project_id,name,version,target,scale,latency,status,kind,previous_version,model_id,workflow_id,integration_id,runtime,desired_replicas,config_json,created_by,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (entity_id, selected_project_id, values["name"], version, values["target"], scale, values["latency"], deployment_status, kind, "", values["model_id"], values["workflow_id"], values["integration_id"], values["runtime"], values["replicas"], json.dumps(values["config"], ensure_ascii=False), request.state.user["name"], timestamp, timestamp),
            )
            audit(conn, "create", "deployment", entity_id, values)
            item = scoped_row_or_404(conn, "deployments", entity_id, selected_project_id)
        return parse_deployment(item)

    @api.patch("/api/deployments/{deployment_id}")
    def update_deployment(deployment_id: str, payload: DeploymentUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            current = parse_deployment(scoped_row_or_404(conn, "deployments", deployment_id, selected_project_id))
            if current["external_name"] and any(key in changes for key in {"version", "runtime", "config"}):
                raise HTTPException(status_code=409, detail="受管部署的版本和运行配置不能直接编辑；请使用灰度发布或回滚")
            runtime = str(changes.get("runtime", current["runtime"])).strip().lower()
            if runtime not in {"auto", "triton", "vllm", "workflow"}:
                raise HTTPException(status_code=422, detail="运行时仅支持 auto、triton、vllm 或 workflow")
            name = str(changes.get("name", current["name"])).strip()
            version = str(changes.get("version", current["version"])).strip()
            target = str(changes.get("target", current["target"])).strip()
            config = changes.get("config", current["config"])
            timestamp = now_iso()
            conn.execute(
                """UPDATE deployments SET name = ?, version = ?, target = ?, runtime = ?, config_json = ?, updated_at = ?
                   WHERE id = ? AND project_id = ?""",
                (name, version, target, runtime, json.dumps(config, ensure_ascii=False), timestamp, deployment_id, selected_project_id),
            )
            audit(conn, "update", "deployment", deployment_id, changes)
            item = scoped_row_or_404(conn, "deployments", deployment_id, selected_project_id)
        return parse_deployment(item)

    @api.post("/api/deployments/{deployment_id}/actions")
    def deployment_action(deployment_id: str, payload: DeploymentAction, request: Request) -> Dict[str, Any]:
        supported = {"start", "stop", "scale", "rollout", "promote", "rollback"}
        if payload.action not in supported:
            raise HTTPException(status_code=400, detail="不支持的部署动作")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            deployment = parse_deployment(scoped_row_or_404(conn, "deployments", deployment_id, selected_project_id))
            model = parse_model(scoped_row_or_404(conn, "models", deployment["model_id"], selected_project_id)) if deployment["model_id"] else None
            workflow = parse_workflow(scoped_row_or_404(conn, "workflows", deployment["workflow_id"], selected_project_id)) if deployment["workflow_id"] else None
            integration = None
            secret = None
            if deployment["integration_id"]:
                integration = scoped_row_or_404(conn, "integrations", deployment["integration_id"], selected_project_id)
                parse_json_fields(integration, ["config_json"])
                integration["config"] = integration.pop("config_json") or {}
                secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None
            if not integration:
                raise HTTPException(status_code=409, detail="上线计划尚未绑定已连通的 Kubernetes 编排，不能执行集群操作")
            if integration["kind"] != "部署编排" or integration["status"] != "已连接":
                raise HTTPException(status_code=409, detail="部署编排当前未连通，请先在系统管理重新测试连接")
            if payload.action in {"start", "rollout", "promote"}:
                preflight = build_deployment_preflight(conn, selected_project_id, deployment["model_id"], deployment["workflow_id"], deployment["integration_id"])
                if not preflight["can_deploy"]:
                    raise HTTPException(status_code=409, detail="生产准入未通过：{}".format("；".join(preflight["blocking_reasons"][:4])))

        try:
            if payload.action == "start":
                if deployment["external_name"]:
                    replicas = max(1, payload.replicas or deployment["desired_replicas"] or int(deployment.get("previous_snapshot", {}).get("replicas", 1)))
                    api.state.deployment_executor.scale(integration, deployment["external_name"], replicas, secret)
                    outcome = {"status": "部署中", "desired_replicas": replicas}
                else:
                    outcome = api.state.deployment_executor.submit(integration, deployment, model, workflow, secret)
            elif payload.action == "stop":
                if not deployment["external_name"]:
                    raise HTTPException(status_code=409, detail="部署尚未提交到集群")
                api.state.deployment_executor.stop(integration, deployment, secret)
                outcome = {"status": "已停止", "desired_replicas": 0}
            elif payload.action == "scale":
                if not deployment["external_name"] or payload.replicas is None:
                    raise HTTPException(status_code=422, detail="扩缩容需要已提交部署和副本数")
                api.state.deployment_executor.scale(integration, deployment["external_name"], payload.replicas, secret)
                outcome = {"status": "部署中", "desired_replicas": payload.replicas}
            elif payload.action == "rollout":
                if not deployment["external_name"] or not payload.version:
                    raise HTTPException(status_code=422, detail="灰度发布需要已提交部署和目标版本")
                outcome = api.state.deployment_executor.rollout(integration, deployment, model, workflow, payload.version, payload.image or "", payload.canary_percent or 10, secret)
            elif payload.action == "promote":
                if not deployment["canary_name"]:
                    raise HTTPException(status_code=409, detail="当前没有可转正的灰度版本")
                api.state.deployment_executor.promote(integration, deployment, model, workflow, secret)
                outcome = {"status": "部署中"}
            else:
                if not deployment["previous_version"]:
                    raise HTTPException(status_code=409, detail="没有可回滚版本")
                api.state.deployment_executor.rollback(integration, deployment, model, workflow, secret)
                outcome = {"status": "部署中"}
        except DeploymentExecutionError as exc:
            error = str(exc)[:500]
            with connection(db(request)) as conn:
                conn.execute("UPDATE deployments SET error = ?, updated_at = ? WHERE id = ?", (error, now_iso(), deployment_id))
                audit(conn, "{}_failed".format(payload.action), "deployment", deployment_id, {"error": error})
            raise HTTPException(status_code=502, detail=error)

        timestamp = now_iso()
        with connection(db(request)) as conn:
            if payload.action == "start":
                conn.execute(
                    """UPDATE deployments SET external_name = COALESCE(?, external_name), service_name = COALESCE(?, service_name), namespace = COALESCE(?, namespace), runtime = COALESCE(?, runtime), endpoint = COALESCE(?, endpoint), status = ?, desired_replicas = ?, scale = ?, error = '', updated_at = ? WHERE id = ?""",
                    (outcome.get("external_name"), outcome.get("service_name"), outcome.get("namespace"), outcome.get("runtime"), outcome.get("endpoint"), outcome["status"], outcome["desired_replicas"], "{} 实例".format(outcome["desired_replicas"]), timestamp, deployment_id),
                )
            elif payload.action in {"stop", "scale"}:
                if payload.action == "stop":
                    conn.execute("UPDATE deployments SET status = ?, desired_replicas = ?, scale = ?, canary_name = '', canary_percent = 0, error = '', updated_at = ? WHERE id = ?", (outcome["status"], outcome["desired_replicas"], "{} 实例".format(outcome["desired_replicas"]), timestamp, deployment_id))
                else:
                    conn.execute("UPDATE deployments SET status = ?, desired_replicas = ?, scale = ?, error = '', updated_at = ? WHERE id = ?", (outcome["status"], outcome["desired_replicas"], "{} 实例".format(outcome["desired_replicas"]), timestamp, deployment_id))
            elif payload.action == "rollout":
                config = dict(deployment["config"])
                config.update({"pending_version": outcome["version"], "pending_image": outcome["image"]})
                previous = {"version": deployment["version"], "image": str(deployment["config"].get("image", "")), "replicas": deployment["desired_replicas"], "config": deployment["config"]}
                conn.execute("""UPDATE deployments SET previous_version = version, version = ?, status = '灰度中', canary_name = ?, canary_percent = ?, config_json = ?, previous_snapshot_json = ?, error = '', updated_at = ? WHERE id = ?""", (outcome["version"], outcome["canary_name"], outcome["canary_percent"], json.dumps(config, ensure_ascii=False), json.dumps(previous, ensure_ascii=False), timestamp, deployment_id))
            elif payload.action == "promote":
                config = dict(deployment["config"])
                config["image"] = config.pop("pending_image", config.get("image", ""))
                config.pop("pending_version", None)
                conn.execute("UPDATE deployments SET status = '部署中', canary_name = '', canary_percent = 0, config_json = ?, error = '', updated_at = ? WHERE id = ?", (json.dumps(config, ensure_ascii=False), timestamp, deployment_id))
            else:
                restored_version = deployment["previous_version"]
                config = deployment.get("previous_snapshot", {}).get("config", deployment["config"])
                conn.execute("UPDATE deployments SET version = ?, status = '部署中', canary_name = '', canary_percent = 0, config_json = ?, error = '', updated_at = ? WHERE id = ?", (restored_version, json.dumps(config, ensure_ascii=False), timestamp, deployment_id))
            audit(conn, payload.action, "deployment", deployment_id, payload.model_dump())
            item = scoped_row_or_404(conn, "deployments", deployment_id, selected_project_id)
        return parse_deployment(item)

    @api.post("/api/deployments/{deployment_id}/sync")
    def sync_deployment(deployment_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            deployment = parse_deployment(scoped_row_or_404(conn, "deployments", deployment_id, selected_project_id))
            if not deployment["integration_id"] or not deployment["external_name"]:
                raise HTTPException(status_code=409, detail="历史部署记录没有可同步的集群资源")
            integration = scoped_row_or_404(conn, "integrations", deployment["integration_id"], selected_project_id)
            parse_json_fields(integration, ["config_json"])
            integration["config"] = integration.pop("config_json") or {}
            secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None
        try:
            outcome = api.state.deployment_executor.sync(integration, deployment["external_name"], deployment["canary_name"], secret)
        except DeploymentExecutionError as exc:
            error = str(exc)[:500]
            with connection(db(request)) as conn:
                conn.execute("UPDATE deployments SET error = ?, updated_at = ? WHERE id = ?", (error, now_iso(), deployment_id))
                audit(conn, "sync_failed", "deployment", deployment_id, {"error": error})
            raise HTTPException(status_code=502, detail=error)
        timestamp = now_iso()
        latency = "{}ms".format(round(outcome["p95_latency_ms"], 1)) if outcome["p95_latency_ms"] else "—"
        with connection(db(request)) as conn:
            conn.execute(
                """UPDATE deployments SET status = ?, desired_replicas = ?, ready_replicas = ?, available_replicas = ?, scale = ?, latency = ?, p95_latency_ms = ?, backlog = ?, health_json = ?, alerts_json = ?, error = '', updated_at = ? WHERE id = ?""",
                (outcome["status"], outcome["desired_replicas"], outcome["ready_replicas"], outcome["available_replicas"], "{} / {} Ready".format(outcome["ready_replicas"], outcome["desired_replicas"]), latency, outcome["p95_latency_ms"], outcome["backlog"], json.dumps({"conditions": outcome["conditions"], "updated_replicas": outcome["updated_replicas"]}, ensure_ascii=False), json.dumps(outcome["alerts"], ensure_ascii=False), timestamp, deployment_id),
            )
            audit(conn, "sync", "deployment", deployment_id, {"status": outcome["status"], "ready": outcome["ready_replicas"], "desired": outcome["desired_replicas"], "alerts": len(outcome["alerts"])})
            item = scoped_row_or_404(conn, "deployments", deployment_id, selected_project_id)
        return parse_deployment(item)

    @api.delete("/api/deployments/{deployment_id}")
    def delete_deployment(deployment_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            deployment = parse_deployment(scoped_row_or_404(conn, "deployments", deployment_id, selected_project_id))
            integration = None
            secret = None
            if deployment["external_name"]:
                if deployment["status"] != "已停止" or int(deployment["desired_replicas"] or 0) != 0:
                    raise HTTPException(status_code=409, detail="受管部署必须先停止并确认副本为 0，才能下线删除")
                if not deployment["integration_id"]:
                    raise HTTPException(status_code=409, detail="部署编排接入已丢失，不能自动清理集群资源")
                integration = scoped_row_or_404(conn, "integrations", deployment["integration_id"], selected_project_id)
                parse_json_fields(integration, ["config_json"])
                integration["config"] = integration.pop("config_json") or {}
                secret = resolve_secret_value(conn, selected_project_id, integration["secret_ref"]) if integration["secret_ref"] else None
        if integration:
            try:
                api.state.deployment_executor.delete(integration, deployment, secret)
            except DeploymentExecutionError as exc:
                with connection(db(request)) as conn:
                    audit(conn, "delete_failed", "deployment", deployment_id, {"error": str(exc)[:500]})
                raise HTTPException(status_code=502, detail=str(exc))
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "deployments", deployment_id, selected_project_id)
            conn.execute("DELETE FROM deployments WHERE id = ? AND project_id = ?", (deployment_id, selected_project_id))
            audit(conn, "delete", "deployment", deployment_id, {
                "external_name": deployment["external_name"], "service_name": deployment["service_name"],
            })
        return {"deleted": True, "id": deployment_id}

    @api.get("/api/on-call-shifts")
    def list_on_call_shifts(
        request: Request,
        status: str = "",
        include_ended: bool = False,
        limit: int = Query(default=200, ge=1, le=500),
    ) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        current = datetime.now().astimezone()
        current_iso = current.isoformat(timespec="seconds")
        clauses = ["s.project_id = ?"]
        params: List[Any] = [selected_project_id]
        if status:
            if status not in {"已排班", "已取消"}:
                raise HTTPException(status_code=422, detail="值班状态不正确")
            clauses.append("s.status = ?")
            params.append(status)
        if not include_ended:
            clauses.append("(s.ends_at > ? OR s.status = '已取消')")
            params.append(current_iso)
        with connection(db(request)) as conn:
            total = int(conn.execute(
                "SELECT COUNT(*) FROM on_call_shifts s WHERE {}".format(" AND ".join(clauses)),
                params,
            ).fetchone()[0])
            rows = rows_to_dict(conn.execute(
                "{} WHERE {} ORDER BY CASE WHEN s.status = '已排班' THEN 0 ELSE 1 END, s.starts_at LIMIT ?".format(
                    ON_CALL_SHIFT_SELECT, " AND ".join(clauses),
                ),
                [*params, limit],
            ).fetchall())
            user_rows = rows_to_dict(conn.execute(
                """SELECT DISTINCT u.id,u.name,u.org,u.role,u.status,pm.role AS member_role,pm.permissions_json
                   FROM users u LEFT JOIN project_members pm ON pm.user_id = u.id AND pm.project_id = ?
                   WHERE u.status = '启用' ORDER BY u.name""",
                (selected_project_id,),
            ).fetchall())
        items = [on_call_shift_runtime(item, current) for item in rows]
        active = [item for item in items if item["is_active"]]
        upcoming = [item for item in items if item["state"] == "scheduled"]
        available_users = []
        for user in user_rows:
            role = str(user.get("member_role") or user.get("role") or "")
            permissions = effective_permissions(role, user.get("permissions_json"))
            if user.get("role") == "平台管理员" or "*" in permissions or "event.manage" in permissions:
                available_users.append({
                    "id": user["id"], "name": user["name"], "org": user["org"], "role": role,
                })
        return {
            "items": items,
            "total": total,
            "active": active,
            "next": upcoming[0] if upcoming else None,
            "available_users": available_users,
            "server_time": current_iso,
        }

    @api.get("/api/on-call-shifts/handover")
    def get_on_call_handover_report(
        request: Request,
        hours: int = Query(default=24, ge=1, le=168),
    ) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        current = datetime.now().astimezone()
        window_start = current - timedelta(hours=hours)
        current_iso = current.isoformat(timespec="seconds")
        window_start_iso = window_start.isoformat(timespec="seconds")
        open_states = ("待研判", "待派单", "待接单", "处置中", "待复核")
        with connection(db(request)) as conn:
            event_rows = rows_to_dict(conn.execute(
                """SELECT * FROM events
                   WHERE project_id = ? AND merged_into_event_id IS NULL AND (
                     state IN ('待研判','待派单','待接单','处置中','待复核') OR
                     COALESCE(dispatched_at,'') >= ? OR COALESCE(resolved_at,'') >= ? OR
                     COALESCE(closed_at,'') >= ? OR updated_at >= ?
                   ) ORDER BY updated_at DESC""",
                (selected_project_id, window_start_iso, window_start_iso, window_start_iso, window_start_iso),
            ).fetchall())
            shift_rows = rows_to_dict(conn.execute(
                """{} WHERE s.project_id = ? AND (
                     (s.starts_at <= ? AND s.ends_at >= ?) OR
                     s.id IN (
                       SELECT DISTINCT on_call_shift_id FROM events
                       WHERE project_id = ? AND merged_into_event_id IS NULL
                         AND state IN ('待研判','待派单','待接单','处置中','待复核')
                         AND on_call_shift_id <> ''
                     )
                   ) ORDER BY s.starts_at DESC""".format(ON_CALL_SHIFT_SELECT),
                (selected_project_id, current_iso, window_start_iso, selected_project_id),
            ).fetchall())

        events = [enrich_event_runtime(item, current) for item in event_rows]
        shifts = [on_call_shift_runtime(item, current) for item in shift_rows]

        def resolution_minutes(item: Dict[str, Any]) -> Optional[float]:
            started = parse_alarm_datetime(item.get("accepted_at")) or parse_alarm_datetime(item.get("dispatched_at"))
            finished = parse_alarm_datetime(item.get("resolved_at"))
            if not started or not finished or finished < started:
                return None
            return round((finished - started).total_seconds() / 60, 1)

        def is_overdue(item: Dict[str, Any]) -> bool:
            return str((item.get("operation_sla") or {}).get("status") or "") in {"breached", "escalated"}

        open_events = [item for item in events if item.get("state") in open_states]
        closed_events = [
            item for item in events
            if item.get("state") == "已闭环"
            and (parse_alarm_datetime(item.get("closed_at")) or datetime.min.replace(tzinfo=current.tzinfo)) >= window_start
        ]
        durations = [value for value in (resolution_minutes(item) for item in events) if value is not None]
        shift_reports = []
        for shift in shifts:
            linked = [item for item in events if item.get("on_call_shift_id") == shift["id"]]
            linked_open = [item for item in linked if item.get("state") in open_states]
            linked_durations = [value for value in (resolution_minutes(item) for item in linked) if value is not None]
            shift_reports.append({
                "id": shift["id"], "team_name": shift["team_name"],
                "user_id": shift["user_id"], "user_name": shift["user_name"],
                "backup_user_id": shift.get("backup_user_id", ""),
                "backup_user_name": shift.get("backup_user_name", ""),
                "starts_at": shift["starts_at"], "ends_at": shift["ends_at"],
                "state": shift["state"], "is_active": shift["is_active"], "note": shift.get("note", ""),
                "linked_events": len(linked), "open_events": len(linked_open),
                "closed_events": sum(1 for item in linked if item.get("state") == "已闭环"),
                "overdue_events": sum(1 for item in linked_open if is_overdue(item)),
                "escalated_events": sum(1 for item in linked_open if int(item.get("escalation_level", 0) or 0) > 0),
                "average_resolution_minutes": round(sum(linked_durations) / len(linked_durations), 1) if linked_durations else None,
            })

        handover_items = []
        for item in open_events:
            operation = item.get("operation_sla") or {}
            handover_items.append({
                "id": item["id"], "type": item["type"], "place": item["place"],
                "camera_id": item["camera_id"], "state": item["state"], "level": item["level"],
                "confidence": item["confidence"], "detected_at": item["detected_at"],
                "updated_at": item["updated_at"], "work_order_id": item.get("work_order_id", ""),
                "assignee": item.get("assignee", ""), "assignee_team": item.get("assignee_team", ""),
                "on_call_shift_id": item.get("on_call_shift_id", ""),
                "stage_label": operation.get("label", "等待研判"),
                "deadline_at": operation.get("deadline_at"),
                "remaining_seconds": operation.get("remaining_seconds"),
                "overdue": is_overdue(item),
                "escalation_level": int(item.get("escalation_level", 0) or 0),
            })
        handover_items.sort(key=lambda item: (
            not item["overdue"], -item["escalation_level"], item["deadline_at"] or "9999", item["detected_at"],
        ))
        return {
            "generated_at": current_iso,
            "window_start": window_start_iso,
            "window_end": current_iso,
            "window_hours": hours,
            "summary": {
                "shift_count": len(shifts),
                "active_shift_count": sum(1 for item in shifts if item["is_active"]),
                "events_touched": len(events),
                "open_events": len(open_events),
                "overdue_events": sum(1 for item in open_events if is_overdue(item)),
                "escalated_events": sum(1 for item in open_events if int(item.get("escalation_level", 0) or 0) > 0),
                "closed_events": len(closed_events),
                "unassigned_events": sum(1 for item in open_events if not item.get("assignee_user_id")),
                "average_resolution_minutes": round(sum(durations) / len(durations), 1) if durations else None,
            },
            "shifts": shift_reports,
            "handover_items": handover_items[:100],
            "handover_total": len(handover_items),
        }

    @api.post("/api/on-call-shifts", status_code=201)
    def create_on_call_shift(payload: OnCallShiftCreate, request: Request) -> Dict[str, Any]:
        values = payload.model_dump()
        team_name = values["team_name"].strip()
        note = values["note"].strip()
        starts_at, ends_at = normalize_on_call_window(values["starts_at"], values["ends_at"])
        shift_id = make_id("SHIFT")
        timestamp = now_iso()
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            primary, backup = validate_on_call_shift_users(conn, values["user_id"], values["backup_user_id"])
            for account in [primary] + ([backup] if backup else []):
                permissions = user_permissions(conn, account)
                if "*" not in permissions and "event.manage" not in permissions:
                    raise HTTPException(status_code=422, detail="值班账号必须具备事件处置权限")
            ensure_on_call_shift_available(
                conn, selected_project_id, team_name, values["user_id"], values["backup_user_id"], starts_at, ends_at,
            )
            conn.execute(
                """INSERT INTO on_call_shifts
                   (id,project_id,team_name,user_id,backup_user_id,starts_at,ends_at,status,note,created_by,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,'已排班',?,?,?,?)""",
                (
                    shift_id, selected_project_id, team_name, values["user_id"], values["backup_user_id"],
                    starts_at, ends_at, note, request.state.user["name"], timestamp, timestamp,
                ),
            )
            audit(conn, "create", "on_call_shift", shift_id, {
                "team_name": team_name, "user_id": primary["id"],
                "backup_user_id": backup["id"] if backup else "", "starts_at": starts_at, "ends_at": ends_at,
            })
            item = load_on_call_shift(conn, shift_id, selected_project_id)
        return item

    @api.patch("/api/on-call-shifts/{shift_id}")
    def update_on_call_shift(shift_id: str, payload: OnCallShiftUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        selected_project_id = project_id(request)
        current = datetime.now().astimezone()
        with connection(db(request)) as conn:
            existing = scoped_row_or_404(conn, "on_call_shifts", shift_id, selected_project_id)
            existing_end = parse_alarm_datetime(existing.get("ends_at"))
            if existing_end and existing_end <= current:
                raise HTTPException(status_code=409, detail="已结束班次属于历史记录，不能修改")
            status_value = str(changes.get("status", existing["status"]))
            if status_value not in {"已排班", "已取消"}:
                raise HTTPException(status_code=422, detail="值班状态只能是已排班或已取消")
            team_name = str(changes.get("team_name", existing["team_name"])).strip()
            user_id = str(changes.get("user_id", existing["user_id"]))
            backup_user_id = str(changes.get("backup_user_id", existing["backup_user_id"]))
            starts_at, ends_at = normalize_on_call_window(
                str(changes.get("starts_at", existing["starts_at"])),
                str(changes.get("ends_at", existing["ends_at"])),
            )
            primary, backup = validate_on_call_shift_users(conn, user_id, backup_user_id)
            for account in [primary] + ([backup] if backup else []):
                permissions = user_permissions(conn, account)
                if "*" not in permissions and "event.manage" not in permissions:
                    raise HTTPException(status_code=422, detail="值班账号必须具备事件处置权限")
            if status_value == "已排班":
                ensure_on_call_shift_available(
                    conn, selected_project_id, team_name, user_id, backup_user_id, starts_at, ends_at, shift_id,
                )
            normalized_changes = {
                **changes,
                "team_name": team_name,
                "user_id": user_id,
                "backup_user_id": backup_user_id,
                "starts_at": starts_at,
                "ends_at": ends_at,
                "status": status_value,
            }
            if "note" in normalized_changes:
                normalized_changes["note"] = str(normalized_changes["note"]).strip()
            update_fields(
                conn, "on_call_shifts", shift_id, normalized_changes,
                ["team_name", "user_id", "backup_user_id", "starts_at", "ends_at", "status", "note"],
            )
            audit(conn, "cancel" if status_value == "已取消" else "update", "on_call_shift", shift_id, normalized_changes)
            item = load_on_call_shift(conn, shift_id, selected_project_id)
        return item

    @api.delete("/api/on-call-shifts/{shift_id}")
    def delete_on_call_shift(shift_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        current = datetime.now().astimezone()
        with connection(db(request)) as conn:
            existing = scoped_row_or_404(conn, "on_call_shifts", shift_id, selected_project_id)
            starts_at = parse_alarm_datetime(existing.get("starts_at"))
            if existing["status"] != "已取消" and (not starts_at or starts_at <= current):
                raise HTTPException(status_code=409, detail="仅未来班次或已取消班次允许删除")
            if conn.execute(
                "SELECT 1 FROM events WHERE project_id = ? AND on_call_shift_id = ? LIMIT 1",
                (selected_project_id, shift_id),
            ).fetchone():
                raise HTTPException(status_code=409, detail="该班次已关联事件，必须保留用于审计")
            conn.execute("DELETE FROM on_call_shifts WHERE id = ? AND project_id = ?", (shift_id, selected_project_id))
            audit(conn, "delete", "on_call_shift", shift_id, {
                "team_name": existing["team_name"], "starts_at": existing["starts_at"], "ends_at": existing["ends_at"],
            })
        return {"deleted": True, "id": shift_id}

    @api.get("/api/events")
    def list_events(request: Request, state: str = "", q: str = "", limit: int = 100) -> Dict[str, Any]:
        clauses: List[str] = ["project_id = ?", "merged_into_event_id IS NULL"]
        params: List[Any] = [project_id(request)]
        scope = camera_scope(request)
        if scope is not None:
            clauses.append("camera_id IN ({})".format(",".join(["?"] * len(scope))))
            params.extend(scope)
        if state and state != "全部事件":
            clauses.append("state = ?")
            params.append(state)
        if q:
            clauses.append("(type LIKE ? OR place LIKE ? OR id LIKE ?)")
            params.extend(["%{}%".format(q)] * 3)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        page_size = max(20, min(limit, 500))
        with connection(db(request)) as conn:
            total = conn.execute("SELECT COUNT(*) FROM events{}".format(where), params).fetchone()[0]
            state_rows = rows_to_dict(conn.execute(
                "SELECT state,COUNT(*) AS count FROM events{} GROUP BY state".format(where), params,
            ).fetchall())
            items = rows_to_dict(conn.execute(
                "SELECT * FROM events{} ORDER BY detected_at DESC LIMIT ?".format(where), [*params, page_size],
            ).fetchall())
            current_iso = now_iso()
            operation_summary = conn.execute(
                """SELECT
                     SUM(CASE WHEN suppression_state = 'normal' AND (
                         (state = '待派单' AND dispatch_deadline_at IS NOT NULL AND dispatch_deadline_at < ?) OR
                         (state = '待接单' AND acceptance_deadline_at IS NOT NULL AND acceptance_deadline_at < ?) OR
                         (state = '处置中' AND resolution_deadline_at IS NOT NULL AND resolution_deadline_at < ?) OR
                         (state = '待复核' AND review_deadline_at IS NOT NULL AND review_deadline_at < ?)
                     ) THEN 1 ELSE 0 END) AS overdue,
                     SUM(CASE WHEN state IN ('待派单','待接单','处置中','待复核') AND escalation_level > 0 THEN 1 ELSE 0 END) AS escalated
                   FROM events{}""".format(where),
                [current_iso, current_iso, current_iso, current_iso, *params],
            ).fetchone()
            for item in items:
                enrich_event_runtime(item)
            attach_event_evidence_availability(items, Path(request.app.state.storage_root))
            attach_event_attachments(conn, items, project_id(request), Path(request.app.state.storage_root))
            attach_event_timelines(conn, items, project_id(request))
        state_counts = {str(row["state"]): int(row["count"]) for row in state_rows}
        return {
            "items": items,
            "total": total,
            "summary": {
                "pending": state_counts.get("待研判", 0),
                "processing": state_counts.get("待接单", 0) + state_counts.get("处置中", 0) + state_counts.get("待复核", 0),
                "closed": state_counts.get("已闭环", 0),
                "rejected": state_counts.get("已驳回", 0),
                "returned": len(items),
                "operation_overdue": int(operation_summary["overdue"] or 0),
                "escalated": int(operation_summary["escalated"] or 0),
            },
        }

    @api.get("/api/events/migrations")
    def list_event_migrations(request: Request, limit: int = Query(default=10, ge=1, le=50)) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute(
                """SELECT id,status,plan_hash,eligible_count,canonical_count,alias_count,occurrence_count,
                          created_by,created_at,executed_at,result_json
                   FROM event_migration_runs WHERE project_id = ? ORDER BY created_at DESC LIMIT ?""",
                (project_id(request), limit),
            ).fetchall())
        for item in items:
            parse_json_fields(item, ["result_json"])
            item["result"] = item.pop("result_json") or {}
        return {"items": items, "total": len(items)}

    @api.post("/api/events/migrations/preview", status_code=201)
    def preview_event_migration(payload: EventMigrationPreviewRequest, request: Request) -> Dict[str, Any]:
        migration_id = make_id("EVMIG")
        selected_project_id = project_id(request)
        scope = camera_scope(request)
        with connection(db(request)) as conn:
            plan = build_event_migration_plan(
                conn,
                selected_project_id,
                window_seconds=payload.window_seconds,
                camera_ids=None if scope is None else sorted(scope),
            )
            timestamp = now_iso()
            conn.execute(
                """INSERT INTO event_migration_runs
                   (id,project_id,status,policy_json,plan_json,plan_hash,eligible_count,canonical_count,alias_count,
                    occurrence_count,result_json,created_by,created_at,executed_at)
                   VALUES (?,?,'已预演',?,?,?,?,?,?,?,'{}',?,?,NULL)""",
                (
                    migration_id, selected_project_id, json.dumps(plan["policy"], ensure_ascii=False),
                    json.dumps(plan, ensure_ascii=False), plan["plan_hash"], plan["eligible_count"],
                    plan["canonical_count"], plan["alias_count"], plan["occurrence_count"],
                    request.state.user["name"], timestamp,
                ),
            )
            audit(conn, "preview_migration", "event_migration", migration_id, {
                "plan_hash": plan["plan_hash"], "window_seconds": payload.window_seconds,
                "eligible_count": plan["eligible_count"], "canonical_count": plan["canonical_count"],
                "alias_count": plan["alias_count"], "physical_delete": False,
            })
        return {"id": migration_id, "status": "已预演", **plan}

    @api.post("/api/events/migrations/{migration_id}/execute")
    def execute_event_migration(
        migration_id: str,
        payload: EventMigrationExecuteRequest,
        request: Request,
    ) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM event_migration_runs WHERE id = ? AND project_id = ?",
                (migration_id, selected_project_id),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="事件迁移预演不存在")
        migration = dict(row)
        if migration["status"] != "已预演":
            raise HTTPException(status_code=409, detail="该事件迁移预演已经执行或失效，请重新生成")
        if payload.plan_hash != migration["plan_hash"]:
            raise HTTPException(status_code=409, detail="事件迁移计划哈希不匹配，请重新生成预演")
        try:
            stored_plan = json.loads(migration["plan_json"] or "{}")
            policy = json.loads(migration["policy_json"] or "{}")
        except (TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=409, detail="事件迁移预演记录损坏，请重新生成") from exc

        stale = False
        result: Dict[str, Any] = {}
        timestamp = now_iso()
        try:
            with connection(db(request)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                locked = conn.execute(
                    "SELECT status,plan_hash FROM event_migration_runs WHERE id = ? AND project_id = ?",
                    (migration_id, selected_project_id),
                ).fetchone()
                if not locked or locked["status"] != "已预演" or locked["plan_hash"] != payload.plan_hash:
                    raise EventMigrationConflict("事件迁移预演状态已变化，请重新生成")
                current_plan = build_event_migration_plan(
                    conn,
                    selected_project_id,
                    window_seconds=int(policy.get("window_seconds", 300)),
                    camera_ids=policy.get("camera_scope"),
                )
                if current_plan["plan_hash"] != payload.plan_hash:
                    conn.execute("UPDATE event_migration_runs SET status = '已失效' WHERE id = ?", (migration_id,))
                    audit(conn, "invalidate_migration", "event_migration", migration_id, {
                        "reason": "eligible_events_changed", "expected_hash": payload.plan_hash,
                        "actual_hash": current_plan["plan_hash"],
                    })
                    stale = True
                else:
                    result = execute_event_migration_plan(
                        conn, selected_project_id, migration_id, stored_plan, payload.plan_hash, timestamp,
                    )
                    conn.execute(
                        "UPDATE event_migration_runs SET status = '已执行', result_json = ?, executed_at = ? WHERE id = ?",
                        (json.dumps(result, ensure_ascii=False), timestamp, migration_id),
                    )
                    audit(conn, "execute_migration", "event_migration", migration_id, {
                        "plan_hash": payload.plan_hash, "canonical_count": result["canonical_count"],
                        "alias_count": result["alias_count"], "occurrence_count": result["occurrence_count"],
                        "physical_deleted": 0,
                    })
        except EventMigrationConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if stale:
            raise HTTPException(status_code=409, detail="待治理事件已发生变化，原预演已失效，请重新生成")
        return {"id": migration_id, "status": "已执行", "plan_hash": payload.plan_hash, "result": result}

    @api.get("/api/events/{event_id}")
    def get_event(event_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            item = resolve_canonical_event(conn, event_id, project_id(request))
            accessible_camera(conn, request, item["camera_id"])
            enrich_event_runtime(item)
            attach_event_evidence_availability([item], Path(request.app.state.storage_root))
            attach_event_attachments(conn, [item], project_id(request), Path(request.app.state.storage_root))
            attach_event_timelines(conn, [item], project_id(request))
        return item

    @api.post("/api/events/{event_id}/attachments", status_code=201)
    async def upload_event_attachments(
        event_id: str,
        request: Request,
        files: List[UploadFile] = File(...),
        caption: str = Form(default=""),
    ) -> Dict[str, Any]:
        if not files or len(files) > 6:
            raise HTTPException(status_code=422, detail="每次必须上传1至6张现场照片")
        guard_storage_write(request, "event_attachment", essential=True)
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            event = resolve_canonical_event(conn, event_id, selected_project_id)
            accessible_camera(conn, request, event["camera_id"])
            if event["state"] != "处置中":
                raise HTTPException(status_code=409, detail="只有处置中的事件可以上传现场照片")
            if request.state.user["id"] != event.get("assignee_user_id") and request.state.user["role"] != "平台管理员":
                raise HTTPException(status_code=403, detail="只有当前责任人或平台管理员可以上传现场照片")
            if not event.get("arrived_at"):
                raise HTTPException(status_code=409, detail="请先提交到场反馈，再上传本轮现场照片")
            canonical_event_id = str(event["canonical_event_id"])

        storage_root = Path(request.app.state.storage_root)
        event_root = (storage_root / "event_artifacts" / canonical_event_id).resolve()
        try:
            event_root.relative_to(storage_root.resolve())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="现场证据目录无效") from exc
        event_root.mkdir(parents=True, exist_ok=True)
        prepared: List[Dict[str, Any]] = []
        temporary_paths: List[Path] = []
        try:
            for upload in files:
                attachment_id = make_id("EVATT")
                temporary = event_root / ".{}.upload".format(attachment_id)
                temporary_paths.append(temporary)
                digest = hashlib.sha256()
                size_bytes = 0
                header = b""
                with temporary.open("wb") as handle:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        size_bytes += len(chunk)
                        if size_bytes > 10 * 1024 * 1024:
                            raise HTTPException(status_code=413, detail="单张现场照片不能超过10MB")
                        if len(header) < 16:
                            header = (header + chunk)[:16]
                        digest.update(chunk)
                        handle.write(chunk)
                detected = detect_event_image_type(header)
                if size_bytes == 0 or detected is None:
                    raise HTTPException(status_code=422, detail="仅支持内容有效的JPG、PNG或WebP现场照片")
                extension, content_type = detected
                original_name = Path(upload.filename or "现场照片{}".format(extension)).name.replace("\x00", "")[:240]
                prepared.append({
                    "id": attachment_id,
                    "temporary": temporary,
                    "target": event_root / "{}{}".format(attachment_id, extension),
                    "filename": original_name or "现场照片{}".format(extension),
                    "content_type": content_type,
                    "size_bytes": size_bytes,
                    "sha256": digest.hexdigest(),
                    "uri": "{}{}".format(attachment_id, extension),
                })

            moved_paths: List[Path] = []
            restored_paths: List[Path] = []
            result_rows: List[Dict[str, Any]] = []
            duplicate_count = 0
            timestamp = now_iso()
            try:
                with connection(db(request)) as conn:
                    event = resolve_canonical_event(conn, canonical_event_id, selected_project_id)
                    if event["state"] != "处置中" or not event.get("arrived_at"):
                        raise HTTPException(status_code=409, detail="事件状态已变化，请刷新后重试上传")
                    if request.state.user["id"] != event.get("assignee_user_id") and request.state.user["role"] != "平台管理员":
                        raise HTTPException(status_code=403, detail="当前账号已不是该事件的处置责任人")
                    for item in prepared:
                        duplicate = conn.execute(
                            "SELECT * FROM event_attachments WHERE project_id = ? AND event_id = ? AND sha256 = ?",
                            (selected_project_id, canonical_event_id, item["sha256"]),
                        ).fetchone()
                        if duplicate:
                            duplicate_count += 1
                            existing = dict(duplicate)
                            existing_path = resolve_event_attachment_path(storage_root, canonical_event_id, str(existing["uri"]))
                            if existing_path is None:
                                restore_target = event_root / str(existing["uri"])
                                if restore_target.parent != event_root:
                                    raise HTTPException(status_code=409, detail="历史现场证据路径无效，无法恢复")
                                item["temporary"].replace(restore_target)
                                restored_paths.append(restore_target)
                            else:
                                item["temporary"].unlink(missing_ok=True)
                            result_rows.append(existing)
                            continue
                        item["temporary"].replace(item["target"])
                        moved_paths.append(item["target"])
                        conn.execute(
                            """INSERT INTO event_attachments
                               (id,project_id,event_id,kind,filename,content_type,size_bytes,sha256,uri,caption,
                                uploaded_by_id,uploaded_by_name,created_at)
                               VALUES (?,?,?,'现场照片',?,?,?,?,?,?,?,?,?)""",
                            (
                                item["id"], selected_project_id, canonical_event_id, item["filename"], item["content_type"],
                                item["size_bytes"], item["sha256"], item["uri"], caption.strip()[:500],
                                request.state.user["id"], request.state.user["name"], timestamp,
                            ),
                        )
                        result_rows.append(dict(conn.execute("SELECT * FROM event_attachments WHERE id = ?", (item["id"],)).fetchone()))
                    audit(conn, "upload_attachment", "event", canonical_event_id, {
                        "attachment_ids": [row["id"] for row in result_rows],
                        "uploaded_count": len(result_rows) - duplicate_count,
                        "duplicate_count": duplicate_count,
                        "size_bytes": sum(int(item["size_bytes"]) for item in prepared),
                    })
            except Exception:
                for target in [*moved_paths, *restored_paths]:
                    target.unlink(missing_ok=True)
                raise
        finally:
            for temporary in temporary_paths:
                temporary.unlink(missing_ok=True)

        return {
            "items": [parse_event_attachment(row, storage_root) for row in result_rows],
            "uploaded": len(result_rows) - duplicate_count,
            "duplicates": duplicate_count,
        }

    @api.get("/api/events/{event_id}/attachments/{attachment_id}")
    def get_event_attachment(event_id: str, attachment_id: str, request: Request) -> FileResponse:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            event = resolve_canonical_event(conn, event_id, selected_project_id)
            accessible_camera(conn, request, event["camera_id"])
            row = conn.execute(
                "SELECT * FROM event_attachments WHERE id = ? AND project_id = ? AND event_id = ?",
                (attachment_id, selected_project_id, event["canonical_event_id"]),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="现场证据不存在")
        attachment = dict(row)
        target = resolve_event_attachment_path(Path(request.app.state.storage_root), str(attachment["event_id"]), str(attachment["uri"]))
        if target is None:
            raise HTTPException(status_code=404, detail="现场证据文件已缺失")
        return FileResponse(
            str(target), media_type=str(attachment["content_type"]), filename=str(attachment["filename"]),
            headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
        )

    @api.post("/api/events/{event_id}/work-order-syncs/{sync_id}/retry")
    def retry_event_work_order_sync(event_id: str, sync_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            event = resolve_canonical_event(conn, event_id, selected_project_id)
            accessible_camera(conn, request, event["camera_id"])
            canonical_event_id = str(event["canonical_event_id"])
            sync = conn.execute(
                "SELECT id FROM work_order_syncs WHERE id = ? AND project_id = ? AND event_id = ?",
                (sync_id, selected_project_id, canonical_event_id),
            ).fetchone()
            if not sync:
                raise HTTPException(status_code=404, detail="该事件的外部工单同步记录不存在")
        return retry_work_order_sync(sync_id, request)

    @api.get("/api/events/{event_id}/occurrences")
    def list_event_occurrences(
        event_id: str,
        request: Request,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
    ) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        offset = (page - 1) * page_size
        with connection(db(request)) as conn:
            event = resolve_canonical_event(conn, event_id, selected_project_id)
            accessible_camera(conn, request, event["camera_id"])
            canonical_id = str(event["canonical_event_id"])
            total = int(conn.execute(
                "SELECT COUNT(*) FROM event_occurrences WHERE project_id = ? AND event_id = ?",
                (selected_project_id, canonical_id),
            ).fetchone()[0])
            items = rows_to_dict(conn.execute(
                """SELECT * FROM event_occurrences WHERE project_id = ? AND event_id = ?
                   ORDER BY detected_at DESC LIMIT ? OFFSET ?""",
                (selected_project_id, canonical_id, page_size, offset),
            ).fetchall())
        for item in items:
            parse_json_fields(item, ["result_json"])
            item["result"] = item.pop("result_json") or {}
        attach_event_evidence_availability(items, Path(request.app.state.storage_root))
        return {
            "items": items, "total": total, "page": page, "page_size": page_size,
            "requested_event_id": event_id, "canonical_event_id": canonical_id,
            "migration_notice": event.get("migration_notice", ""),
        }

    @api.post("/api/events/{event_id}/transition")
    def transition_event(event_id: str, payload: EventTransition, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            selected_project_id = project_id(request)
            current = resolve_canonical_event(conn, event_id, selected_project_id)
            canonical_event_id = str(current["canonical_event_id"])
            accessible_camera(conn, request, current["camera_id"])
            state = current["state"]
            target = ""
            work_order_id = current["work_order_id"]
            feedback_dataset_id = current["feedback_dataset_id"]
            feedback_sample_id = ""
            feedback_dataset_version: Optional[int] = None
            assignee = str(current.get("assignee", ""))
            assignee_user_id = str(current.get("assignee_user_id", ""))
            assignee_team = str(current.get("assignee_team", ""))
            on_call_shift_id = str(current.get("on_call_shift_id", ""))
            dispatch_note = str(current.get("dispatch_note", ""))
            acceptance_note = str(current.get("acceptance_note", ""))
            arrival_note = str(current.get("arrival_note", ""))
            resolution_note = str(current.get("resolution_note", ""))
            review_note = str(current.get("review_note", ""))
            dispatched_at = current.get("dispatched_at")
            dispatch_deadline_at = current.get("dispatch_deadline_at")
            accepted_at = current.get("accepted_at")
            acceptance_deadline_at = current.get("acceptance_deadline_at")
            arrived_at = current.get("arrived_at")
            resolved_at = current.get("resolved_at")
            resolution_deadline_at = current.get("resolution_deadline_at")
            review_deadline_at = current.get("review_deadline_at")
            reviewed_at = current.get("reviewed_at")
            reviewer_id = str(current.get("reviewer_id", ""))
            reviewer = str(current.get("reviewer", ""))
            escalation_level = int(current.get("escalation_level", 0) or 0)
            escalated_at = current.get("escalated_at")
            closed_at = current.get("closed_at")
            acknowledged_at = current.get("acknowledged_at")
            previous_assignee_user_id = assignee_user_id
            previous_assignee = assignee
            timestamp = now_iso()

            def dispatch_assignment() -> Tuple[Dict[str, Any], Dict[str, Any]]:
                requested_user_id = payload.assignee_user_id.strip()
                if not requested_user_id:
                    raise HTTPException(status_code=422, detail="派单必须选择当前值班账号，不能自由填写姓名")
                user_row = conn.execute(
                    "SELECT id,name,email,org,role,status FROM users WHERE id = ?",
                    (requested_user_id,),
                ).fetchone()
                if not user_row or user_row["status"] != "启用":
                    raise HTTPException(status_code=422, detail="处置人账号不存在或已停用")
                shift_row = conn.execute(
                    """SELECT * FROM on_call_shifts WHERE project_id = ? AND status = '已排班'
                       AND starts_at <= ? AND ends_at > ? AND (user_id = ? OR backup_user_id = ?)
                       ORDER BY CASE WHEN user_id = ? THEN 0 ELSE 1 END, starts_at DESC LIMIT 1""",
                    (selected_project_id, timestamp, timestamp, requested_user_id, requested_user_id, requested_user_id),
                ).fetchone()
                if not shift_row:
                    raise HTTPException(status_code=409, detail="所选账号当前没有有效值班班次，请先在值班配置中排班")
                return dict(user_row), dict(shift_row)

            if payload.action == "confirm" and state == "待研判":
                target = "待派单"
                acknowledged_at = acknowledged_at or timestamp
                dispatch_deadline_at = (
                    datetime.now().astimezone() + timedelta(minutes=event_stage_minutes(current["level"], "dispatch"))
                ).isoformat(timespec="seconds")
            elif payload.action == "confirm_and_dispatch" and state == "待研判":
                assigned_user, assigned_shift = dispatch_assignment()
                target = "待接单"
                work_order_id = "WO-{}-{}".format(datetime.now().strftime("%Y%m%d"), uuid.uuid4().hex[:4].upper())
                assignee_user_id = str(assigned_user["id"])
                assignee = str(assigned_user["name"])
                assignee_team = str(assigned_shift["team_name"])
                on_call_shift_id = str(assigned_shift["id"])
                dispatch_note = payload.note.strip() or "请按事件要求完成现场核验与处置"
                dispatched_at = timestamp
                acceptance_deadline_at = (
                    datetime.now().astimezone() + timedelta(minutes=event_stage_minutes(current["level"], "acceptance"))
                ).isoformat(timespec="seconds")
                accepted_at = None
                acceptance_note = ""
                arrived_at = None
                arrival_note = ""
                resolution_deadline_at = None
                escalation_level = 0
                escalated_at = None
                acknowledged_at = acknowledged_at or timestamp
            elif payload.action == "reject" and state == "待研判":
                if not payload.note.strip():
                    raise HTTPException(status_code=422, detail="驳回事件必须填写误报原因，用于生成难例标注")
                target = "已驳回"
                acknowledged_at = acknowledged_at or timestamp
                if payload.feedback_dataset_id:
                    feedback_row = conn.execute(
                        "SELECT * FROM datasets WHERE id = ? AND project_id = ?",
                        (payload.feedback_dataset_id, project_id(request)),
                    ).fetchone()
                else:
                    feedback_row = conn.execute(
                        "SELECT * FROM datasets WHERE project_id = ? AND status != '空数据集' ORDER BY updated_at DESC LIMIT 1",
                        (project_id(request),),
                    ).fetchone()
                if not feedback_row:
                    raise HTTPException(status_code=409, detail="当前项目没有可接收难例的数据集")
                feedback_dataset_id = str(feedback_row["id"])
                feedback_sample_id, feedback_dataset_version = persist_event_feedback_sample(
                    conn, Path(request.app.state.storage_root), project_id(request), current, dict(feedback_row),
                    payload.note.strip(), request.state.user["name"],
                )
            elif payload.action == "dispatch" and state == "待派单":
                assigned_user, assigned_shift = dispatch_assignment()
                target = "待接单"
                work_order_id = "WO-{}-{}".format(datetime.now().strftime("%Y%m%d"), uuid.uuid4().hex[:4].upper())
                assignee_user_id = str(assigned_user["id"])
                assignee = str(assigned_user["name"])
                assignee_team = str(assigned_shift["team_name"])
                on_call_shift_id = str(assigned_shift["id"])
                dispatch_note = payload.note.strip() or "请按事件要求完成现场核验与处置"
                dispatched_at = timestamp
                acceptance_deadline_at = (
                    datetime.now().astimezone() + timedelta(minutes=event_stage_minutes(current["level"], "acceptance"))
                ).isoformat(timespec="seconds")
                accepted_at = None
                acceptance_note = ""
                arrived_at = None
                arrival_note = ""
                resolution_deadline_at = None
                escalation_level = 0
                escalated_at = None
                acknowledged_at = acknowledged_at or timestamp
            elif payload.action == "reassign" and state in {"待接单", "处置中"}:
                if not payload.note.strip():
                    raise HTTPException(status_code=422, detail="重新派单必须填写原因")
                assigned_user, assigned_shift = dispatch_assignment()
                if str(assigned_user["id"]) == assignee_user_id:
                    raise HTTPException(status_code=422, detail="重新派单必须选择不同的值班人员")
                target = "待接单"
                assignee_user_id = str(assigned_user["id"])
                assignee = str(assigned_user["name"])
                assignee_team = str(assigned_shift["team_name"])
                on_call_shift_id = str(assigned_shift["id"])
                dispatch_note = payload.note.strip()
                dispatched_at = timestamp
                acceptance_note = ""
                accepted_at = None
                arrival_note = ""
                arrived_at = None
                acceptance_deadline_at = (
                    datetime.now().astimezone() + timedelta(minutes=event_stage_minutes(current["level"], "acceptance"))
                ).isoformat(timespec="seconds")
                resolution_deadline_at = None
                escalation_level = 0
                escalated_at = None
            elif payload.action == "accept" and state == "待接单":
                if not assignee_user_id or request.state.user["id"] != assignee_user_id:
                    raise HTTPException(status_code=403, detail="只有当前被派单人可以确认接单")
                target = "处置中"
                acceptance_note = payload.note.strip() or "处置人已确认接单"
                accepted_at = timestamp
                arrival_note = ""
                arrived_at = None
                resolution_deadline_at = (
                    datetime.now().astimezone() + timedelta(minutes=event_stage_minutes(current["level"], "resolution"))
                ).isoformat(timespec="seconds")
                escalation_level = 0
                escalated_at = None
            elif payload.action == "arrive" and state == "处置中":
                if not assignee_user_id or request.state.user["id"] != assignee_user_id:
                    raise HTTPException(status_code=403, detail="只有当前责任人可以提交到场反馈")
                if arrived_at:
                    raise HTTPException(status_code=409, detail="该事件已记录到场时间，不能覆盖既有事实")
                if not payload.note.strip():
                    raise HTTPException(status_code=422, detail="到场反馈必须填写现场位置和初步情况")
                target = "处置中"
                arrival_note = payload.note.strip()
                arrived_at = timestamp
            elif payload.action == "resolve" and state == "处置中":
                if not payload.note.strip():
                    raise HTTPException(status_code=422, detail="提交处置结果必须填写现场核验和实际处置内容")
                if assignee_user_id and request.state.user["id"] != assignee_user_id and request.state.user["role"] != "平台管理员":
                    raise HTTPException(status_code=403, detail="只有被派单人或平台管理员可以提交处置结果")
                if not arrived_at:
                    raise HTTPException(status_code=409, detail="请先由当前责任人提交到场反馈")
                if not event_has_valid_disposition_evidence(conn, current, Path(request.app.state.storage_root)):
                    raise HTTPException(status_code=409, detail="请先上传至少一张本轮到场后的有效现场照片")
                target = "待复核"
                resolution_note = payload.note.strip()
                resolved_at = timestamp
                review_deadline_at = (
                    datetime.now().astimezone() + timedelta(minutes=event_stage_minutes(current["level"], "review"))
                ).isoformat(timespec="seconds")
                escalation_level = 0
                escalated_at = None
            elif payload.action == "close" and state == "待复核":
                if not payload.note.strip():
                    raise HTTPException(status_code=422, detail="复核闭环必须填写复核意见")
                if assignee_user_id and request.state.user["id"] == assignee_user_id:
                    raise HTTPException(status_code=409, detail="处置人与复核人不能是同一账号，请由另一名研判人员复核")
                if not event_has_valid_disposition_evidence(conn, current, Path(request.app.state.storage_root)):
                    raise HTTPException(status_code=409, detail="现场证据文件缺失，补齐可读取图片后才能复核闭环")
                target = "已闭环"
                review_note = payload.note.strip()
                reviewed_at = timestamp
                reviewer_id = str(request.state.user["id"])
                reviewer = str(request.state.user["name"])
                closed_at = timestamp
            elif payload.action == "reopen" and state in ["已驳回", "已闭环"]:
                target = "待研判"
                work_order_id = ""
                assignee_user_id = ""
                assignee = ""
                assignee_team = ""
                on_call_shift_id = ""
                dispatch_note = ""
                acceptance_note = ""
                arrival_note = ""
                resolution_note = ""
                review_note = ""
                dispatched_at = None
                dispatch_deadline_at = None
                accepted_at = None
                acceptance_deadline_at = None
                arrived_at = None
                resolved_at = None
                resolution_deadline_at = None
                review_deadline_at = None
                reviewed_at = None
                reviewer_id = ""
                reviewer = ""
                escalation_level = 0
                escalated_at = None
                closed_at = None
            else:
                raise HTTPException(status_code=409, detail="状态 {} 不允许执行 {}".format(state, payload.action))
            conn.execute(
                """UPDATE events SET state = ?, work_order_id = ?, feedback_dataset_id = ?, assignee = ?, assignee_user_id = ?,
                   assignee_team = ?, on_call_shift_id = ?, dispatch_note = ?, acceptance_note = ?, arrival_note = ?, resolution_note = ?, review_note = ?,
                   dispatched_at = ?, dispatch_deadline_at = ?, accepted_at = ?, acceptance_deadline_at = ?, arrived_at = ?, resolved_at = ?, resolution_deadline_at = ?,
                   review_deadline_at = ?, reviewed_at = ?, reviewer_id = ?, reviewer = ?, escalation_level = ?, escalated_at = ?,
                   closed_at = ?, acknowledged_at = ?, updated_at = ?
                   WHERE id = ?""",
                (
                    target, work_order_id, feedback_dataset_id, assignee, assignee_user_id, assignee_team, on_call_shift_id,
                    dispatch_note, acceptance_note, arrival_note, resolution_note, review_note, dispatched_at, dispatch_deadline_at,
                    accepted_at, acceptance_deadline_at, arrived_at, resolved_at, resolution_deadline_at, review_deadline_at,
                    reviewed_at, reviewer_id, reviewer, escalation_level,
                    escalated_at, closed_at, acknowledged_at, timestamp, canonical_event_id,
                ),
            )
            work_order_syncs_queued = 0
            work_order_operation = {
                "dispatch": "create",
                "confirm_and_dispatch": "create",
                "accept": "accept",
                "arrive": "arrive",
                "reassign": "reassign",
                "resolve": "resolve",
                "close": "close",
            }.get(payload.action)
            if work_order_operation:
                event_for_sync = scoped_row_or_404(conn, "events", canonical_event_id, selected_project_id)
                work_order_syncs_queued = enqueue_work_order_syncs(
                    conn,
                    selected_project_id,
                    event_for_sync,
                    work_order_operation,
                    work_order_id,
                    {"transition_action": payload.action, "from": state, "to": target, "actor": request.state.user["name"]},
                    timestamp,
                )
            if payload.action in {"dispatch", "confirm_and_dispatch", "reassign"}:
                insert_user_notification(
                    conn, selected_project_id, assignee_user_id, "事件派单", "新的事件处置工单待接单",
                    "{} · {} · {}，请在 {} 前确认接单。".format(canonical_event_id, current["type"], current["place"], acceptance_deadline_at),
                    "高" if current["level"] == "高" else "中", "event", canonical_event_id, timestamp,
                )
                if payload.action == "reassign" and previous_assignee_user_id:
                    insert_user_notification(
                        conn, selected_project_id, previous_assignee_user_id, "事件改派", "事件已重新派单",
                        "{} 已由 {} 改派给 {}，原处置责任已解除。".format(canonical_event_id, request.state.user["name"], assignee),
                        "信息", "event", canonical_event_id, timestamp,
                    )
            elif payload.action == "resolve":
                reviewer_rows = conn.execute(
                    """SELECT DISTINCT u.*,pm.role AS member_role,pm.permissions_json FROM users u
                       LEFT JOIN project_members pm ON pm.user_id = u.id AND pm.project_id = ?
                       WHERE u.status = '启用'""",
                    (selected_project_id,),
                ).fetchall()
                for reviewer_row in reviewer_rows:
                    candidate = dict(reviewer_row)
                    role = str(candidate.get("member_role") or candidate.get("role") or "")
                    permissions = effective_permissions(role, candidate.get("permissions_json"))
                    if str(candidate["id"]) != assignee_user_id and ("*" in permissions or "event.manage" in permissions):
                        insert_user_notification(
                            conn, selected_project_id, str(candidate["id"]), "事件复核", "事件处置结果待复核",
                            "{} · {} 已提交处置结果，请在 {} 前完成复核。".format(canonical_event_id, assignee, review_deadline_at),
                            "中", "event", canonical_event_id, timestamp,
                        )
            elif payload.action == "close" and assignee_user_id:
                insert_user_notification(
                    conn, selected_project_id, assignee_user_id, "事件闭环", "事件已复核闭环",
                    "{} 已由 {} 复核通过。".format(canonical_event_id, reviewer), "信息", "event", canonical_event_id, timestamp,
                )
            audit(conn, payload.action, "event", canonical_event_id, {
                "from": state, "to": target, "note": payload.note,
                "assignee_user_id": assignee_user_id, "assignee": assignee, "assignee_team": assignee_team,
                "on_call_shift_id": on_call_shift_id, "work_order_id": work_order_id,
                "dispatch_deadline_at": dispatch_deadline_at, "resolution_deadline_at": resolution_deadline_at,
                "acceptance_deadline_at": acceptance_deadline_at, "accepted_at": accepted_at,
                "arrived_at": arrived_at, "arrival_note": arrival_note,
                "previous_assignee_user_id": previous_assignee_user_id if payload.action == "reassign" else "",
                "previous_assignee": previous_assignee if payload.action == "reassign" else "",
                "review_deadline_at": review_deadline_at, "reviewer_id": reviewer_id, "reviewer": reviewer,
                "feedback_dataset_id": feedback_dataset_id, "feedback_sample_id": feedback_sample_id,
                "feedback_dataset_version": feedback_dataset_version, "requested_event_id": event_id,
                "work_order_syncs_queued": work_order_syncs_queued,
            })
            item = scoped_row_or_404(conn, "events", canonical_event_id, project_id(request))
            item["requested_event_id"] = event_id
            item["canonical_event_id"] = canonical_event_id
            item["migrated_alias"] = event_id != canonical_event_id
            item["migration_notice"] = current.get("migration_notice", "")
            enrich_event_runtime(item)
            attach_event_evidence_availability([item], Path(request.app.state.storage_root))
            attach_event_attachments(conn, [item], project_id(request), Path(request.app.state.storage_root))
            attach_event_timelines(conn, [item], project_id(request))
        return item

    @api.post("/api/events/batch-transition")
    def batch_transition_events(payload: EventBatchTransition, request: Request) -> Dict[str, Any]:
        if payload.action not in {"confirm", "confirm_and_dispatch"}:
            raise HTTPException(status_code=422, detail="批量研判仅支持确认有效或确认并派单")
        if payload.action == "confirm_and_dispatch" and not payload.assignee_user_id.strip():
            raise HTTPException(status_code=422, detail="批量确认并派单必须选择当前值班账号")
        succeeded: List[Dict[str, Any]] = []
        failed: List[Dict[str, str]] = []
        for event_id in dict.fromkeys(payload.event_ids):
            try:
                succeeded.append(transition_event(
                    event_id,
                    EventTransition(
                        action=payload.action, note=payload.note,
                        assignee_user_id=payload.assignee_user_id,
                        assignee=payload.assignee, assignee_team=payload.assignee_team,
                    ),
                    request,
                ))
            except HTTPException as exc:
                failed.append({"id": event_id, "error": str(exc.detail)})
        return {
            "requested": len(dict.fromkeys(payload.event_ids)),
            "succeeded": succeeded,
            "failed": failed,
        }

    @api.delete("/api/events/{event_id}")
    def delete_event(event_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "events", event_id, selected_project_id)
            accessible_camera(conn, request, current["camera_id"])
            if current.get("merged_into_event_id"):
                raise HTTPException(status_code=409, detail="该记录是历史聚合别名，请打开主事件处理；审计证据不能单独删除")
            if current.get("migration_run_id"):
                raise HTTPException(status_code=409, detail="历史治理后的事件和发生明细必须保留用于审计，不能物理删除")
            if conn.execute(
                "SELECT 1 FROM work_order_syncs WHERE project_id = ? AND event_id = ? LIMIT 1",
                (selected_project_id, event_id),
            ).fetchone():
                raise HTTPException(status_code=409, detail="该事件已有外部工单同步证据，必须保留用于审计，不能物理删除")
            if conn.execute(
                "SELECT 1 FROM event_attachments WHERE project_id = ? AND event_id = ? LIMIT 1",
                (selected_project_id, event_id),
            ).fetchone():
                raise HTTPException(status_code=409, detail="该事件已有现场图片证据，必须保留用于审计，不能物理删除")
            if current["state"] not in {"已驳回", "已闭环"}:
                raise HTTPException(status_code=409, detail="只有已驳回或已闭环的事件可以删除")
            conn.execute("DELETE FROM events WHERE id = ? AND project_id = ?", (event_id, selected_project_id))
            audit(conn, "delete", "event", event_id, {"state": current["state"]})
        return {"deleted": True, "id": event_id}

    @api.get("/api/evaluations")
    def list_evaluations(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM evaluations WHERE project_id = ? ORDER BY created_at DESC", (project_id(request),)).fetchall())
        storage_root = Path(request.app.state.storage_root)
        return {"items": [parse_evaluation(item, storage_root) for item in items], "total": len(items)}

    def load_evaluation_context(selected_project_id: str, values: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        def load_execution_model(conn: sqlite3.Connection, model_id: str) -> Dict[str, Any]:
            model = parse_model(scoped_row_or_404(conn, "models", model_id, selected_project_id))
            if model.get("deleted_at"):
                raise HTTPException(status_code=404, detail="评测模型版本已删除")
            runtime = dict(model.get("runtime") or {})
            integration_id = str(runtime.get("integration_id", ""))
            if integration_id:
                integration = conn.execute(
                    "SELECT * FROM integrations WHERE id = ? AND project_id = ?",
                    (integration_id, selected_project_id),
                ).fetchone()
                if not integration:
                    raise HTTPException(status_code=409, detail="模型绑定的推理服务集成不存在")
                runtime.setdefault("endpoint", integration["endpoint"])
                runtime.setdefault("secret_ref", integration["secret_ref"])
                runtime.setdefault("provider", integration["provider"])
            model["runtime"] = runtime
            return model

        media: List[Dict[str, Any]] = []
        with connection(resolved_path) as conn:
            model = load_execution_model(conn, str(values.get("model_id", "")))
            baseline_model = load_execution_model(conn, str(values.get("baseline_model_id", ""))) if values.get("baseline_model_id") else None
            if values.get("dataset_id"):
                dataset = scoped_row_or_404(conn, "datasets", str(values["dataset_id"]), selected_project_id)
                sample_rows = conn.execute(
                    """SELECT * FROM dataset_samples WHERE dataset_id = ? AND project_id = ?
                       AND version <= ?
                       ORDER BY CASE split WHEN 'test' THEN 0 WHEN 'val' THEN 1 WHEN 'validation' THEN 1 WHEN 'train' THEN 2 ELSE 3 END,
                                created_at DESC""",
                    (values["dataset_id"], selected_project_id, int(dataset["version"])),
                )
                found_samples = False
                for sample_row in sample_rows:
                    found_samples = True
                    sample = dict(sample_row)
                    try:
                        sample_metadata = json.loads(sample.get("metadata_json") or "{}")
                    except json.JSONDecodeError:
                        sample_metadata = {}
                    override = effective_sample_annotation(
                        conn,
                        str(values["dataset_id"]),
                        selected_project_id,
                        str(sample["id"]),
                        int(dataset["version"]),
                        str(sample.get("label_uri", "")),
                    )
                    if values.get("gate_profile") == "production" and dataset_sample_review(sample, override if override.get("version") is not None else None)["status"] != "approved":
                        continue
                    label_uri = str(override.get("label_uri", ""))
                    asset_path = dataset_artifacts_root / str(values["dataset_id"]) / str(sample["uri"])
                    label_path = dataset_artifacts_root / str(values["dataset_id"]) / label_uri if label_uri else None
                    media.append({
                        "id": sample["id"], "media_type": sample["media_type"], "path": str(asset_path),
                        "label_path": str(label_path) if label_path else "", "dataset_id": dataset["id"],
                        "metadata": sample_metadata, "split": sample.get("split", "unassigned"),
                    })
                    if len(media) >= int(values.get("max_samples", 100)):
                        break
                if not found_samples:
                    raise HTTPException(status_code=409, detail="所选数据集没有可执行的媒体样本")
                if values.get("gate_profile") == "production" and not media:
                    raise HTTPException(status_code=422, detail="所选数据集没有已复核且带真值的生产评测样本")
            if values.get("camera_id"):
                camera = parse_camera(scoped_row_or_404(conn, "cameras", str(values["camera_id"]), selected_project_id))
                if str(camera.get("status", "")) != "在线":
                    raise HTTPException(status_code=409, detail="所选视频点位当前不在线，不能作为评测输入")
                runtime_row = conn.execute(
                    "SELECT source_uri,state,desired_state FROM camera_stream_states WHERE camera_id = ? AND project_id = ?",
                    (camera["id"], selected_project_id),
                ).fetchone()
                runtime_source = str(runtime_row["source_uri"] or "").strip() if runtime_row else ""
                source_uri = runtime_source or str(camera["stream_uri"] or "").strip()
                if not source_uri:
                    detail = "所选国标点位尚未请求播放，请先在视频资源中启动点播" if camera.get("protocol") == "GB28181" else "所选视频点位尚未配置真实流地址"
                    raise HTTPException(status_code=409, detail=detail)
                media.append({
                    "id": camera["id"], "media_type": "video", "path": source_uri,
                    "label_path": "", "camera_id": camera["id"],
                })
        return model, baseline_model, media

    def run_evaluation_task(entity_id: str, selected_project_id: str, values: Dict[str, Any], cancel_event: threading.Event) -> None:
        started_at = now_iso()
        sample_results: Dict[str, List[Dict[str, Any]]] = {"primary": [], "baseline": []}
        with connection(resolved_path) as conn:
            conn.execute(
                "UPDATE evaluations SET status = '运行中', phase = '准备输入', progress = 3, error = '', started_at = ?, completed_at = NULL, updated_at = ? WHERE id = ? AND project_id = ?",
                (started_at, started_at, entity_id, selected_project_id),
            )

        def update_progress(phase: str, progress: int) -> None:
            with connection(resolved_path) as progress_conn:
                progress_conn.execute(
                    "UPDATE evaluations SET phase = ?, progress = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                    (phase, progress, now_iso(), entity_id, selected_project_id),
                )

        try:
            model, baseline_model, media = load_evaluation_context(selected_project_id, values)

            def evaluation_secret_resolver(secret_ref: str) -> Optional[str]:
                with connection(resolved_path) as secret_conn:
                    return resolve_secret_value(secret_conn, selected_project_id, secret_ref)

            evaluation_artifact_dir = Path(api.state.storage_root) / "evaluation_artifacts" / entity_id
            shutil.rmtree(evaluation_artifact_dir, ignore_errors=True)
            outcome = api.state.evaluation_executor.execute(
                model=model,
                media=media,
                evaluation_type=str(values.get("type", "综合评测")),
                gates=values.get("gates") if isinstance(values.get("gates"), dict) else {},
                baseline_model=baseline_model,
                max_video_frames=int(values.get("max_video_frames", 30)),
                prompt=str(values.get("prompt", "")),
                secret_resolver=evaluation_secret_resolver,
                progress_callback=update_progress,
                cancel_check=cancel_event.is_set,
                artifact_dir=evaluation_artifact_dir,
                artifact_url_prefix="/api/evaluations/{}/artifacts".format(entity_id),
            )
            outcome["report"]["bindings"] = {
                "model_id": model["id"],
                "baseline_model_id": baseline_model["id"] if baseline_model else "",
                "dataset_id": str(values.get("dataset_id", "")),
                "camera_id": str(values.get("camera_id", "")),
            }
            status = outcome["status"]
            score = outcome["score"]
            data_size = outcome["data_size"]
            report = outcome["report"]
            sample_results = outcome.get("sample_results") if isinstance(outcome.get("sample_results"), dict) else sample_results
            error = ""
            phase = "报告已生成"
        except Exception as exc:
            cancelled = cancel_event.is_set()
            status = "已取消" if cancelled else "失败"
            score = 0.0
            data_size = "0 帧"
            error = ("用户取消任务" if cancelled else str(exc))[:500]
            phase = "已取消" if cancelled else "执行失败"
            report = {
                "schema_version": 1,
                "execution_mode": "real_inference",
                "evaluation_type": str(values.get("type", "综合评测")),
                "bindings": {
                    "model_id": str(values.get("model_id", "")),
                    "baseline_model_id": str(values.get("baseline_model_id", "")),
                    "dataset_id": str(values.get("dataset_id", "")),
                    "camera_id": str(values.get("camera_id", "")),
                },
                "error": error,
                "executed_at": now_iso(),
            }

        completed_at = now_iso()
        report["error"] = error
        with connection(resolved_path) as conn:
            conn.execute("DELETE FROM evaluation_samples WHERE evaluation_id = ? AND project_id = ?", (entity_id, selected_project_id))
            sample_rows = []
            for model_role in ("primary", "baseline"):
                role_samples = sample_results.get(model_role, []) if isinstance(sample_results, dict) else []
                metric_mode = str((((report.get(model_role) or {}).get("metrics") or {}).get("metric_mode", "detection")))
                for sequence, sample in enumerate(role_samples if isinstance(role_samples, list) else []):
                    outcome_values = sample.get("semantic_outcome") if metric_mode == "semantic" else sample.get("detection_outcome")
                    outcome_values = outcome_values if isinstance(outcome_values, dict) else {}
                    sample_rows.append((
                        make_id("EVS"), selected_project_id, entity_id, model_role,
                        int(sample.get("sequence", sequence)), str(sample.get("input_id", "")), float(sample.get("timestamp_ms", 0) or 0),
                        str(sample.get("status", "completed")), float(sample.get("latency_ms", 0) or 0),
                        int(outcome_values.get("true_positives", 0) or 0), int(outcome_values.get("false_positives", 0) or 0),
                        int(outcome_values.get("false_negatives", 0) or 0), int(outcome_values.get("true_negatives", 0) or 0),
                        json.dumps(sample.get("detections") or [], ensure_ascii=False), json.dumps(sample.get("ground_truth") or [], ensure_ascii=False),
                        json.dumps(sample.get("semantic_ground_truth"), ensure_ascii=False), json.dumps(sample.get("semantic") or {}, ensure_ascii=False),
                        json.dumps(sample.get("result") or {}, ensure_ascii=False), str(sample.get("input_image_uri", "")),
                        str(sample.get("annotated_image_uri", "")), str(sample.get("error", ""))[:500], completed_at,
                    ))
            if sample_rows:
                conn.executemany(
                    """INSERT INTO evaluation_samples
                       (id,project_id,evaluation_id,model_role,sequence,input_id,timestamp_ms,status,latency_ms,
                        true_positives,false_positives,false_negatives,true_negatives,detections_json,ground_truth_json,
                        semantic_ground_truth_json,semantic_json,result_json,input_image_uri,annotated_image_uri,error,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    sample_rows,
                )
            conn.execute(
                """UPDATE evaluations SET data_size = ?, score = ?, status = ?, phase = ?, progress = 100,
                   report_json = ?, error = ?, completed_at = ?, updated_at = ? WHERE id = ? AND project_id = ?""",
                (data_size, score, status, phase, json.dumps(report, ensure_ascii=False), error, completed_at, completed_at, entity_id, selected_project_id),
            )
            if status == "通过" and bool((report.get("gate_summary") or {}).get("release_eligible")):
                model_row = conn.execute("SELECT status FROM models WHERE id = ? AND project_id = ?", (values.get("model_id"), selected_project_id)).fetchone()
                if model_row and model_row["status"] == "待评测" and report.get("primary"):
                    conn.execute(
                        "UPDATE models SET status = '评测通过', score = ?, latency_ms = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                        (score, report["primary"]["metrics"]["p95_latency_ms"], completed_at, values.get("model_id"), selected_project_id),
                    )
            audit(conn, "complete", "evaluation", entity_id, {"status": status, "score": score, "error": error})
        api.state.evaluation_cancel_events.pop(entity_id, None)

    @api.post("/api/evaluations", status_code=201)
    def create_evaluation(payload: EvaluationCreate, request: Request) -> Dict[str, Any]:
        guard_storage_write(request, "evaluation")
        entity_id = make_id("EVAL")
        timestamp = now_iso()
        values = payload.model_dump()
        selected_project_id = project_id(request)
        if not values["model_id"]:
            raise HTTPException(status_code=422, detail="请选择当前项目的主评测模型版本")
        if bool(values["dataset_id"]) == bool(values["camera_id"]):
            raise HTTPException(status_code=422, detail="评测数据集与视频回放点位必须且只能选择一个")
        if values["baseline_model_id"] and values["baseline_model_id"] == values["model_id"]:
            raise HTTPException(status_code=422, detail="A/B基线模型不能与主评测模型相同")
        if values["camera_id"] and "性能" not in str(values.get("type", "")):
            raise HTTPException(status_code=422, detail="视频点位没有人工真值，只能创建性能/接口契约评测；准确率评测请选择已复核数据集")
        model, _, media = load_evaluation_context(selected_project_id, values)
        if values["dataset_id"]:
            training_dataset_id = str((model.get("lineage") or {}).get("dataset_id", "")).strip()
            if training_dataset_id and training_dataset_id == str(values["dataset_id"]):
                raise HTTPException(status_code=422, detail="独立评测不能使用训练数据集本身，请选择未参与训练的数据集")
            with connection(db(request)) as conn:
                evaluation_dataset = scoped_row_or_404(conn, "datasets", str(values["dataset_id"]), selected_project_id)
                preflight = dataset_preflight_report(
                    conn,
                    Path(request.app.state.storage_root),
                    evaluation_dataset,
                    selected_project_id,
                    compare_dataset_id=training_dataset_id,
                )
            values["data_preflight"] = preflight
            accuracy_evaluation = "性能" not in str(values.get("type", ""))
            quality_blockers = (
                list(preflight["production_evaluation_blocking_issues"])
                if values["gate_profile"] == "production"
                else [
                    issue for issue in preflight["blocking_issues"]
                    if training_dataset_id or accuracy_evaluation
                ]
            )
            if quality_blockers:
                raise HTTPException(
                    status_code=422,
                    detail="评测数据体检未通过：{}".format("；".join(quality_blockers[:4])),
                )
        values["gates"] = normalize_evaluation_gates(model, values)
        if values["gate_profile"] == "production":
            expected_inputs = min(int(values["max_samples"]), len(media)) if values["dataset_id"] else int(values["max_video_frames"])
            required_inputs = int(values["gates"]["min_samples"])
            if expected_inputs < required_inputs:
                raise HTTPException(
                    status_code=422,
                    detail="生产评测至少需要 {} 个输入，当前最多只有 {} 个；请补充数据或改用探索评测".format(required_inputs, expected_inputs),
                )
            if not values["dataset_id"] and "性能" not in values["type"]:
                raise HTTPException(status_code=422, detail="生产准确率评测必须绑定带真值标注的数据集；视频点位只能用于性能或探索评测")
        display_version = "{} {}".format(model["name"], model["version"])
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO evaluations
                   (id,project_id,name,model_version,type,data_size,score,status,data_origin,report_json,progress,phase,error,config_json,created_by,started_at,completed_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,0,'排队中','real','{}',0,'等待启动','',?,?,NULL,NULL,?,?)""",
                (entity_id, selected_project_id, values["name"], display_version, values["type"], "待执行", json.dumps(values, ensure_ascii=False), request.state.user["name"], timestamp, timestamp),
            )
            audit(conn, "create", "evaluation", entity_id, {
                "model_id": values["model_id"], "baseline_model_id": values["baseline_model_id"],
                "dataset_id": values["dataset_id"], "camera_id": values["camera_id"], "task_mode": values["task_mode"],
                "gate_profile": values["gate_profile"],
            })
        if not values["task_mode"]:
            run_evaluation_task(entity_id, selected_project_id, values, threading.Event())
        with connection(db(request)) as conn:
            item = scoped_row_or_404(conn, "evaluations", entity_id, selected_project_id)
        return parse_evaluation(item, Path(request.app.state.storage_root))

    @api.post("/api/evaluations/{evaluation_id}/actions")
    def evaluation_action(evaluation_id: str, payload: JobAction, request: Request) -> Dict[str, Any]:
        if payload.action not in {"start", "cancel", "retry"}:
            raise HTTPException(status_code=400, detail="不支持的评测任务动作")
        if payload.action == "start":
            guard_storage_write(request, "evaluation")
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            item = parse_evaluation(scoped_row_or_404(conn, "evaluations", evaluation_id, selected_project_id))
        if payload.action == "cancel":
            if item["status"] not in {"运行中", "排队中"}:
                raise HTTPException(status_code=409, detail="当前评测任务不在运行或排队中")
            event = api.state.evaluation_cancel_events.get(evaluation_id)
            if event:
                event.set()
            timestamp = now_iso()
            with connection(db(request)) as conn:
                if item["status"] == "排队中":
                    conn.execute("UPDATE evaluations SET status = '已取消', phase = '已取消', progress = 100, completed_at = ?, updated_at = ? WHERE id = ?", (timestamp, timestamp, evaluation_id))
                else:
                    conn.execute("UPDATE evaluations SET phase = '正在取消', updated_at = ? WHERE id = ?", (timestamp, evaluation_id))
                audit(conn, "cancel", "evaluation", evaluation_id)
                result = scoped_row_or_404(conn, "evaluations", evaluation_id, selected_project_id)
            return parse_evaluation(result, Path(request.app.state.storage_root))
        if payload.action == "retry":
            if item["status"] not in {"失败", "已取消", "未通过"}:
                raise HTTPException(status_code=409, detail="只有失败、已取消或未通过的任务可以重试")
            timestamp = now_iso()
            with connection(db(request)) as conn:
                feedback_count = int(conn.execute(
                    "SELECT COUNT(*) FROM evaluation_samples WHERE evaluation_id = ? AND project_id = ? AND feedback_sample_id != ''",
                    (evaluation_id, selected_project_id),
                ).fetchone()[0])
                if feedback_count:
                    raise HTTPException(status_code=409, detail="该评测已有 {} 条失败样本回流，不能覆盖原证据；请新建评测任务".format(feedback_count))
                conn.execute("""UPDATE evaluations SET status = '排队中', phase = '等待启动', progress = 0, data_size = '待执行',
                           score = 0, report_json = '{}', error = '', started_at = NULL, completed_at = NULL, updated_at = ? WHERE id = ?""", (timestamp, evaluation_id))
                audit(conn, "retry", "evaluation", evaluation_id)
                result = scoped_row_or_404(conn, "evaluations", evaluation_id, selected_project_id)
            return parse_evaluation(result, Path(request.app.state.storage_root))
        if item["status"] != "排队中":
            raise HTTPException(status_code=409, detail="只有排队中的评测任务可以启动")
        cancel_event = threading.Event()
        api.state.evaluation_cancel_events[evaluation_id] = cancel_event
        thread = threading.Thread(
            target=run_evaluation_task,
            args=(evaluation_id, selected_project_id, item["config"], cancel_event),
            name="evaluation-{}".format(evaluation_id),
            daemon=True,
        )
        with connection(db(request)) as conn:
            conn.execute("UPDATE evaluations SET status = '运行中', phase = '准备输入', progress = 2, updated_at = ? WHERE id = ?", (now_iso(), evaluation_id))
            audit(conn, "start", "evaluation", evaluation_id)
            result = scoped_row_or_404(conn, "evaluations", evaluation_id, selected_project_id)
        thread.start()
        return parse_evaluation(result, Path(request.app.state.storage_root))

    @api.get("/api/evaluations/{evaluation_id}")
    def get_evaluation(evaluation_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            item = scoped_row_or_404(conn, "evaluations", evaluation_id, project_id(request))
        return parse_evaluation(item, Path(request.app.state.storage_root))

    @api.get("/api/evaluations/{evaluation_id}/samples")
    def list_evaluation_samples(
        evaluation_id: str,
        request: Request,
        model_role: str = Query(default="primary", pattern="^(primary|baseline)$"),
        status: str = Query(default=""),
        failure_only: bool = Query(default=False),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=24, ge=1, le=100),
    ) -> Dict[str, Any]:
        storage_root = Path(request.app.state.storage_root)
        clauses = ["project_id = ?", "evaluation_id = ?", "model_role = ?"]
        params: List[Any] = [project_id(request), evaluation_id, model_role]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if failure_only:
            clauses.append("(status != 'completed' OR false_positives > 0 OR false_negatives > 0)")
        where = " AND ".join(clauses)
        with connection(db(request)) as conn:
            evaluation_row = scoped_row_or_404(conn, "evaluations", evaluation_id, project_id(request))
            failure_total = int(conn.execute(
                """SELECT COUNT(*) FROM evaluation_samples WHERE project_id = ? AND evaluation_id = ? AND model_role = ?
                   AND (status != 'completed' OR false_positives > 0 OR false_negatives > 0)""",
                (project_id(request), evaluation_id, model_role),
            ).fetchone()[0])
            feedback_total = int(conn.execute(
                """SELECT COUNT(*) FROM evaluation_samples WHERE project_id = ? AND evaluation_id = ? AND model_role = ?
                   AND feedback_sample_id != ''""",
                (project_id(request), evaluation_id, model_role),
            ).fetchone()[0])
            artifact_rows = rows_to_dict(conn.execute(
                """SELECT sequence,input_id,input_image_uri,annotated_image_uri FROM evaluation_samples
                   WHERE project_id = ? AND evaluation_id = ? AND model_role = ?""",
                (project_id(request), evaluation_id, model_role),
            ).fetchall())
            total = int(conn.execute("SELECT COUNT(*) FROM evaluation_samples WHERE {}".format(where), params).fetchone()[0])
            summary = conn.execute(
                """SELECT COALESCE(SUM(true_positives),0) AS true_positives,
                          COALESCE(SUM(false_positives),0) AS false_positives,
                          COALESCE(SUM(false_negatives),0) AS false_negatives,
                          COALESCE(SUM(true_negatives),0) AS true_negatives,
                          COALESCE(AVG(latency_ms),0) AS mean_latency_ms
                   FROM evaluation_samples WHERE {}""".format(where),
                params,
            ).fetchone()
            rows = rows_to_dict(conn.execute(
                """SELECT * FROM evaluation_samples WHERE {} ORDER BY sequence
                   LIMIT ? OFFSET ?""".format(where),
                (*params, page_size, (page - 1) * page_size),
            ).fetchall())
        evaluation = parse_evaluation(dict(evaluation_row), storage_root)
        role_report = (evaluation.get("report") or {}).get(model_role) or {}
        previews = role_report.get("previews") if isinstance(role_report, dict) else []
        previews = previews if isinstance(previews, list) else []
        metrics = role_report.get("metrics") if isinstance(role_report, dict) else {}
        metrics = metrics if isinstance(metrics, dict) else {}
        metric_mode = str(metrics.get("metric_mode", "detection"))
        all_inputs_labeled = (
            int(metrics.get("total_inputs", 0) or 0) > 0
            and int(metrics.get("labeled_inputs", 0) or 0) >= int(metrics.get("total_inputs", 0) or 0)
        )
        preview_by_input_id = {
            str(preview.get("input_id", "")): preview
            for preview in previews
            if isinstance(preview, dict) and str(preview.get("input_id", ""))
        }
        preview_by_sequence = {
            int(preview.get("sequence", index)): preview
            for index, preview in enumerate(previews)
            if isinstance(preview, dict)
        }

        def normalize_sample_artifacts(item: Dict[str, Any], parse_sample: bool = False) -> Dict[str, Any]:
            normalized = parse_evaluation_sample(item) if parse_sample else item
            normalize_evaluation_artifact_fields(normalized, storage_root, evaluation_id)
            fallback = preview_by_input_id.get(str(normalized.get("input_id", "")))
            if fallback is None:
                try:
                    fallback = preview_by_sequence.get(int(normalized.get("sequence", -1)))
                except (TypeError, ValueError):
                    fallback = None
            merge_evaluation_artifact_fallback(normalized, fallback)
            if parse_sample:
                outcome_total = sum(int(normalized.get(key, 0) or 0) for key in (
                    "true_positives", "false_positives", "false_negatives", "true_negatives",
                ))
                normalized["truth_available"] = bool(
                    normalized.get("semantic_ground_truth")
                    if metric_mode == "semantic"
                    else normalized.get("ground_truth") or outcome_total or all_inputs_labeled
                )
                normalized["feedback_available"] = True
            return normalized

        report_samples = role_report.get("samples") if isinstance(role_report, dict) else []
        report_samples = report_samples if isinstance(report_samples, list) and report_samples else previews

        def report_sample_record(sample: Dict[str, Any], index: int) -> Dict[str, Any]:
            outcome_key = "semantic_outcome" if metric_mode == "semantic" else "detection_outcome"
            outcome = sample.get(outcome_key) if isinstance(sample.get(outcome_key), dict) else {}
            ground_truth = sample.get("ground_truth") if isinstance(sample.get("ground_truth"), list) else []
            semantic_truth = sample.get("semantic_ground_truth") if isinstance(sample.get("semantic_ground_truth"), dict) else None
            sequence = int(sample.get("sequence", index) or 0)
            record = {
                "id": "{}:{}:{}:report".format(evaluation_id, model_role, sequence),
                "input_id": str(sample.get("input_id", "sample-{}".format(sequence))),
                "sequence": sequence,
                "status": str(sample.get("status", "completed")),
                "timestamp_ms": float(sample.get("timestamp_ms", 0) or 0),
                "latency_ms": float(sample.get("latency_ms", 0) or 0),
                "true_positives": int(outcome.get("true_positives", 0) or 0),
                "false_positives": int(outcome.get("false_positives", 0) or 0),
                "false_negatives": int(outcome.get("false_negatives", 0) or 0),
                "true_negatives": int(outcome.get("true_negatives", 0) or 0),
                "detections": sample.get("detections") if isinstance(sample.get("detections"), list) else [],
                "ground_truth": ground_truth,
                "semantic_ground_truth": semantic_truth,
                "semantic": sample.get("semantic") if isinstance(sample.get("semantic"), dict) else {},
                "result": sample.get("result") if isinstance(sample.get("result"), dict) else {},
                "input_image_uri": str(sample.get("input_image_uri", "") or ""),
                "annotated_image_uri": str(sample.get("annotated_image_uri", "") or ""),
                "error": str(sample.get("error", "") or ""),
                "feedback_dataset_id": "",
                "feedback_dataset_version": 0,
                "feedback_sample_id": "",
                "feedback_at": None,
                "feedback_by": "",
                "feedback_available": False,
            }
            normalize_evaluation_artifact_fields(record, storage_root, evaluation_id)
            outcome_total = sum(int(record.get(key, 0) or 0) for key in (
                "true_positives", "false_positives", "false_negatives", "true_negatives",
            ))
            record["truth_available"] = bool(
                semantic_truth
                if metric_mode == "semantic"
                else sample.get("ground_truth_available") is True or ground_truth or outcome_total or all_inputs_labeled
            )
            if metric_mode != "semantic" and record["truth_available"]:
                matched, unmatched_predictions, unmatched_truth = match_detection_outcome(record["detections"], ground_truth)
                record["true_positives"] = matched
                record["false_positives"] = unmatched_predictions
                record["false_negatives"] = unmatched_truth
            record["failure_types"] = evaluation_sample_failure_types(record)
            return record

        if total == 0 and report_samples:
            report_records = [
                report_sample_record(sample, index)
                for index, sample in enumerate(report_samples)
                if isinstance(sample, dict)
            ]
            failure_total = sum(1 for item in report_records if item["failure_types"])
            filtered_records = [item for item in report_records if not status or item["status"] == status]
            if failure_only:
                filtered_records = [item for item in filtered_records if item["failure_types"]]
            filtered_total = len(filtered_records)
            start = (page - 1) * page_size
            normalized_rows = filtered_records[start:start + page_size]
            artifact_available_total = sum(1 for item in report_records if item["artifact_state"] == "available")
            return {
                "evaluation_id": evaluation_id,
                "model_role": model_role,
                "failure_only": failure_only,
                "items": normalized_rows,
                "total": filtered_total,
                "page": page,
                "page_size": page_size,
                "pages": math.ceil(filtered_total / page_size) if filtered_total else 0,
                "failure_total": failure_total,
                "feedback_total": 0,
                "artifact_available_total": artifact_available_total,
                "sample_source": "report_snapshot",
                "summary": {
                    "true_positives": sum(item["true_positives"] for item in filtered_records),
                    "false_positives": sum(item["false_positives"] for item in filtered_records),
                    "false_negatives": sum(item["false_negatives"] for item in filtered_records),
                    "true_negatives": sum(item["true_negatives"] for item in filtered_records),
                    "mean_latency_ms": round(sum(item["latency_ms"] for item in filtered_records) / filtered_total, 2) if filtered_total else 0,
                },
            }

        normalized_artifact_rows = [normalize_sample_artifacts(item) for item in artifact_rows]
        normalized_rows = [normalize_sample_artifacts(item, parse_sample=True) for item in rows]
        persisted_artifact_total = sum(1 for item in normalized_artifact_rows if item["artifact_state"] == "available")
        report_artifact_total = sum(
            1 for preview in previews
            if isinstance(preview, dict) and preview.get("artifact_state") == "available"
        )
        artifact_available_total = max(persisted_artifact_total, report_artifact_total)
        return {
            "evaluation_id": evaluation_id,
            "model_role": model_role,
            "failure_only": failure_only,
            "items": normalized_rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": math.ceil(total / page_size) if total else 0,
            "failure_total": failure_total,
            "feedback_total": feedback_total,
            "artifact_available_total": artifact_available_total,
            "sample_source": "persisted",
            "summary": dict(summary),
        }

    @api.post("/api/evaluations/{evaluation_id}/samples/feedback")
    def feedback_evaluation_samples(
        evaluation_id: str,
        payload: EvaluationSampleFeedbackRequest,
        request: Request,
    ) -> Dict[str, Any]:
        guard_storage_write(request, "dataset")
        selected_project_id = project_id(request)
        storage_root = Path(request.app.state.storage_root)
        selected_sample_ids = list(dict.fromkeys(payload.sample_ids))
        version_root: Optional[Path] = None
        try:
            with connection(db(request)) as conn:
                evaluation = parse_evaluation(scoped_row_or_404(conn, "evaluations", evaluation_id, selected_project_id))
                if evaluation.get("data_origin") != "real":
                    raise HTTPException(status_code=409, detail="演示评测没有真实原图和模型证据，不能回流数据集")
                if evaluation.get("status") in {"排队中", "运行中", "已取消"} or not evaluation.get("completed_at"):
                    raise HTTPException(status_code=409, detail="只有已经完成的真实评测可以回流失败样本")
                dataset = scoped_row_or_404(conn, "datasets", payload.dataset_id, selected_project_id)
                source_dataset_id = str((evaluation.get("config") or {}).get("dataset_id", "")).strip()
                if source_dataset_id and source_dataset_id == payload.dataset_id:
                    raise HTTPException(status_code=409, detail="不能回流到本次评测使用的基准集，请选择独立的难例或训练数据集")

                placeholders = ",".join(["?"] * len(selected_sample_ids))
                rows = rows_to_dict(conn.execute(
                    "SELECT * FROM evaluation_samples WHERE project_id = ? AND evaluation_id = ? AND id IN ({})".format(placeholders),
                    (selected_project_id, evaluation_id, *selected_sample_ids),
                ).fetchall())
                if len(rows) != len(selected_sample_ids):
                    raise HTTPException(status_code=404, detail="部分评测样本不存在或不属于当前任务")

                actor = str(request.state.user["name"])
                timestamp = now_iso()
                already_feedback: List[Dict[str, Any]] = []
                duplicate_feedback: List[Dict[str, Any]] = []
                pending_feedback: List[Dict[str, Any]] = []
                pending_by_digest: Dict[str, Dict[str, Any]] = {}
                next_dataset_version = int(dataset["version"]) + 1
                for row in rows:
                    sample = parse_evaluation_sample(row)
                    if str(sample.get("model_role")) != "primary":
                        raise HTTPException(status_code=422, detail="只能回流主模型的失败样本，基线结果仅用于对比")
                    failure_types = evaluation_sample_failure_types(sample)
                    if not failure_types:
                        raise HTTPException(status_code=422, detail="样本 {} 没有误报、漏报或推理错误，不能作为失败样本回流".format(sample["input_id"]))
                    semantic_ground_truth = sample.get("semantic_ground_truth")
                    has_corrected_truth = bool(sample.get("ground_truth")) or isinstance(semantic_ground_truth, dict) or int(sample.get("false_positives", 0) or 0) > 0
                    if not has_corrected_truth:
                        raise HTTPException(status_code=422, detail="样本 {} 没有可验证的真值标注，不能生成伪标签".format(sample["input_id"]))
                    if sample.get("feedback_sample_id"):
                        already_feedback.append(sample)
                        continue
                    source_image = resolve_evaluation_input_image(storage_root, evaluation_id, str(sample.get("input_image_uri", "")))
                    if source_image is None:
                        raise HTTPException(status_code=409, detail="样本 {} 的原图不存在，不能只增加数据集计数".format(sample["input_id"]))
                    image_bytes = source_image.read_bytes()
                    digest = hashlib.sha256(image_bytes).hexdigest()
                    existing = conn.execute(
                        "SELECT id,version FROM dataset_samples WHERE project_id = ? AND dataset_id = ? AND sha256 = ? AND version <= ? ORDER BY version LIMIT 1",
                        (selected_project_id, payload.dataset_id, digest, int(dataset["version"])),
                    ).fetchone()
                    prepared = {"sample": sample, "source_image": source_image, "digest": digest, "failure_types": failure_types}
                    if existing:
                        prepared["existing_sample_id"] = str(existing["id"])
                        prepared["existing_version"] = int(existing["version"])
                        duplicate_feedback.append(prepared)
                    elif digest in pending_by_digest:
                        prepared["existing_sample_id"] = str(pending_by_digest[digest]["feedback_sample_id"])
                        prepared["existing_version"] = next_dataset_version
                        duplicate_feedback.append(prepared)
                    else:
                        prepared["feedback_sample_id"] = make_id("SAMPLE")
                        pending_feedback.append(prepared)
                        pending_by_digest[digest] = prepared

                for prepared in duplicate_feedback:
                    sample = prepared["sample"]
                    conn.execute(
                        """UPDATE evaluation_samples SET feedback_dataset_id = ?, feedback_dataset_version = ?, feedback_sample_id = ?,
                                  feedback_at = ?, feedback_by = ? WHERE id = ? AND project_id = ?""",
                        (payload.dataset_id, prepared["existing_version"], prepared["existing_sample_id"], timestamp, actor, sample["id"], selected_project_id),
                    )

                created_sample_ids: List[str] = []
                target_version = int(dataset["version"])
                if pending_feedback:
                    target_version += 1
                    dataset_root = (storage_root / "dataset_artifacts" / payload.dataset_id).resolve()
                    version_root = (dataset_root / "v{}".format(target_version) / "evaluation_feedback").resolve()
                    try:
                        version_root.relative_to(dataset_root)
                    except ValueError:
                        raise HTTPException(status_code=400, detail="评测回流目录无效")
                    version_root.mkdir(parents=True, exist_ok=False)
                    labels_payload = json.loads(dataset.get("labels_json") or "{}")
                    label_counts = dict(labels_payload) if isinstance(labels_payload, dict) else {}
                    prompt = str((evaluation.get("config") or {}).get("prompt", ""))
                    model_id = str((evaluation.get("config") or {}).get("model_id", ""))
                    for prepared in pending_feedback:
                        sample = prepared["sample"]
                        feedback_sample_id = str(prepared["feedback_sample_id"])
                        sample_root = version_root / feedback_sample_id
                        sample_root.mkdir(parents=True, exist_ok=False)
                        image_path = sample_root / "input.jpg"
                        label_path = sample_root / "annotation.json"
                        shutil.copy2(str(prepared["source_image"]), str(image_path))
                        ground_truth = sample.get("ground_truth") or []
                        semantic_ground_truth = sample.get("semantic_ground_truth") if isinstance(sample.get("semantic_ground_truth"), dict) else None
                        for detection in ground_truth:
                            if not isinstance(detection, dict):
                                continue
                            label = str(detection.get("label", detection.get("class_id", "object")))
                            label_counts[label] = int(label_counts.get(label, 0) or 0) + 1
                        if semantic_ground_truth:
                            for label in ("fire", "smoke"):
                                if semantic_ground_truth.get(label) is True:
                                    label_counts[label] = int(label_counts.get(label, 0) or 0) + 1
                        annotation = {
                            "schema_version": 1,
                            "task": "evaluation_feedback",
                            "image": "input.jpg",
                            "detections": ground_truth,
                            "semantic_ground_truth": semantic_ground_truth,
                            "prompt": prompt,
                            "response": semantic_ground_truth if semantic_ground_truth is not None else ground_truth,
                            "failure_types": prepared["failure_types"],
                            "metrics": {
                                "true_positives": sample.get("true_positives", 0),
                                "false_positives": sample.get("false_positives", 0),
                                "false_negatives": sample.get("false_negatives", 0),
                                "true_negatives": sample.get("true_negatives", 0),
                            },
                            "prediction": {
                                "detections": sample.get("detections") or [],
                                "semantic": sample.get("semantic") or {},
                                "result": sample.get("result") or {},
                                "error": sample.get("error", ""),
                            },
                            "source": {
                                "evaluation_id": evaluation_id,
                                "evaluation_sample_id": sample["id"],
                                "input_id": sample["input_id"],
                                "model_id": model_id,
                                "model_version": evaluation.get("model_version", ""),
                            },
                            "review_note": payload.note.strip(),
                            "created_at": timestamp,
                            "created_by": actor,
                        }
                        label_path.write_text(json.dumps(annotation, ensure_ascii=False, indent=2), encoding="utf-8")
                        image_uri = image_path.relative_to(dataset_root).as_posix()
                        label_uri = label_path.relative_to(dataset_root).as_posix()
                        metadata = {
                            "filename": "evaluation-{}-{}.jpg".format(evaluation_id, sample["sequence"]),
                            "source_evaluation_id": evaluation_id,
                            "source_evaluation_sample_id": sample["id"],
                            "source_input_id": sample["input_id"],
                            "source_model_id": model_id,
                            "failure_types": prepared["failure_types"],
                            "prompt": prompt,
                            "response": json.dumps(annotation["response"], ensure_ascii=False),
                            "review_note": payload.note.strip(),
                        }
                        conn.execute(
                            """INSERT INTO dataset_samples
                               (id,project_id,dataset_id,version,media_type,uri,sha256,label_uri,split,source,metadata_json,created_at)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (feedback_sample_id, selected_project_id, payload.dataset_id, target_version, "image", image_uri,
                             prepared["digest"], label_uri, "unassigned", "evaluation:{}".format(evaluation_id),
                             json.dumps(metadata, ensure_ascii=False), timestamp),
                        )
                        conn.execute(
                            """UPDATE evaluation_samples SET feedback_dataset_id = ?, feedback_dataset_version = ?, feedback_sample_id = ?,
                                      feedback_at = ?, feedback_by = ? WHERE id = ? AND project_id = ?""",
                            (payload.dataset_id, target_version, feedback_sample_id, timestamp, actor, sample["id"], selected_project_id),
                        )
                        created_sample_ids.append(feedback_sample_id)

                    sample_count = int(conn.execute(
                        "SELECT COUNT(*) FROM dataset_samples WHERE project_id = ? AND dataset_id = ? AND version <= ?",
                        (selected_project_id, payload.dataset_id, target_version),
                    ).fetchone()[0])
                    lineage = {
                        "parent_version": int(dataset["version"]),
                        "source": "evaluation_feedback",
                        "evaluation_id": evaluation_id,
                        "evaluation_sample_ids": [prepared["sample"]["id"] for prepared in pending_feedback],
                        "model_id": model_id,
                    }
                    manifest = {
                        "sample_count": sample_count,
                        "added_samples": len(created_sample_ids),
                        "duplicate_samples": len(duplicate_feedback),
                        "sample_ids": created_sample_ids,
                    }
                    quality_report = {"detail_available": True, "feedback_samples": len(created_sample_ids), "pending_inspection": True}
                    conn.execute(
                        """INSERT INTO dataset_versions
                           (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (payload.dataset_id, selected_project_id, target_version, "待质检", sample_count, float(dataset.get("quality_score", 0) or 0),
                         "dataset_artifacts/{}/v{}".format(payload.dataset_id, target_version), json.dumps(manifest, ensure_ascii=False),
                         json.dumps(lineage, ensure_ascii=False), json.dumps(quality_report, ensure_ascii=False), 1, actor, timestamp),
                    )
                    conn.execute(
                        """UPDATE datasets SET version = ?, sample_count = ?, status = '待质检', labels_json = ?, lineage_json = ?, updated_at = ?
                           WHERE id = ? AND project_id = ?""",
                        (target_version, sample_count, json.dumps(label_counts, ensure_ascii=False), json.dumps(lineage, ensure_ascii=False),
                         timestamp, payload.dataset_id, selected_project_id),
                    )

                audit(conn, "feedback_samples", "evaluation", evaluation_id, {
                    "dataset_id": payload.dataset_id,
                    "dataset_version": target_version,
                    "selected_sample_ids": selected_sample_ids,
                    "created_sample_ids": created_sample_ids,
                    "duplicate_count": len(duplicate_feedback),
                    "already_feedback_count": len(already_feedback),
                    "note": payload.note.strip(),
                })
                updated_dataset = parse_dataset(scoped_row_or_404(conn, "datasets", payload.dataset_id, selected_project_id))
            version_root = None
        except Exception:
            if version_root is not None:
                shutil.rmtree(version_root, ignore_errors=True)
            raise
        return {
            "dataset": updated_dataset,
            "dataset_version": target_version,
            "created_count": len(created_sample_ids),
            "duplicate_count": len(duplicate_feedback),
            "already_feedback_count": len(already_feedback),
            "created_sample_ids": created_sample_ids,
        }

    @api.delete("/api/evaluations/{evaluation_id}")
    def delete_evaluation(evaluation_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            item = scoped_row_or_404(conn, "evaluations", evaluation_id, selected_project_id)
            if item["status"] in {"运行中", "排队中"}:
                raise HTTPException(status_code=409, detail="运行中或排队中的评测任务不能删除，请先取消任务")
            feedback_count = int(conn.execute(
                "SELECT COUNT(*) FROM evaluation_samples WHERE evaluation_id = ? AND project_id = ? AND feedback_sample_id != ''",
                (evaluation_id, selected_project_id),
            ).fetchone()[0])
            if feedback_count:
                raise HTTPException(status_code=409, detail="该评测已有 {} 条样本进入数据集版本，必须保留来源证据".format(feedback_count))
            approval_count = int(conn.execute(
                "SELECT COUNT(*) FROM release_approvals WHERE project_id = ? AND evaluation_id = ?",
                (selected_project_id, evaluation_id),
            ).fetchone()[0])
            if approval_count:
                raise HTTPException(status_code=409, detail="评测报告已被 {} 条发布审批引用，必须保留审计证据".format(approval_count))
            conn.execute("DELETE FROM evaluation_samples WHERE evaluation_id = ? AND project_id = ?", (evaluation_id, selected_project_id))
            conn.execute("DELETE FROM evaluations WHERE id = ? AND project_id = ?", (evaluation_id, selected_project_id))
            audit(conn, "delete", "evaluation", evaluation_id)
        shutil.rmtree(Path(api.state.storage_root) / "evaluation_artifacts" / evaluation_id, ignore_errors=True)
        return {"deleted": True, "id": evaluation_id}

    @api.get("/api/evaluations/{evaluation_id}/artifacts/{filename}")
    def get_evaluation_artifact(evaluation_id: str, filename: str, request: Request) -> FileResponse:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "evaluations", evaluation_id, project_id(request))
        if Path(filename).name != filename or not filename.endswith(".jpg"):
            raise HTTPException(status_code=400, detail="评测图片路径无效")
        root = (Path(request.app.state.storage_root) / "evaluation_artifacts" / evaluation_id).resolve()
        target = (root / filename).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise HTTPException(status_code=400, detail="评测图片路径无效")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="评测图片不存在")
        return FileResponse(str(target), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})

    @api.get("/api/storage/overview")
    def get_storage_overview(request: Request) -> Dict[str, Any]:
        overview = request.app.state.storage_monitor.snapshot(storage_policy(request))
        with connection(db(request)) as conn:
            runs = rows_to_dict(conn.execute(
                """SELECT id,status,plan_hash,candidate_count,candidate_bytes,protected_count,created_by,created_at,executed_at,result_json
                   FROM storage_cleanup_runs WHERE project_id = ? ORDER BY created_at DESC LIMIT 10""",
                (project_id(request),),
            ).fetchall())
            dedup_runs = rows_to_dict(conn.execute(
                """SELECT id,status,plan_hash,scanned_file_count,candidate_count,candidate_file_count,candidate_bytes,created_by,created_at,executed_at,result_json
                   FROM storage_dedup_runs WHERE project_id = ? ORDER BY created_at DESC LIMIT 10""",
                (project_id(request),),
            ).fetchall())
        for run in runs:
            parse_json_fields(run, ["result_json"])
            run["result"] = run.pop("result_json") or {}
        for run in dedup_runs:
            parse_json_fields(run, ["result_json"])
            run["result"] = run.pop("result_json") or {}
        overview["cleanup_runs"] = runs
        overview["dedup_runs"] = dedup_runs
        return overview

    @api.post("/api/storage/cleanup/preview", status_code=201)
    def preview_storage_cleanup(payload: StorageCleanupPreviewRequest, request: Request) -> Dict[str, Any]:
        values = payload.model_dump()
        cleanup_id = make_id("STGCLEAN")
        plan = build_cleanup_plan(
            Path(request.app.state.storage_root),
            db(request),
            retention_days=values["retention_days"],
            orphan_grace_hours=values["orphan_grace_hours"],
            categories=values["categories"] or None,
        )
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO storage_cleanup_runs
                   (id,project_id,status,policy_json,plan_json,plan_hash,candidate_count,candidate_bytes,protected_count,result_json,created_by,created_at,executed_at)
                   VALUES (?,?,'已预演',?,?,?,?,?,?, '{}',?,?,NULL)""",
                (
                    cleanup_id, project_id(request), json.dumps(plan["policy"], ensure_ascii=False),
                    json.dumps(plan, ensure_ascii=False), plan["plan_hash"], plan["candidate_count"],
                    plan["candidate_bytes"], plan["protected_count"], request.state.user["name"], timestamp,
                ),
            )
            audit(conn, "preview_cleanup", "storage_cleanup", cleanup_id, {
                "plan_hash": plan["plan_hash"], "candidate_count": plan["candidate_count"],
                "candidate_bytes": plan["candidate_bytes"], "protected_count": plan["protected_count"],
            })
        return {"id": cleanup_id, "status": "已预演", **plan}

    @api.post("/api/storage/cleanup/{cleanup_id}/execute")
    def execute_storage_cleanup(cleanup_id: str, payload: StorageCleanupExecuteRequest, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM storage_cleanup_runs WHERE id = ? AND project_id = ?",
                (cleanup_id, selected_project_id),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="清理预演不存在")
        cleanup = dict(row)
        if cleanup["status"] != "已预演":
            raise HTTPException(status_code=409, detail="该清理预演已经执行或失效，请重新生成预演")
        if payload.plan_hash != cleanup["plan_hash"]:
            raise HTTPException(status_code=409, detail="清理计划哈希不匹配，请重新生成预演")
        try:
            policy = json.loads(cleanup["policy_json"] or "{}")
            stored_plan = json.loads(cleanup["plan_json"] or "{}")
        except (TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=409, detail="清理预演记录损坏，请重新生成预演") from exc
        current_plan = build_cleanup_plan(
            Path(request.app.state.storage_root),
            db(request),
            retention_days=int(policy.get("retention_days", 30)),
            orphan_grace_hours=int(policy.get("orphan_grace_hours", 24)),
            categories=policy.get("categories") or None,
        )
        if current_plan["plan_hash"] != cleanup["plan_hash"]:
            with connection(db(request)) as conn:
                conn.execute("UPDATE storage_cleanup_runs SET status = '已失效' WHERE id = ?", (cleanup_id,))
                audit(conn, "invalidate_cleanup", "storage_cleanup", cleanup_id, {"reason": "references_or_candidates_changed"})
            raise HTTPException(status_code=409, detail="业务引用或候选对象已变化，原预演已失效，请重新生成")
        result = execute_cleanup_plan(Path(request.app.state.storage_root), stored_plan, payload.plan_hash)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                "UPDATE storage_cleanup_runs SET status = '已执行', result_json = ?, executed_at = ? WHERE id = ?",
                (json.dumps(result, ensure_ascii=False), timestamp, cleanup_id),
            )
            audit(conn, "execute_cleanup", "storage_cleanup", cleanup_id, {
                "plan_hash": payload.plan_hash, "deleted_count": result["deleted_count"],
                "released_bytes": result["released_bytes"], "skipped_count": len(result["skipped"]),
            })
        request.app.state.storage_monitor.refresh(storage_policy(request))
        return {"id": cleanup_id, "status": "已执行", "plan_hash": payload.plan_hash, "result": result}

    @api.post("/api/storage/dedup/preview", status_code=201)
    def preview_storage_dedup(payload: StorageDedupPreviewRequest, request: Request) -> Dict[str, Any]:
        dedup_id = make_id("STGDEDUP")
        plan = build_workflow_dedup_plan(
            Path(request.app.state.storage_root),
            minimum_size_bytes=payload.minimum_size_bytes,
        )
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO storage_dedup_runs
                   (id,project_id,status,policy_json,plan_json,plan_hash,scanned_file_count,candidate_count,candidate_file_count,candidate_bytes,result_json,created_by,created_at,executed_at)
                   VALUES (?,?,'已预演',?,?,?,?,?,?,?,'{}',?,?,NULL)""",
                (
                    dedup_id, project_id(request), json.dumps(plan["policy"], ensure_ascii=False),
                    json.dumps(plan, ensure_ascii=False), plan["plan_hash"], plan["scanned_file_count"],
                    plan["candidate_count"], plan["candidate_file_count"], plan["candidate_bytes"],
                    request.state.user["name"], timestamp,
                ),
            )
            audit(conn, "preview_dedup", "storage_dedup", dedup_id, {
                "plan_hash": plan["plan_hash"], "scanned_file_count": plan["scanned_file_count"],
                "candidate_count": plan["candidate_count"], "candidate_file_count": plan["candidate_file_count"],
                "candidate_bytes": plan["candidate_bytes"],
            })
        preview_limit = 200
        return {
            "id": dedup_id,
            "status": "已预演",
            **plan,
            "items": plan["items"][:preview_limit],
            "item_preview_count": min(len(plan["items"]), preview_limit),
            "items_truncated": len(plan["items"]) > preview_limit,
        }

    @api.post("/api/storage/dedup/{dedup_id}/execute")
    def execute_storage_dedup(dedup_id: str, payload: StorageCleanupExecuteRequest, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM storage_dedup_runs WHERE id = ? AND project_id = ?",
                (dedup_id, selected_project_id),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="去重预演不存在")
            dedup = dict(row)
            if dedup["status"] != "已预演":
                raise HTTPException(status_code=409, detail="该去重预演已经执行、执行中或失效，请重新生成预演")
            if payload.plan_hash != dedup["plan_hash"]:
                raise HTTPException(status_code=409, detail="去重计划哈希不匹配，请重新生成预演")
            updated = conn.execute(
                "UPDATE storage_dedup_runs SET status = '执行中' WHERE id = ? AND status = '已预演'",
                (dedup_id,),
            ).rowcount
            if updated != 1:
                raise HTTPException(status_code=409, detail="去重任务状态已变化，请刷新后重试")
        try:
            stored_plan = json.loads(dedup["plan_json"] or "{}")
        except (TypeError, json.JSONDecodeError) as exc:
            with connection(db(request)) as conn:
                conn.execute("UPDATE storage_dedup_runs SET status = '已失效' WHERE id = ?", (dedup_id,))
            raise HTTPException(status_code=409, detail="去重预演记录损坏，请重新生成预演") from exc
        try:
            result = execute_workflow_dedup_plan(Path(request.app.state.storage_root), stored_plan, payload.plan_hash)
        except ValueError as exc:
            with connection(db(request)) as conn:
                conn.execute("UPDATE storage_dedup_runs SET status = '已失效', result_json = ? WHERE id = ?", (json.dumps({"error": str(exc)}, ensure_ascii=False), dedup_id))
                audit(conn, "invalidate_dedup", "storage_dedup", dedup_id, {"reason": str(exc)[:240]})
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                "UPDATE storage_dedup_runs SET status = '已执行', result_json = ?, executed_at = ? WHERE id = ?",
                (json.dumps(result, ensure_ascii=False), timestamp, dedup_id),
            )
            audit(conn, "execute_dedup", "storage_dedup", dedup_id, {
                "plan_hash": payload.plan_hash, "deduplicated_objects": result["deduplicated_objects"],
                "deduplicated_files": result["deduplicated_files"], "released_bytes": result["released_bytes"],
                "skipped_count": len(result["skipped"]),
            })
        request.app.state.storage_monitor.refresh(storage_policy(request))
        return {"id": dedup_id, "status": "已执行", "plan_hash": payload.plan_hash, "result": result}

    @api.get("/api/resource-telemetry")
    def get_resource_telemetry(
        request: Request,
        hours: int = Query(default=24, ge=1, le=168),
        limit: int = Query(default=288, ge=2, le=1000),
    ) -> Dict[str, Any]:
        return request.app.state.resource_telemetry_monitor.overview(project_id(request), hours, limit)

    @api.post("/api/resource-telemetry/collect")
    def collect_resource_telemetry(request: Request) -> Dict[str, Any]:
        result = request.app.state.resource_telemetry_monitor.collect(project_id(request))
        with connection(db(request)) as conn:
            audit(conn, "collect", "resource_telemetry", result["id"], {
                "source": result.get("source", "nvidia-smi"),
                "status": result.get("status", "unavailable"),
                "gpu_count": result.get("summary", {}).get("gpu_count", 0),
                "capacity_state": result.get("summary", {}).get("capacity_state", "unavailable"),
                "error": result.get("error", ""),
            })
        return result

    @api.get("/api/resources")
    def list_resources(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM resources WHERE project_id = ? ORDER BY name", (project_id(request),)).fetchall())
        return {"items": items, "total": len(items)}

    @api.post("/api/resources", status_code=201)
    def create_resource(payload: ResourceCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("RES")
        timestamp = now_iso()
        values = payload.model_dump()
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO resources
                   (id,project_id,name,type,region,gpu,utilization,memory,workload,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,0,?,'等待监控接入','待接入',?,?)""",
                (
                    entity_id, project_id(request), values["name"], values["type"], values["region"],
                    values["gpu"], values["memory"], timestamp, timestamp,
                ),
            )
            audit(conn, "create", "resource", entity_id, values)
            item = scoped_row_or_404(conn, "resources", entity_id, project_id(request))
        return item

    @api.get("/api/resources/{resource_id}")
    def get_resource(resource_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            return scoped_row_or_404(conn, "resources", resource_id, project_id(request))

    @api.patch("/api/resources/{resource_id}")
    def update_resource(resource_id: str, payload: ResourceUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        if any(key in changes for key in ["status", "utilization", "workload"]):
            raise HTTPException(status_code=422, detail="资源健康、利用率和工作负载必须由监控采集器上报，不能人工修改")
        with connection(db(request)) as conn:
            previous = scoped_row_or_404(conn, "resources", resource_id, project_id(request))
            update_fields(conn, "resources", resource_id, changes, ["name", "type", "region", "gpu", "memory"])
            audit(conn, "update", "resource", resource_id, {
                "before": {key: previous.get(key) for key in changes},
                "after": changes,
            })
            item = scoped_row_or_404(conn, "resources", resource_id, project_id(request))
        return item

    @api.delete("/api/resources/{resource_id}", status_code=204)
    def delete_resource(resource_id: str, request: Request) -> Response:
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "resources", resource_id, project_id(request))
            audit(conn, "delete", "resource", resource_id, {
                "name": current["name"], "type": current["type"], "region": current["region"],
            })
            conn.execute("DELETE FROM resources WHERE id = ? AND project_id = ?", (resource_id, project_id(request)))
        return Response(status_code=204)

    @api.get("/api/users")
    def list_users(request: Request, q: str = "") -> Dict[str, Any]:
        sql = "SELECT id,name,email,org,role,last_login,status,mfa,auth_provider,created_at,updated_at FROM users"
        params: List[Any] = []
        if q:
            sql += " WHERE name LIKE ? OR email LIKE ? OR org LIKE ?"
            params.extend(["%{}%".format(q)] * 3)
        sql += " ORDER BY created_at"
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute(sql, params).fetchall())
        for item in items:
            item["mfa"] = bool(item["mfa"])
        return {"items": items, "total": len(items)}

    @api.get("/api/users/{user_id}")
    def get_user(user_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            return public_user(row_or_404(conn, "users", user_id))

    @api.post("/api/users", status_code=201)
    def create_user(payload: UserCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("USR")
        timestamp = now_iso()
        values = payload.model_dump()
        if not values.get("password"):
            raise HTTPException(status_code=422, detail="本地账号必须设置至少10位的临时密码")
        password_digest = hash_password(values["password"])
        try:
            with connection(db(request)) as conn:
                conn.execute(
                    """INSERT INTO users (id,name,email,org,role,last_login,status,mfa,password_hash,auth_provider,password_changed_at,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,'local',?,?,?)""",
                    (entity_id, values["name"], values["email"].strip().lower(), values["org"], values["role"], "从未登录", "启用", 0, password_digest, timestamp, timestamp, timestamp),
                )
                audit(conn, "create", "user", entity_id, {"email": values["email"], "role": values["role"], "mfa_enrollment_required": bool(values["mfa"])})
                item = row_or_404(conn, "users", entity_id)
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="邮箱已存在")
        return public_user(item)

    @api.patch("/api/users/{user_id}")
    def update_user(user_id: str, payload: UserUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        if "mfa" in changes:
            raise HTTPException(status_code=422, detail="MFA必须由用户本人完成绑定或停用")
        with connection(db(request)) as conn:
            previous = row_or_404(conn, "users", user_id)
            target_status = str(changes.get("status", previous["status"]))
            target_role = str(changes.get("role", previous["role"]))
            if user_id == str(request.state.user["id"]) and target_status != "启用":
                raise HTTPException(status_code=409, detail="不能停用当前登录账号，请由其他平台管理员操作")
            removes_active_admin = previous["role"] == "平台管理员" and previous["status"] == "启用" and (
                target_role != "平台管理员" or target_status != "启用"
            )
            if removes_active_admin:
                remaining_admins = int(conn.execute(
                    "SELECT COUNT(*) FROM users WHERE id != ? AND role = '平台管理员' AND status = '启用'",
                    (user_id,),
                ).fetchone()[0])
                if remaining_admins == 0:
                    raise HTTPException(status_code=409, detail="必须保留至少一个启用的平台管理员账号")
            update_fields(conn, "users", user_id, changes, ["name", "org", "role", "status"])
            revoked_sessions = 0
            if any(key in changes and changes[key] != previous.get(key) for key in ["role", "status"]):
                revoked_sessions = conn.execute(
                    "UPDATE auth_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                    (now_iso(), user_id),
                ).rowcount
            audit(conn, "update", "user", user_id, {"before": {key: previous.get(key) for key in changes}, "after": changes, "revoked_sessions": revoked_sessions})
            item = row_or_404(conn, "users", user_id)
        return public_user(item)

    @api.get("/api/export-requests")
    def list_export_requests(
        request: Request,
        status: str = "",
        resource_key: str = "",
        mine: bool = False,
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        clauses = ["project_id = ?"]
        params: List[Any] = [selected_project_id]
        if not system_manager(request) or mine:
            clauses.append("requested_by_id = ?")
            params.append(str(request.state.user["id"]))
        if status:
            clauses.append("status = ?")
            params.append(status)
        if resource_key:
            require_export_resource(request, resource_key)
            clauses.append("resource_key = ?")
            params.append(resource_key)
        where_sql = " AND ".join(clauses)
        with connection(db(request)) as conn:
            expire_export_requests(conn, selected_project_id)
            total = int(conn.execute("SELECT COUNT(*) FROM export_requests WHERE {}".format(where_sql), params).fetchone()[0])
            rows = rows_to_dict(conn.execute(
                """SELECT * FROM export_requests WHERE {}
                   ORDER BY CASE status WHEN '待审批' THEN 0 WHEN '已批准' THEN 1 ELSE 2 END, requested_at DESC LIMIT ?""".format(where_sql),
                [*params, limit],
            ).fetchall())
            approval_required = bool(security_policy(conn).get("export_approval", True))
        return {
            "items": [serialize_export_request(item) for item in rows],
            "total": total,
            "approval_required": approval_required,
            "can_review": system_manager(request),
        }

    @api.get("/api/export-requests/{export_id}")
    def get_export_request(export_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            expire_export_requests(conn, selected_project_id)
            item = scoped_row_or_404(conn, "export_requests", export_id, selected_project_id)
        if not system_manager(request) and item["requested_by_id"] != request.state.user["id"]:
            raise HTTPException(status_code=404, detail="导出申请不存在")
        return serialize_export_request(item)

    @api.post("/api/export-requests", status_code=201)
    def create_export_request(payload: ExportRequestCreate, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        resource_label, _ = require_export_resource(request, payload.resource_key)
        filename = Path(payload.filename).name
        if filename != payload.filename or not filename.lower().endswith(".csv"):
            raise HTTPException(status_code=422, detail="导出文件名必须是无路径的CSV文件名")
        content, fields, row_count = canonical_export_csv(payload.content)
        content_sha256 = hashlib.sha256(content).hexdigest()
        timestamp = now_iso()
        with connection(db(request)) as conn:
            expire_export_requests(conn, selected_project_id)
            approval_required = bool(security_policy(conn).get("export_approval", True))
            if approval_required:
                existing = conn.execute(
                    """SELECT * FROM export_requests
                       WHERE project_id = ? AND requested_by_id = ? AND resource_key = ? AND content_sha256 = ? AND status = '待审批'
                       ORDER BY requested_at DESC LIMIT 1""",
                    (selected_project_id, request.state.user["id"], payload.resource_key, content_sha256),
                ).fetchone()
                if existing:
                    audit(conn, "reuse_export_request", "export_request", existing["id"], {
                        "resource_key": payload.resource_key, "content_sha256": content_sha256,
                    })
                    result = serialize_export_request(dict(existing))
                    result["approval_required"] = True
                    result["reused"] = True
                    return result

            requester_storage = conn.execute(
                """SELECT COUNT(*) AS active_count, COALESCE(SUM(length(content_blob)),0) AS stored_bytes
                   FROM export_requests WHERE project_id = ? AND requested_by_id = ? AND status IN ('待审批','已批准')""",
                (selected_project_id, request.state.user["id"]),
            ).fetchone()
            project_stored_bytes = int(conn.execute(
                "SELECT COALESCE(SUM(length(content_blob)),0) FROM export_requests WHERE project_id = ? AND status IN ('待审批','已批准')",
                (selected_project_id,),
            ).fetchone()[0] or 0)
            if int(requester_storage["active_count"] or 0) >= 10:
                raise HTTPException(status_code=429, detail="每位用户最多保留10个待审批或待下载申请，请先处理已有申请")
            if int(requester_storage["stored_bytes"] or 0) + len(content) > 10 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="当前用户未消费导出内容不能超过10MB")
            if project_stored_bytes + len(content) > 50 * 1024 * 1024:
                raise HTTPException(status_code=507, detail="管理空间待审批导出内容已达到50MB上限")

            export_id = make_id("EXP")
            status = "待审批" if approval_required else "已批准"
            expires_at = utc_iso_after(days=7)
            review_note = "" if approval_required else "导出审批策略已关闭，按当前查看权限直接授权"
            reviewed_at = None if approval_required else timestamp
            reviewer_name = "" if approval_required else "系统策略"
            conn.execute(
                """INSERT INTO export_requests
                   (id,project_id,resource_key,resource_label,filename,mime_type,fields_json,row_count,byte_size,
                    content_sha256,content_blob,reason,status,requested_by_id,requested_by_name,reviewer_name,review_note,
                    requested_at,reviewed_at,expires_at,updated_at)
                   VALUES (?,?,?,?,?,'text/csv;charset=utf-8',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    export_id, selected_project_id, payload.resource_key, resource_label, filename,
                    json.dumps(fields, ensure_ascii=False), row_count, len(content), content_sha256, content,
                    payload.reason, status, request.state.user["id"], request.state.user["name"], reviewer_name,
                    review_note, timestamp, reviewed_at, expires_at, timestamp,
                ),
            )
            audit(conn, "request_export" if approval_required else "authorize_export_by_policy", "export_request", export_id, {
                "resource_key": payload.resource_key, "resource_label": resource_label, "filename": filename,
                "fields": fields, "row_count": row_count, "byte_size": len(content),
                "content_sha256": content_sha256, "reason": payload.reason,
                "approval_required": approval_required,
            })
            if approval_required:
                reviewers = conn.execute(
                    "SELECT id FROM users WHERE role = '平台管理员' AND status = '启用' AND id != ?",
                    (request.state.user["id"],),
                ).fetchall()
                for reviewer in reviewers:
                    insert_user_notification(
                        conn, selected_project_id, reviewer["id"], "审批", "数据导出申请待处理",
                        "{}申请导出{}：{}行，{}".format(request.state.user["name"], resource_label, row_count, filename),
                        "中", "export_request", export_id, timestamp,
                    )
            item = dict(conn.execute("SELECT * FROM export_requests WHERE id = ?", (export_id,)).fetchone())
        result = serialize_export_request(item)
        result["approval_required"] = approval_required
        result["reused"] = False
        return result

    @api.post("/api/export-requests/{export_id}/decision")
    def decide_export_request(export_id: str, payload: ExportReviewDecision, request: Request) -> Dict[str, Any]:
        if not system_manager(request):
            raise HTTPException(status_code=403, detail="只有平台管理员可以审批导出申请")
        selected_project_id = project_id(request)
        integrity_error = False
        with connection(db(request)) as conn:
            expire_export_requests(conn, selected_project_id)
            item = scoped_row_or_404(conn, "export_requests", export_id, selected_project_id)
            if item["requested_by_id"] == request.state.user["id"]:
                raise HTTPException(status_code=409, detail="申请人不能审批自己的导出申请")
            if item["status"] != "待审批":
                raise HTTPException(status_code=409, detail="该导出申请已处理，不能重复审批")
            if payload.decision == "reject" and not payload.note:
                raise HTTPException(status_code=422, detail="驳回时必须填写原因")
            timestamp = now_iso()
            if payload.decision == "approve":
                content = bytes(item["content_blob"] or b"")
                if not content or hashlib.sha256(content).hexdigest() != item["content_sha256"]:
                    conn.execute(
                        "UPDATE export_requests SET status = '完整性异常', reviewer_id = ?, reviewer_name = ?, review_note = ?, reviewed_at = ?, updated_at = ? WHERE id = ?",
                        (request.state.user["id"], request.state.user["name"], "审批前内容SHA-256校验失败", timestamp, timestamp, export_id),
                    )
                    audit(conn, "approve_export_blocked", "export_request", export_id, {
                        "content_sha256": item["content_sha256"], "error_code": "content_hash_mismatch",
                    }, result="failure", error_code="content_hash_mismatch")
                    integrity_error = True
                else:
                    conn.execute(
                        """UPDATE export_requests SET status = '已批准', reviewer_id = ?, reviewer_name = ?, review_note = ?,
                                  reviewed_at = ?, expires_at = ?, updated_at = ? WHERE id = ?""",
                        (request.state.user["id"], request.state.user["name"], payload.note, timestamp, utc_iso_after(days=7), timestamp, export_id),
                    )
                    audit(conn, "approve_export", "export_request", export_id, {
                        "content_sha256": item["content_sha256"], "row_count": item["row_count"], "review_note": payload.note,
                    })
            else:
                conn.execute(
                    """UPDATE export_requests SET status = '已驳回', content_blob = X'', reviewer_id = ?, reviewer_name = ?,
                              review_note = ?, reviewed_at = ?, expires_at = NULL, updated_at = ? WHERE id = ?""",
                    (request.state.user["id"], request.state.user["name"], payload.note, timestamp, timestamp, export_id),
                )
                audit(conn, "reject_export", "export_request", export_id, {
                    "content_sha256": item["content_sha256"], "review_note": payload.note,
                })
            if not integrity_error:
                insert_user_notification(
                    conn, selected_project_id, item["requested_by_id"], "审批",
                    "数据导出申请已{}".format("批准" if payload.decision == "approve" else "驳回"),
                    "{}：{}".format(item["filename"], payload.note or "审批通过，请在7天内下载"),
                    "信息" if payload.decision == "approve" else "中", "export_request", export_id, timestamp,
                )
            result = dict(conn.execute("SELECT * FROM export_requests WHERE id = ?", (export_id,)).fetchone())
        if integrity_error:
            raise HTTPException(status_code=409, detail="导出内容完整性校验失败，申请已冻结")
        return serialize_export_request(result)

    @api.post("/api/export-requests/{export_id}/download-token")
    def authorize_export_download(export_id: str, request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        integrity_error = False
        with connection(db(request)) as conn:
            expire_export_requests(conn, selected_project_id)
            item = scoped_row_or_404(conn, "export_requests", export_id, selected_project_id)
            if item["requested_by_id"] != request.state.user["id"]:
                raise HTTPException(status_code=403, detail="只有申请人可以下载该导出文件")
            if item["status"] != "已批准":
                raise HTTPException(status_code=409, detail="当前导出状态为{}，不能下载".format(item["status"]))
            content = bytes(item["content_blob"] or b"")
            if not content or hashlib.sha256(content).hexdigest() != item["content_sha256"]:
                timestamp = now_iso()
                conn.execute(
                    "UPDATE export_requests SET status = '完整性异常', download_token_hash = '', download_token_expires_at = NULL, updated_at = ? WHERE id = ?",
                    (timestamp, export_id),
                )
                audit(conn, "authorize_export_blocked", "export_request", export_id, {
                    "content_sha256": item["content_sha256"], "error_code": "content_hash_mismatch",
                }, result="failure", error_code="content_hash_mismatch")
                integrity_error = True
                token = ""
                token_expires_at = ""
            else:
                token = generate_token()
                token_expires_at = utc_iso_after(minutes=10)
                conn.execute(
                    "UPDATE export_requests SET download_token_hash = ?, download_token_expires_at = ?, updated_at = ? WHERE id = ?",
                    (hash_token(token), token_expires_at, now_iso(), export_id),
                )
                audit(conn, "authorize_export_download", "export_request", export_id, {
                    "content_sha256": item["content_sha256"], "token_expires_at": token_expires_at,
                })
        if integrity_error:
            raise HTTPException(status_code=409, detail="导出内容完整性校验失败，申请已冻结")
        return {"id": export_id, "token": token, "expires_at": token_expires_at, "content_sha256": item["content_sha256"]}

    @api.post("/api/export-requests/{export_id}/download")
    def download_export(export_id: str, payload: ExportDownloadRequest, request: Request) -> Response:
        selected_project_id = project_id(request)
        failure: Optional[HTTPException] = None
        content = b""
        filename = "export.csv"
        mime_type = "text/csv;charset=utf-8"
        with connection(db(request)) as conn:
            expire_export_requests(conn, selected_project_id)
            item = scoped_row_or_404(conn, "export_requests", export_id, selected_project_id)
            if item["requested_by_id"] != request.state.user["id"]:
                raise HTTPException(status_code=403, detail="只有申请人可以下载该导出文件")
            if item["status"] != "已批准":
                raise HTTPException(status_code=409, detail="当前导出状态为{}，不能下载".format(item["status"]))
            token_valid = bool(item["download_token_hash"]) and hmac.compare_digest(hash_token(payload.token), item["download_token_hash"])
            token_valid = token_valid and bool(item["download_token_expires_at"]) and not is_expired(str(item["download_token_expires_at"]))
            if not token_valid:
                audit(conn, "download_export_blocked", "export_request", export_id, {
                    "error_code": "invalid_download_token",
                }, result="failure", error_code="invalid_download_token")
                failure = HTTPException(status_code=403, detail="下载令牌无效或已过期")
            else:
                content = bytes(item["content_blob"] or b"")
                if not content or hashlib.sha256(content).hexdigest() != item["content_sha256"]:
                    conn.execute(
                        "UPDATE export_requests SET status = '完整性异常', download_token_hash = '', download_token_expires_at = NULL, updated_at = ? WHERE id = ?",
                        (now_iso(), export_id),
                    )
                    audit(conn, "download_export_blocked", "export_request", export_id, {
                        "content_sha256": item["content_sha256"], "error_code": "content_hash_mismatch",
                    }, result="failure", error_code="content_hash_mismatch")
                    failure = HTTPException(status_code=409, detail="导出内容完整性校验失败，申请已冻结")
                else:
                    consumed_at = now_iso()
                    filename = item["filename"]
                    mime_type = item["mime_type"]
                    conn.execute(
                        """UPDATE export_requests SET status = '已下载', content_blob = X'', consumed_at = ?,
                                  download_token_hash = '', download_token_expires_at = NULL, updated_at = ? WHERE id = ?""",
                        (consumed_at, consumed_at, export_id),
                    )
                    audit(conn, "download_export", "export_request", export_id, {
                        "filename": filename, "content_sha256": item["content_sha256"],
                        "row_count": item["row_count"], "byte_size": item["byte_size"],
                    })
        if failure:
            raise failure
        return Response(
            content=content,
            media_type=mime_type,
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''{}".format(quote(filename)),
                "Cache-Control": "no-store, max-age=0",
                "X-Content-Type-Options": "nosniff",
                "X-Content-SHA256": hashlib.sha256(content).hexdigest(),
            },
        )

    @api.get("/api/settings")
    def list_settings(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute("SELECT * FROM settings ORDER BY key").fetchall())
        return {row["key"]: json.loads(row["value_json"]) for row in rows}

    @api.put("/api/settings/{key}")
    def save_setting(key: str, payload: SettingUpdate, request: Request) -> Dict[str, Any]:
        if key not in ["platform", "security", "notifications", "storage", "oidc"]:
            raise HTTPException(status_code=400, detail="不支持的设置分组")
        value = dict(payload.value)
        if key == "security":
            external_model_policy = str(value.get("external_model_policy", "审批后允许"))
            if external_model_policy not in {"审批后允许", "仅测试环境", "禁止接入"}:
                raise HTTPException(status_code=422, detail="不支持的外部模型准入策略")
            value = {
                "mfa_required": bool(value.get("mfa_required", False)),
                "export_approval": bool(value.get("export_approval", True)),
                "external_model_policy": external_model_policy,
            }
        if key == "oidc":
            value = {
                "enabled": bool(value.get("enabled")),
                "issuer": str(value.get("issuer", "")).strip().rstrip("/"),
                "client_id": str(value.get("client_id", "")).strip(),
                "client_secret_ref": str(value.get("client_secret_ref", "")).strip(),
                "scopes": list(dict.fromkeys(
                    str(scope).strip()
                    for scope in (value.get("scopes") or ["openid", "profile", "email"])
                    if str(scope).strip()
                )),
            }
            if "openid" not in value["scopes"]:
                value["scopes"].insert(0, "openid")
            if value["enabled"] and (not value["issuer"] or not value["client_id"]):
                raise HTTPException(status_code=422, detail="启用OIDC前必须填写Issuer和Client ID")
            if value["issuer"]:
                parsed_issuer = urlparse(value["issuer"])
                if parsed_issuer.scheme not in ["http", "https"] or not parsed_issuer.netloc:
                    raise HTTPException(status_code=422, detail="OIDC Issuer必须是有效的HTTP(S)地址")
            secret_ref = value["client_secret_ref"]
            if secret_ref and not secret_ref.startswith(("secret://", "env://")):
                raise HTTPException(status_code=422, detail="OIDC客户端密钥必须使用secret://或env://引用")
            if secret_ref.startswith("secret://"):
                with connection(db(request)) as conn:
                    secret = conn.execute(
                        "SELECT id,status,expires_at FROM secrets WHERE project_id = ? AND ref = ?",
                        (DEFAULT_PROJECT_ID, secret_ref),
                    ).fetchone()
                if not secret or secret["status"] != "启用" or (secret["expires_at"] and is_expired(secret["expires_at"])):
                    raise HTTPException(status_code=422, detail="OIDC客户端密钥引用不存在、已停用或已过期")
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute("INSERT INTO settings (key,value_json,updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at", (key, json.dumps(value, ensure_ascii=False), timestamp))
            audit(conn, "update", "setting", key, value)
        return {"key": key, "value": value, "updated_at": timestamp}

    @api.post("/api/settings/oidc/test")
    def test_oidc_setting(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            config = oidc_settings(conn)
        issuer = str(config.get("issuer", "")).strip()
        if not issuer:
            raise HTTPException(status_code=409, detail="请先保存OIDC Issuer")
        started = time.perf_counter()
        discovery = oidc_discovery(issuer)
        required = ["authorization_endpoint", "token_endpoint", "userinfo_endpoint"]
        missing = [field for field in required if not discovery.get(field)]
        if missing:
            raise HTTPException(status_code=502, detail="OIDC发现文档缺少：{}".format("、".join(missing)))
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        with connection(db(request)) as conn:
            audit(conn, "test", "setting", "oidc", {"issuer": issuer, "latency_ms": latency_ms})
        return {
            "connected": True,
            "issuer": discovery.get("issuer", issuer),
            "authorization_endpoint": discovery["authorization_endpoint"],
            "token_endpoint": discovery["token_endpoint"],
            "userinfo_endpoint": discovery["userinfo_endpoint"],
            "latency_ms": latency_ms,
        }

    @api.get("/api/secrets")
    def list_secrets(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute(
                """SELECT s.id,s.project_id,s.ref,s.namespace,s.name,s.description,s.version,s.status,s.expires_at,
                          s.last_used_at,s.created_by,s.created_at,s.rotated_at,
                          (SELECT COUNT(*) FROM integrations i WHERE i.project_id = s.project_id AND i.secret_ref = s.ref) AS usage_count
                   FROM secrets s WHERE s.project_id = ? ORDER BY s.namespace,s.name""",
                (project_id(request),),
            ).fetchall())
        return {"items": items, "total": len(items)}

    @api.post("/api/secrets", status_code=201)
    def create_secret(payload: SecretCreate, request: Request) -> Dict[str, Any]:
        namespace = payload.namespace.strip()
        name = payload.name.strip()
        if any(character in namespace + name for character in ["/", "?", "#"]):
            raise HTTPException(status_code=422, detail="命名空间和名称不能包含 /、? 或 #")
        entity_id = make_id("SEC")
        secret_ref = "secret://{}/{}".format(namespace, name)
        timestamp = now_iso()
        encrypted = api.state.secret_cipher.encrypt(payload.value)
        try:
            with connection(db(request)) as conn:
                conn.execute(
                    """INSERT INTO secrets (id,project_id,ref,namespace,name,description,encrypted_value,version,status,expires_at,last_used_at,created_by,created_at,rotated_at)
                       VALUES (?,?,?,?,?,?,?,1,'启用',?,NULL,?,?,?)""",
                    (entity_id, project_id(request), secret_ref, namespace, name, payload.description, encrypted, payload.expires_at, request.state.user["name"], timestamp, timestamp),
                )
                conn.execute(
                    "INSERT INTO secret_versions (secret_id,project_id,version,encrypted_value,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,?)",
                    (entity_id, project_id(request), 1, encrypted, request.state.user["name"], timestamp, payload.expires_at),
                )
                audit(conn, "create", "secret", entity_id, {"ref": secret_ref, "version": 1, "expires_at": payload.expires_at})
                item = dict(conn.execute(
                    "SELECT id,project_id,ref,namespace,name,description,version,status,expires_at,last_used_at,created_by,created_at,rotated_at FROM secrets WHERE id = ?",
                    (entity_id,),
                ).fetchone())
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="密钥引用已存在")
        return item

    @api.post("/api/secrets/{secret_id}/rotate")
    def rotate_secret(secret_id: str, payload: SecretRotate, request: Request) -> Dict[str, Any]:
        timestamp = now_iso()
        encrypted = api.state.secret_cipher.encrypt(payload.value)
        with connection(db(request)) as conn:
            current_row = conn.execute("SELECT * FROM secrets WHERE id = ? AND project_id = ?", (secret_id, project_id(request))).fetchone()
            if not current_row:
                raise HTTPException(status_code=404, detail="密钥不存在或无访问权限")
            current = dict(current_row)
            version = int(current["version"]) + 1
            conn.execute(
                "UPDATE secrets SET encrypted_value = ?, version = ?, status = '启用', expires_at = ?, rotated_at = ? WHERE id = ?",
                (encrypted, version, payload.expires_at, timestamp, secret_id),
            )
            conn.execute(
                "INSERT INTO secret_versions (secret_id,project_id,version,encrypted_value,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,?)",
                (secret_id, project_id(request), version, encrypted, request.state.user["name"], timestamp, payload.expires_at),
            )
            audit(conn, "rotate", "secret", secret_id, {"ref": current["ref"], "version": version, "expires_at": payload.expires_at})
            item = dict(conn.execute(
                "SELECT id,project_id,ref,namespace,name,description,version,status,expires_at,last_used_at,created_by,created_at,rotated_at FROM secrets WHERE id = ?",
                (secret_id,),
            ).fetchone())
        return item

    @api.post("/api/secrets/{secret_id}/disable")
    def disable_secret(secret_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = conn.execute("SELECT id,ref FROM secrets WHERE id = ? AND project_id = ?", (secret_id, project_id(request))).fetchone()
            if not current:
                raise HTTPException(status_code=404, detail="密钥不存在或无访问权限")
            conn.execute("UPDATE secrets SET status = '已停用', rotated_at = ? WHERE id = ?", (now_iso(), secret_id))
            audit(conn, "disable", "secret", secret_id, {"ref": current["ref"]})
        return {"id": secret_id, "status": "已停用"}

    @api.get("/api/secrets/{secret_id}/versions")
    def list_secret_versions(secret_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = conn.execute("SELECT 1 FROM secrets WHERE id = ? AND project_id = ?", (secret_id, project_id(request))).fetchone()
            if not current:
                raise HTTPException(status_code=404, detail="密钥不存在或无访问权限")
            items = rows_to_dict(conn.execute(
                "SELECT secret_id,project_id,version,created_by,created_at,expires_at FROM secret_versions WHERE secret_id = ? AND project_id = ? ORDER BY version DESC",
                (secret_id, project_id(request)),
            ).fetchall())
        return {"items": items, "total": len(items)}

    @api.get("/api/integrations")
    def list_integrations(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            items = rows_to_dict(conn.execute("SELECT * FROM integrations WHERE project_id = ? ORDER BY kind, name", (project_id(request),)).fetchall())
        for item in items:
            parse_json_fields(item, ["config_json"])
            item["config"] = item.pop("config_json") or {}
        return {"items": items, "total": len(items)}

    @api.post("/api/integrations", status_code=201)
    def create_integration(payload: IntegrationCreate, request: Request) -> Dict[str, Any]:
        entity_id = make_id("INT")
        timestamp = now_iso()
        values = payload.model_dump()
        with connection(db(request)) as conn:
            conn.execute("INSERT INTO integrations (id,project_id,name,kind,provider,endpoint,status,secret_ref,config_json,last_tested_at,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (entity_id, project_id(request), values["name"], values["kind"], values["provider"], values["endpoint"], "未测试", values["secret_ref"], json.dumps(values["config"], ensure_ascii=False), None, timestamp, timestamp))
            audit(conn, "create", "integration", entity_id, {"kind": values["kind"], "provider": values["provider"], "endpoint": values["endpoint"], "secret_ref": values["secret_ref"]})
            item = scoped_row_or_404(conn, "integrations", entity_id, project_id(request))
        parse_json_fields(item, ["config_json"])
        item["config"] = item.pop("config_json") or {}
        return item

    @api.patch("/api/integrations/{integration_id}")
    def update_integration(integration_id: str, payload: IntegrationUpdate, request: Request) -> Dict[str, Any]:
        changes = payload.model_dump(exclude_none=True)
        changes["status"] = "未测试"
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "integrations", integration_id, project_id(request))
            update_fields(conn, "integrations", integration_id, changes, ["name", "endpoint", "secret_ref", "config", "status"], ["config"])
            audit(conn, "update", "integration", integration_id, {key: value for key, value in changes.items() if key != "config"})
            item = scoped_row_or_404(conn, "integrations", integration_id, project_id(request))
        parse_json_fields(item, ["config_json"])
        item["config"] = item.pop("config_json") or {}
        return item

    @api.post("/api/integrations/{integration_id}/test")
    def test_integration(integration_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            current = scoped_row_or_404(conn, "integrations", integration_id, project_id(request))
        parse_json_fields(current, ["config_json"])
        current["config"] = current.pop("config_json") or {}
        endpoint = current["endpoint"].strip()
        parsed = urlparse(endpoint)
        allowed_schemes = {
            "视频平台": {"gb28181", "rtsp", "rtsps", "http", "https"},
            "推理服务": {"http", "https", "grpc"},
            "大模型": {"http", "https"},
            "对象存储": {"s3", "minio", "http", "https"},
            "消息队列": {"kafka", "pulsar", "mqtt"},
            "标注服务": {"http", "https"},
        }
        if not endpoint or parsed.scheme.lower() not in allowed_schemes.get(current["kind"], {"http", "https"}):
            raise HTTPException(status_code=422, detail="接入地址协议与类型不匹配")
        providers_requiring_secret = {"GB28181", "OpenAI Compatible", "Label Studio", "S3", "MinIO"}
        if current["provider"] in providers_requiring_secret and not current["secret_ref"].startswith("secret://"):
            raise HTTPException(status_code=422, detail="该接入需要 secret:// 密钥引用")
        def integration_secret_resolver(secret_ref: str) -> Optional[str]:
            with connection(db(request)) as secret_conn:
                return resolve_secret_value(secret_conn, project_id(request), secret_ref)

        probe = probe_integration(current, integration_secret_resolver)
        status = "已连接" if probe["connected"] else "连接失败" if probe["network_probe"] else "配置有效"
        tested_at = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                "UPDATE integrations SET status = ?, last_tested_at = ?, latency_ms = ?, last_error = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                (status, tested_at, probe["latency_ms"], probe["error"], tested_at, integration_id, project_id(request)),
            )
            audit(conn, "test", "integration", integration_id, {"result": status, "network_probe": probe["network_probe"], "connected": probe["connected"], "latency_ms": probe["latency_ms"], "probe_target": probe["probe_target"], "error": probe["error"]})
            item = scoped_row_or_404(conn, "integrations", integration_id, project_id(request))
        parse_json_fields(item, ["config_json"])
        item["config"] = item.pop("config_json") or {}
        item["probe"] = probe
        item["test_note"] = "{}；{}".format(status, probe["note"])
        return item

    @api.delete("/api/integrations/{integration_id}")
    def delete_integration(integration_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            scoped_row_or_404(conn, "integrations", integration_id, project_id(request))
            conn.execute("DELETE FROM integrations WHERE id = ?", (integration_id,))
            audit(conn, "delete", "integration", integration_id)
        return {"deleted": True, "id": integration_id}

    def disaster_recovery_run_or_404(conn: sqlite3.Connection, run_id: str, selected_project_id: str) -> Dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM disaster_recovery_runs WHERE id = ? AND project_id = ?",
            (run_id, selected_project_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="灾备记录不存在")
        return dict(row)

    def controlled_backup_path(filename: str) -> Path:
        target = (disaster_recovery_root / filename).resolve()
        if not filename or target.parent != disaster_recovery_root.resolve():
            raise HTTPException(status_code=409, detail="备份文件路径不在受控目录")
        return target

    def finish_disaster_recovery_run(
        run_id: str,
        status: str,
        result: Optional[Dict[str, Any]] = None,
        error: str = "",
    ) -> Dict[str, Any]:
        values = result or {}
        with connection(resolved_path) as conn:
            conn.execute(
                """UPDATE disaster_recovery_runs SET status = ?, filename = COALESCE(NULLIF(?, ''), filename),
                          size_bytes = ?, sha256 = COALESCE(NULLIF(?, ''), sha256), table_count = ?, row_count = ?,
                          integrity_check = ?, duration_ms = ?, completed_at = ?, error = ?, details_json = ?
                   WHERE id = ?""",
                (
                    status,
                    str(values.get("filename", "")),
                    int(values.get("size_bytes", values.get("source_size_bytes", 0)) or 0),
                    str(values.get("sha256", values.get("source_sha256", ""))),
                    int(values.get("table_count", 0) or 0),
                    int(values.get("row_count", 0) or 0),
                    str(values.get("integrity_check", "")),
                    int(values.get("duration_ms", 0) or 0),
                    now_iso(),
                    error[:1000],
                    json.dumps(values, ensure_ascii=False),
                    run_id,
                ),
            )
            row = conn.execute("SELECT * FROM disaster_recovery_runs WHERE id = ?", (run_id,)).fetchone()
        return parse_disaster_recovery_run(dict(row))

    def create_disaster_recovery_run(
        request: Request,
        kind: str,
        prefix: str,
        backup_id: str = "",
        filename: str = "",
    ) -> Dict[str, Any]:
        run_id = make_id(prefix)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO disaster_recovery_runs
                   (id,project_id,kind,backup_id,status,filename,initiated_by,started_at,details_json)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    project_id(request),
                    kind,
                    backup_id,
                    "执行中",
                    filename,
                    request.state.user["name"],
                    timestamp,
                    "{}",
                ),
            )
        return {"id": run_id, "started_at": timestamp}

    @api.get("/api/disaster-recovery")
    def disaster_recovery_summary(request: Request) -> Dict[str, Any]:
        selected_project_id = project_id(request)
        with connection(db(request)) as conn:
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM disaster_recovery_runs WHERE project_id = ? ORDER BY started_at DESC LIMIT 50",
                (selected_project_id,),
            ).fetchall())
        items = [parse_disaster_recovery_run(row) for row in rows]
        latest_backup = next(
            (
                item for item in items
                if item["kind"] == "backup" and item["status"] == "成功"
                and item.get("filename") and controlled_backup_path(str(item["filename"])).is_file()
            ),
            None,
        )
        latest_drill = next((item for item in items if item["kind"] == "restore_drill" and item["status"] == "成功"), None)
        current = datetime.now().astimezone()

        def age_hours(item: Optional[Dict[str, Any]]) -> Optional[float]:
            if not item:
                return None
            timestamp = str(item.get("completed_at") or item.get("started_at") or "")
            try:
                return round(max(0.0, (current - datetime.fromisoformat(timestamp)).total_seconds() / 3600), 2)
            except ValueError:
                return None

        backup_age = age_hours(latest_backup)
        drill_age = age_hours(latest_drill)
        backup_current = backup_age is not None and backup_age <= 24
        drill_current = drill_age is not None and drill_age <= 24 * 30
        rto_met = bool(latest_drill and int(latest_drill.get("duration_ms", 0) or 0) <= 300_000)
        return {
            "status": "verified" if backup_current and drill_current and rto_met else "attention",
            "database": {"filename": resolved_path.name, "size_bytes": resolved_path.stat().st_size},
            "policy": {"rpo_target_hours": 24, "rto_target_seconds": 300, "drill_valid_days": 30},
            "backup": {"current": backup_current, "age_hours": backup_age, "latest": latest_backup},
            "restore_drill": {"current": drill_current and rto_met, "age_hours": drill_age, "latest": latest_drill},
            "coverage": {
                "database": True,
                "artifacts": False,
                "message": "当前只覆盖平台SQLite数据库；模型、录像、图片和训练产物仍需对象存储备份策略。",
            },
            "items": items,
            "total": len(items),
        }

    @api.get("/api/disaster-recovery/runs/{run_id}")
    def get_disaster_recovery_run(run_id: str, request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            return parse_disaster_recovery_run(disaster_recovery_run_or_404(conn, run_id, project_id(request)))

    @api.post("/api/disaster-recovery/backups", status_code=201)
    def create_disaster_recovery_backup(request: Request) -> Dict[str, Any]:
        if not disaster_recovery_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="已有灾备操作正在执行")
        run: Optional[Dict[str, Any]] = None
        try:
            storage = request.app.state.storage_monitor.snapshot(storage_policy(request))
            required_free = max(resolved_path.stat().st_size * 2, 256 * 1024 * 1024)
            if int(storage.get("free_bytes", 0) or 0) < required_free:
                raise HTTPException(status_code=409, detail="磁盘空间不足，至少需要预留数据库大小两倍或256MB")
            run_id = make_id("DRBKP")
            filename = "cvops-{}-{}.db".format(datetime.now().strftime("%Y%m%dT%H%M%S"), run_id)
            timestamp = now_iso()
            with connection(db(request)) as conn:
                conn.execute(
                    """INSERT INTO disaster_recovery_runs
                       (id,project_id,kind,status,filename,initiated_by,started_at,details_json)
                       VALUES (?,?,'backup','执行中',?,?,?,?)""",
                    (run_id, project_id(request), filename, request.state.user["name"], timestamp, "{}"),
                )
            run = {"id": run_id}
            result = create_database_backup(resolved_path, disaster_recovery_root, filename)
            completed = finish_disaster_recovery_run(run_id, "成功", result)
            with connection(db(request)) as conn:
                audit(conn, "create_backup", "disaster_recovery", run_id, {
                    "filename": result["filename"], "size_bytes": result["size_bytes"],
                    "sha256": result["sha256"], "integrity_check": result["integrity_check"],
                })
            return completed
        except HTTPException:
            raise
        except Exception as reason:
            if run:
                finish_disaster_recovery_run(str(run["id"]), "失败", error=str(reason))
            raise HTTPException(status_code=500, detail="数据库备份失败：{}".format(reason)) from reason
        finally:
            disaster_recovery_lock.release()

    @api.post("/api/disaster-recovery/backups/{backup_id}/verify", status_code=201)
    def verify_disaster_recovery_backup(backup_id: str, request: Request) -> Dict[str, Any]:
        if not disaster_recovery_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="已有灾备操作正在执行")
        run: Optional[Dict[str, Any]] = None
        try:
            with connection(db(request)) as conn:
                backup = disaster_recovery_run_or_404(conn, backup_id, project_id(request))
            if backup["kind"] != "backup" or backup["status"] != "成功":
                raise HTTPException(status_code=409, detail="只能校验成功且未删除的数据库备份")
            backup_path = controlled_backup_path(str(backup["filename"]))
            if not backup_path.is_file():
                raise HTTPException(status_code=409, detail="备份文件已丢失")
            run = create_disaster_recovery_run(request, "verification", "DRVER", backup_id, backup["filename"])
            result = verify_database_backup(backup_path, str(backup["sha256"]))
            completed = finish_disaster_recovery_run(str(run["id"]), "成功", result)
            with connection(db(request)) as conn:
                audit(conn, "verify_backup", "disaster_recovery", str(run["id"]), {
                    "backup_id": backup_id, "sha256": result["sha256"], "integrity_check": result["integrity_check"],
                })
            return completed
        except HTTPException:
            raise
        except Exception as reason:
            if run:
                finish_disaster_recovery_run(str(run["id"]), "失败", error=str(reason))
            raise HTTPException(status_code=500, detail="备份校验失败：{}".format(reason)) from reason
        finally:
            disaster_recovery_lock.release()

    @api.post("/api/disaster-recovery/backups/{backup_id}/restore-drill", status_code=201)
    def run_disaster_recovery_restore_drill(backup_id: str, request: Request) -> Dict[str, Any]:
        if not disaster_recovery_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="已有灾备操作正在执行")
        run: Optional[Dict[str, Any]] = None
        try:
            with connection(db(request)) as conn:
                backup = disaster_recovery_run_or_404(conn, backup_id, project_id(request))
            if backup["kind"] != "backup" or backup["status"] != "成功":
                raise HTTPException(status_code=409, detail="只能使用成功且未删除的数据库备份执行恢复演练")
            backup_path = controlled_backup_path(str(backup["filename"]))
            if not backup_path.is_file():
                raise HTTPException(status_code=409, detail="备份文件已丢失")
            run = create_disaster_recovery_run(request, "restore_drill", "DRILL", backup_id, backup["filename"])
            drill_path = disaster_recovery_root / ".drills" / "{}.db".format(run["id"])
            result = restore_database_drill(backup_path, drill_path)
            completed = finish_disaster_recovery_run(str(run["id"]), "成功", result)
            with connection(db(request)) as conn:
                audit(conn, "restore_drill", "disaster_recovery", str(run["id"]), {
                    "backup_id": backup_id, "duration_ms": result["duration_ms"],
                    "table_count": result["table_count"], "row_count": result["row_count"],
                    "production_database_untouched": True,
                })
            return completed
        except HTTPException:
            raise
        except Exception as reason:
            if run:
                finish_disaster_recovery_run(str(run["id"]), "失败", error=str(reason))
            raise HTTPException(status_code=500, detail="隔离恢复演练失败：{}".format(reason)) from reason
        finally:
            disaster_recovery_lock.release()

    @api.delete("/api/disaster-recovery/backups/{backup_id}")
    def delete_disaster_recovery_backup(backup_id: str, request: Request) -> Dict[str, Any]:
        if not disaster_recovery_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="已有灾备操作正在执行")
        try:
            with connection(db(request)) as conn:
                backup = disaster_recovery_run_or_404(conn, backup_id, project_id(request))
                if backup["kind"] != "backup" or backup["status"] != "成功":
                    raise HTTPException(status_code=409, detail="只能删除成功且尚未删除的数据库备份文件")
                backup_path = controlled_backup_path(str(backup["filename"]))
                backup_path.unlink(missing_ok=True)
                cleanup_sqlite_sidecars(backup_path)
                conn.execute(
                    "UPDATE disaster_recovery_runs SET status = '已删除', completed_at = ?, details_json = ? WHERE id = ?",
                    (now_iso(), json.dumps({"deleted_file": backup["filename"], "evidence_retained": True}, ensure_ascii=False), backup_id),
                )
                audit(conn, "delete_backup_file", "disaster_recovery", backup_id, {
                    "filename": backup["filename"], "evidence_retained": True,
                })
            return {"deleted": True, "id": backup_id, "evidence_retained": True}
        finally:
            disaster_recovery_lock.release()

    asset_recovery_categories = [*MANAGED_ASSET_CATEGORIES, "external_model_files", "video_sources"]

    def normalize_asset_recovery_policy(value: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        raw = value or {}
        requested_categories = raw.get("categories") or asset_recovery_categories
        categories = [name for name in asset_recovery_categories if name in requested_categories]
        if not categories:
            raise ValueError("资产备份至少需要选择一个受保护类别")
        return {
            "target_root": str(raw.get("target_root", "")).strip(),
            "rpo_target_hours": max(1, min(720, int(raw.get("rpo_target_hours", 24) or 24))),
            "rto_target_seconds": max(30, min(86400, int(raw.get("rto_target_seconds", 1800) or 1800))),
            "drill_valid_days": max(1, min(365, int(raw.get("drill_valid_days", 30) or 30))),
            "categories": categories,
        }

    def load_asset_recovery_policy() -> Dict[str, Any]:
        with connection(resolved_path) as conn:
            row = conn.execute("SELECT value_json FROM settings WHERE key = 'asset_recovery'").fetchone()
        if not row:
            return normalize_asset_recovery_policy()
        try:
            return normalize_asset_recovery_policy(json.loads(str(row["value_json"] or "{}")))
        except (TypeError, ValueError, json.JSONDecodeError):
            return normalize_asset_recovery_policy()

    def parse_asset_recovery_run(row: Dict[str, Any]) -> Dict[str, Any]:
        parse_json_fields(row, ["details_json"])
        row["details"] = row.pop("details_json", {}) or {}
        return row

    def asset_recovery_run_or_404(conn: sqlite3.Connection, run_id: str, selected_project_id: str) -> Dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM asset_recovery_runs WHERE id = ? AND project_id = ?",
            (run_id, selected_project_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="资产灾备记录不存在")
        return parse_asset_recovery_run(dict(row))

    def asset_recovery_age_hours(item: Optional[Dict[str, Any]]) -> Optional[float]:
        if not item:
            return None
        try:
            timestamp = datetime.fromisoformat(str(item.get("completed_at") or item.get("started_at") or ""))
            return round(max(0.0, (datetime.now().astimezone() - timestamp).total_seconds() / 3600), 2)
        except (TypeError, ValueError):
            return None

    def asset_recovery_summary_for_project(selected_project_id: str) -> Dict[str, Any]:
        policy = load_asset_recovery_policy()
        target: Dict[str, Any] = {
            "configured": bool(policy["target_root"]), "path": policy["target_root"], "exists": False,
            "separate_volume": False, "free_bytes": 0, "total_bytes": 0, "error": "",
        }
        if policy["target_root"]:
            try:
                target.update(validate_repository_target(
                    Path(policy["target_root"]), storage_root,
                    require_separate_volume=not api.state.allow_test_identity,
                ))
            except (OSError, ValueError) as reason:
                target["error"] = str(reason)
        with connection(resolved_path) as conn:
            rows = rows_to_dict(conn.execute(
                "SELECT * FROM asset_recovery_runs WHERE project_id = ? ORDER BY started_at DESC LIMIT 50",
                (selected_project_id,),
            ).fetchall())
        items = [parse_asset_recovery_run(row) for row in rows]
        normalized_target = str(Path(policy["target_root"]).resolve()) if policy["target_root"] else ""
        latest_backup = next((
            item for item in items
            if item["kind"] == "asset_backup" and item["status"] == "成功"
            and str(Path(item.get("target_root") or "").resolve()) == normalized_target
            and (Path(item["target_root"]) / str(item.get("manifest_path") or "")).is_file()
        ), None)
        latest_drill = next((
            item for item in items
            if item["kind"] == "asset_restore_drill" and item["status"] == "成功"
            and str(Path(item.get("target_root") or "").resolve()) == normalized_target
        ), None)
        backup_age = asset_recovery_age_hours(latest_backup)
        drill_age = asset_recovery_age_hours(latest_drill)
        backup_current = backup_age is not None and backup_age <= policy["rpo_target_hours"]
        drill_current = drill_age is not None and drill_age <= policy["drill_valid_days"] * 24
        rto_met = bool(latest_drill and int(latest_drill.get("duration_ms", 0) or 0) <= policy["rto_target_seconds"] * 1000)
        target_ready = bool(target["configured"] and target["exists"] and not target["error"])
        verified = bool(target_ready and backup_current and drill_current and rto_met)
        return {
            "status": "verified" if verified else "attention",
            "policy": policy,
            "target": target,
            "backup": {"current": backup_current, "age_hours": backup_age, "latest": latest_backup},
            "restore_drill": {"current": drill_current and rto_met, "age_hours": drill_age, "latest": latest_drill},
            "coverage": {
                "assets": verified,
                "categories": list(((latest_backup or {}).get("details") or {}).get("categories", {}).keys()),
                "message": "覆盖模型、数据集、训练、工作流证据、评测、推理、截帧及数据库引用的本地模型和录像；不复制远端模型服务或WVP程序目录。",
            },
            "items": items,
            "total": len(items),
        }

    def _local_file_path(value: str) -> Optional[Path]:
        raw = str(value or "").strip()
        if not raw:
            return None
        if raw.lower().startswith("file://"):
            parsed = urlparse(raw)
            decoded = unquote(parsed.path)
            if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
                decoded = decoded[1:]
            return Path(decoded)
        candidate = Path(raw)
        if candidate.is_absolute() or candidate.drive:
            return candidate
        return None

    def _path_is_managed(candidate: Path) -> bool:
        try:
            candidate.resolve().relative_to(storage_root.resolve())
            return True
        except ValueError:
            return False

    def asset_sources_for_project(selected_project_id: str, categories: List[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        sources: List[Dict[str, Any]] = []
        missing: List[Dict[str, Any]] = []
        for category in MANAGED_ASSET_CATEGORIES:
            if category in categories:
                sources.append({"category": category, "path": storage_root / category, "logical_prefix": category})
        with connection(resolved_path) as conn:
            models = rows_to_dict(conn.execute(
                "SELECT id,name,artifact_uri FROM models WHERE project_id = ? AND deleted_at IS NULL",
                (selected_project_id,),
            ).fetchall())
            cameras = rows_to_dict(conn.execute(
                "SELECT id,name,stream_uri,location FROM cameras WHERE project_id = ?",
                (selected_project_id,),
            ).fetchall())
        if "external_model_files" in categories:
            for model in models:
                candidate = _local_file_path(str(model.get("artifact_uri") or ""))
                if not candidate or _path_is_managed(candidate):
                    continue
                reference = {"type": "model", "id": model["id"], "name": model["name"]}
                if candidate.exists():
                    sources.append({
                        "category": "external_model_files", "path": candidate,
                        "logical_prefix": "external_models/{}".format(model["id"]), "reference": reference,
                    })
                else:
                    missing.append({"label": "模型 {}".format(model["name"]), "path": str(candidate), **reference})
        if "video_sources" in categories:
            search_roots = [Path(__file__).resolve().parents[3], Path(__file__).resolve().parents[1], Path.cwd()]
            for camera in cameras:
                reference = {"type": "camera", "id": camera["id"], "name": camera["name"]}
                candidate = _local_file_path(str(camera.get("stream_uri") or ""))
                virtual_name = ""
                location = str(camera.get("location") or "")
                if not candidate and location.lower().startswith("virtual://"):
                    virtual_name = unquote(location[len("virtual://"):]).strip()
                    if virtual_name and Path(virtual_name).name == virtual_name:
                        candidate = next((root / virtual_name for root in search_roots if (root / virtual_name).is_file()), None)
                if candidate and candidate.exists():
                    sources.append({
                        "category": "video_sources", "path": candidate,
                        "logical_prefix": "video_sources/{}".format(camera["id"]), "reference": reference,
                    })
                elif candidate or virtual_name:
                    missing.append({
                        "label": "录像通道 {}".format(camera["name"]),
                        "path": str(candidate or virtual_name), **reference,
                    })
        return sources, missing

    def create_asset_recovery_run(
        request: Request, kind: str, prefix: str, target_root: str, backup_id: str = "",
    ) -> Dict[str, Any]:
        run_id = make_id(prefix)
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                """INSERT INTO asset_recovery_runs
                   (id,project_id,kind,backup_id,status,target_root,initiated_by,started_at,details_json)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (run_id, project_id(request), kind, backup_id, "执行中", target_root, request.state.user["name"], timestamp, "{}"),
            )
        return {"id": run_id, "started_at": timestamp}

    def finish_asset_recovery_run(
        run_id: str, status: str, result: Optional[Dict[str, Any]] = None, error: str = "",
    ) -> Dict[str, Any]:
        values = result or {}
        with connection(resolved_path) as conn:
            conn.execute(
                """UPDATE asset_recovery_runs SET status = ?, target_root = COALESCE(NULLIF(?, ''), target_root),
                          manifest_path = COALESCE(NULLIF(?, ''), manifest_path),
                          manifest_sha256 = COALESCE(NULLIF(?, ''), manifest_sha256), file_count = ?,
                          logical_bytes = ?, unique_objects = ?, stored_bytes = ?, new_objects = ?, new_bytes = ?,
                          duration_ms = ?, completed_at = ?, error = ?, details_json = ? WHERE id = ?""",
                (
                    status, str(values.get("repository_root", "")), str(values.get("manifest_path", "")),
                    str(values.get("manifest_sha256", "")), int(values.get("file_count", 0) or 0),
                    int(values.get("logical_bytes", values.get("restored_logical_bytes", 0)) or 0),
                    int(values.get("unique_objects", 0) or 0), int(values.get("stored_bytes", 0) or 0),
                    int(values.get("new_objects", 0) or 0), int(values.get("new_bytes", 0) or 0),
                    int(values.get("duration_ms", 0) or 0), now_iso(), error[:1000],
                    json.dumps(values, ensure_ascii=False), run_id,
                ),
            )
            row = conn.execute("SELECT * FROM asset_recovery_runs WHERE id = ?", (run_id,)).fetchone()
        return parse_asset_recovery_run(dict(row))

    @api.get("/api/asset-recovery")
    def asset_recovery_summary(request: Request) -> Dict[str, Any]:
        return asset_recovery_summary_for_project(project_id(request))

    @api.put("/api/asset-recovery/policy")
    def save_asset_recovery_policy(payload: AssetRecoveryPolicyUpdate, request: Request) -> Dict[str, Any]:
        policy = normalize_asset_recovery_policy(payload.model_dump())
        try:
            target = validate_repository_target(
                Path(policy["target_root"]), storage_root,
                require_separate_volume=not request.app.state.allow_test_identity, create=True,
            )
        except (OSError, ValueError) as reason:
            raise HTTPException(status_code=422, detail=str(reason)) from reason
        timestamp = now_iso()
        with connection(db(request)) as conn:
            conn.execute(
                "INSERT INTO settings (key,value_json,updated_at) VALUES ('asset_recovery',?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                (json.dumps(policy, ensure_ascii=False), timestamp),
            )
            audit(conn, "update_policy", "asset_recovery", "asset_recovery", {**policy, "separate_volume": target["separate_volume"]})
        return {"policy": policy, "target": target, "updated_at": timestamp}

    @api.post("/api/asset-recovery/backups", status_code=201)
    def create_asset_recovery_backup(request: Request) -> Dict[str, Any]:
        if not asset_recovery_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="已有资产灾备操作正在执行")
        run: Optional[Dict[str, Any]] = None
        try:
            policy = load_asset_recovery_policy()
            if not policy["target_root"]:
                raise HTTPException(status_code=409, detail="请先配置跨盘资产备份目标")
            target = validate_repository_target(
                Path(policy["target_root"]), storage_root,
                require_separate_volume=not request.app.state.allow_test_identity, create=True,
            )
            sources, missing = asset_sources_for_project(project_id(request), policy["categories"])
            run = create_asset_recovery_run(request, "asset_backup", "ARBKP", target["path"])
            result = create_asset_backup(sources, Path(target["path"]), str(run["id"]), missing_sources=missing)
            result["target"] = target
            result["missing_sources"] = missing
            completed = finish_asset_recovery_run(str(run["id"]), "成功", result)
            with connection(db(request)) as conn:
                audit(conn, "create_backup", "asset_recovery", str(run["id"]), {
                    "target_root": target["path"], "manifest_sha256": result["manifest_sha256"],
                    "file_count": result["file_count"], "logical_bytes": result["logical_bytes"],
                    "stored_bytes": result["stored_bytes"], "new_bytes": result["new_bytes"],
                })
            return completed
        except HTTPException:
            raise
        except Exception as reason:
            if run:
                finish_asset_recovery_run(str(run["id"]), "失败", error=str(reason))
            raise HTTPException(status_code=500, detail="业务资产备份失败：{}".format(reason)) from reason
        finally:
            asset_recovery_lock.release()

    @api.post("/api/asset-recovery/backups/{backup_id}/verify", status_code=201)
    def verify_asset_recovery_snapshot(backup_id: str, request: Request) -> Dict[str, Any]:
        if not asset_recovery_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="已有资产灾备操作正在执行")
        run: Optional[Dict[str, Any]] = None
        try:
            with connection(db(request)) as conn:
                backup = asset_recovery_run_or_404(conn, backup_id, project_id(request))
            if backup["kind"] != "asset_backup" or backup["status"] != "成功":
                raise HTTPException(status_code=409, detail="只能校验成功且未删除的资产快照")
            target = validate_repository_target(
                Path(backup["target_root"]), storage_root,
                require_separate_volume=not request.app.state.allow_test_identity,
            )
            run = create_asset_recovery_run(request, "asset_verification", "ARVER", target["path"], backup_id)
            result = verify_asset_backup(Path(target["path"]), backup_id, str(backup["manifest_sha256"]))
            result["repository_root"] = target["path"]
            completed = finish_asset_recovery_run(str(run["id"]), "成功", result)
            with connection(db(request)) as conn:
                audit(conn, "verify_backup", "asset_recovery", str(run["id"]), {
                    "backup_id": backup_id, "manifest_sha256": result["manifest_sha256"],
                    "file_count": result["file_count"], "integrity_check": "ok",
                })
            return completed
        except HTTPException:
            raise
        except Exception as reason:
            if run:
                finish_asset_recovery_run(str(run["id"]), "失败", error=str(reason))
            raise HTTPException(status_code=500, detail="业务资产校验失败：{}".format(reason)) from reason
        finally:
            asset_recovery_lock.release()

    @api.post("/api/asset-recovery/backups/{backup_id}/restore-drill", status_code=201)
    def run_asset_recovery_restore_drill(backup_id: str, request: Request) -> Dict[str, Any]:
        if not asset_recovery_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="已有资产灾备操作正在执行")
        run: Optional[Dict[str, Any]] = None
        try:
            with connection(db(request)) as conn:
                backup = asset_recovery_run_or_404(conn, backup_id, project_id(request))
            if backup["kind"] != "asset_backup" or backup["status"] != "成功":
                raise HTTPException(status_code=409, detail="只能使用成功且未删除的资产快照执行恢复演练")
            target = validate_repository_target(
                Path(backup["target_root"]), storage_root,
                require_separate_volume=not request.app.state.allow_test_identity,
            )
            run = create_asset_recovery_run(request, "asset_restore_drill", "ARDRILL", target["path"], backup_id)
            result = restore_asset_backup_drill(
                Path(target["path"]), backup_id, str(run["id"]), str(backup["manifest_sha256"]),
            )
            result["repository_root"] = target["path"]
            completed = finish_asset_recovery_run(str(run["id"]), "成功", result)
            with connection(db(request)) as conn:
                audit(conn, "restore_drill", "asset_recovery", str(run["id"]), {
                    "backup_id": backup_id, "duration_ms": result["duration_ms"],
                    "restored_files": result["restored_files"], "source_assets_untouched": True,
                })
            return completed
        except HTTPException:
            raise
        except Exception as reason:
            if run:
                finish_asset_recovery_run(str(run["id"]), "失败", error=str(reason))
            raise HTTPException(status_code=500, detail="业务资产隔离恢复失败：{}".format(reason)) from reason
        finally:
            asset_recovery_lock.release()

    @api.delete("/api/asset-recovery/backups/{backup_id}")
    def delete_asset_recovery_backup(backup_id: str, request: Request) -> Dict[str, Any]:
        if not asset_recovery_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="已有资产灾备操作正在执行")
        try:
            with connection(db(request)) as conn:
                backup = asset_recovery_run_or_404(conn, backup_id, project_id(request))
                if backup["kind"] != "asset_backup" or backup["status"] != "成功":
                    raise HTTPException(status_code=409, detail="只能删除成功且尚未删除的资产快照清单")
            result = delete_asset_snapshot(Path(backup["target_root"]), backup_id)
            details = dict(backup.get("details") or {})
            details.update({"deleted_manifest": backup["manifest_path"], **result})
            with connection(db(request)) as conn:
                conn.execute(
                    "UPDATE asset_recovery_runs SET status = '已删除',completed_at = ?,details_json = ? WHERE id = ?",
                    (now_iso(), json.dumps(details, ensure_ascii=False), backup_id),
                )
                audit(conn, "delete_snapshot", "asset_recovery", backup_id, result)
            return {"id": backup_id, **result}
        finally:
            asset_recovery_lock.release()

    def serialize_audit_record(item: Dict[str, Any]) -> Dict[str, Any]:
        parse_json_fields(item, ["details_json", "before_json", "after_json"])
        item["details"] = item.pop("details_json") or {}
        item["before"] = item.pop("before_json") or {}
        item["after"] = item.pop("after_json") or {}
        return item

    @api.get("/api/audit-logs")
    def list_audit_logs(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        result: str = Query(default="", pattern="^(|success|failure)$"),
        actor: str = Query(default="", max_length=100),
        entity_type: str = Query(default="", max_length=100),
        query: str = Query(default="", max_length=120),
    ) -> Dict[str, Any]:
        conditions = ["project_id = ?"]
        params: List[Any] = [project_id(request)]
        if result:
            conditions.append("result = ?")
            params.append(result)
        if actor.strip():
            conditions.append("actor = ?")
            params.append(actor.strip())
        if entity_type.strip():
            conditions.append("entity_type = ?")
            params.append(entity_type.strip())
        if query.strip():
            like_query = "%{}%".format(query.strip())
            conditions.append("(actor LIKE ? OR action LIKE ? OR entity_type LIKE ? OR entity_id LIKE ? OR request_id LIKE ?)")
            params.extend([like_query] * 5)
        where_sql = " AND ".join(conditions)
        with connection(db(request)) as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM audit_logs WHERE {}".format(where_sql), params).fetchone()[0])
            items = rows_to_dict(conn.execute(
                "SELECT * FROM audit_logs WHERE {} ORDER BY id DESC LIMIT ? OFFSET ?".format(where_sql),
                [*params, limit, offset],
            ).fetchall())
        return {"items": [serialize_audit_record(item) for item in items], "total": total}

    @api.get("/api/audit-logs/integrity")
    def get_audit_integrity(request: Request) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            return verify_audit_integrity(conn, project_id(request))

    @api.get("/api/audit-logs/{audit_id}")
    def get_audit_log(request: Request, audit_id: int) -> Dict[str, Any]:
        with connection(db(request)) as conn:
            row = conn.execute(
                "SELECT * FROM audit_logs WHERE project_id = ? AND id = ?",
                (project_id(request), audit_id),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="审计记录不存在")
        return serialize_audit_record(dict(row))

    register_dataset_import_routes(api)
    return api



app = create_app()
