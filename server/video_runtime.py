import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

import cv2

from .db import connection, now_iso
from .gb_runtime import future_timestamp, parse_timestamp


def is_local_file_source(source_uri: str) -> bool:
    if "://" in source_uri:
        return False
    try:
        return Path(source_uri).is_file()
    except OSError:
        return False


def stable_effective_fps(measured_fps: float, input_fps: float) -> float:
    """Keep decoder bursts from being reported as the source frame rate."""
    measured = max(0.0, float(measured_fps or 0))
    source = max(0.0, float(input_fps or 0))
    if 0 < source <= 240:
        measured = min(measured, source)
    return round(measured, 2)


class StreamWorker:
    def __init__(self, db_path: Path, camera_id: str, project_id: str, source_uri: str) -> None:
        self.db_path = db_path
        self.camera_id = camera_id
        self.project_id = project_id
        self.source_uri = source_uri
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="cvops-stream-{}".format(camera_id), daemon=True)
        self.frame_lock = threading.Lock()
        self.frame_condition = threading.Condition(self.frame_lock)
        self.latest_jpeg: Optional[bytes] = None
        self.latest_sequence = 0

    def start(self) -> None:
        self.thread.start()

    def stop(self, timeout: float = 4.0) -> None:
        self.stop_event.set()
        with self.frame_condition:
            self.frame_condition.notify_all()
        self.thread.join(timeout=timeout)

    def snapshot(self) -> Optional[bytes]:
        with self.frame_lock:
            return self.latest_jpeg

    def snapshot_with_sequence(self) -> Tuple[int, Optional[bytes]]:
        with self.frame_lock:
            return self.latest_sequence, self.latest_jpeg

    def wait_for_snapshot(self, last_sequence: int, timeout: float = 1.0) -> Tuple[int, Optional[bytes]]:
        with self.frame_condition:
            self.frame_condition.wait_for(
                lambda: self.latest_sequence != last_sequence or self.stop_event.is_set(),
                timeout=timeout,
            )
            return self.latest_sequence, self.latest_jpeg

    def _update(self, **changes: Any) -> None:
        if not changes:
            return
        changes["updated_at"] = now_iso()
        assignments = ", ".join("{} = ?".format(key) for key in changes)
        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE camera_stream_states SET {} WHERE camera_id = ? AND project_id = ?".format(assignments),
                list(changes.values()) + [self.camera_id, self.project_id],
            )
            if changes.get("last_frame_at"):
                session = conn.execute(
                    """SELECT s.id,s.session_ttl_seconds,s.invite_requested_at
                       FROM camera_stream_states r
                       JOIN gb_play_sessions s ON s.id = r.session_id AND s.camera_id = r.camera_id AND s.project_id = r.project_id
                       WHERE r.camera_id = ? AND r.project_id = ?
                         AND s.state NOT IN ('invite_failed','failed','stopped','expired')""",
                    (self.camera_id, self.project_id),
                ).fetchone()
                activity_at = str(changes["last_frame_at"])
                activity_time = parse_timestamp(activity_at)
                invite_time = parse_timestamp(session["invite_requested_at"]) if session else None
                if session and activity_time and invite_time and activity_time >= invite_time:
                    conn.execute(
                        """UPDATE gb_play_sessions SET state = 'streaming',
                           decode_first_frame_at = COALESCE(decode_first_frame_at, ?), last_activity_at = ?,
                           expires_at = ?, error = '', updated_at = ? WHERE id = ?""",
                        (
                            activity_at,
                            activity_at,
                            future_timestamp(activity_time, int(session["session_ttl_seconds"] or 120)),
                            changes["updated_at"],
                            session["id"],
                        ),
                    )

    def _open_alert(self, message: str) -> None:
        timestamp = now_iso()
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT id FROM camera_stream_alerts WHERE camera_id = ? AND project_id = ? AND state = 'open' ORDER BY id DESC LIMIT 1",
                (self.camera_id, self.project_id),
            ).fetchone()
            if row:
                conn.execute("UPDATE camera_stream_alerts SET message = ?, last_seen_at = ? WHERE id = ?", (message, timestamp, row["id"]))
            else:
                conn.execute(
                    "INSERT INTO camera_stream_alerts (camera_id,project_id,level,message,state,first_seen_at,last_seen_at,resolved_at) VALUES (?,?,'高',?,'open',?,?,NULL)",
                    (self.camera_id, self.project_id, message, timestamp, timestamp),
                )

    def _resolve_alerts(self) -> None:
        timestamp = now_iso()
        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE camera_stream_alerts SET state = 'resolved', resolved_at = ?, last_seen_at = ? WHERE camera_id = ? AND project_id = ? AND state = 'open'",
                (timestamp, timestamp, self.camera_id, self.project_id),
            )

    def _run(self) -> None:
        reconnects = 0
        stalls = 0
        backoff = 0.25
        total_frames = 0
        started_at = now_iso()
        started_monotonic = time.monotonic()
        last_frame_monotonic: Optional[float] = None
        self._update(state="connecting", last_error="", started_at=started_at)
        try:
            while not self.stop_event.is_set():
                local_source = is_local_file_source(self.source_uri)
                if local_source:
                    capture = cv2.VideoCapture(self.source_uri)
                else:
                    try:
                        capture = cv2.VideoCapture(
                            self.source_uri,
                            cv2.CAP_FFMPEG,
                            [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000],
                        )
                    except (AttributeError, TypeError):
                        capture = cv2.VideoCapture(self.source_uri)
                if not capture.isOpened():
                    capture.release()
                    reconnects += 1
                    self._update(state="reconnecting", effective_fps=0, reconnect_count=reconnects, last_error="视频源无法打开")
                    self._open_alert("视频源无法打开，运行时正在退避重连")
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2, 5.0)
                    continue

                if not local_source:
                    try:
                        capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    except (AttributeError, cv2.error):
                        pass

                input_fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
                width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                pace_file_source = local_source and input_fps > 0
                frame_interval = 1.0 / input_fps if pace_file_source else 0.0
                next_frame_at = time.monotonic()
                backoff = 0.25
                interval_started = time.monotonic()
                interval_frames = 0
                last_snapshot_at = 0.0
                self._update(state="streaming", input_fps=round(input_fps, 2), effective_fps=0, width=width, height=height, last_error="", reconnect_count=reconnects)
                self._resolve_alerts()

                while not self.stop_event.is_set():
                    ok, frame = capture.read()
                    if not ok or frame is None:
                        if pace_file_source:
                            capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            next_frame_at = time.monotonic()
                            continue
                        break
                    if pace_file_source:
                        next_frame_at += frame_interval
                        self.stop_event.wait(max(0.0, next_frame_at - time.monotonic()))
                        if self.stop_event.is_set():
                            break
                    total_frames += 1
                    interval_frames += 1
                    now_monotonic = time.monotonic()
                    frame_gap_ms = (now_monotonic - last_frame_monotonic) * 1000 if last_frame_monotonic is not None else 0.0
                    stall_threshold_ms = max(1000.0, 3000.0 / input_fps) if input_fps > 0 else 1000.0
                    if last_frame_monotonic is not None and frame_gap_ms > stall_threshold_ms:
                        stalls += 1
                        self._update(stall_count=stalls, last_frame_gap_ms=round(frame_gap_ms, 1), last_stall_at=now_iso())
                    last_frame_monotonic = now_monotonic
                    if now_monotonic - last_snapshot_at >= 1.0 / 15.0:
                        display_frame = frame
                        if frame.shape[1] > 960:
                            scale = 960.0 / float(frame.shape[1])
                            display_frame = cv2.resize(frame, (960, max(1, int(frame.shape[0] * scale))), interpolation=cv2.INTER_AREA)
                        encoded_ok, encoded = cv2.imencode(".jpg", display_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
                        if encoded_ok:
                            with self.frame_condition:
                                self.latest_jpeg = encoded.tobytes()
                                self.latest_sequence += 1
                                self.frame_condition.notify_all()
                            if total_frames == 1:
                                self._update(
                                    frames_read=total_frames,
                                    width=int(frame.shape[1]),
                                    height=int(frame.shape[0]),
                                    first_frame_latency_ms=round((now_monotonic - started_monotonic) * 1000, 1),
                                    last_frame_gap_ms=0,
                                    last_frame_at=now_iso(),
                                )
                        last_snapshot_at = now_monotonic
                    elapsed = now_monotonic - interval_started
                    if elapsed >= 1.0:
                        effective_fps = stable_effective_fps(interval_frames / elapsed, input_fps)
                        self._update(
                            state="streaming",
                            frames_read=total_frames,
                            effective_fps=effective_fps,
                            width=int(frame.shape[1]),
                            height=int(frame.shape[0]),
                            last_frame_gap_ms=round(frame_gap_ms, 1),
                            last_frame_at=now_iso(),
                            last_error="",
                        )
                        interval_started = now_monotonic
                        interval_frames = 0

                capture.release()
                if self.stop_event.is_set():
                    break
                reconnects += 1
                stalls += 1
                self._update(state="reconnecting", effective_fps=0, reconnect_count=reconnects, stall_count=stalls, last_stall_at=now_iso(), last_error="视频读取中断，正在重连")
                self._open_alert("视频读取中断，运行时正在重连")
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 5.0)
        finally:
            self._update(state="stopped", effective_fps=0)


