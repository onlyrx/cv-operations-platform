import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple


class EventMigrationConflict(RuntimeError):
    pass


def _timestamp(value: str) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _plan_hash(policy: Dict[str, Any], groups: List[Dict[str, Any]]) -> str:
    payload = json.dumps(
        {"policy": policy, "groups": groups},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _legacy_incident_key(camera_id: str, event_type: str, workflow_version: str) -> str:
    raw = "legacy|{}|{}|{}".format(camera_id.strip(), event_type.strip().lower(), workflow_version.strip())
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_event_migration_plan(
    conn: sqlite3.Connection,
    project_id: str,
    window_seconds: int = 300,
    camera_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    if window_seconds < 30 or window_seconds > 86400:
        raise ValueError("事件聚合窗口必须在 30 秒到 24 小时之间")
    scope = None if camera_ids is None else sorted({str(item) for item in camera_ids if str(item)})
    clauses = [
        "e.project_id = ?",
        "e.state = '待研判'",
        "COALESCE(e.merged_into_event_id, '') = ''",
        "COALESCE(e.migration_run_id, '') = ''",
        "NOT EXISTS (SELECT 1 FROM event_occurrences o WHERE o.project_id = e.project_id AND o.event_id = e.id)",
    ]
    params: List[Any] = [project_id]
    if scope is not None:
        if not scope:
            clauses.append("1 = 0")
        else:
            clauses.append("e.camera_id IN ({})".format(",".join(["?"] * len(scope))))
            params.extend(scope)
    rows = [dict(row) for row in conn.execute(
        "SELECT e.* FROM events e WHERE {} ORDER BY e.camera_id,e.type,e.workflow_version,e.detected_at,e.id".format(
            " AND ".join(clauses)
        ),
        params,
    ).fetchall()]

    grouped: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    for row in rows:
        key = (str(row["camera_id"]), str(row["type"]), str(row["workflow_version"] or ""))
        grouped.setdefault(key, []).append(row)

    plan_groups: List[Dict[str, Any]] = []
    invalid_timestamp_count = 0
    for key in sorted(grouped):
        valid: List[Tuple[float, Dict[str, Any]]] = []
        invalid: List[Dict[str, Any]] = []
        for row in grouped[key]:
            detected = _timestamp(str(row["detected_at"]))
            if detected is None:
                invalid.append(row)
            else:
                valid.append((detected, row))
        valid.sort(key=lambda item: (item[0], str(item[1]["id"])))
        windows: List[List[Dict[str, Any]]] = []
        last_timestamp: Optional[float] = None
        for detected, row in valid:
            if not windows or last_timestamp is None or detected - last_timestamp > window_seconds:
                windows.append([])
            windows[-1].append(row)
            last_timestamp = detected
        for row in sorted(invalid, key=lambda item: str(item["id"])):
            windows.append([row])
            invalid_timestamp_count += 1

        for members in windows:
            canonical = members[0]
            best = max(members, key=lambda item: (float(item.get("confidence") or 0), str(item["id"])))
            member_snapshots = [
                {
                    "id": str(item["id"]),
                    "state": str(item["state"]),
                    "detected_at": str(item["detected_at"]),
                    "confidence": float(item.get("confidence") or 0),
                    "level": str(item.get("level") or ""),
                    "model_version": str(item.get("model_version") or ""),
                    "workflow_version": str(item.get("workflow_version") or ""),
                    "evidence_uri": str(item.get("evidence_uri") or ""),
                    "vlm_result": str(item.get("vlm_result") or ""),
                }
                for item in members
            ]
            plan_groups.append({
                "canonical_event_id": str(canonical["id"]),
                "camera_id": key[0],
                "event_type": key[1],
                "workflow_version": key[2],
                "incident_key": _legacy_incident_key(*key),
                "first_detected_at": str(members[0]["detected_at"]),
                "last_detected_at": str(members[-1]["detected_at"]),
                "best_evidence_event_id": str(best["id"]),
                "members": member_snapshots,
            })

    plan_groups.sort(key=lambda item: (item["camera_id"], item["event_type"], item["workflow_version"], item["first_detected_at"], item["canonical_event_id"]))
    policy = {
        "window_seconds": int(window_seconds),
        "group_by": ["camera_id", "type", "workflow_version"],
        "eligible_state": "待研判",
        "camera_scope": scope,
        "physical_delete": False,
    }
    eligible_count = sum(len(group["members"]) for group in plan_groups)
    canonical_count = len(plan_groups)
    return {
        "policy": policy,
        "groups": plan_groups,
        "eligible_count": eligible_count,
        "canonical_count": canonical_count,
        "alias_count": max(0, eligible_count - canonical_count),
        "occurrence_count": eligible_count,
        "invalid_timestamp_count": invalid_timestamp_count,
        "plan_hash": _plan_hash(policy, plan_groups),
    }


def execute_event_migration_plan(
    conn: sqlite3.Connection,
    project_id: str,
    migration_id: str,
    plan: Dict[str, Any],
    expected_hash: str,
    executed_at: str,
) -> Dict[str, Any]:
    groups = plan.get("groups") if isinstance(plan.get("groups"), list) else []
    policy = plan.get("policy") if isinstance(plan.get("policy"), dict) else {}
    actual_hash = _plan_hash(policy, groups)
    if actual_hash != expected_hash or plan.get("plan_hash") not in {None, "", expected_hash}:
        raise EventMigrationConflict("事件迁移计划哈希不匹配")

    canonical_ids: List[str] = []
    alias_ids: List[str] = []
    occurrence_ids: List[str] = []
    for group in groups:
        members = group.get("members") if isinstance(group.get("members"), list) else []
        if not members:
            continue
        canonical_id = str(group["canonical_event_id"])
        best_id = str(group.get("best_evidence_event_id") or canonical_id)
        snapshots = {str(item["id"]): item for item in members}
        if canonical_id not in snapshots or best_id not in snapshots:
            raise EventMigrationConflict("事件迁移计划包含无效主事件")
        current_rows = conn.execute(
            "SELECT * FROM events WHERE project_id = ? AND id IN ({})".format(",".join(["?"] * len(snapshots))),
            (project_id, *snapshots.keys()),
        ).fetchall()
        if len(current_rows) != len(snapshots):
            raise EventMigrationConflict("历史事件已被删除或不再属于当前管理空间")
        for raw in current_rows:
            current = dict(raw)
            snapshot = snapshots[str(current["id"])]
            checked = {
                "state": str(current["state"]),
                "detected_at": str(current["detected_at"]),
                "confidence": float(current.get("confidence") or 0),
                "level": str(current.get("level") or ""),
                "model_version": str(current.get("model_version") or ""),
                "workflow_version": str(current.get("workflow_version") or ""),
                "evidence_uri": str(current.get("evidence_uri") or ""),
                "vlm_result": str(current.get("vlm_result") or ""),
            }
            if any(checked[key] != snapshot[key] for key in checked):
                raise EventMigrationConflict("历史事件 {} 已发生变化，请重新预演".format(current["id"]))
            if str(current.get("merged_into_event_id") or "") or str(current.get("migration_run_id") or ""):
                raise EventMigrationConflict("历史事件 {} 已被治理，请重新预演".format(current["id"]))

        for source_id, snapshot in snapshots.items():
            occurrence_id = "EVOCC-MIG-{}".format(hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:16].upper())
            if conn.execute("SELECT 1 FROM event_occurrences WHERE id = ? OR source_event_id = ?", (occurrence_id, source_id)).fetchone():
                raise EventMigrationConflict("历史事件 {} 已存在迁移明细".format(source_id))
            try:
                original_result: Any = json.loads(snapshot["vlm_result"] or "{}")
            except (TypeError, json.JSONDecodeError):
                original_result = snapshot["vlm_result"]
            result = {
                "migration": {
                    "run_id": migration_id,
                    "source_event_id": source_id,
                    "source_event_state": snapshot["state"],
                    "canonical_event_id": canonical_id,
                },
                "original_result": original_result,
            }
            conn.execute(
                """INSERT INTO event_occurrences
                   (id,project_id,event_id,run_id,detected_at,confidence,model_version,workflow_version,evidence_uri,result_json,
                    source_event_id,source_event_state,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    occurrence_id, project_id, canonical_id, "", snapshot["detected_at"], snapshot["confidence"],
                    snapshot["model_version"], snapshot["workflow_version"], snapshot["evidence_uri"],
                    json.dumps(result, ensure_ascii=False), source_id, snapshot["state"], executed_at,
                ),
            )
            occurrence_ids.append(occurrence_id)

        best = snapshots[best_id]
        max_confidence = max(float(item["confidence"]) for item in members)
        level = "高" if max_confidence >= 0.8 else "中" if max_confidence >= 0.5 else "低"
        conn.execute(
            """UPDATE events SET incident_key = ?, occurrence_count = ?, first_detected_at = ?, last_detected_at = ?,
               confidence = ?, level = ?, evidence_uri = ?, vlm_result = ?, migration_run_id = ?, merged_into_event_id = NULL,
               updated_at = ? WHERE id = ? AND project_id = ?""",
            (
                group["incident_key"], len(members), group["first_detected_at"], group["last_detected_at"],
                max_confidence, level, best["evidence_uri"], best["vlm_result"], migration_id, executed_at,
                canonical_id, project_id,
            ),
        )
        canonical_ids.append(canonical_id)
        for source_id in snapshots:
            if source_id == canonical_id:
                continue
            conn.execute(
                """UPDATE events SET merged_into_event_id = ?, migration_run_id = ?, updated_at = ?
                   WHERE id = ? AND project_id = ?""",
                (canonical_id, migration_id, executed_at, source_id, project_id),
            )
            alias_ids.append(source_id)

    return {
        "canonical_count": len(canonical_ids),
        "alias_count": len(alias_ids),
        "occurrence_count": len(occurrence_ids),
        "canonical_event_ids": canonical_ids,
        "alias_event_ids": alias_ids,
        "physical_deleted": 0,
    }
