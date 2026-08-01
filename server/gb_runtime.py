import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .db import connection, now_iso


TERMINAL_SESSION_STATES = {"invite_failed", "failed", "stopped", "expired"}


def parse_timestamp(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def future_timestamp(base: datetime, seconds: int) -> str:
    return (base + timedelta(seconds=max(1, int(seconds)))).astimezone().isoformat(timespec="seconds")


class GbRuntimeMonitor:
    """Reconciles GB28181 control-plane health with playback session evidence."""

    def __init__(
        self,
        db_path: Path,
        video_runtime: Any,
        stop_gateway_session: Callable[[Dict[str, Any]], str],
        interval_seconds: float = 5.0,
    ) -> None:
        self.db_path = Path(db_path)
        self.video_runtime = video_runtime
        self.stop_gateway_session = stop_gateway_session
        self.interval_seconds = max(1.0, float(interval_seconds))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="gb28181-health-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=max(2.0, self.interval_seconds + 1.0))
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            try:
                self.sweep()
            except Exception:
                # A failed inspection must not terminate the next inspection cycle.
                continue

    def sweep(self, now: Optional[datetime] = None) -> Dict[str, int]:
        checked_at = (now or datetime.now(timezone.utc).astimezone()).astimezone()
        checked_iso = checked_at.isoformat(timespec="seconds")
        timed_out_platforms = 0
        refreshed_sessions = 0

        with connection(self.db_path) as conn:
            platforms = conn.execute(
                """SELECT id,project_id,heartbeat_interval,registration_state,registered_at,last_heartbeat_at,
                          heartbeat_deadline_at,heartbeat_state
                   FROM gb_platforms WHERE registration_state = 'registered'"""
            ).fetchall()
            for row in platforms:
                base = parse_timestamp(row["last_heartbeat_at"]) or parse_timestamp(row["registered_at"])
                deadline = parse_timestamp(row["heartbeat_deadline_at"])
                if deadline is None and base is not None:
                    deadline = base + timedelta(seconds=max(15, int(row["heartbeat_interval"] or 60) * 3))
                if deadline is None or checked_at <= deadline:
                    continue
                if row["heartbeat_state"] != "timeout":
                    timed_out_platforms += 1
                    conn.execute(
                        """UPDATE gb_platforms SET heartbeat_state = 'timeout', status = '心跳超时',
                           last_error = '超过3个心跳周期未收到有效心跳', updated_at = ? WHERE id = ?""",
                        (checked_iso, row["id"]),
                    )
                    conn.execute(
                        "UPDATE video_devices SET status = '平台离线', updated_at = ? WHERE project_id = ? AND gb_platform_id = ?",
                        (checked_iso, row["project_id"], row["id"]),
                    )
                    conn.execute(
                        "UPDATE cameras SET status = '平台离线', updated_at = ? WHERE project_id = ? AND gb_platform_id = ?",
                        (checked_iso, row["project_id"], row["id"]),
                    )
                    conn.execute(
                        """INSERT INTO audit_logs (project_id,actor,action,entity_type,entity_id,details_json,created_at)
                           VALUES (?,'国标健康巡检','heartbeat_timeout','gb_platform',?,?,?)""",
                        (
                            row["project_id"],
                            row["id"],
                            json.dumps({"deadline": deadline.isoformat(timespec="seconds"), "threshold_cycles": 3}, ensure_ascii=False),
                            checked_iso,
                        ),
                    )

            sessions = conn.execute(
                """SELECT s.*,r.state AS runtime_state,r.last_frame_at,r.last_error AS runtime_error
                   FROM gb_play_sessions s
                   LEFT JOIN camera_stream_states r ON r.camera_id = s.camera_id AND r.project_id = s.project_id AND r.session_id = s.id
                   WHERE s.state NOT IN ('invite_failed','failed','stopped','expired')"""
            ).fetchall()
            for row in sessions:
                last_frame = parse_timestamp(row["last_frame_at"])
                last_activity = parse_timestamp(row["last_activity_at"])
                invite_requested = parse_timestamp(row["invite_requested_at"])
                if last_frame and invite_requested and last_frame >= invite_requested and (not row["decode_first_frame_at"] or last_activity is None or last_frame > last_activity):
                    ttl = max(15, int(row["session_ttl_seconds"] or 120))
                    conn.execute(
                        """UPDATE gb_play_sessions SET state = 'streaming',
                           decode_first_frame_at = COALESCE(decode_first_frame_at, ?), last_activity_at = ?,
                           expires_at = ?, error = '', updated_at = ? WHERE id = ?""",
                        (
                            row["last_frame_at"],
                            row["last_frame_at"],
                            future_timestamp(last_frame, ttl),
                            checked_iso,
                            row["id"],
                        ),
                    )
                    refreshed_sessions += 1
                elif row["runtime_state"] == "reconnecting" and row["state"] != "reconnecting":
                    conn.execute(
                        "UPDATE gb_play_sessions SET state = 'reconnecting', error = ?, updated_at = ? WHERE id = ?",
                        (str(row["runtime_error"] or "媒体读取中断，正在重连")[:500], checked_iso, row["id"]),
                    )

            expired = [dict(row) for row in conn.execute(
                """SELECT * FROM gb_play_sessions
                   WHERE state NOT IN ('invite_failed','failed','stopped','expired') AND expires_at <= ?""",
                (checked_iso,),
            ).fetchall()]

        expired_sessions = 0
        for session in expired:
            stop_error = ""
            try:
                stop_error = self.stop_gateway_session(session) or ""
            except Exception as exc:
                stop_error = str(exc)[:500]
            self.video_runtime.stop(str(session["camera_id"]))
            with connection(self.db_path) as conn:
                conn.execute(
                    """UPDATE gb_play_sessions SET state = 'expired', stopped_at = ?, stop_reason = 'inactivity_timeout',
                       error = ?, port_released = 1, updated_at = ? WHERE id = ?""",
                    (checked_iso, stop_error, checked_iso, session["id"]),
                )
                conn.execute(
                    """UPDATE camera_stream_states SET session_id = '', playback_mode = 'stopped', gateway_stream_id = '',
                       desired_state = 'stopped', state = 'stopped', effective_fps = 0, last_error = ?, updated_at = ?
                       WHERE camera_id = ? AND project_id = ? AND session_id = ?""",
                    (stop_error or "点播会话超过活动有效期，已自动回收", checked_iso, session["camera_id"], session["project_id"], session["id"]),
                )
                conn.execute(
                    """INSERT INTO audit_logs (project_id,actor,action,entity_type,entity_id,details_json,created_at)
                       VALUES (?,'国标健康巡检','expire_play_session','gb_play_session',?,?,?)""",
                    (
                        session["project_id"],
                        session["id"],
                        json.dumps({"camera_id": session["camera_id"], "gateway_stop_error": stop_error}, ensure_ascii=False),
                        checked_iso,
                    ),
                )
            expired_sessions += 1

        return {
            "timed_out_platforms": timed_out_platforms,
            "refreshed_sessions": refreshed_sessions,
            "expired_sessions": expired_sessions,
        }