class VideoRuntimeManager:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._workers: Dict[str, StreamWorker] = {}

    def start(self, camera_id: str, project_id: str, source_uri: str) -> None:
        self.stop(camera_id, preserve_desired=True)
        timestamp = now_iso()
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO camera_stream_states
                   (camera_id,project_id,desired_state,state,source_uri,frames_read,input_fps,effective_fps,width,height,reconnect_count,last_frame_at,last_error,started_at,updated_at)
                   VALUES (?,?, 'running','connecting',?,0,0,0,0,0,0,NULL,'',?,?)
                   ON CONFLICT(camera_id) DO UPDATE SET project_id=excluded.project_id,desired_state='running',state='connecting',
                   source_uri=excluded.source_uri,frames_read=0,input_fps=0,effective_fps=0,width=0,height=0,reconnect_count=0,
                   stall_count=0,last_frame_gap_ms=0,first_frame_latency_ms=0,last_stall_at=NULL,
                   session_id='',playback_mode='stopped',gateway_stream_id='',requested_at=NULL,
                   last_frame_at=NULL,last_error='',started_at=excluded.started_at,updated_at=excluded.updated_at""",
                (camera_id, project_id, source_uri, timestamp, timestamp),
            )
        worker = StreamWorker(self.db_path, camera_id, project_id, source_uri)
        with self._lock:
            self._workers[camera_id] = worker
        worker.start()

    def stop(self, camera_id: str, preserve_desired: bool = False) -> None:
        with self._lock:
            worker = self._workers.pop(camera_id, None)
        if worker:
            worker.stop()
        with connection(self.db_path) as conn:
            if preserve_desired:
                conn.execute("UPDATE camera_stream_states SET state = 'stopped', effective_fps = 0, updated_at = ? WHERE camera_id = ?", (now_iso(), camera_id))
            else:
                conn.execute("UPDATE camera_stream_states SET desired_state = 'stopped', state = 'stopped', effective_fps = 0, updated_at = ? WHERE camera_id = ?", (now_iso(), camera_id))
                conn.execute("UPDATE camera_stream_alerts SET state = 'resolved', resolved_at = ?, last_seen_at = ? WHERE camera_id = ? AND state = 'open'", (now_iso(), now_iso(), camera_id))

    def snapshot(self, camera_id: str) -> Optional[bytes]:
        with self._lock:
            worker = self._workers.get(camera_id)
        return worker.snapshot() if worker else None

    def mjpeg_frames(self, camera_id: str, max_fps: float = 12.0) -> Iterator[bytes]:
        interval = 1.0 / max(1.0, min(max_fps, 15.0))
        last_sequence = -1
        next_frame_at = 0.0
        while True:
            with self._lock:
                worker = self._workers.get(camera_id)
            if not worker or worker.stop_event.is_set():
                return
            remaining = next_frame_at - time.monotonic()
            if remaining > 0 and worker.stop_event.wait(remaining):
                return
            sequence, payload = worker.wait_for_snapshot(last_sequence)
            if worker.stop_event.is_set():
                return
            if payload and sequence != last_sequence:
                last_sequence = sequence
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + "Content-Length: {}\r\n\r\n".format(len(payload)).encode("ascii")
                    + payload
                    + b"\r\n"
                )
                next_frame_at = time.monotonic() + interval

    def restore(self) -> None:
        with connection(self.db_path) as conn:
            rows = conn.execute(
                """SELECT s.camera_id,s.project_id,c.stream_uri FROM camera_stream_states s JOIN cameras c ON c.id = s.camera_id
                   WHERE s.desired_state = 'running'"""
            ).fetchall()
        for row in rows:
            stream_uri = str(row["stream_uri"] or "").strip()
            if stream_uri:
                self.start(str(row["camera_id"]), str(row["project_id"]), stream_uri)
                continue
            with connection(self.db_path) as conn:
                conn.execute(
                    """UPDATE camera_stream_states
                       SET desired_state = 'stopped', state = 'stopped', session_id = '', playback_mode = 'stopped',
                           gateway_stream_id = '', effective_fps = 0, last_error = ?, updated_at = ?
                       WHERE camera_id = ? AND project_id = ?""",
                    ("服务重启后动态点播会话已失效，请重新请求播放", now_iso(), row["camera_id"], row["project_id"]),
                )

    def shutdown(self) -> None:
        with self._lock:
            camera_ids = list(self._workers)
        for camera_id in camera_ids:
            self.stop(camera_id, preserve_desired=True)
