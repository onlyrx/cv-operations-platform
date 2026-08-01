import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from server.app import create_app
from server.db import DEFAULT_PROJECT_ID, connection, now_iso
from server.gb_runtime import GbRuntimeMonitor
from server.video_runtime import StreamWorker


class GbHealthTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "gb-health.db"
        with patch.dict(os.environ, {
            "CVOPS_SEED_DEMO": "0",
            "CVOPS_BOOTSTRAP_ADMIN_PASSWORD": "Cvops-test-only!",
        }):
            self.app = create_app(self.db_path, allow_test_identity=True)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.app.state.video_runtime.shutdown()
        self.client.close()
        self.temp_dir.cleanup()

    def create_platform(self, config=None) -> str:
        response = self.client.post("/api/gb-platforms", json={
            "name": "国标健康验收平台",
            "direction": "downstream",
            "local_sip_id": "34020000002000000001",
            "local_domain": "3402000000",
            "remote_sip_id": "34020000002000000002",
            "remote_domain": "3402000000",
            "remote_host": "127.0.0.1",
            "gateway_base_url": "http://127.0.0.1:65534",
            "heartbeat_interval": 5,
            "config": config or {"play_path": "/play", "stop_play_path": "/stop", "play_session_ttl_seconds": 15},
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def attach_camera(self, platform_id: str) -> str:
        timestamp = now_iso()
        device_id = "DEV-GB-HEALTH"
        camera_id = "CAM-GB-HEALTH"
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO video_devices
                   (id,project_id,gb_platform_id,device_code,name,device_type,status,config_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,'NVR','在线','{}',?,?)""",
                (device_id, DEFAULT_PROJECT_ID, platform_id, "34020000001320000001", "国标验收设备", timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO cameras
                   (id,project_id,device_id,gb_platform_id,device_code,channel_code,name,group_name,status,quality,stream,fps,
                    protocol,stream_uri,location,owner,sensitivity,algorithms_json,algorithm_running,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,'在线','良好','1080P',25,'GB28181','','','','内部','[]',0,?,?)""",
                (
                    camera_id, DEFAULT_PROJECT_ID, device_id, platform_id,
                    "34020000001320000001", "34020000001310000001", "国标验收通道", "验收分组",
                    timestamp, timestamp,
                ),
            )
            conn.execute(
                """INSERT INTO camera_stream_states
                   (camera_id,project_id,desired_state,state,source_uri,updated_at)
                   VALUES (?,?,'stopped','stopped','',?)""",
                (camera_id, DEFAULT_PROJECT_ID, timestamp),
            )
        return camera_id

    def test_heartbeat_timeout_only_after_three_cycles(self) -> None:
        platform_id = self.create_platform()
        camera_id = self.attach_camera(platform_id)
        checked_at = datetime.now(timezone.utc).astimezone().replace(microsecond=0)
        deadline = checked_at + timedelta(seconds=10)
        with connection(self.db_path) as conn:
            conn.execute(
                """UPDATE gb_platforms SET registration_state = 'registered', registered_at = ?,
                   heartbeat_state = 'healthy', last_heartbeat_at = ?, heartbeat_deadline_at = ?, status = '已注册'
                   WHERE id = ?""",
                ((checked_at - timedelta(seconds=5)).isoformat(), (checked_at - timedelta(seconds=5)).isoformat(), deadline.isoformat(), platform_id),
            )

        before = self.app.state.gb_runtime_monitor.sweep(checked_at)
        self.assertEqual(before["timed_out_platforms"], 0)
        after = self.app.state.gb_runtime_monitor.sweep(deadline + timedelta(seconds=1))
        self.assertEqual(after["timed_out_platforms"], 1)
        with connection(self.db_path) as conn:
            platform = conn.execute("SELECT heartbeat_state,status FROM gb_platforms WHERE id = ?", (platform_id,)).fetchone()
            camera = conn.execute("SELECT status FROM cameras WHERE id = ?", (camera_id,)).fetchone()
        self.assertEqual(platform["heartbeat_state"], "timeout")
        self.assertEqual(platform["status"], "心跳超时")
        self.assertEqual(camera["status"], "平台离线")

    def test_invite_failure_is_persisted(self) -> None:
        platform_id = self.create_platform()
        camera_id = self.attach_camera(platform_id)
        with patch("server.app.call_gb_gateway", side_effect=ValueError("SIP INVITE 488 Not Acceptable")):
            response = self.client.post("/api/cameras/{}/stream/start".format(camera_id))
        self.assertEqual(response.status_code, 502, response.text)
        sessions = self.client.get("/api/cameras/{}/stream/sessions".format(camera_id)).json()
        self.assertEqual(sessions["total"], 1)
        self.assertEqual(sessions["items"][0]["state"], "invite_failed")
        self.assertIn("488", sessions["items"][0]["error"])

    def test_decoded_frame_does_not_forge_rtp_telemetry(self) -> None:
        platform_id = self.create_platform()
        camera_id = self.attach_camera(platform_id)
        timestamp = datetime.now(timezone.utc).astimezone().replace(microsecond=0)
        session_id = "PLAY-NO-RTP-TELEMETRY"
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO gb_play_sessions
                   (id,project_id,camera_id,gb_platform_id,device_code,channel_code,state,invite_requested_at,
                    invite_succeeded_at,last_activity_at,session_ttl_seconds,expires_at,gateway_result_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,'waiting_media',?,?,?,?,?,'{}',?,?)""",
                (
                    session_id, DEFAULT_PROJECT_ID, camera_id, platform_id,
                    "34020000001320000001", "34020000001310000001", timestamp.isoformat(), timestamp.isoformat(),
                    timestamp.isoformat(), 30, (timestamp + timedelta(seconds=30)).isoformat(), timestamp.isoformat(), timestamp.isoformat(),
                ),
            )
            conn.execute(
                """UPDATE camera_stream_states SET desired_state = 'running', state = 'streaming', session_id = ?,
                   playback_mode = 'gb28181_gateway', last_frame_at = ?, frames_read = 1 WHERE camera_id = ?""",
                (session_id, timestamp.isoformat(), camera_id),
            )
        result = self.app.state.gb_runtime_monitor.sweep(timestamp + timedelta(seconds=1))
        self.assertEqual(result["refreshed_sessions"], 1)
        with connection(self.db_path) as conn:
            session = conn.execute("SELECT * FROM gb_play_sessions WHERE id = ?", (session_id,)).fetchone()
        self.assertEqual(session["state"], "streaming")
        self.assertIsNotNone(session["decode_first_frame_at"])
        self.assertIsNone(session["rtp_first_packet_at"])

    def test_decoded_frame_updates_only_the_bound_current_session(self) -> None:
        platform_id = self.create_platform()
        camera_id = self.attach_camera(platform_id)
        timestamp = datetime.now(timezone.utc).astimezone().replace(microsecond=0)
        old_session_id = "PLAY-HISTORICAL"
        current_session_id = "PLAY-CURRENT"
        future_session_id = "PLAY-FUTURE"
        with connection(self.db_path) as conn:
            for session_id, invite_at in [
                (old_session_id, timestamp - timedelta(seconds=30)),
                (current_session_id, timestamp),
                (future_session_id, timestamp + timedelta(seconds=30)),
            ]:
                conn.execute(
                    """INSERT INTO gb_play_sessions
                       (id,project_id,camera_id,gb_platform_id,state,invite_requested_at,invite_succeeded_at,
                        last_activity_at,session_ttl_seconds,expires_at,created_at,updated_at)
                       VALUES (?,?,?,?,'waiting_media',?,?,?,?,?,?,?)""",
                    (
                        session_id,
                        DEFAULT_PROJECT_ID,
                        camera_id,
                        platform_id,
                        invite_at.isoformat(),
                        invite_at.isoformat(),
                        invite_at.isoformat(),
                        60,
                        (invite_at + timedelta(seconds=60)).isoformat(),
                        invite_at.isoformat(),
                        invite_at.isoformat(),
                    ),
                )
            conn.execute(
                "UPDATE camera_stream_states SET desired_state = 'running', state = 'streaming', session_id = ?, playback_mode = 'gb28181_gateway' WHERE camera_id = ?",
                (current_session_id, camera_id),
            )
        worker = StreamWorker(self.db_path, camera_id, DEFAULT_PROJECT_ID, "unused://test")
        frame_at = timestamp + timedelta(seconds=2)
        worker._update(last_frame_at=frame_at.isoformat())
        with connection(self.db_path) as conn:
            old_session = conn.execute("SELECT state,decode_first_frame_at FROM gb_play_sessions WHERE id = ?", (old_session_id,)).fetchone()
            current_session = conn.execute("SELECT state,decode_first_frame_at FROM gb_play_sessions WHERE id = ?", (current_session_id,)).fetchone()
            conn.execute("UPDATE camera_stream_states SET session_id = ? WHERE camera_id = ?", (future_session_id, camera_id))
        self.assertEqual(old_session["state"], "waiting_media")
        self.assertIsNone(old_session["decode_first_frame_at"])
        self.assertEqual(current_session["state"], "streaming")
        self.assertEqual(current_session["decode_first_frame_at"], frame_at.isoformat())

        worker._update(last_frame_at=(timestamp + timedelta(seconds=5)).isoformat())
        with connection(self.db_path) as conn:
            future_session = conn.execute("SELECT state,decode_first_frame_at FROM gb_play_sessions WHERE id = ?", (future_session_id,)).fetchone()
            conn.execute("UPDATE camera_stream_states SET session_id = '' WHERE camera_id = ?", (camera_id,))
        self.assertEqual(future_session["state"], "waiting_media")
        self.assertIsNone(future_session["decode_first_frame_at"])

        live_state = self.client.get("/api/cameras/{}/stream".format(camera_id))
        self.assertEqual(live_state.status_code, 200, live_state.text)
        self.assertIsNone(live_state.json()["gb_session"])
        history = self.client.get("/api/cameras/{}/stream/sessions".format(camera_id)).json()
        self.assertEqual(history["total"], 3)

    def test_expired_session_stops_runtime_and_is_audited(self) -> None:
        platform_id = self.create_platform()
        camera_id = self.attach_camera(platform_id)
        checked_at = datetime.now(timezone.utc).astimezone().replace(microsecond=0)
        session_id = "PLAY-EXPIRED"
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO gb_play_sessions
                   (id,project_id,camera_id,gb_platform_id,state,invite_requested_at,invite_succeeded_at,
                    last_activity_at,session_ttl_seconds,expires_at,created_at,updated_at)
                   VALUES (?,?,?,?,'waiting_media',?,?,?,?,?,?,?)""",
                (
                    session_id, DEFAULT_PROJECT_ID, camera_id, platform_id,
                    (checked_at - timedelta(seconds=30)).isoformat(), (checked_at - timedelta(seconds=29)).isoformat(),
                    (checked_at - timedelta(seconds=20)).isoformat(), 15, (checked_at - timedelta(seconds=5)).isoformat(),
                    (checked_at - timedelta(seconds=30)).isoformat(), (checked_at - timedelta(seconds=20)).isoformat(),
                ),
            )
            conn.execute(
                """UPDATE camera_stream_states SET desired_state = 'running', state = 'connecting', session_id = ?,
                   playback_mode = 'gb28181_gateway' WHERE camera_id = ?""",
                (session_id, camera_id),
            )
        monitor = GbRuntimeMonitor(self.db_path, self.app.state.video_runtime, lambda _session: "")
        result = monitor.sweep(checked_at)
        self.assertEqual(result["expired_sessions"], 1)
        with connection(self.db_path) as conn:
            session = conn.execute("SELECT state,stop_reason,port_released FROM gb_play_sessions WHERE id = ?", (session_id,)).fetchone()
            runtime = conn.execute("SELECT desired_state,state,session_id FROM camera_stream_states WHERE camera_id = ?", (camera_id,)).fetchone()
            audit_count = conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'expire_play_session' AND entity_id = ?", (session_id,)).fetchone()[0]
        self.assertEqual(dict(session), {"state": "expired", "stop_reason": "inactivity_timeout", "port_released": 1})
        self.assertEqual(runtime["desired_state"], "stopped")
        self.assertEqual(runtime["state"], "stopped")
        self.assertEqual(runtime["session_id"], "")
        self.assertEqual(audit_count, 1)


if __name__ == "__main__":
    unittest.main()
