import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import onnx
from onnx import TensorProto, helper
from fastapi.testclient import TestClient

from server.app import create_app, insert_user_notification, persist_workflow_trace_artifacts
from server.db import DEFAULT_PROJECT_ID, connection
from server.video_runtime import VideoRuntimeManager, is_local_file_source, stable_effective_fps
from server.inference import InferenceExecutor
from server.workflow_runtime import FramePacket, WorkflowExecutor
from server.evaluation_runtime import EvaluationExecutor


class ProductionFeatureTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "production.db"
        with patch.dict(os.environ, {
            "CVOPS_SEED_DEMO": "0",
            "CVOPS_BOOTSTRAP_ADMIN_PASSWORD": "Cvops-test-only!",
        }):
            self.client = TestClient(create_app(self.db_path, allow_test_identity=True))

    def tearDown(self) -> None:
        self.client.close()
        self.temp_dir.cleanup()

    def test_production_boots_without_demo_business_data(self) -> None:
        with connection(self.db_path) as conn:
            for table in ["cameras", "datasets", "models", "workflows", "events", "resources", "integrations"]:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM {}".format(table)).fetchone()[0], 0, table)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
        overview = self.client.get("/api/overview")
        self.assertEqual(overview.status_code, 200, overview.text)
        self.assertEqual(overview.json()["cameras"]["total"], 0)
        self.assertEqual(overview.json()["assets"]["models"], 0)
        self.assertEqual(overview.json()["notifications"]["state"], "unconfigured")
        self.assertTrue(any(item["id"] == "notifications" for item in overview.json()["pending_items"]))

    def test_fresh_install_requires_explicit_bootstrap_password(self) -> None:
        unconfigured_db = Path(self.temp_dir.name) / "missing-bootstrap-password.db"
        with patch.dict(os.environ, {"CVOPS_BOOTSTRAP_ADMIN_PASSWORD": ""}):
            with self.assertRaisesRegex(RuntimeError, "CVOPS_BOOTSTRAP_ADMIN_PASSWORD"):
                create_app(unconfigured_db, allow_test_identity=False)

    def test_local_demo_admin_must_change_temporary_password_before_management(self) -> None:
        demo_db = Path(self.temp_dir.name) / "local-demo.db"
        with patch.dict(os.environ, {
            "CVOPS_SEED_DEMO": "0",
            "CVOPS_BOOTSTRAP_ADMIN_EMAIL": "admin",
            "CVOPS_BOOTSTRAP_ADMIN_PASSWORD": "123",
            "CVOPS_INSECURE_LOCAL_BOOTSTRAP": "1",
        }):
            demo_app = create_app(demo_db, allow_test_identity=False)

        with TestClient(demo_app) as client:
            logged_in = client.post("/api/auth/login", json={"email": "admin", "password": "123"})
            self.assertEqual(logged_in.status_code, 200, logged_in.text)
            self.assertTrue(logged_in.json()["password_change_required"])

            session = client.get("/api/session")
            self.assertEqual(session.status_code, 200, session.text)
            self.assertTrue(session.json()["user"]["password_change_required"])

            blocked = client.get("/api/overview")
            self.assertEqual(blocked.status_code, 403, blocked.text)
            self.assertEqual(blocked.json()["code"], "password_change_required")

            changed = client.post("/api/auth/password", json={
                "current_password": "123",
                "new_password": "OpenSource#2026",
            })
            self.assertEqual(changed.status_code, 200, changed.text)
            self.assertFalse(changed.json()["password_change_required"])
            self.assertFalse(client.get("/api/session").json()["user"]["password_change_required"])

            updated = client.put("/api/settings/platform", json={
                "value": {"name": "自定义CV平台", "timezone": "Asia/Shanghai", "retention_days": 30},
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(updated.json()["value"]["name"], "自定义CV平台")

    def test_overview_exposes_notification_failures_and_direct_action(self) -> None:
        created = self.client.post("/api/notification-channels", json={
            "name": "运营失败监控",
            "provider": "webhook",
            "webhook_url": "http://127.0.0.1:9/notification-test",
        })
        self.assertEqual(created.status_code, 201, created.text)
        channel_id = created.json()["id"]
        timestamp = "2026-08-01T12:00:00+08:00"
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO notification_deliveries
                   (id,project_id,channel_id,notification_type,title,message,severity,status,attempt_count,max_attempts,error,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("NTFD-FAILED", DEFAULT_PROJECT_ID, channel_id, "事件派单", "投递失败", "测试", "高", "failed", 3, 3, "connection refused", timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO notification_deliveries
                   (id,project_id,channel_id,notification_type,title,message,severity,status,attempt_count,max_attempts,next_attempt_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("NTFD-RETRY", DEFAULT_PROJECT_ID, channel_id, "事件升级", "等待重试", "测试", "高", "retrying", 1, 3, timestamp, timestamp, timestamp),
            )
        overview = self.client.get("/api/overview")
        self.assertEqual(overview.status_code, 200, overview.text)
        notifications = overview.json()["notifications"]
        self.assertEqual(notifications["state"], "critical")
        self.assertEqual(notifications["enabled_channels"], 1)
        self.assertEqual(notifications["failed_24h"], 1)
        self.assertEqual(notifications["retrying"], 1)
        pending = next(item for item in overview.json()["pending_items"] if item["id"] == "notification-deliveries")
        self.assertEqual(pending["target"], "system?section=notifications")

    def test_workflow_trace_artifacts_deduplicate_identical_images_without_losing_node_evidence(self) -> None:
        image = np.zeros((90, 160, 3), dtype=np.uint8)
        image[:, :] = (24, 48, 72)
        encoded_ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(encoded_ok)
        artifact = {
            "jpeg": encoded.tobytes(),
            "frame_index": 7,
            "timestamp_ms": 1200,
            "width": 160,
            "height": 90,
            "detections": [],
        }
        traces = [
            {"node_id": "source", "output_summary": {}, "artifacts": [dict(artifact)]},
            {"node_id": "sample", "output_summary": {}, "artifacts": [dict(artifact)]},
        ]

        uris = persist_workflow_trace_artifacts(Path(self.temp_dir.name), "WFRUN-DEDUP", traces)

        files = sorted((Path(self.temp_dir.name) / "workflow_artifacts" / "WFRUN-DEDUP").glob("*.jpg"))
        self.assertEqual(len(uris), 2)
        self.assertEqual(len(files), 2)
        self.assertEqual(files[0].stat().st_ino, files[1].stat().st_ino)
        self.assertGreaterEqual(files[0].stat().st_nlink, 2)
        first = traces[0]["output_summary"]["artifacts"][0]
        second = traces[1]["output_summary"]["artifacts"][0]
        self.assertEqual(first["content_sha256"], second["content_sha256"])
        self.assertFalse(first["deduplicated"])
        self.assertTrue(second["deduplicated"])

        limited_traces = [
            {"node_id": "source", "output_summary": {}, "artifacts": [dict(artifact), dict(artifact)]},
            {"node_id": "sample", "output_summary": {}, "artifacts": [dict(artifact), dict(artifact)]},
        ]
        limited_uris = persist_workflow_trace_artifacts(
            Path(self.temp_dir.name),
            "WFRUN-LIMITED",
            limited_traces,
            max_artifacts_per_node=1,
        )
        self.assertEqual(len(limited_uris), 2)
        self.assertEqual(len(limited_traces[0]["output_summary"]["artifacts"]), 1)
        self.assertEqual(len(limited_traces[1]["output_summary"]["artifacts"]), 1)

    def test_bootstrap_operator_has_platform_admin_access(self) -> None:
        headers = {"X-User-Id": "USR-001"}
        session = self.client.get("/api/session", headers=headers)
        self.assertEqual(session.status_code, 200, session.text)
        self.assertEqual(session.json()["user"]["role"], "平台管理员")
        self.assertEqual(session.json()["permissions"], ["*"])
        created = self.client.post(
            "/api/datasets",
            headers=headers,
            json={"name": "管理员权限验收数据集", "task_type": "目标检测"},
        )
        self.assertEqual(created.status_code, 201, created.text)

    def test_notification_channel_delivery_retry_filters_and_secret_redaction(self) -> None:
        class WebhookHandler(BaseHTTPRequestHandler):
            requests = []
            fail = False

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                self.__class__.requests.append({"path": self.path, "body": body})
                if self.__class__.fail:
                    payload = json.dumps({"errcode": 50001, "errmsg": "temporary failure"}).encode("utf-8")
                    self.send_response(500)
                else:
                    payload = json.dumps({"errcode": 0, "errmsg": "ok"}).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_: object) -> None:
                return

        webhook = ThreadingHTTPServer(("127.0.0.1", 0), WebhookHandler)
        thread = threading.Thread(target=webhook.serve_forever, daemon=True)
        thread.start()
        secret_key = "this-token-must-never-be-returned"
        webhook_url = "http://127.0.0.1:{}/cgi-bin/webhook/send?key={}".format(webhook.server_address[1], secret_key)
        try:
            created = self.client.post("/api/notification-channels", json={
                "name": "企业微信生产告警",
                "provider": "wecom",
                "webhook_url": webhook_url,
                "min_severity": "中",
                "notification_types": ["事件派单"],
                "max_attempts": 3,
                "timeout_seconds": 3,
            })
            self.assertEqual(created.status_code, 201, created.text)
            channel = created.json()
            channel_id = channel["id"]
            self.assertTrue(channel["has_webhook"])
            self.assertNotIn("secret_ref", channel)
            self.assertNotIn(secret_key, created.text)
            self.assertEqual(channel["endpoint_masked"], "http://127.0.0.1:{}/••••".format(webhook.server_address[1]))

            test_delivery = self.client.post("/api/notification-channels/{}/test".format(channel_id))
            self.assertEqual(test_delivery.status_code, 200, test_delivery.text)
            self.assertEqual(test_delivery.json()["status"], "delivered")
            self.assertEqual(WebhookHandler.requests[-1]["body"]["msgtype"], "markdown")
            self.assertNotIn(secret_key, test_delivery.text)

            with connection(self.db_path) as conn:
                insert_user_notification(
                    conn, DEFAULT_PROJECT_ID, "USR-001", "事件闭环", "不匹配类型", "不应外发",
                    "高", "event", "EVT-FILTER-TYPE",
                )
                insert_user_notification(
                    conn, DEFAULT_PROJECT_ID, "USR-001", "事件派单", "低于严重级别", "不应外发",
                    "信息", "event", "EVT-FILTER-SEVERITY",
                )
                insert_user_notification(
                    conn, DEFAULT_PROJECT_ID, "USR-001", "事件派单", "真实派单", "请立即处置",
                    "高", "event", "EVT-DELIVERY-001",
                )
                secret = conn.execute(
                    "SELECT encrypted_value,status FROM secrets WHERE project_id = ? AND namespace = 'notification'",
                    (DEFAULT_PROJECT_ID,),
                ).fetchone()
                self.assertIsNotNone(secret)
                self.assertNotIn(secret_key, str(secret["encrypted_value"]))
            deliveries = self.client.get("/api/notification-deliveries").json()["items"]
            business_deliveries = [item for item in deliveries if item["notification_type"] != "通道测试"]
            self.assertEqual(len(business_deliveries), 1)
            self.assertEqual(business_deliveries[0]["title"], "真实派单")
            delivered = self.client.post("/api/notification-deliveries/{}/retry".format(business_deliveries[0]["id"]))
            self.assertEqual(delivered.status_code, 200, delivered.text)
            self.assertEqual(delivered.json()["status"], "delivered")

            WebhookHandler.fail = True
            with connection(self.db_path) as conn:
                insert_user_notification(
                    conn, DEFAULT_PROJECT_ID, "USR-001", "事件派单", "失败后重试", "临时网络异常",
                    "高", "event", "EVT-DELIVERY-RETRY",
                )
            retry_candidate = next(
                item for item in self.client.get("/api/notification-deliveries").json()["items"]
                if item["title"] == "失败后重试"
            )
            failed_attempt = self.client.post("/api/notification-deliveries/{}/retry".format(retry_candidate["id"]))
            self.assertEqual(failed_attempt.status_code, 200, failed_attempt.text)
            self.assertEqual(failed_attempt.json()["status"], "retrying")
            self.assertEqual(failed_attempt.json()["attempt_count"], 1)
            self.assertIsNotNone(failed_attempt.json()["next_attempt_at"])
            self.assertNotIn(secret_key, failed_attempt.text)

            WebhookHandler.fail = False
            recovered = self.client.post("/api/notification-deliveries/{}/retry".format(retry_candidate["id"]))
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.json()["status"], "delivered")
            self.assertEqual(recovered.json()["attempt_count"], 1)

            channels = self.client.get("/api/notification-channels").json()
            self.assertEqual(channels["summary"]["enabled_channels"], 1)
            self.assertGreaterEqual(channels["summary"]["delivered"], 3)
            self.assertNotIn(secret_key, json.dumps(channels, ensure_ascii=False))

            deleted = self.client.delete("/api/notification-channels/{}".format(channel_id))
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertEqual(self.client.get("/api/notification-channels").json()["total"], 0)
            with connection(self.db_path) as conn:
                self.assertEqual(
                    conn.execute("SELECT status FROM secrets WHERE namespace = 'notification'").fetchone()["status"],
                    "已停用",
                )
                self.assertGreaterEqual(
                    conn.execute("SELECT COUNT(*) FROM notification_deliveries WHERE channel_id = ?", (channel_id,)).fetchone()[0],
                    3,
                )
                self.assertGreaterEqual(
                    conn.execute("SELECT COUNT(*) FROM audit_logs WHERE entity_type = 'notification_delivery'", ()).fetchone()[0],
                    3,
                )
        finally:
            webhook.shutdown()
            webhook.server_close()
            thread.join(timeout=2)

    def test_multimodal_lora_uses_dedicated_local_executor(self) -> None:
        executor = InferenceExecutor()
        self.assertEqual(executor.executor_kind({"format": "Transformers LoRA", "runtime": {"executor": "transformers_lora"}}), "transformers_lora")

    def test_onnx_inference_applies_supported_request_parameters(self) -> None:
        executor = InferenceExecutor()
        model = {
            "format": "ONNX",
            "runtime": {
                "executor": "onnx",
                "confidence_threshold": 0.25,
                "nms_threshold": 0.45,
                "parameters": {"confidence_threshold": 0.2},
            },
        }
        with patch.object(executor, "_infer_onnx", return_value={"detections": []}) as mocked:
            executor.infer(
                model,
                b"image",
                parameters={"confidence_threshold": 0.05, "nms_threshold": 0.3, "providers": ["invalid"]},
            )
        effective_runtime = mocked.call_args.args[1]
        self.assertEqual(effective_runtime["confidence_threshold"], 0.05)
        self.assertEqual(effective_runtime["nms_threshold"], 0.3)
        self.assertNotIn("providers", effective_runtime)

    def test_workflow_create_save_and_delete(self) -> None:
        created = self.client.post("/api/workflows", json={"name": "火情识别流程"})
        self.assertEqual(created.status_code, 201, created.text)
        workflow_id = created.json()["id"]
        definition = {"nodes": [{"id": "source", "data": {"title": "视频源", "kind": "source", "meta": "待配置"}}], "edges": []}
        saved = self.client.put("/api/workflows/{}".format(workflow_id), json={"name": "火情识别流程 v2", "definition": definition})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["name"], "火情识别流程 v2")
        deleted = self.client.delete("/api/workflows/{}".format(workflow_id))
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.client.get("/api/workflows").json()["total"], 0)

    def test_model_references_are_computed_from_workflow_snapshots_before_delete(self) -> None:
        model = self.client.post(
            "/api/models",
            json={"name": "引用保护模型", "type": "目标检测", "version": "v1", "format": "ONNX", "artifact_uri": "model://reference"},
        )
        self.assertEqual(model.status_code, 201, model.text)
        model_id = model.json()["id"]
        workflow = self.client.post("/api/workflows", json={"name": "引用保护工作流"})
        workflow_id = workflow.json()["id"]
        definition = {
            "nodes": [
                {"id": "source", "data": {"title": "视频源", "kind": "source", "outputType": "VideoStream"}},
                {"id": "sample", "data": {"title": "抽帧采样", "kind": "process", "inputType": "VideoStream", "outputType": "Frame"}},
                {"id": "model", "data": {"title": "火情检测", "kind": "model", "inputType": "Frame", "outputType": "Detection[]", "config": {"model_id": model_id}}},
                {"id": "event", "data": {"title": "事件输出", "kind": "output", "inputType": "Detection[]", "outputType": "Event"}},
            ],
            "edges": [
                {"id": "e1", "source": "source", "target": "sample", "data": {"dataType": "VideoStream"}},
                {"id": "e2", "source": "sample", "target": "model", "data": {"dataType": "Frame"}},
                {"id": "e3", "source": "model", "target": "event", "data": {"dataType": "Detection[]"}},
            ],
        }
        saved = self.client.put("/api/workflows/{}".format(workflow_id), json={"definition": definition})
        self.assertTrue(saved.json()["validation"]["valid"], saved.text)
        self.assertEqual(self.client.post("/api/workflows/{}/publish".format(workflow_id)).status_code, 200)
        detail = self.client.get("/api/models/{}".format(model_id)).json()
        self.assertGreaterEqual(detail["references_count"], 2)
        self.assertTrue(any(item["kind"] == "workflow_version" for item in detail["references"]))
        blocked = self.client.delete("/api/models/{}".format(model_id))
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(self.client.delete("/api/workflows/{}".format(workflow_id)).status_code, 200)
        deleted = self.client.delete("/api/models/{}".format(model_id))
        self.assertEqual(deleted.status_code, 200, deleted.text)

    def test_workflow_threshold_branches_and_time_sampling(self) -> None:
        executor = WorkflowExecutor(None)  # type: ignore[arg-type]
        packets = [
            {"frame_index": 1, "result": {"detections": [{"label": "fire", "confidence": 0.86}]}},
            {"frame_index": 2, "result": {"detections": [{"label": "fire", "confidence": 0.32}]}},
            {"frame_index": 3, "result": {"detections": []}},
        ]
        branches = executor._logic_node("阈值判断", "threshold", {"confidence": 0.4}, packets)
        self.assertEqual(len(executor._edge_value(branches, "true")), 1)
        self.assertEqual(len(executor._edge_value(branches, "false")), 2)
        summary = executor._summarize(branches)
        self.assertEqual(summary["matched"], 1)
        self.assertEqual(summary["unmatched"], 2)
        self.assertEqual(summary["outputs"]["false"], "不满足")

        frames = [FramePacket(b"frame", index, index * 500.0, 16, 16, "memory") for index in range(10)]
        sampled = executor._process_node(
            "抽帧采样",
            "sample",
            {"capture_interval_seconds": 2, "images_per_interval": 2},
            frames,
            {},
        )
        self.assertEqual([frame.timestamp_ms for frame in sampled], [0.0, 1000.0, 2000.0, 3000.0, 4000.0])

    def test_multimodal_semantic_json_is_not_treated_as_zero_detection(self) -> None:
        executor = EvaluationExecutor(None)  # type: ignore[arg-type]
        semantic = executor._semantic_result({
            "text": "```json\n{\"fire\": true, \"smoke\": false, \"risk_level\": \"high\", \"description\": \"明火\", \"evidence\": [\"橙色火焰\"]}\n```",
        })
        self.assertTrue(semantic["fire"])
        self.assertFalse(semantic["smoke"])
        self.assertEqual(semantic["risk_level"], "high")
        self.assertEqual(semantic["evidence"], ["橙色火焰"])

    def test_published_workflow_noop_save_is_idempotent(self) -> None:
        created = self.client.post("/api/workflows", json={"name": "幂等发布工作流"})
        workflow_id = created.json()["id"]
        definition = {
            "nodes": [
                {"id": "source", "data": {"title": "视频源", "kind": "source", "meta": "CAM-REAL", "outputType": "VideoStream", "config": {"camera_id": "CAM-REAL"}}},
                {"id": "sample", "data": {"title": "抽帧采样", "kind": "process", "meta": "每2帧", "inputType": "VideoStream", "outputType": "Frame", "config": {"operation": "sample", "every_n_frames": 2}}},
                {"id": "output", "data": {"title": "日志/Trace", "kind": "output", "meta": "审计", "inputType": "Frame", "outputType": "Event", "config": {"event_type": "trace"}}},
            ],
            "edges": [
                {"id": "e1", "source": "source", "target": "sample", "data": {"dataType": "VideoStream"}},
                {"id": "e2", "source": "sample", "target": "output", "data": {"dataType": "Frame"}},
            ],
        }
        saved = self.client.put("/api/workflows/{}".format(workflow_id), json={"definition": definition})
        self.assertTrue(saved.json()["changed"])
        published = self.client.post("/api/workflows/{}/publish".format(workflow_id))
        self.assertEqual(published.status_code, 200, published.text)
        before = self.client.get("/api/workflows/{}".format(workflow_id)).json()
        noop = self.client.put("/api/workflows/{}".format(workflow_id), json={"name": before["name"], "definition": before["definition"]})
        self.assertEqual(noop.status_code, 200, noop.text)
        self.assertFalse(noop.json()["changed"])
        self.assertEqual(noop.json()["status"], "已发布")
        self.assertEqual(noop.json()["published_version"], before["published_version"])
        self.assertEqual(noop.json()["updated_at"], before["updated_at"])

    def test_gb28181_platform_requires_real_gateway(self) -> None:
        created = self.client.post("/api/gb-platforms", json={
            "name": "市级上级平台", "direction": "upstream",
            "local_sip_id": "34020000002000000001", "local_domain": "3402000000",
            "remote_sip_id": "34020000002000000002", "remote_domain": "3402000000",
            "remote_host": "127.0.0.1", "transport": "UDP",
        })
        self.assertEqual(created.status_code, 201, created.text)
        platform_id = created.json()["id"]
        tested = self.client.post("/api/gb-platforms/{}/test".format(platform_id))
        self.assertEqual(tested.status_code, 409, tested.text)
        synced = self.client.post("/api/gb-platforms/{}/sync-catalog".format(platform_id))
        self.assertEqual(synced.status_code, 502, synced.text)
        self.assertIn("网关", synced.json()["detail"])

    def test_gb28181_credentials_are_optional_encrypted_and_support_common_gateway_auth(self) -> None:
        class CredentialGatewayHandler(BaseHTTPRequestHandler):
            authorization = ""
            request_path = ""

            def log_message(self, *_args: object) -> None:
                return

            def do_GET(self) -> None:
                CredentialGatewayHandler.authorization = self.headers.get("Authorization", "")
                CredentialGatewayHandler.request_path = self.path
                body = json.dumps({"status": "ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        gateway = ThreadingHTTPServer(("127.0.0.1", 0), CredentialGatewayHandler)
        thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        base_url = "http://127.0.0.1:{}".format(gateway.server_address[1])
        try:
            created = self.client.post("/api/gb-platforms", json={
                "name": "国内网关鉴权验收", "direction": "upstream",
                "local_sip_id": "34020000002000000001", "local_domain": "3402000000",
                "remote_sip_id": "34020000002000000002", "remote_domain": "3402000000",
                "remote_host": "127.0.0.1", "transport": "TCP",
                "username": "sip-user", "sip_password": "sip-password-acceptance",
                "gateway_base_url": base_url, "gateway_auth_mode": "basic",
                "gateway_auth_username": "wvp-user", "gateway_credential": "wvp-password-acceptance",
                "config": {"health_url": base_url + "/health"},
            })
            self.assertEqual(created.status_code, 201, created.text)
            platform = created.json()
            platform_id = platform["id"]
            self.assertTrue(platform["has_sip_password"])
            self.assertTrue(platform["has_gateway_credential"])
            self.assertEqual(platform["gateway_auth_mode"], "basic")
            self.assertNotIn("sip-password-acceptance", created.text)
            self.assertNotIn("wvp-password-acceptance", created.text)

            tested = self.client.post("/api/gb-platforms/{}/test".format(platform_id))
            self.assertEqual(tested.status_code, 200, tested.text)
            self.assertTrue(CredentialGatewayHandler.authorization.startswith("Basic "))
            self.assertEqual(CredentialGatewayHandler.request_path, "/health")

            with connection(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT ref,encrypted_value,status FROM secrets WHERE project_id = ? AND ref IN (?,?) ORDER BY ref",
                    ("PRJ-CVOPS", platform["secret_ref"], platform["gateway_secret_ref"]),
                ).fetchall()
            decrypted = sorted(self.client.app.state.secret_cipher.decrypt(row["encrypted_value"]) for row in rows)
            self.assertEqual(decrypted, ["sip-password-acceptance", "wvp-password-acceptance"])
            self.assertTrue(all(row["status"] == "启用" for row in rows))

            rotated = self.client.patch("/api/gb-platforms/{}".format(platform_id), json={
                "gateway_auth_mode": "query", "gateway_auth_param": "api_key",
                "gateway_credential": "wvp-query-acceptance",
            })
            self.assertEqual(rotated.status_code, 200, rotated.text)
            self.assertEqual(rotated.json()["gateway_auth_mode"], "query")
            self.assertTrue(rotated.json()["has_gateway_credential"])
            tested_query = self.client.post("/api/gb-platforms/{}/test".format(platform_id))
            self.assertEqual(tested_query.status_code, 200, tested_query.text)
            self.assertEqual(CredentialGatewayHandler.authorization, "")
            self.assertIn("api_key=wvp-query-acceptance", CredentialGatewayHandler.request_path)

            cleared = self.client.patch("/api/gb-platforms/{}".format(platform_id), json={
                "gateway_auth_mode": "none", "clear_gateway_credential": True,
                "clear_sip_password": True,
            })
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertFalse(cleared.json()["has_sip_password"])
            self.assertFalse(cleared.json()["has_gateway_credential"])
            self.assertEqual(cleared.json()["gateway_auth_mode"], "none")
            with connection(self.db_path) as conn:
                disabled = conn.execute(
                    "SELECT COUNT(*) FROM secrets WHERE project_id = ? AND ref LIKE ? AND status = '已停用'",
                    ("PRJ-CVOPS", "secret://video/{}-%".format(platform_id.lower())),
                ).fetchone()[0]
            self.assertEqual(disabled, 2)
        finally:
            gateway.shutdown()
            gateway.server_close()
            thread.join(timeout=2)

    def test_gb28181_playback_prefers_gateway_fmp4_for_browser(self) -> None:
        platform = self.client.post("/api/gb-platforms", json={
            "name": "浏览器播放网关", "direction": "downstream",
            "local_sip_id": "34020000002000000001", "local_domain": "3402000000",
            "remote_sip_id": "34020000002000000002", "remote_domain": "3402000000",
            "remote_host": "127.0.0.1", "transport": "UDP",
            "gateway_base_url": "http://127.0.0.1:18082",
            "config": {"play_path": "/adapter/play/start"},
        })
        self.assertEqual(platform.status_code, 201, platform.text)
        camera = self.client.post("/api/cameras", json={
            "gb_platform_id": platform.json()["id"],
            "device_code": "34020000001320000001",
            "channel_code": "34020000001310000001",
            "name": "HLS播放测试通道",
            "group_name": "国标测试",
            "protocol": "GB28181",
        })
        self.assertEqual(camera.status_code, 201, camera.text)
        gateway_result = {
            "play_url": "rtsp://127.0.0.1:10002/rtp/test-stream",
            "play_urls": {
                "rtsp": "rtsp://127.0.0.1:10002/rtp/test-stream",
                "fmp4": "http://127.0.0.1:8080/rtp/test-stream.live.mp4",
                "hls": "http://127.0.0.1:8080/rtp/test-stream/hls.m3u8",
            },
            "stream_id": "test-stream",
        }
        def mark_stream_running(camera_id, project_id, source_uri):
            with connection(self.db_path) as conn:
                conn.execute(
                    "UPDATE camera_stream_states SET desired_state = 'running', state = 'connecting', source_uri = ? WHERE camera_id = ? AND project_id = ?",
                    (source_uri, camera_id, project_id),
                )

        with patch("server.app.call_gb_gateway", return_value=gateway_result), patch.object(self.client.app.state.video_runtime, "start", side_effect=mark_stream_running):
            started = self.client.post("/api/cameras/{}/stream/start".format(camera.json()["id"]))
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(started.json()["browser_playback_kind"], "fmp4", started.text)
        self.assertEqual(started.json()["browser_playback_url"], gateway_result["play_urls"]["fmp4"])
        self.assertEqual(started.json()["browser_playback_media_type"], "video/mp4")

    def test_model_upload_persists_runtime_contract(self) -> None:
        runtime = {"executor": "onnx", "output_parser": "yolo", "class_names": ["fire", "smoke"], "input_size": [640, 640]}
        response = self.client.post(
            "/api/models/upload",
            data={
                "name": "Local-Fire-YOLO", "type": "目标检测", "version": "v1.0.0", "format": "ONNX",
                "runtime_json": json.dumps(runtime),
                "input_schema_json": json.dumps({"media": "image/*"}),
                "output_schema_json": json.dumps({"detections": "array"}),
            },
            files={"file": ("fire.onnx", b"not-a-real-model", "application/octet-stream")},
        )
        self.assertEqual(response.status_code, 201, response.text)
        model = response.json()
        self.assertEqual(model["runtime"]["executor"], "onnx")
        self.assertEqual(model["runtime"]["class_names"], ["fire", "smoke"])
        self.assertEqual(model["input_schema"]["media"], "image/*")
        torchscript = self.client.post(
            "/api/models/upload",
            data={"name": "Local-Fire-TorchScript", "type": "目标检测", "version": "v1.0.0", "format": "TorchScript"},
            files={"file": ("fire.torchscript.pt", b"torchscript-artifact", "application/octet-stream")},
        )
        self.assertEqual(torchscript.status_code, 201, torchscript.text)
        self.assertEqual(torchscript.json()["runtime"]["executor"], "torchscript")
        self.assertFalse(torchscript.json()["runtime"]["conversion_required"])
        self.assertEqual(torchscript.json()["status"], "待评测")
        tensorrt = self.client.post(
            "/api/models/upload",
            data={"name": "Local-Fire-TensorRT", "type": "目标检测", "version": "v1.0.0", "format": "TensorRT"},
            files={"file": ("fire.engine", b"tensorrt-artifact", "application/octet-stream")},
        )
        self.assertEqual(tensorrt.status_code, 201, tensorrt.text)
        self.assertTrue(tensorrt.json()["runtime"]["deployment_required"])
        self.assertEqual(tensorrt.json()["runtime"]["deployment_target"], "Triton")
        self.assertFalse(tensorrt.json()["runtime"]["runnable"])

    def test_pt_model_conversion_creates_validated_onnx_version(self) -> None:
        uploaded = self.client.post(
            "/api/models/upload",
            data={
                "name": "Conversion-YOLO",
                "type": "目标检测",
                "version": "v1.0.0",
                "format": "PT",
                "runtime_json": json.dumps({"class_names": ["fire", "smoke"], "input_size": [640, 640]}),
            },
            files={"file": ("conversion.pt", b"ultralytics-package-placeholder", "application/octet-stream")},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        self.assertFalse(uploaded.json()["runtime"]["conversion_required"])
        self.assertTrue(uploaded.json()["runtime"]["conversion_available"])
        self.assertTrue(uploaded.json()["runtime"]["runnable"])
        self.assertEqual(uploaded.json()["runtime"]["executor"], "ultralytics")
        self.assertEqual(uploaded.json()["status"], "待评测")

        class FakeYOLO:
            def __init__(self, source: str) -> None:
                self.source = Path(source)

            def export(self, **_: object) -> str:
                output = self.source.with_suffix(".onnx")
                input_tensor = helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, 32, 32])
                output_tensor = helper.make_tensor_value_info("output", TensorProto.FLOAT, [1, 3, 32, 32])
                graph = helper.make_graph([helper.make_node("Identity", ["images"], ["output"])], "conversion-test", [input_tensor], [output_tensor])
                onnx.save(helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=9), str(output))
                return str(output)

        with patch("ultralytics.YOLO", FakeYOLO):
            converted = self.client.post(
                "/api/models/{}/convert".format(uploaded.json()["id"]),
                json={"target_format": "ONNX", "input_size": 32, "opset": 17, "dynamic": False},
            )
        self.assertEqual(converted.status_code, 201, converted.text)
        result = converted.json()
        self.assertEqual(result["format"], "ONNX")
        self.assertEqual(result["status"], "待评测")
        self.assertTrue(result["version"].startswith("v1.0.0-onnx"))
        self.assertFalse(result["runtime"]["conversion_required"])
        self.assertTrue(result["runtime"]["runnable"])
        self.assertEqual(result["lineage"]["parent_model_version"], uploaded.json()["id"])
        self.assertTrue(Path(result["artifact_uri"]).is_file())

    def test_ultralytics_pt_model_runs_without_conversion(self) -> None:
        uploaded = self.client.post(
            "/api/models/upload",
            data={
                "name": "Direct-PT-YOLO",
                "type": "目标检测",
                "version": "v1.0.0",
                "format": "PT",
                "runtime_json": json.dumps({"class_names": ["fire", "smoke"], "input_size": [640, 640], "confidence_threshold": 0.35}),
            },
            files={"file": ("direct.pt", b"ultralytics-test-artifact", "application/octet-stream")},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        self.assertEqual(uploaded.json()["runtime"]["executor"], "ultralytics")
        self.assertFalse(uploaded.json()["runtime"]["conversion_required"])
        self.assertTrue(uploaded.json()["runtime"]["runnable"])

        class FakeTensor:
            def __init__(self, value: object) -> None:
                self.value = np.asarray(value)

            def detach(self) -> "FakeTensor":
                return self

            def to(self, _: str) -> "FakeTensor":
                return self

            def numpy(self) -> np.ndarray:
                return self.value

        class FakeBoxes:
            xyxy = FakeTensor([[10, 20, 40, 60]])
            conf = FakeTensor([0.91])
            cls = FakeTensor([0])

        class FakeResult:
            boxes = FakeBoxes()
            masks = None
            probs = None
            names = {0: "fire", 1: "smoke"}

        class FakeYOLO:
            names = {0: "fire", 1: "smoke"}

            def __init__(self, _: str) -> None:
                pass

            def predict(self, **kwargs: object) -> object:
                self.last_kwargs = kwargs
                return [FakeResult()]

        frame = np.zeros((80, 100, 3), dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", frame)
        self.assertTrue(ok)
        with patch("ultralytics.YOLO", FakeYOLO):
            inferred = self.client.post(
                "/api/models/{}/infer".format(uploaded.json()["id"]),
                data={"parameters_json": json.dumps({"conf": 0.4})},
                files={"file": ("frame.jpg", encoded.tobytes(), "image/jpeg")},
            )
        self.assertEqual(inferred.status_code, 201, inferred.text)
        self.assertEqual(inferred.json()["executor"], "ultralytics")
        detection = inferred.json()["result"]["detections"][0]
        self.assertEqual(detection["label"], "fire")
        self.assertEqual(detection["bbox"], [10.0, 20.0, 30.0, 40.0])
        self.assertEqual(detection["confidence"], 0.91)
        self.assertEqual(inferred.json()["detection_count"], 1)
        input_image = self.client.get(inferred.json()["input_image_uri"])
        annotated_image = self.client.get(inferred.json()["annotated_image_uri"])
        self.assertEqual(input_image.status_code, 200, input_image.text)
        self.assertEqual(annotated_image.status_code, 200, annotated_image.text)
        decoded_input = cv2.imdecode(np.frombuffer(input_image.content, dtype=np.uint8), cv2.IMREAD_COLOR)
        decoded_annotated = cv2.imdecode(np.frombuffer(annotated_image.content, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(decoded_input)
        self.assertIsNotNone(decoded_annotated)
        self.assertGreater(int(cv2.absdiff(decoded_input, decoded_annotated).sum()), 0)

    def test_real_torchscript_model_inference(self) -> None:
        try:
            import torch
        except ImportError:
            self.skipTest("PyTorch runtime is not installed")

        class TinyClassifier(torch.nn.Module):
            def forward(self, value: object) -> object:
                return value.mean(dim=(2, 3))

        artifact = Path(self.temp_dir.name) / "tiny.torchscript.pt"
        traced = torch.jit.trace(TinyClassifier().eval(), torch.zeros(1, 3, 32, 32))
        traced.save(str(artifact))
        runtime = {"executor": "torchscript", "input_size": [32, 32], "output_parser": "classification", "class_names": ["blue", "green", "red"], "top_k": 2}
        with artifact.open("rb") as handle:
            uploaded = self.client.post(
                "/api/models/upload",
                data={"name": "Tiny-Real-TorchScript", "type": "图像分类", "version": "v1.0.0", "format": "TorchScript", "runtime_json": json.dumps(runtime)},
                files={"file": (artifact.name, handle, "application/octet-stream")},
            )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        frame = np.zeros((48, 64, 3), dtype=np.uint8)
        frame[:, :] = (240, 40, 10)
        ok, encoded = cv2.imencode(".jpg", frame)
        self.assertTrue(ok)
        inferred = self.client.post(
            "/api/models/{}/infer".format(uploaded.json()["id"]),
            data={"prompt": "真实图片分类", "parameters_json": "{}"},
            files={"file": ("frame.jpg", encoded.tobytes(), "image/jpeg")},
        )
        self.assertEqual(inferred.status_code, 201, inferred.text)
        self.assertEqual(inferred.json()["status"], "completed")
        self.assertEqual(inferred.json()["executor"], "torchscript")
        self.assertEqual(len(inferred.json()["result"]["predictions"]), 2)

    def test_restart_resets_unrecoverable_dynamic_playback_session(self) -> None:
        device = self.client.post("/api/video-devices", json={
            "device_code": "34020000001320008801", "name": "重启恢复设备", "status": "在线",
        })
        self.assertEqual(device.status_code, 201, device.text)
        camera = self.client.post("/api/cameras", json={
            "device_id": device.json()["id"], "device_code": device.json()["device_code"],
            "channel_code": "34020000001310008801", "name": "动态国标通道",
            "group_name": "重启恢复", "protocol": "GB28181", "stream_uri": "",
        })
        self.assertEqual(camera.status_code, 201, camera.text)
        camera_id = camera.json()["id"]
        with connection(self.db_path) as conn:
            conn.execute(
                """UPDATE camera_stream_states
                   SET desired_state = 'running', state = 'streaming', session_id = 'PLAY-STALE',
                       playback_mode = 'gb28181_gateway', gateway_stream_id = 'stale-stream'
                   WHERE camera_id = ?""",
                (camera_id,),
            )
        VideoRuntimeManager(self.db_path).restore()
        state = self.client.get("/api/cameras/{}/stream".format(camera_id)).json()
        self.assertEqual(state["desired_state"], "stopped")
        self.assertEqual(state["state"], "stopped")
        self.assertEqual(state["session_id"], "")
        self.assertEqual(state["playback_mode"], "stopped")
        self.assertIn("重新请求播放", state["last_error"])

    def test_network_stream_uri_is_not_probed_as_a_windows_file_path(self) -> None:
        uri = "rtsp://192.168.134.241:10002/rtp/live?videoCodec=H264"
        with patch("server.video_runtime.Path.is_file", side_effect=AssertionError("network URI reached Path.is_file")):
            self.assertFalse(is_local_file_source(uri))

        with patch("server.video_runtime.Path.is_file", side_effect=OSError("invalid path")):
            self.assertFalse(is_local_file_source("invalid-local-path"))

        class NetworkCapture:
            def __init__(self) -> None:
                self.read_count = 0

            def isOpened(self) -> bool:
                return True

            def get(self, property_id: int) -> float:
                if property_id == cv2.CAP_PROP_FPS:
                    return 25.0
                if property_id == cv2.CAP_PROP_POS_FRAMES:
                    return 1.0
                if property_id == cv2.CAP_PROP_POS_MSEC:
                    return 40.0
                return 0.0

            def read(self):
                self.read_count += 1
                return True, np.zeros((48, 64, 3), dtype=np.uint8)

            def release(self) -> None:
                return

        workflow_capture = NetworkCapture()
        with patch("server.workflow_runtime.cv2.VideoCapture", return_value=workflow_capture) as open_workflow_stream:
            frames = WorkflowExecutor(InferenceExecutor())._read_source(
                {"id": "CAM-RTSP", "name": "RTSP channel", "stream_uri": uri},
                {"max_frames": 1},
            )
        self.assertEqual(len(frames), 1)
        self.assertEqual(open_workflow_stream.call_args.args[0], uri)

        evaluation_capture = NetworkCapture()
        with patch("server.evaluation_runtime.cv2.VideoCapture", return_value=evaluation_capture) as open_evaluation_stream:
            opened = EvaluationExecutor(InferenceExecutor())._open_video(uri)
        self.assertIs(opened, evaluation_capture)
        self.assertEqual(open_evaluation_stream.call_args.args[0], uri)

    def test_effective_fps_rejects_short_decoder_bursts(self) -> None:
        self.assertEqual(stable_effective_fps(114.29, 15.0), 15.0)
        self.assertEqual(stable_effective_fps(11.72, 15.0), 11.72)
        self.assertEqual(stable_effective_fps(17.25, 0), 17.25)

    def test_workflow_time_window_uses_plain_seconds_sampling_contract(self) -> None:
        class TimedCapture:
            def __init__(self) -> None:
                self.read_count = 0
                self.released = False

            def isOpened(self) -> bool:
                return True

            def get(self, property_id: int) -> float:
                if property_id == cv2.CAP_PROP_FPS:
                    return 10.0
                if property_id == cv2.CAP_PROP_POS_FRAMES:
                    return float(self.read_count)
                if property_id == cv2.CAP_PROP_POS_MSEC:
                    return float(self.read_count * 100)
                return 0.0

            def read(self):
                self.read_count += 1
                return True, np.zeros((48, 64, 3), dtype=np.uint8)

            def release(self) -> None:
                self.released = True

        capture = TimedCapture()
        executor = WorkflowExecutor(InferenceExecutor())
        with patch("server.workflow_runtime.cv2.VideoCapture", return_value=capture):
            frames = executor._read_source(
                {"id": "CAM-TIMED", "name": "Timed channel", "stream_uri": "rtsp://127.0.0.1/timed"},
                {"observation_seconds": 2},
            )
        self.assertEqual(len(frames), 20)
        self.assertTrue(capture.released)
        summary = executor._summarize(frames)
        self.assertEqual(summary["observation_seconds"], 2)
        self.assertAlmostEqual(summary["decoded_duration_seconds"], 1.9)
        sampled = executor._process_node(
            "抽帧采样",
            "sample",
            {"capture_interval_seconds": 0.5, "images_per_interval": 1},
            frames,
            {},
        )
        self.assertEqual(len(sampled), 4)
        overridden = executor._process_node(
            "抽帧采样",
            "sample",
            {"capture_interval_seconds": 0.5, "images_per_interval": 1},
            frames,
            {"capture_interval_seconds": 1, "images_per_interval": 1},
        )
        self.assertEqual(len(overridden), 2)

    def test_detection_output_does_not_create_events_for_empty_results(self) -> None:
        executor = WorkflowExecutor(InferenceExecutor())
        empty_detection = [{"frame_index": 1, "model_id": "MODEL-EMPTY", "result": {"detections": []}}]
        detected = [{"frame_index": 2, "model_id": "MODEL-FIRE", "result": {"detections": [{"label": "fire", "confidence": 0.91}]}}]
        generic_json = [{"frame_index": 3, "result": {"risk": "high"}}]

        self.assertEqual(executor._output_node("火情事件", "event", {"event_type": "fire"}, empty_detection, {}), [])
        self.assertEqual(len(executor._output_node("火情事件", "event", {"event_type": "fire"}, detected, {})), 1)
        self.assertEqual(len(executor._output_node("结构化事件", "event", {"event_type": "risk"}, generic_json, {})), 1)

    def test_device_catalog_and_click_playback_decode_real_recording(self) -> None:
        recording = Path(self.temp_dir.name) / "acceptance-recording.avi"
        writer = cv2.VideoWriter(str(recording), cv2.VideoWriter_fourcc(*"MJPG"), 12, (320, 180))
        self.assertTrue(writer.isOpened())
        for index in range(72):
            frame = np.zeros((180, 320, 3), dtype=np.uint8)
            frame[:, :] = (24, 32 + index % 90, 48)
            cv2.rectangle(frame, (20 + index * 3 % 220, 55), (90 + index * 3 % 220, 125), (20, 145, 255), -1)
            cv2.putText(frame, "CVOPS ACCEPTANCE {:03d}".format(index), (24, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1)
            writer.write(frame)
        writer.release()

        class GatewayHandler(BaseHTTPRequestHandler):
            fail_stop = False
            last_heartbeat_payload = {}
            play_count = 0
            stop_count = 0

            def log_message(self, *_args: object) -> None:
                return

            def respond(self, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path == "/health":
                    return self.respond({"status": "ok"})
                if self.path == "/catalog":
                    return self.respond({"devices": [{
                        "device_code": "34020000001320000001", "device_name": "验收录像设备",
                        "device_type": "NVR", "manufacturer": "CVOPS",
                        "channels": [{"channel_code": "34020000001310000001", "channel_name": "验收录像通道"}],
                    }]})
                self.send_error(404)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/register":
                    return self.respond({"ok": True, "registered": payload.get("remote_sip_id")})
                if self.path == "/heartbeat":
                    GatewayHandler.last_heartbeat_payload = payload
                    return self.respond({"ok": True, "heartbeat_interval": payload.get("heartbeat_interval")})
                if self.path == "/play":
                    GatewayHandler.play_count += 1
                    return self.respond({"play_url": str(recording), "stream_id": "acceptance-stream-01", "session_id": payload.get("session_id")})
                if self.path == "/stop":
                    GatewayHandler.stop_count += 1
                    if self.fail_stop:
                        self.send_error(503)
                        return
                    return self.respond({"ok": True, "stopped": payload.get("stream_id")})
                self.send_error(404)

        gateway = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
        thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        base_url = "http://127.0.0.1:{}".format(gateway.server_address[1])
        try:
            platform = self.client.post("/api/gb-platforms", json={
                "name": "专用录像验收平台", "direction": "downstream",
                "local_sip_id": "34020000002000000001", "local_domain": "3402000000",
                "remote_sip_id": "34020000002000000099", "remote_domain": "3402000000",
                "remote_host": "127.0.0.1", "transport": "TCP", "gateway_base_url": base_url, "heartbeat_interval": 45,
                "media_gateway_type": "专用验收网关",
                "config": {"health_url": base_url + "/health", "register_path": "/register", "heartbeat_path": "/heartbeat", "catalog_path": "/catalog", "play_path": "/play", "stop_play_path": "/stop"},
            })
            self.assertEqual(platform.status_code, 201, platform.text)
            platform_id = platform.json()["id"]
            self.assertTrue(self.client.post("/api/gb-platforms/{}/test".format(platform_id)).json()["probe"]["connected"])
            self.assertEqual(self.client.post("/api/gb-platforms/{}/register".format(platform_id)).status_code, 200)
            heartbeat = self.client.post("/api/gb-platforms/{}/heartbeat".format(platform_id))
            self.assertEqual(heartbeat.status_code, 200, heartbeat.text)
            self.assertEqual(GatewayHandler.last_heartbeat_payload["heartbeat_interval"], 45)
            self.assertIsNotNone(heartbeat.json()["last_heartbeat_at"])
            catalog = self.client.post("/api/gb-platforms/{}/sync-catalog".format(platform_id))
            self.assertEqual(catalog.status_code, 200, catalog.text)
            self.assertEqual(catalog.json()["channel_count"], 1)
            devices = self.client.get("/api/video-devices").json()
            self.assertEqual(devices["total"], 1)
            self.assertEqual(devices["items"][0]["device_code"], "34020000001320000001")
            self.assertEqual(devices["items"][0]["channel_count"], 1)
            device_channels = self.client.get("/api/video-devices/{}/channels".format(devices["items"][0]["id"]))
            self.assertEqual(device_channels.status_code, 200, device_channels.text)
            self.assertEqual(device_channels.json()["total"], 1)
            self.assertEqual(device_channels.json()["items"][0]["channel_code"], "34020000001310000001")
            cameras = self.client.get("/api/cameras").json()["items"]
            self.assertEqual(cameras[0]["channel_code"], "34020000001310000001")
            camera_id = cameras[0]["id"]

            acceptance = self.client.post(
                "/api/gb-platforms/{}/acceptance-runs".format(platform_id),
                json={"camera_id": camera_id, "timeout_seconds": 5},
            )
            self.assertEqual(acceptance.status_code, 201, acceptance.text)
            acceptance_run = acceptance.json()
            self.assertTrue(acceptance_run["technical_passed"], acceptance.text)
            self.assertFalse(acceptance_run["production_accepted"])
            self.assertEqual(acceptance_run["status"], "技术验收通过")
            self.assertEqual(
                [step["key"] for step in acceptance_run["steps"]],
                ["gateway", "register", "heartbeat", "catalog", "invite", "media", "stop"],
            )
            self.assertTrue(all(step["status"] == "passed" for step in acceptance_run["steps"]))
            self.assertEqual(
                acceptance_run["evidence"]["play_session"]["gateway_stream_id"],
                "acceptance-stream-01",
            )
            self.assertEqual(acceptance_run["evidence"]["play_session"]["state"], "stopped")
            self.assertTrue(acceptance_run["evidence"]["play_session"]["port_released"])
            acceptance_id = acceptance_run["id"]
            listed_acceptance = self.client.get(
                "/api/gb-platforms/{}/acceptance-runs".format(platform_id)
            )
            self.assertEqual(listed_acceptance.status_code, 200, listed_acceptance.text)
            self.assertEqual(listed_acceptance.json()["items"][0]["id"], acceptance_id)
            latest_platform = self.client.get("/api/gb-platforms/{}".format(platform_id))
            self.assertEqual(latest_platform.status_code, 200, latest_platform.text)
            self.assertEqual(latest_platform.json()["latest_acceptance"]["id"], acceptance_id)
            confirmation = self.client.post(
                "/api/gb-platforms/{}/acceptance-runs/{}/external-confirmation".format(platform_id, acceptance_id),
                json={
                    "external_operator": "上级平台验收员",
                    "external_ticket": "UAT-GB28181-001",
                    "catalog_visible": True,
                    "playback_verified": True,
                    "note": "目录和实时点播均已人工核验",
                },
            )
            self.assertEqual(confirmation.status_code, 200, confirmation.text)
            self.assertTrue(confirmation.json()["production_accepted"])
            self.assertEqual(confirmation.json()["status"], "生产验收通过")

            unreachable_platform = self.client.post("/api/gb-platforms", json={
                "name": "不可达验收平台", "direction": "downstream",
                "local_sip_id": "34020000002000000002", "local_domain": "3402000000",
                "remote_sip_id": "34020000002000000098", "remote_domain": "3402000000",
                "remote_host": "127.0.0.1", "transport": "TCP",
                "gateway_base_url": "http://127.0.0.1:1", "heartbeat_interval": 45,
                "media_gateway_type": "不可达验收网关",
            })
            self.assertEqual(unreachable_platform.status_code, 201, unreachable_platform.text)
            unreachable_id = unreachable_platform.json()["id"]
            failed_acceptance = self.client.post(
                "/api/gb-platforms/{}/acceptance-runs".format(unreachable_id),
                json={"timeout_seconds": 3},
            )
            self.assertEqual(failed_acceptance.status_code, 201, failed_acceptance.text)
            self.assertFalse(failed_acceptance.json()["technical_passed"])
            self.assertIsNone(failed_acceptance.json()["camera_id"])
            self.assertEqual(failed_acceptance.json()["steps"][0]["status"], "failed")
            self.assertTrue(all(step["status"] == "skipped" for step in failed_acceptance.json()["steps"][1:]))
            rejected_confirmation = self.client.post(
                "/api/gb-platforms/{}/acceptance-runs/{}/external-confirmation".format(
                    unreachable_id, failed_acceptance.json()["id"],
                ),
                json={
                    "external_operator": "上级平台验收员",
                    "external_ticket": "UAT-GB28181-FAIL",
                    "catalog_visible": True,
                    "playback_verified": True,
                    "note": "不应通过",
                },
            )
            self.assertEqual(rejected_confirmation.status_code, 409, rejected_confirmation.text)

            started = self.client.post("/api/cameras/{}/stream/start".format(camera_id))
            self.assertEqual(started.status_code, 200, started.text)
            self.assertEqual(started.json()["playback_mode"], "gb28181_gateway")
            self.assertTrue(started.json()["session_id"].startswith("PLAY-"))
            play_count_after_start = GatewayHandler.play_count
            duplicate_start = self.client.post("/api/cameras/{}/stream/start".format(camera_id))
            self.assertEqual(duplicate_start.status_code, 200, duplicate_start.text)
            self.assertEqual(duplicate_start.json()["session_id"], started.json()["session_id"])
            self.assertEqual(GatewayHandler.play_count, play_count_after_start)
            for _ in range(30):
                state = self.client.get("/api/cameras/{}/stream".format(camera_id)).json()
                snapshot = self.client.get("/api/cameras/{}/stream/snapshot".format(camera_id))
                if state["frames_read"] > 0 and snapshot.status_code == 200:
                    break
                time.sleep(0.1)
            self.assertEqual(snapshot.status_code, 200, snapshot.text)
            self.assertGreater(len(snapshot.content), 1000)
            stopped = self.client.post("/api/cameras/{}/stream/stop".format(camera_id))
            self.assertEqual(stopped.status_code, 200, stopped.text)
            self.assertEqual(stopped.json()["playback_mode"], "stopped")

            workflow = self.client.post("/api/workflows", json={"name": "国标动态点播工作流"})
            self.assertEqual(workflow.status_code, 201, workflow.text)
            workflow_id = workflow.json()["id"]
            definition = {
                "nodes": [
                    {"id": "source", "data": {"title": "GB28181视频源", "kind": "source", "meta": camera_id, "outputType": "VideoStream", "config": {"camera_id": camera_id}}},
                    {"id": "sample", "data": {"title": "抽帧采样", "kind": "process", "meta": "每2帧", "inputType": "VideoStream", "outputType": "Frame", "config": {"operation": "sample", "every_n_frames": 2}}},
                    {"id": "trace", "data": {"title": "日志/Trace", "kind": "output", "meta": "验收", "inputType": "Frame", "outputType": "Event", "config": {"event_type": "acceptance_frame"}}},
                ],
                "edges": [
                    {"id": "source-sample", "source": "source", "target": "sample", "data": {"dataType": "VideoStream"}},
                    {"id": "sample-trace", "source": "sample", "target": "trace", "data": {"dataType": "Frame"}},
                ],
            }
            saved = self.client.put("/api/workflows/{}".format(workflow_id), json={"definition": definition})
            self.assertTrue(saved.json()["validation"]["valid"], saved.text)
            run = self.client.post("/api/workflows/{}/runs".format(workflow_id), json={"mode": "replay", "input": {"camera_id": camera_id, "max_frames": 4}})
            self.assertEqual(run.status_code, 201, run.text)
            self.assertEqual(run.json()["status"], "已完成", run.text)
            self.assertEqual(run.json()["processed_frames"], 4)
            self.assertEqual(run.json()["summary"]["source"]["playback_mode"], "gb28181_gateway")
            self.assertFalse(run.json()["summary"]["source"]["session_reused"])

            restarted = self.client.post("/api/cameras/{}/stream/start".format(camera_id))
            self.assertEqual(restarted.status_code, 200, restarted.text)
            play_count_before_reuse = GatewayHandler.play_count
            stop_count_before_reuse = GatewayHandler.stop_count
            reused_run = self.client.post("/api/workflows/{}/runs".format(workflow_id), json={"mode": "replay", "input": {"camera_id": camera_id, "max_frames": 4}})
            self.assertEqual(reused_run.status_code, 201, reused_run.text)
            self.assertEqual(reused_run.json()["status"], "已完成", reused_run.text)
            self.assertTrue(reused_run.json()["summary"]["source"]["session_reused"])
            self.assertEqual(GatewayHandler.play_count, play_count_before_reuse)
            self.assertEqual(GatewayHandler.stop_count, stop_count_before_reuse)
            self.assertEqual(self.client.get("/api/cameras/{}/stream".format(camera_id)).json()["desired_state"], "running")
            GatewayHandler.fail_stop = True
            failed_stop = self.client.post("/api/cameras/{}/stream/stop".format(camera_id))
            self.assertEqual(failed_stop.status_code, 502, failed_stop.text)
            stopped_state = self.client.get("/api/cameras/{}/stream".format(camera_id)).json()
            self.assertEqual(stopped_state["desired_state"], "stopped")
            self.assertEqual(stopped_state["playback_mode"], "stopped")
            self.assertEqual(stopped_state["session_id"], "")
            self.assertIn("媒体网关", failed_stop.json()["detail"])
        finally:
            gateway.shutdown()
            gateway.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
