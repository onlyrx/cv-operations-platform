import csv
import json
import os
import shutil
import subprocess
import threading
import uuid
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Optional

from .db import DEFAULT_PROJECT_ID, connection, now_iso, rows_to_dict


GPU_QUERY_FIELDS = [
    "index",
    "uuid",
    "name",
    "driver_version",
    "memory.total",
    "memory.used",
    "utilization.gpu",
    "temperature.gpu",
    "power.draw",
    "power.limit",
]
PROCESS_QUERY_FIELDS = ["gpu_uuid", "pid", "process_name", "used_memory"]


def _number(value: Any, default: float = 0.0) -> float:
    try:
        text = str(value).strip()
        if not text or text in {"N/A", "[N/A]", "Not Supported"}:
            return default
        return float(text)
    except (TypeError, ValueError):
        return default


def _process_label(value: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return "未知进程"
    return Path(normalized.replace("\\", "/")).name or normalized[:120]


class NvidiaTelemetryCollector:
    def __init__(self, executable: Optional[str] = None, timeout_seconds: float = 8.0) -> None:
        self.executable = executable or shutil.which("nvidia-smi") or ""
        self.timeout_seconds = max(2.0, float(timeout_seconds))

    def _query(self, fields: List[str], query_kind: str) -> str:
        if not self.executable:
            raise FileNotFoundError("当前主机未安装nvidia-smi或未加入PATH")
        command = [
            self.executable,
            "--query-{}={}".format(query_kind, ",".join(fields)),
            "--format=csv,noheader,nounits",
        ]
        options: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": self.timeout_seconds,
            "check": False,
        }
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        completed = subprocess.run(command, **options)
        if completed.returncode != 0:
            raise RuntimeError((completed.stderr or completed.stdout or "nvidia-smi查询失败").strip()[:500])
        return completed.stdout

    def collect(self) -> Dict[str, Any]:
        sampled_at = now_iso()
        try:
            gpu_output = self._query(GPU_QUERY_FIELDS, "gpu")
        except (FileNotFoundError, RuntimeError, subprocess.TimeoutExpired) as exc:
            return {
                "status": "unavailable",
                "source": "nvidia-smi",
                "sampled_at": sampled_at,
                "gpus": [],
                "error": str(exc)[:500],
            }

        processes_by_gpu: Dict[str, List[Dict[str, Any]]] = {}
        process_error = ""
        try:
            process_output = self._query(PROCESS_QUERY_FIELDS, "compute-apps")
            for row in csv.reader(StringIO(process_output), skipinitialspace=True):
                if len(row) < len(PROCESS_QUERY_FIELDS):
                    continue
                gpu_uuid = row[0].strip()
                processes_by_gpu.setdefault(gpu_uuid, []).append({
                    "pid": int(_number(row[1])),
                    "name": _process_label(row[2]),
                    "memory_used_mb": round(_number(row[3]), 1) if _number(row[3], -1) >= 0 else None,
                })
        except (FileNotFoundError, RuntimeError, subprocess.TimeoutExpired) as exc:
            process_error = str(exc)[:500]

        gpus: List[Dict[str, Any]] = []
        for row in csv.reader(StringIO(gpu_output), skipinitialspace=True):
            if len(row) < len(GPU_QUERY_FIELDS):
                continue
            gpu_uuid = row[1].strip()
            total_memory = _number(row[4])
            used_memory = _number(row[5])
            gpus.append({
                "index": int(_number(row[0])),
                "uuid": gpu_uuid,
                "name": row[2].strip(),
                "driver_version": row[3].strip(),
                "memory_total_mb": round(total_memory, 1),
                "memory_used_mb": round(used_memory, 1),
                "memory_percent": round(used_memory / total_memory * 100, 2) if total_memory else 0.0,
                "utilization_percent": round(_number(row[6]), 2),
                "temperature_c": round(_number(row[7]), 1),
                "power_draw_w": round(_number(row[8]), 2),
                "power_limit_w": round(_number(row[9]), 2),
                "processes": processes_by_gpu.get(gpu_uuid, []),
            })
        if not gpus:
            return {
                "status": "unavailable",
                "source": "nvidia-smi",
                "sampled_at": sampled_at,
                "gpus": [],
                "error": "nvidia-smi没有返回可解析的GPU记录",
            }
        return {
            "status": "ready",
            "source": "nvidia-smi",
            "sampled_at": sampled_at,
            "gpus": gpus,
            "error": "",
            "process_error": process_error,
        }


class ResourceTelemetryMonitor:
    def __init__(
        self,
        db_path: Path,
        interval_seconds: float = 60.0,
        retention_hours: int = 168,
        collector: Optional[NvidiaTelemetryCollector] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.interval_seconds = max(15.0, float(interval_seconds))
        self.retention_hours = max(24, int(retention_hours))
        self.collector = collector or NvidiaTelemetryCollector()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="resource-telemetry-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=max(5.0, self.collector.timeout_seconds + 1.0))
        self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.collect(DEFAULT_PROJECT_ID)
            except Exception:
                pass
            if self._stop.wait(self.interval_seconds):
                break

    def _queue_summary(self, project_id: str) -> Dict[str, int]:
        with connection(self.db_path) as conn:
            training_running = int(conn.execute(
                "SELECT COUNT(*) FROM training_jobs WHERE project_id = ? AND status IN ('运行中','训练中','恢复中')",
                (project_id,),
            ).fetchone()[0])
            training_queued = int(conn.execute(
                "SELECT COUNT(*) FROM training_jobs WHERE project_id = ? AND status IN ('排队中','待执行')",
                (project_id,),
            ).fetchone()[0])
            workflow_running = int(conn.execute(
                "SELECT COUNT(*) FROM workflow_runs WHERE project_id = ? AND status = '运行中'",
                (project_id,),
            ).fetchone()[0])
            alarm_running = int(conn.execute(
                "SELECT COUNT(*) FROM alarm_tasks WHERE project_id = ? AND lease_owner != ''",
                (project_id,),
            ).fetchone()[0])
        return {
            "training_running": training_running,
            "training_queued": training_queued,
            "workflow_running": workflow_running,
            "alarm_running": alarm_running,
            "platform_active": training_running + workflow_running + alarm_running,
            "platform_queued": training_queued,
        }

    def _summary(self, result: Dict[str, Any], project_id: str) -> Dict[str, Any]:
        gpus = list(result.get("gpus") or [])
        queue = self._queue_summary(project_id)
        if not gpus:
            return {
                "gpu_count": 0,
                "capacity_state": "unavailable",
                "capacity_message": result.get("error") or "没有GPU采集数据",
                "queue": queue,
                "process_count": 0,
                "estimated_4gb_job_slots": 0,
            }
        total_memory = sum(float(gpu.get("memory_total_mb", 0) or 0) for gpu in gpus)
        used_memory = sum(float(gpu.get("memory_used_mb", 0) or 0) for gpu in gpus)
        available_memory = max(0.0, total_memory - used_memory)
        memory_percent = used_memory / total_memory * 100 if total_memory else 0.0
        average_utilization = sum(float(gpu.get("utilization_percent", 0) or 0) for gpu in gpus) / len(gpus)
        maximum_temperature = max(float(gpu.get("temperature_c", 0) or 0) for gpu in gpus)
        total_power_draw = sum(float(gpu.get("power_draw_w", 0) or 0) for gpu in gpus)
        total_power_limit = sum(float(gpu.get("power_limit_w", 0) or 0) for gpu in gpus)
        process_count = sum(len(gpu.get("processes") or []) for gpu in gpus)
        estimated_slots = max(0, int(max(0.0, available_memory - 2048.0) // 4096.0))
        reasons: List[str] = []
        capacity_state = "healthy"
        if memory_percent >= 90 or maximum_temperature >= 85:
            capacity_state = "critical"
            reasons.append("显存使用达到90%或GPU温度达到85°C")
        elif memory_percent >= 80 or maximum_temperature >= 78 or average_utilization >= 95:
            capacity_state = "warning"
            reasons.append("GPU资源接近持续高负载阈值")
        if queue["platform_queued"] > estimated_slots:
            capacity_state = "critical" if estimated_slots == 0 else "warning"
            reasons.append("排队训练数超过按4GB显存估算的可用槽位")
        capacity_message = "；".join(reasons) if reasons else "GPU温度、显存和平台任务队列均在安全范围"
        return {
            "gpu_count": len(gpus),
            "average_utilization_percent": round(average_utilization, 2),
            "memory_total_mb": round(total_memory, 1),
            "memory_used_mb": round(used_memory, 1),
            "memory_available_mb": round(available_memory, 1),
            "memory_percent": round(memory_percent, 2),
            "maximum_temperature_c": round(maximum_temperature, 1),
            "power_draw_w": round(total_power_draw, 2),
            "power_limit_w": round(total_power_limit, 2),
            "process_count": process_count,
            "estimated_4gb_job_slots": estimated_slots,
            "capacity_state": capacity_state,
            "capacity_message": capacity_message,
            "queue": queue,
        }

    def collect(self, project_id: str = DEFAULT_PROJECT_ID) -> Dict[str, Any]:
        with self._lock:
            result = self.collector.collect()
            summary = self._summary(result, project_id)
            snapshot_id = "RTS-{}".format(uuid.uuid4().hex[:12].upper())
            sampled_at = str(result.get("sampled_at") or now_iso())
            cutoff = (datetime.now(timezone.utc).astimezone() - timedelta(hours=self.retention_hours)).isoformat(timespec="seconds")
            with connection(self.db_path) as conn:
                conn.execute(
                    """INSERT INTO resource_telemetry_snapshots
                       (id,project_id,source,status,gpus_json,summary_json,error,sampled_at,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        snapshot_id, project_id, str(result.get("source") or "nvidia-smi"),
                        str(result.get("status") or "unavailable"), json.dumps(result.get("gpus") or [], ensure_ascii=False),
                        json.dumps(summary, ensure_ascii=False), str(result.get("error") or ""), sampled_at, now_iso(),
                    ),
                )
                conn.execute(
                    "DELETE FROM resource_telemetry_snapshots WHERE project_id = ? AND sampled_at < ?",
                    (project_id, cutoff),
                )
            return {"id": snapshot_id, **result, "summary": summary}

    def overview(self, project_id: str = DEFAULT_PROJECT_ID, hours: int = 24, limit: int = 288) -> Dict[str, Any]:
        bounded_hours = max(1, min(self.retention_hours, int(hours)))
        bounded_limit = max(2, min(1000, int(limit)))
        cutoff = (datetime.now(timezone.utc).astimezone() - timedelta(hours=bounded_hours)).isoformat(timespec="seconds")
        with connection(self.db_path) as conn:
            rows = rows_to_dict(conn.execute(
                """SELECT * FROM resource_telemetry_snapshots
                   WHERE project_id = ? AND sampled_at >= ? ORDER BY sampled_at DESC LIMIT ?""",
                (project_id, cutoff, bounded_limit),
            ).fetchall())
        if not rows:
            self.collect(project_id)
            with connection(self.db_path) as conn:
                rows = rows_to_dict(conn.execute(
                    """SELECT * FROM resource_telemetry_snapshots
                       WHERE project_id = ? ORDER BY sampled_at DESC LIMIT ?""",
                    (project_id, bounded_limit),
                ).fetchall())
        history: List[Dict[str, Any]] = []
        for row in reversed(rows):
            try:
                summary = json.loads(row.get("summary_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                summary = {}
            history.append({
                "id": row["id"], "sampled_at": row["sampled_at"], "status": row["status"],
                "summary": summary if isinstance(summary, dict) else {},
            })
        latest = rows[0] if rows else {}
        try:
            latest_gpus = json.loads(latest.get("gpus_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            latest_gpus = []
        try:
            latest_summary = json.loads(latest.get("summary_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            latest_summary = {}
        latest_status = str(latest.get("status") or "unavailable")
        stale_after_seconds = max(45.0, self.interval_seconds * 3.0)
        age_seconds: Optional[float] = None
        is_stale = False
        sampled_at = latest.get("sampled_at")
        if sampled_at:
            try:
                sampled_datetime = datetime.fromisoformat(str(sampled_at).replace("Z", "+00:00"))
                if sampled_datetime.tzinfo is None:
                    sampled_datetime = sampled_datetime.replace(tzinfo=timezone.utc)
                age_seconds = max(0.0, (datetime.now(timezone.utc) - sampled_datetime.astimezone(timezone.utc)).total_seconds())
            except (TypeError, ValueError):
                age_seconds = None
        if latest_status == "ready" and age_seconds is not None and age_seconds > stale_after_seconds:
            latest_status = "stale"
            is_stale = True
            if isinstance(latest_summary, dict):
                latest_summary = {
                    **latest_summary,
                    "capacity_state": "stale",
                    "capacity_message": "GPU采样已超过{}秒未更新，请检查采集服务".format(int(stale_after_seconds)),
                }
        return {
            "status": latest_status,
            "source": latest.get("source", "nvidia-smi"),
            "sampled_at": sampled_at,
            "error": latest.get("error", ""),
            "gpus": latest_gpus if isinstance(latest_gpus, list) else [],
            "summary": latest_summary if isinstance(latest_summary, dict) else {},
            "history": history,
            "history_hours": bounded_hours,
            "retention_hours": self.retention_hours,
            "collection_interval_seconds": self.interval_seconds,
            "stale_after_seconds": stale_after_seconds,
            "age_seconds": round(age_seconds, 1) if age_seconds is not None else None,
            "is_stale": is_stale,
        }
