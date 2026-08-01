import tempfile
import threading
import unittest
import io
import json
import hashlib
import os
import time
import zipfile
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import onnx
from onnx import TensorProto, helper
from fastapi.testclient import TestClient
from fastapi import HTTPException

from server.app import create_app, normalize_evaluation_gates, parse_training, process_event_sla_escalations
from server.evaluation_runtime import evaluation_release_eligible
from server.asset_recovery import validate_repository_target
from server.db import (
    DEFAULT_BOOTSTRAP_ADMIN_EMAIL,
    DEFAULT_PROJECT_ID,
    connection,
)
from server.security import totp_code
from server.workflow_runtime import WorkflowExecutionResult

TEST_BOOTSTRAP_ADMIN_PASSWORD = "Cvops-test-only!"


class LifespanTestClient(TestClient):
    def __exit__(self, *args: object) -> None:
        try:
            super().__exit__(*args)
        finally:
            for stream_name in ("stream_send", "stream_receive"):
                stream = getattr(self, stream_name, None)
                if stream is not None:
                    stream.send_stream.close()
                    stream.receive_stream.close()
            self.close()


class ApiTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.bootstrap_env = patch.dict(
            os.environ,
            {"CVOPS_BOOTSTRAP_ADMIN_PASSWORD": TEST_BOOTSTRAP_ADMIN_PASSWORD},
        )
        self.bootstrap_env.start()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        app = create_app(self.db_path, allow_test_identity=True)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        self.temp_dir.cleanup()
        self.bootstrap_env.stop()

    def import_archive(self, dataset_id: str, filename: str, payload: bytes, class_names=None):
        preview = self.client.post(
            "/api/datasets/{}/import-archive/preview".format(dataset_id),
            files={"file": (filename, payload, "application/zip")},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_payload = preview.json()
        resolved_names = class_names if class_names is not None else preview_payload["class_names"]
        confirmed = self.client.post(
            "/api/datasets/{}/import-archive/confirm".format(dataset_id),
            json={
                "preview_token": preview_payload["preview_token"],
                "class_names": resolved_names,
                "confirmed": True,
            },
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        return confirmed

    def create_local_pt_model(self, name: str = "本地YOLO回归基座"):
        artifact = Path(self.temp_dir.name) / "models" / "base.pt"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(b"pytorch-checkpoint-placeholder")
        created = self.client.post("/api/models", json={
            "name": name, "type": "目标检测", "version": "test-v1", "format": "PT",
            "artifact_uri": str(artifact), "runtime": {"executor": "ultralytics", "training_ready": True},
        })
        self.assertEqual(created.status_code, 201, created.text)
        return created.json()

    def create_active_on_call_shift(
        self,
        user_id: str = "USR-003",
        backup_user_id: str = "USR-001",
        team_name: str = "消防应急组",
    ):
        current = datetime.now().astimezone()
        created = self.client.post("/api/on-call-shifts", json={
            "team_name": team_name,
            "user_id": user_id,
            "backup_user_id": backup_user_id,
            "starts_at": (current - timedelta(minutes=5)).isoformat(timespec="seconds"),
            "ends_at": (current + timedelta(hours=2)).isoformat(timespec="seconds"),
            "note": "API回归专用班次",
        })
        self.assertEqual(created.status_code, 201, created.text)
        return created.json()

    def arrive_and_upload_event(self, event_id: str, user_id: str = "USR-003", extension: str = ".jpg"):
        headers = {"X-User-Id": user_id}
        arrived = self.client.post(
            "/api/events/{}/transition".format(event_id),
            headers=headers,
            json={"action": "arrive", "note": "已到达告警点位，确认现场位置并开始处置"},
        )
        self.assertEqual(arrived.status_code, 200, arrived.text)
        self.assertTrue(arrived.json()["arrived_at"])
        image = np.zeros((16, 24, 3), dtype=np.uint8)
        image[:, :, 2] = 220
        encoded_ok, encoded = cv2.imencode(extension, image)
        self.assertTrue(encoded_ok)
        content_type = "image/png" if extension == ".png" else "image/jpeg"
        uploaded = self.client.post(
            "/api/events/{}/attachments".format(event_id),
            headers=headers,
            files=[("files", ("现场证据{}".format(extension), encoded.tobytes(), content_type))],
            data={"caption": "到场后拍摄的现场全景"},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        self.assertEqual(uploaded.json()["uploaded"], 1)
        return arrived.json(), uploaded.json()["items"][0], encoded.tobytes()

    def test_resource_inventory_supports_audited_crud_without_forging_telemetry(self) -> None:
        created = self.client.post("/api/resources", json={
            "name": "边缘验收节点",
            "type": "边缘计算节点",
            "region": "测试机房",
            "gpu": "NVIDIA T4",
            "memory": "16 GB",
        })
        self.assertEqual(created.status_code, 201, created.text)
        resource = created.json()
        self.assertEqual(resource["status"], "待接入")
        self.assertEqual(resource["workload"], "等待监控接入")
        self.assertEqual(resource["utilization"], 0)

        detail = self.client.get("/api/resources/{}".format(resource["id"]))
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["name"], "边缘验收节点")

        updated = self.client.patch("/api/resources/{}".format(resource["id"]), json={
            "name": "边缘验收节点-A",
            "region": "测试机房A区",
            "memory": "24 GB",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["name"], "边缘验收节点-A")
        self.assertEqual(updated.json()["memory"], "24 GB")

        forged = self.client.patch("/api/resources/{}".format(resource["id"]), json={"utilization": 99})
        self.assertEqual(forged.status_code, 422, forged.text)
        self.assertIn("监控采集器", forged.json()["detail"])

        deleted = self.client.delete("/api/resources/{}".format(resource["id"]))
        self.assertEqual(deleted.status_code, 204, deleted.text)
        self.assertEqual(self.client.get("/api/resources/{}".format(resource["id"])).status_code, 404)
        with connection(self.db_path) as conn:
            actions = [row[0] for row in conn.execute(
                "SELECT action FROM audit_logs WHERE entity_type = 'resource' AND entity_id = ? ORDER BY id",
                (resource["id"],),
            ).fetchall()]
        self.assertEqual(actions, ["create", "update", "delete"])

    def test_resource_telemetry_collects_real_contract_history_capacity_and_audit(self) -> None:
        collector = self.client.app.state.resource_telemetry_monitor.collector
        ready_sample = {
            "status": "ready",
            "source": "nvidia-smi",
            "sampled_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "error": "",
            "gpus": [{
                "index": 0,
                "uuid": "GPU-TEST-001",
                "name": "NVIDIA Test GPU",
                "driver_version": "999.1",
                "memory_total_mb": 16384.0,
                "memory_used_mb": 4096.0,
                "memory_percent": 25.0,
                "utilization_percent": 42.0,
                "temperature_c": 52.0,
                "power_draw_w": 75.5,
                "power_limit_w": 200.0,
                "processes": [{"pid": 1234, "name": "python.exe", "memory_used_mb": 2048.0}],
            }],
        }
        with patch.object(collector, "collect", return_value=ready_sample):
            collected = self.client.post("/api/resource-telemetry/collect")
        self.assertEqual(collected.status_code, 200, collected.text)
        self.assertEqual(collected.json()["status"], "ready")
        self.assertEqual(collected.json()["summary"]["gpu_count"], 1)
        self.assertEqual(collected.json()["summary"]["memory_percent"], 25.0)
        self.assertEqual(collected.json()["summary"]["estimated_4gb_job_slots"], 2)
        self.assertEqual(collected.json()["summary"]["capacity_state"], "healthy")
        self.assertIn("queue", collected.json()["summary"])

        overview = self.client.get("/api/resource-telemetry?hours=24&limit=20")
        self.assertEqual(overview.status_code, 200, overview.text)
        self.assertEqual(overview.json()["source"], "nvidia-smi")
        self.assertEqual(overview.json()["gpus"][0]["uuid"], "GPU-TEST-001")
        self.assertEqual(overview.json()["history"][-1]["summary"]["average_utilization_percent"], 42.0)
        self.assertFalse(overview.json()["is_stale"])
        self.assertGreaterEqual(overview.json()["stale_after_seconds"], 45)

        stale_sampled_at = (datetime.now().astimezone() - timedelta(minutes=10)).isoformat(timespec="seconds")
        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE resource_telemetry_snapshots SET sampled_at = ? WHERE id = ?",
                (stale_sampled_at, collected.json()["id"]),
            )
        stale = self.client.get("/api/resource-telemetry?hours=24&limit=20").json()
        self.assertEqual(stale["status"], "stale")
        self.assertTrue(stale["is_stale"])
        self.assertEqual(stale["summary"]["capacity_state"], "stale")
        self.assertIn("未更新", stale["summary"]["capacity_message"])
        self.assertEqual(stale["history"][-1]["status"], "ready")

        unavailable_sample = {
            "status": "unavailable",
            "source": "nvidia-smi",
            "sampled_at": (datetime.now().astimezone() + timedelta(seconds=1)).isoformat(timespec="seconds"),
            "error": "nvidia-smi不可用",
            "gpus": [],
        }
        with patch.object(collector, "collect", return_value=unavailable_sample):
            unavailable = self.client.post("/api/resource-telemetry/collect")
        self.assertEqual(unavailable.status_code, 200, unavailable.text)
        self.assertEqual(unavailable.json()["summary"]["capacity_state"], "unavailable")
        latest = self.client.get("/api/resource-telemetry?hours=24&limit=20").json()
        self.assertEqual(latest["status"], "unavailable")
        self.assertEqual(latest["error"], "nvidia-smi不可用")
        self.assertEqual(len(latest["history"]), 2)
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT action,entity_type FROM audit_logs WHERE entity_type = 'resource_telemetry' ORDER BY id"
            ).fetchall()
        self.assertEqual([(row["action"], row["entity_type"]) for row in rows], [
            ("collect", "resource_telemetry"),
            ("collect", "resource_telemetry"),
        ])

    def test_database_backup_verification_restore_drill_and_evidence_retention(self) -> None:
        initial = self.client.get("/api/disaster-recovery")
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["status"], "attention")
        self.assertFalse(initial.json()["coverage"]["artifacts"])

        forbidden = self.client.post(
            "/api/disaster-recovery/backups",
            headers={"X-User-Id": "USR-003"},
        )
        self.assertEqual(forbidden.status_code, 403, forbidden.text)

        with connection(self.db_path) as conn:
            user_count_before = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        created = self.client.post("/api/disaster-recovery/backups")
        self.assertEqual(created.status_code, 201, created.text)
        backup = created.json()
        self.assertEqual(backup["kind"], "backup")
        self.assertEqual(backup["status"], "成功")
        self.assertEqual(backup["integrity_check"], "ok")
        self.assertEqual(len(backup["sha256"]), 64)
        self.assertGreater(backup["size_bytes"], 0)
        backup_path = Path(self.temp_dir.name) / "backups" / backup["filename"]
        self.assertTrue(backup_path.is_file())
        self.assertFalse(backup_path.with_name(backup_path.name + "-wal").exists())
        self.assertFalse(backup_path.with_name(backup_path.name + "-shm").exists())

        verified = self.client.post("/api/disaster-recovery/backups/{}/verify".format(backup["id"]))
        self.assertEqual(verified.status_code, 201, verified.text)
        self.assertEqual(verified.json()["kind"], "verification")
        self.assertEqual(verified.json()["sha256"], backup["sha256"])
        self.assertFalse(backup_path.with_name(backup_path.name + "-wal").exists())
        self.assertFalse(backup_path.with_name(backup_path.name + "-shm").exists())

        drill = self.client.post("/api/disaster-recovery/backups/{}/restore-drill".format(backup["id"]))
        self.assertEqual(drill.status_code, 201, drill.text)
        drill_payload = drill.json()
        self.assertEqual(drill_payload["kind"], "restore_drill")
        self.assertEqual(drill_payload["status"], "成功")
        self.assertTrue(drill_payload["details"]["isolated"])
        self.assertTrue(drill_payload["details"]["production_database_untouched"])
        self.assertEqual(drill_payload["table_count"], backup["table_count"])
        self.assertEqual(drill_payload["row_count"], backup["row_count"])
        self.assertFalse(backup_path.with_name(backup_path.name + "-wal").exists())
        self.assertFalse(backup_path.with_name(backup_path.name + "-shm").exists())
        self.assertEqual(list((Path(self.temp_dir.name) / "backups" / ".drills").glob("*")), [])

        with connection(self.db_path) as conn:
            user_count_after = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
            actions = [row[0] for row in conn.execute(
                "SELECT action FROM audit_logs WHERE entity_type = 'disaster_recovery' ORDER BY id"
            ).fetchall()]
        self.assertEqual(user_count_after, user_count_before)
        self.assertEqual(actions, ["create_backup", "verify_backup", "restore_drill"])

        summary = self.client.get("/api/disaster-recovery").json()
        self.assertEqual(summary["status"], "verified")
        self.assertTrue(summary["backup"]["current"])
        self.assertTrue(summary["restore_drill"]["current"])
        self.assertEqual(summary["restore_drill"]["latest"]["backup_id"], backup["id"])

        deleted = self.client.delete("/api/disaster-recovery/backups/{}".format(backup["id"]))
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["evidence_retained"])
        detail = self.client.get("/api/disaster-recovery/runs/{}".format(backup["id"]))
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["status"], "已删除")
        self.assertFalse(backup_path.exists())
        self.assertFalse(backup_path.with_name(backup_path.name + "-wal").exists())
        self.assertFalse(backup_path.with_name(backup_path.name + "-shm").exists())
        self.assertEqual(
            self.client.post("/api/disaster-recovery/backups/{}/restore-drill".format(backup["id"])).status_code,
            409,
        )

    def test_asset_backup_is_deduplicated_verified_restorable_and_audited(self) -> None:
        source_root = Path(self.temp_dir.name) / "dataset_artifacts" / "DR-DATASET" / "v1" / "files"
        source_root.mkdir(parents=True, exist_ok=True)
        source_payload = b"cvops-asset-recovery-regression"
        first_source = source_root / "frame-001.jpg"
        second_source = source_root / "frame-002.jpg"
        first_source.write_bytes(source_payload)
        second_source.write_bytes(source_payload)
        source_hashes_before = {
            str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (first_source, second_source)
        }

        with tempfile.TemporaryDirectory() as repository_dir:
            repository = Path(repository_dir) / "cvops-assets"
            with self.assertRaises(ValueError):
                validate_repository_target(
                    repository,
                    Path(self.temp_dir.name),
                    require_separate_volume=True,
                )

            with connection(self.db_path) as conn:
                conn.execute("UPDATE users SET status = '启用' WHERE id = 'USR-005'")
            visitor_headers = {"X-User-Id": "USR-005"}
            self.assertEqual(self.client.get("/api/asset-recovery", headers=visitor_headers).status_code, 403)
            self.assertEqual(self.client.put(
                "/api/asset-recovery/policy",
                headers=visitor_headers,
                json={"target_root": str(repository), "categories": ["dataset_artifacts"]},
            ).status_code, 403)

            policy_response = self.client.put("/api/asset-recovery/policy", json={
                "target_root": str(repository),
                "rpo_target_hours": 24,
                "rto_target_seconds": 1800,
                "drill_valid_days": 30,
                "categories": ["dataset_artifacts"],
            })
            self.assertEqual(policy_response.status_code, 200, policy_response.text)
            self.assertFalse(policy_response.json()["target"]["separate_volume"])
            self.assertTrue(policy_response.json()["target"]["exists"])

            created = self.client.post("/api/asset-recovery/backups")
            self.assertEqual(created.status_code, 201, created.text)
            backup = created.json()
            self.assertEqual(backup["status"], "成功")
            self.assertEqual(backup["kind"], "asset_backup")
            self.assertEqual(backup["file_count"], 2)
            self.assertEqual(backup["logical_bytes"], len(source_payload) * 2)
            self.assertEqual(backup["unique_objects"], 1)
            self.assertEqual(backup["new_objects"], 1)
            manifest_path = repository / backup["manifest_path"]
            self.assertTrue(manifest_path.is_file())
            self.assertEqual(hashlib.sha256(manifest_path.read_bytes()).hexdigest(), backup["manifest_sha256"])
            object_paths = list((repository / "objects" / "sha256").glob("*/*"))
            self.assertEqual(len(object_paths), 1)
            object_path = object_paths[0]
            self.assertEqual(hashlib.sha256(object_path.read_bytes()).hexdigest(), object_path.name)

            verified = self.client.post("/api/asset-recovery/backups/{}/verify".format(backup["id"]))
            self.assertEqual(verified.status_code, 201, verified.text)
            self.assertEqual(verified.json()["details"]["integrity_check"], "ok")
            self.assertEqual(verified.json()["file_count"], 2)

            drilled = self.client.post("/api/asset-recovery/backups/{}/restore-drill".format(backup["id"]))
            self.assertEqual(drilled.status_code, 201, drilled.text)
            drill = drilled.json()
            self.assertTrue(drill["details"]["isolated"])
            self.assertTrue(drill["details"]["drill_cleaned"])
            self.assertTrue(drill["details"]["source_assets_untouched"])
            self.assertEqual(drill["details"]["restored_files"], 2)
            self.assertEqual(drill["details"]["restored_logical_bytes"], len(source_payload) * 2)
            self.assertEqual(list((repository / ".drills").glob("*")), [])
            source_hashes_after = {
                str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (first_source, second_source)
            }
            self.assertEqual(source_hashes_after, source_hashes_before)

            incremental = self.client.post("/api/asset-recovery/backups")
            self.assertEqual(incremental.status_code, 201, incremental.text)
            self.assertEqual(incremental.json()["new_objects"], 0)
            self.assertEqual(incremental.json()["new_bytes"], 0)
            self.assertEqual(len(list((repository / "objects" / "sha256").glob("*/*"))), 1)

            summary = self.client.get("/api/asset-recovery")
            self.assertEqual(summary.status_code, 200, summary.text)
            self.assertEqual(summary.json()["status"], "verified")
            self.assertTrue(summary.json()["backup"]["current"])
            self.assertTrue(summary.json()["restore_drill"]["current"])

            overview_before_database_drill = self.client.get("/api/overview").json()
            self.assertTrue(overview_before_database_drill["resilience"]["assets_verified"])
            self.assertFalse(overview_before_database_drill["resilience"]["database_verified"])
            self.assertFalse(overview_before_database_drill["resilience"]["verified"])
            database_backup_response = self.client.post("/api/disaster-recovery/backups")
            self.assertEqual(database_backup_response.status_code, 201, database_backup_response.text)
            database_backup = database_backup_response.json()
            database_drill_response = self.client.post(
                "/api/disaster-recovery/backups/{}/restore-drill".format(database_backup["id"])
            )
            self.assertEqual(database_drill_response.status_code, 201, database_drill_response.text)
            overview_verified = self.client.get("/api/overview").json()["resilience"]
            self.assertTrue(overview_verified["database_verified"])
            self.assertTrue(overview_verified["assets_verified"])
            self.assertTrue(overview_verified["verified"])

            deleted = self.client.delete("/api/asset-recovery/backups/{}".format(backup["id"]))
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertTrue(deleted.json()["objects_retained"])
            self.assertFalse(manifest_path.exists())
            self.assertTrue(object_path.is_file())
            retained = next(
                item for item in self.client.get("/api/asset-recovery").json()["items"]
                if item["id"] == backup["id"]
            )
            self.assertEqual(retained["status"], "已删除")
            self.assertTrue(retained["details"]["evidence_retained"])

            with connection(self.db_path) as conn:
                actions = [row[0] for row in conn.execute(
                    "SELECT action FROM audit_logs WHERE entity_type = 'asset_recovery' ORDER BY id"
                ).fetchall()]
            self.assertEqual(actions, [
                "update_policy", "create_backup", "verify_backup", "restore_drill", "create_backup", "delete_snapshot",
            ])

            missing_model = Path(repository_dir) / "missing-model.pt"
            with connection(self.db_path) as conn:
                conn.execute(
                    "UPDATE models SET artifact_uri = ? WHERE id = (SELECT id FROM models WHERE deleted_at IS NULL LIMIT 1)",
                    (str(missing_model),),
                )
            changed_policy = self.client.put("/api/asset-recovery/policy", json={
                "target_root": str(repository),
                "categories": ["external_model_files"],
            })
            self.assertEqual(changed_policy.status_code, 200, changed_policy.text)
            missing_backup = self.client.post("/api/asset-recovery/backups")
            self.assertNotEqual(missing_backup.status_code, 201)
            self.assertIn("缺失", missing_backup.json()["detail"])
            failed_run = self.client.get("/api/asset-recovery").json()["items"][0]
            self.assertEqual(failed_run["status"], "失败")
            self.assertIn("缺失", failed_run["error"])

    def test_user_management_supports_detail_edit_and_auditable_deactivation(self) -> None:
        created = self.client.post("/api/users", json={
            "name": "资源值班员",
            "email": "resource.operator@example.cn",
            "password": "Cvops-Test-2026!",
            "org": "平台运营中心",
            "role": "业务访客",
        })
        self.assertEqual(created.status_code, 201, created.text)
        user = created.json()
        self.assertNotIn("password_hash", user)

        detail = self.client.get("/api/users/{}".format(user["id"]))
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["email"], "resource.operator@example.cn")

        updated = self.client.patch("/api/users/{}".format(user["id"]), json={
            "name": "资源运营值班员",
            "org": "资源运营组",
            "role": "数据管理员",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["role"], "数据管理员")

        disabled = self.client.patch("/api/users/{}".format(user["id"]), json={"status": "已停用"})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(disabled.json()["status"], "已停用")

        current_user_id = self.client.get("/api/session").json()["user"]["id"]
        self_disable = self.client.patch("/api/users/{}".format(current_user_id), json={"status": "已停用"})
        self.assertEqual(self_disable.status_code, 409, self_disable.text)
        self.assertIn("当前登录账号", self_disable.json()["detail"])

        with connection(self.db_path) as conn:
            audit_rows = conn.execute(
                "SELECT details_json FROM audit_logs WHERE entity_type = 'user' AND entity_id = ? AND action = 'update'",
                (user["id"],),
            ).fetchall()
        self.assertGreaterEqual(len(audit_rows), 2)
        self.assertTrue(any("revoked_sessions" in json.loads(row[0]) for row in audit_rows))

    def test_production_evaluation_gates_cannot_be_weakened_to_zero(self) -> None:
        model = {"type": "目标检测", "format": "ONNX"}
        with self.assertRaises(HTTPException) as raised:
            normalize_evaluation_gates(model, {
                "gate_profile": "production",
                "gates": {
                    "min_samples": 1,
                    "min_success_rate": 0,
                    "min_precision": 0,
                    "min_recall": 0,
                    "max_p95_latency_ms": 999999,
                },
            })
        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("生产门禁不能被放宽", str(raised.exception.detail))

    def test_evaluation_rejects_ambiguous_source_and_same_ab_model(self) -> None:
        model = self.client.get("/api/models").json()["items"][0]
        dataset = self.client.get("/api/datasets").json()["items"][0]
        camera = self.client.get("/api/cameras").json()["items"][0]
        ambiguous = self.client.post("/api/evaluations", json={
            "name": "双输入源应阻止", "model_id": model["id"], "dataset_id": dataset["id"],
            "camera_id": camera["id"], "gate_profile": "exploratory", "task_mode": True,
        })
        self.assertEqual(ambiguous.status_code, 422, ambiguous.text)
        self.assertIn("必须且只能选择一个", ambiguous.json()["detail"])
        same_baseline = self.client.post("/api/evaluations", json={
            "name": "同模型AB应阻止", "model_id": model["id"], "baseline_model_id": model["id"],
            "camera_id": camera["id"], "gate_profile": "exploratory", "task_mode": True,
        })
        self.assertEqual(same_baseline.status_code, 422, same_baseline.text)
        self.assertIn("不能与主评测模型相同", same_baseline.json()["detail"])
        camera_accuracy = self.client.post("/api/evaluations", json={
            "name": "视频点位不应伪造准确率", "model_id": model["id"], "camera_id": camera["id"],
            "type": "综合评测", "gate_profile": "exploratory", "task_mode": True,
        })
        self.assertEqual(camera_accuracy.status_code, 422, camera_accuracy.text)
        self.assertIn("视频点位没有人工真值", camera_accuracy.json()["detail"])

    def test_performance_only_evaluation_cannot_approve_model_release(self) -> None:
        performance_metrics = {"accuracy_available": False}
        labeled_metrics = {"accuracy_available": True}
        self.assertFalse(evaluation_release_eligible(True, "production", performance_metrics))
        self.assertFalse(evaluation_release_eligible(True, "exploratory", labeled_metrics))
        self.assertFalse(evaluation_release_eligible(False, "production", labeled_metrics))
        self.assertTrue(evaluation_release_eligible(True, "production", labeled_metrics))

    def test_seed_evaluations_are_explicit_demo_evidence(self) -> None:
        response = self.client.get("/api/evaluations")
        self.assertEqual(response.status_code, 200, response.text)
        seeded = [item for item in response.json()["items"] if item["id"] in {"EVAL-0042", "EVAL-0041", "EVAL-0039", "EVAL-0038"}]
        self.assertEqual(len(seeded), 4)
        self.assertTrue(all(item["data_origin"] == "demo" for item in seeded))
        self.assertTrue(all(item["status"] == "演示结果" for item in seeded))
        self.assertTrue(all(item["progress"] == 100 for item in seeded))
        self.assertTrue(all(not item["report"]["gate_summary"]["release_eligible"] for item in seeded))
        approval = next(item for item in self.client.get("/api/release-approvals").json()["items"] if item["id"] == "APR-0001")
        self.assertEqual(approval["status"], "演示记录")



    def test_missing_dataset_artifacts_are_not_returned_as_broken_urls(self) -> None:
        created = self.client.post(
            "/api/datasets",
            json={"name": "missing dataset artifact regression", "task_type": "detection", "labels": {"fire": 0}},
        )
        self.assertEqual(created.status_code, 201, created.text)
        dataset_id = created.json()["id"]
        sample_id = "SMP-MISSING-01"
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO dataset_samples
                   (id,project_id,dataset_id,version,media_type,uri,sha256,label_uri,split,source,metadata_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sample_id, DEFAULT_PROJECT_ID, dataset_id, 1, "image", "v1/files/missing.jpg", "missing-sha",
                 "v1/labels/missing.txt", "train", "regression", json.dumps({"filename": "missing.jpg"}), timestamp),
            )

        response = self.client.get("/api/datasets/{}/samples".format(dataset_id))
        self.assertEqual(response.status_code, 200, response.text)
        sample = response.json()["items"][0]
        self.assertEqual(sample["content_uri"], "")
        self.assertEqual(sample["content_state"], "missing")
        self.assertEqual(sample["label_content_uri"], "")
        self.assertEqual(sample["label_state"], "missing")
        self.assertEqual(sample["annotation"]["boxes"], [])
        self.assertEqual(self.client.get("/api/datasets/{}/samples/{}/content".format(dataset_id, sample_id)).status_code, 404)
        self.assertEqual(self.client.get("/api/datasets/{}/samples/{}/label".format(dataset_id, sample_id)).status_code, 404)

    def test_dataset_declared_count_reconciliation_is_versioned_and_race_safe(self) -> None:
        created = self.client.post(
            "/api/datasets",
            json={"name": "数据集数量治理回归", "task_type": "视频事件"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        dataset_id = created.json()["id"]
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with connection(self.db_path) as conn:
            for index in range(2):
                conn.execute(
                    """INSERT INTO dataset_samples
                       (id,project_id,dataset_id,version,media_type,uri,sha256,label_uri,split,source,metadata_json,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "SMP-RECONCILE-{}".format(index + 1), DEFAULT_PROJECT_ID, dataset_id, 1, "video",
                        "v1/files/video-{}.mp4".format(index + 1), "reconcile-sha-{}".format(index + 1), "",
                        "train", "count-reconciliation-regression", "{}", timestamp,
                    ),
                )
            conn.execute(
                "UPDATE datasets SET sample_count = 3, status = '待治理' WHERE id = ? AND project_id = ?",
                (dataset_id, DEFAULT_PROJECT_ID),
            )

        preflight = self.client.get("/api/datasets/{}/preflight".format(dataset_id))
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertEqual(preflight.json()["declared_samples"], 3)
        self.assertEqual(preflight.json()["analyzed_samples"], 2)
        self.assertIn("登记样本数 3 与可追踪明细 2 不一致", preflight.json()["blocking_issues"])

        stale = self.client.post(
            "/api/datasets/{}/reconcile-count".format(dataset_id),
            json={
                "source_version": 1,
                "expected_declared_samples": 3,
                "expected_analyzed_samples": 1,
                "note": "陈旧页面数量",
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        forbidden = self.client.post(
            "/api/datasets/{}/reconcile-count".format(dataset_id),
            headers={"X-User-Id": "USR-003"},
            json={
                "source_version": 1,
                "expected_declared_samples": 3,
                "expected_analyzed_samples": 2,
                "note": "无数据管理权限",
            },
        )
        self.assertEqual(forbidden.status_code, 403, forbidden.text)

        reconciled = self.client.post(
            "/api/datasets/{}/reconcile-count".format(dataset_id),
            json={
                "source_version": 1,
                "expected_declared_samples": 3,
                "expected_analyzed_samples": 2,
                "note": "按可追踪明细修正登记数量",
            },
        )
        self.assertEqual(reconciled.status_code, 200, reconciled.text)
        self.assertEqual(reconciled.json()["dataset"]["sample_count"], 2)
        self.assertEqual(reconciled.json()["dataset"]["version"], 2)
        self.assertEqual(reconciled.json()["version"]["manifest"]["declared_samples_before"], 3)
        self.assertEqual(reconciled.json()["version"]["manifest"]["declared_samples_after"], 2)
        self.assertNotIn("登记样本数", "；".join(reconciled.json()["preflight"]["blocking_issues"]))

        repeated = self.client.post(
            "/api/datasets/{}/reconcile-count".format(dataset_id),
            json={
                "source_version": 1,
                "expected_declared_samples": 3,
                "expected_analyzed_samples": 2,
                "note": "重复提交旧页面",
            },
        )
        self.assertEqual(repeated.status_code, 409, repeated.text)
        with connection(self.db_path) as conn:
            audit_row = conn.execute(
                "SELECT action,details_json FROM audit_logs WHERE entity_id = ? AND action = 'reconcile_count' ORDER BY id DESC LIMIT 1",
                (dataset_id,),
            ).fetchone()
            self.assertIsNotNone(audit_row)
            self.assertEqual(json.loads(audit_row["details_json"])["declared_samples_after"], 2)

    def test_missing_evaluation_artifacts_are_not_returned_as_broken_urls(self) -> None:
        evaluation_id = "EVAL-MISSING-ARTIFACTS"
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        missing_input_uri = "/api/evaluations/{}/artifacts/input-000.jpg".format(evaluation_id)
        missing_annotated_uri = "/api/evaluations/{}/artifacts/primary-000-annotated.jpg".format(evaluation_id)
        preview = {
            "input_id": "missing-frame",
            "timestamp_ms": 0,
            "detections": [],
            "latency_ms": 12.5,
            "input_image_uri": missing_input_uri,
            "annotated_image_uri": missing_annotated_uri,
        }
        report = {"primary": {"previews": [preview]}}
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO evaluations
                   (id,project_id,name,model_version,type,data_size,score,status,data_origin,report_json,progress,phase,error,config_json,
                    created_by,started_at,completed_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (evaluation_id, DEFAULT_PROJECT_ID, "missing artifact regression", "v1", "detection", "1 frame", 0,
                 "completed", "real", json.dumps(report), 100, "completed", "", "{}", "tester", timestamp, timestamp,
                 timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO evaluation_samples
                   (id,project_id,evaluation_id,model_role,sequence,input_id,timestamp_ms,status,latency_ms,
                    true_positives,false_positives,false_negatives,true_negatives,detections_json,ground_truth_json,
                    semantic_ground_truth_json,semantic_json,result_json,input_image_uri,annotated_image_uri,error,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVS-MISSING-01", DEFAULT_PROJECT_ID, evaluation_id, "primary", 0, "missing-frame", 0, "completed", 12.5,
                 0, 0, 0, 1, "[]", "[]", "null", "{}", json.dumps({"detections": []}), missing_input_uri,
                 missing_annotated_uri, "", timestamp),
            )

        detail = self.client.get("/api/evaluations/{}".format(evaluation_id))
        self.assertEqual(detail.status_code, 200, detail.text)
        detail_preview = detail.json()["report"]["primary"]["previews"][0]
        self.assertEqual(detail_preview["input_image_uri"], "")
        self.assertEqual(detail_preview["annotated_image_uri"], "")
        self.assertEqual(detail_preview["artifact_state"], "missing")
        self.assertEqual(detail_preview["annotated_image_state"], "missing")

        listed = self.client.get("/api/evaluations")
        self.assertEqual(listed.status_code, 200, listed.text)
        listed_item = next(item for item in listed.json()["items"] if item["id"] == evaluation_id)
        self.assertEqual(listed_item["report"]["primary"]["previews"][0]["annotated_image_uri"], "")

        samples = self.client.get("/api/evaluations/{}/samples".format(evaluation_id))
        self.assertEqual(samples.status_code, 200, samples.text)
        self.assertEqual(samples.json()["evaluation_id"], evaluation_id)
        self.assertEqual(samples.json()["model_role"], "primary")
        self.assertFalse(samples.json()["failure_only"])
        sample = samples.json()["items"][0]
        self.assertEqual(sample["input_image_uri"], "")
        self.assertEqual(sample["annotated_image_uri"], "")
        self.assertEqual(sample["artifact_state"], "missing")
        self.assertEqual(sample["result"], {"detections": []})
        self.assertEqual(samples.json()["artifact_available_total"], 0)
        self.assertEqual(self.client.get(missing_annotated_uri).status_code, 404)

        artifact_root = self.db_path.parent / "evaluation_artifacts" / evaluation_id
        artifact_root.mkdir(parents=True, exist_ok=True)
        (artifact_root / "primary-000-annotated.jpg").write_bytes(b"rendered-evaluation-image")

        partially_recovered = self.client.get("/api/evaluations/{}/samples".format(evaluation_id))
        self.assertEqual(partially_recovered.status_code, 200, partially_recovered.text)
        recovered_sample = partially_recovered.json()["items"][0]
        self.assertEqual(recovered_sample["input_image_state"], "missing")
        self.assertEqual(recovered_sample["annotated_image_state"], "available")
        self.assertEqual(recovered_sample["artifact_state"], "available")
        self.assertEqual(recovered_sample["annotated_image_uri"], missing_annotated_uri)
        self.assertEqual(partially_recovered.json()["artifact_available_total"], 1)
        self.assertEqual(self.client.get(missing_annotated_uri).status_code, 200)

        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE evaluation_samples SET input_image_uri = '', annotated_image_uri = '' WHERE evaluation_id = ?",
                (evaluation_id,),
            )
        legacy_samples = self.client.get("/api/evaluations/{}/samples".format(evaluation_id))
        self.assertEqual(legacy_samples.status_code, 200, legacy_samples.text)
        legacy_sample = legacy_samples.json()["items"][0]
        self.assertEqual(legacy_sample["input_image_state"], "missing")
        self.assertEqual(legacy_sample["annotated_image_state"], "available")
        self.assertEqual(legacy_sample["annotated_image_uri"], missing_annotated_uri)
        self.assertEqual(legacy_sample["artifact_state"], "available")
        self.assertEqual(legacy_samples.json()["artifact_available_total"], 1)

        with connection(self.db_path) as conn:
            conn.execute(
                """UPDATE evaluation_samples
                   SET sequence = 99, input_id = 'legacy-unmatched-row', input_image_uri = '', annotated_image_uri = ''
                   WHERE evaluation_id = ?""",
                (evaluation_id,),
            )
        unmatched_legacy_samples = self.client.get("/api/evaluations/{}/samples".format(evaluation_id))
        self.assertEqual(unmatched_legacy_samples.status_code, 200, unmatched_legacy_samples.text)
        self.assertEqual(unmatched_legacy_samples.json()["items"][0]["artifact_state"], "not_recorded")
        self.assertEqual(unmatched_legacy_samples.json()["artifact_available_total"], 1)

    def test_legacy_evaluation_report_samples_remain_viewable_without_persisted_rows(self) -> None:
        evaluation_id = "EVAL-REPORT-SNAPSHOT"
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        input_uri = "/api/evaluations/{}/artifacts/primary-000-input.jpg".format(evaluation_id)
        annotated_uri = "/api/evaluations/{}/artifacts/primary-000-annotated.jpg".format(evaluation_id)
        artifact_root = self.db_path.parent / "evaluation_artifacts" / evaluation_id
        artifact_root.mkdir(parents=True, exist_ok=True)
        (artifact_root / "primary-000-input.jpg").write_bytes(b"legacy-input")
        (artifact_root / "primary-000-annotated.jpg").write_bytes(b"legacy-annotated")
        sample = {
            "sequence": 0,
            "input_id": "legacy-negative-frame",
            "timestamp_ms": 0,
            "status": "completed",
            "latency_ms": 18.5,
            "detections": [{"label": "smoke", "confidence": 0.42, "bbox": [1, 2, 30, 40]}],
            "ground_truth": [],
            "ground_truth_available": True,
            "semantic_ground_truth": None,
            "semantic": {},
            "result": {"detections": [{"label": "smoke"}]},
            "detection_outcome": {"true_positives": 0, "false_positives": 1, "false_negatives": 0},
            "semantic_outcome": {"true_positives": 0, "false_positives": 0, "false_negatives": 0, "true_negatives": 0},
            "input_image_uri": input_uri,
            "annotated_image_uri": annotated_uri,
            "error": "",
        }
        report = {
            "primary": {
                "metrics": {"metric_mode": "detection", "total_inputs": 1, "labeled_inputs": 1},
                "previews": [sample],
                "samples": [sample],
            },
        }
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO evaluations
                   (id,project_id,name,model_version,type,data_size,score,status,data_origin,report_json,progress,phase,error,config_json,
                    created_by,started_at,completed_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (evaluation_id, DEFAULT_PROJECT_ID, "legacy report snapshot", "v1", "detection", "1 frame", 0,
                 "completed", "real", json.dumps(report), 100, "completed", "", "{}", "tester", timestamp, timestamp,
                 timestamp, timestamp),
            )

        samples = self.client.get("/api/evaluations/{}/samples".format(evaluation_id), params={"failure_only": True})
        self.assertEqual(samples.status_code, 200, samples.text)
        payload = samples.json()
        self.assertEqual(payload["evaluation_id"], evaluation_id)
        self.assertEqual(payload["model_role"], "primary")
        self.assertTrue(payload["failure_only"])
        self.assertEqual(payload["sample_source"], "report_snapshot")
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["failure_total"], 1)
        self.assertEqual(payload["artifact_available_total"], 1)
        self.assertEqual(payload["summary"]["false_positives"], 1)
        self.assertEqual(payload["items"][0]["false_positives"], 1)
        self.assertEqual(payload["items"][0]["failure_types"], ["false_positive"])
        self.assertTrue(payload["items"][0]["truth_available"])
        self.assertFalse(payload["items"][0]["feedback_available"])
        self.assertEqual(payload["items"][0]["artifact_state"], "available")

    def test_health_and_overview(self) -> None:
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")
        self.assertTrue(health.json()["build_sha"])
        self.assertTrue(health.json()["started_at"])
        self.assertTrue(health.json()["schema_version"])
        self.assertTrue(health.json()["scheduler_id"].startswith("scheduler-"))
        self.assertIn(health.json()["storage"]["state"], {"healthy", "warning", "severe", "critical"})
        overview = self.client.get("/api/overview").json()
        self.assertGreaterEqual(overview["cameras"]["total"], 5)
        self.assertGreaterEqual(overview["assets"]["models"], 5)
        self.assertGreaterEqual(overview["workflows"]["configured"], 1)
        self.assertEqual(overview["workflows"]["active_runs"], 0)
        self.assertEqual(overview["models"]["total"], overview["assets"]["models"])
        self.assertEqual(overview["models"]["production_ready"], 0)
        self.assertLessEqual(overview["models"]["callable"], overview["models"]["total"])
        self.assertLessEqual(overview["models"]["reliable"], overview["models"]["total"])
        self.assertEqual(overview["algorithms"], [], "演示评测分不能进入运营总览排行")
        self.assertEqual(sum(item["events"] for item in overview["trend"]), overview["events"]["today_total"])
        self.assertEqual(sum(item["closed"] for item in overview["trend"]), overview["events"]["today_closed"])
        self.assertGreaterEqual(overview["tasks"]["runs_24h"], overview["tasks"]["successful_runs_24h"] + overview["tasks"]["failed_runs_24h"])
        self.assertIn(overview["storage"]["state"], {"healthy", "warning", "severe", "critical"})
        self.assertIn("verified", overview["resilience"])
        self.assertEqual(overview["resilience"]["rpo_target_hours"], 24)
        self.assertEqual(overview["resilience"]["rto_target_seconds"], 300)
        self.assertTrue(all(item["module"] in {"video", "models", "tasks", "resources", "system"} for item in overview["pending_items"]))

    def test_storage_cleanup_preview_hash_and_execution(self) -> None:
        orphan = Path(self.temp_dir.name) / "uploads" / "ORPHAN.tmp"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"orphan cache")
        old = time.time() - 48 * 3600
        os.utime(orphan, (old, old))

        preview = self.client.post(
            "/api/storage/cleanup/preview",
            json={"retention_days": 1, "orphan_grace_hours": 24, "categories": ["uploads"]},
        )
        self.assertEqual(preview.status_code, 201, preview.text)
        plan = preview.json()
        self.assertEqual(plan["candidate_count"], 1)
        self.assertEqual(plan["protected_count"], 0)
        self.assertTrue(plan["plan_hash"])

        rejected = self.client.post(
            "/api/storage/cleanup/{}/execute".format(plan["id"]),
            json={"plan_hash": "0" * 64},
        )
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertTrue(orphan.exists())

        executed = self.client.post(
            "/api/storage/cleanup/{}/execute".format(plan["id"]),
            json={"plan_hash": plan["plan_hash"]},
        )
        self.assertEqual(executed.status_code, 200, executed.text)
        self.assertEqual(executed.json()["result"]["deleted_count"], 1)
        self.assertFalse(orphan.exists())

        overview = self.client.get("/api/storage/overview")
        self.assertEqual(overview.status_code, 200, overview.text)
        self.assertEqual(overview.json()["cleanup_runs"][0]["status"], "已执行")
        with connection(self.db_path) as conn:
            actions = {row["action"] for row in conn.execute(
                "SELECT action FROM audit_logs WHERE entity_id = ?", (plan["id"],)
            ).fetchall()}
        self.assertEqual(actions, {"preview_cleanup", "execute_cleanup"})

    def test_workflow_evidence_dedup_preview_execution_and_audit(self) -> None:
        first = Path(self.temp_dir.name) / "workflow_artifacts" / "WFRUN-A" / "source.jpg"
        duplicate = Path(self.temp_dir.name) / "workflow_artifacts" / "WFRUN-B" / "sample.jpg"
        first.parent.mkdir(parents=True, exist_ok=True)
        duplicate.parent.mkdir(parents=True, exist_ok=True)
        payload = b"workflow-evidence" * 512
        first.write_bytes(payload)
        duplicate.write_bytes(payload)
        original_inode = duplicate.stat().st_ino

        preview = self.client.post("/api/storage/dedup/preview", json={"minimum_size_bytes": 1})
        self.assertEqual(preview.status_code, 201, preview.text)
        plan = preview.json()
        self.assertEqual(plan["candidate_count"], 1)
        self.assertEqual(plan["candidate_file_count"], 1)
        self.assertEqual(plan["candidate_bytes"], len(payload))
        self.assertEqual(plan["scanned_file_count"], 2)
        self.assertEqual(len(plan["items"]), 1)

        rejected = self.client.post(
            "/api/storage/dedup/{}/execute".format(plan["id"]),
            json={"plan_hash": "0" * 64},
        )
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(duplicate.stat().st_ino, original_inode)

        executed = self.client.post(
            "/api/storage/dedup/{}/execute".format(plan["id"]),
            json={"plan_hash": plan["plan_hash"]},
        )
        self.assertEqual(executed.status_code, 200, executed.text)
        result = executed.json()["result"]
        self.assertEqual(result["deduplicated_objects"], 1)
        self.assertEqual(result["deduplicated_files"], 1)
        self.assertEqual(result["released_bytes"], len(payload))
        self.assertEqual(first.read_bytes(), payload)
        self.assertEqual(duplicate.read_bytes(), payload)
        self.assertEqual(first.stat().st_ino, duplicate.stat().st_ino)

        overview = self.client.get("/api/storage/overview")
        self.assertEqual(overview.status_code, 200, overview.text)
        self.assertEqual(overview.json()["dedup_runs"][0]["status"], "已执行")
        with connection(self.db_path) as conn:
            actions = {row["action"] for row in conn.execute(
                "SELECT action FROM audit_logs WHERE entity_id = ?", (plan["id"],)
            ).fetchall()}
        self.assertEqual(actions, {"preview_dedup", "execute_dedup"})

    def test_global_search_and_persistent_notifications(self) -> None:
        search = self.client.get("/api/search", params={"q": "烟火"})
        self.assertEqual(search.status_code, 200, search.text)
        payload = search.json()
        self.assertGreater(payload["total"], 0)
        self.assertTrue({item["kind"] for item in payload["items"]} & {"模型", "工作流", "事件"})
        self.assertTrue(all(item["module"] in {"models", "video", "data", "workflow", "events", "deployment"} for item in payload["items"]))
        notifications = self.client.get("/api/notifications")
        self.assertEqual(notifications.status_code, 200, notifications.text)
        self.assertEqual(notifications.json()["unread"], 3)
        unread_item = next(item for item in notifications.json()["items"] if not item["read_at"])
        marked = self.client.post("/api/notifications/{}/read".format(unread_item["id"]))
        self.assertEqual(marked.status_code, 200, marked.text)
        self.assertTrue(marked.json()["read_at"])
        read_all = self.client.post("/api/notifications/read-all")
        self.assertEqual(read_all.status_code, 200, read_all.text)
        self.assertEqual(self.client.get("/api/notifications").json()["unread"], 0)

    def test_camera_crud_and_algorithm_state(self) -> None:
        created = self.client.post(
            "/api/cameras",
            json={"name": "测试点位", "group_name": "测试分组", "protocol": "RTSP", "algorithms": ["烟火"]},
        )
        self.assertEqual(created.status_code, 201, created.text)
        camera_id = created.json()["id"]
        stopped = self.client.post("/api/cameras/{}/algorithm-state".format(camera_id), json={"running": False})
        self.assertEqual(stopped.status_code, 200)
        self.assertFalse(stopped.json()["algorithm_running"])
        reloaded = self.client.get("/api/cameras", params={"q": "测试点位"}).json()
        self.assertEqual(reloaded["total"], 1)

    def test_camera_real_stream_runtime_snapshot_and_stop(self) -> None:
        video_path = Path(self.temp_dir.name) / "stream-source.avi"
        writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), 12, (240, 136))
        self.assertTrue(writer.isOpened())
        random = np.random.RandomState(99)
        for index in range(72):
            frame = random.randint(0, 255, (136, 240, 3), dtype=np.uint8)
            cv2.putText(frame, "stream {}".format(index), (18, 72), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
            writer.write(frame)
        writer.release()
        created = self.client.post(
            "/api/cameras",
            json={"name": "真实拉流测试点位", "group_name": "测试分组", "protocol": "RTSP", "stream_uri": str(video_path), "algorithms": []},
        )
        self.assertEqual(created.status_code, 201, created.text)
        camera_id = created.json()["id"]
        started = self.client.post("/api/cameras/{}/stream/start".format(camera_id))
        self.assertEqual(started.status_code, 200, started.text)
        state = started.json()
        for _ in range(40):
            state = self.client.get("/api/cameras/{}/stream".format(camera_id)).json()
            snapshot = self.client.get("/api/cameras/{}/stream/snapshot".format(camera_id))
            if state["frames_read"] > 0 and state["effective_fps"] > 0 and state["last_frame_gap_ms"] > 0 and snapshot.status_code == 200:
                break
            time.sleep(0.1)
        self.assertGreater(state["frames_read"], 0)
        self.assertGreater(state["first_frame_latency_ms"], 0)
        self.assertGreater(state["effective_fps"], 8)
        self.assertGreater(state["last_frame_gap_ms"], 0)
        self.assertEqual(state["stall_count"], 0)
        self.assertEqual(state["reconnect_count"], 0)
        self.assertEqual(snapshot.status_code, 200, snapshot.text)
        self.assertEqual(snapshot.headers["content-type"], "image/jpeg")
        self.assertGreater(len(snapshot.content), 1000)
        mjpeg = self.client.app.state.video_runtime.mjpeg_frames(camera_id)
        first_mjpeg_frame = next(mjpeg)
        mjpeg.close()
        self.assertTrue(first_mjpeg_frame.startswith(b"--frame\r\nContent-Type: image/jpeg\r\n"))
        self.assertGreater(len(first_mjpeg_frame), 1000)
        stopped = self.client.post("/api/cameras/{}/stream/stop".format(camera_id))
        self.assertEqual(stopped.json()["desired_state"], "stopped")
        self.assertEqual(stopped.json()["state"], "stopped")
        self.assertEqual(self.client.get("/api/cameras/{}/stream/snapshot".format(camera_id)).status_code, 409)
        self.client.patch("/api/cameras/{}".format(camera_id), json={"stream_uri": str(Path(self.temp_dir.name) / "missing.avi")})
        self.client.post("/api/cameras/{}/stream/start".format(camera_id))
        for _ in range(20):
            state = self.client.get("/api/cameras/{}/stream".format(camera_id)).json()
            if state["open_alerts"]:
                break
            time.sleep(0.1)
        self.assertEqual(state["state"], "reconnecting")
        self.assertEqual(state["open_alerts"], 1)
        self.assertIn("视频源无法打开", state["latest_alert"]["message"])
        stopped_after_alert = self.client.post("/api/cameras/{}/stream/stop".format(camera_id)).json()
        self.assertEqual(stopped_after_alert["open_alerts"], 0)

    def test_local_mp4_exposes_native_browser_playback_with_range_support(self) -> None:
        video_path = Path(self.temp_dir.name) / "browser-playback.mp4"
        content = b"\x00\x00\x00\x18ftypmp42" + bytes(range(128))
        video_path.write_bytes(content)
        created = self.client.post(
            "/api/cameras",
            json={"name": "浏览器原生播放通道", "group_name": "播放验收", "protocol": "RTSP", "stream_uri": str(video_path), "algorithms": []},
        )
        self.assertEqual(created.status_code, 201, created.text)
        camera_id = created.json()["id"]
        started = self.client.post("/api/cameras/{}/stream/start".format(camera_id))
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(started.json()["browser_playback_kind"], "native_video")
        self.assertEqual(started.json()["browser_playback_media_type"], "video/mp4")
        playback = self.client.get(
            started.json()["browser_playback_url"],
            headers={"Range": "bytes=0-15"},
        )
        self.assertIn(playback.status_code, {200, 206}, playback.text)
        self.assertEqual(playback.headers["content-type"], "video/mp4")
        self.assertEqual(playback.headers.get("accept-ranges"), "bytes")
        self.assertTrue(content.startswith(playback.content[:16]))
        stopped = self.client.post("/api/cameras/{}/stream/stop".format(camera_id))
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(self.client.get(started.json()["browser_playback_url"]).status_code, 409)

    def test_capture_policy_test_run_and_publish(self) -> None:
        policies = self.client.get("/api/capture-policies").json()["items"]
        policy_id = policies[0]["id"]
        camera_total = self.client.get("/api/cameras").json()["total"]
        self.assertIn("全部点位", policies[0]["scope"])
        self.assertEqual(policies[0]["scope_count"], camera_total)
        run = self.client.post("/api/capture-policies/{}/test-run".format(policy_id), json={"source_id": "CAM-10023", "seconds": 60})
        self.assertEqual(run.status_code, 201, run.text)
        self.assertGreater(run.json()["kept"], 0)
        self.assertGreater(run.json()["estimate_hourly"], 0)
        updated = self.client.patch("/api/capture-policies/{}".format(policy_id), json={"trigger_type": "固定FPS", "fps": 2.0})
        self.assertEqual(updated.json()["status"], "草稿")
        blocked = self.client.post("/api/capture-policies/{}/publish".format(policy_id))
        self.assertEqual(blocked.status_code, 409)
        video_path = Path(self.temp_dir.name) / "publish-check.avi"
        writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (160, 96))
        random = np.random.RandomState(7)
        for index in range(24):
            frame = random.randint(0, 255, (96, 160, 3), dtype=np.uint8)
            cv2.putText(frame, str(index), (20, 52), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2)
            writer.write(frame)
        writer.release()
        with video_path.open("rb") as handle:
            real_run = self.client.post(
                "/api/capture-policies/{}/extract-video".format(policy_id),
                files={"file": ("publish-check.avi", handle, "video/x-msvideo")},
            )
        self.assertEqual(real_run.status_code, 201, real_run.text)
        self.assertEqual(real_run.json()["execution_mode"], "historical_video")
        published = self.client.post("/api/capture-policies/{}/publish".format(policy_id))
        self.assertEqual(published.json()["status"], "已发布")
        versions = self.client.get("/api/capture-policies/{}/versions".format(policy_id)).json()
        self.assertEqual(versions["items"][0]["version"], published.json()["version"])

    def test_capture_policy_update_and_delete_guards(self) -> None:
        created = self.client.post(
            "/api/capture-policies",
            json={"name": "可删除截帧策略", "trigger_type": "固定FPS", "scope": "全部点位"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        policy_id = created.json()["id"]
        renamed = self.client.patch("/api/capture-policies/{}".format(policy_id), json={"name": "已改名截帧策略"})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(renamed.json()["name"], "已改名截帧策略")
        deleted = self.client.delete("/api/capture-policies/{}".format(policy_id))
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(deleted.json()["deleted"])

        referenced = self.client.post(
            "/api/capture-policies",
            json={"name": "工作流引用策略", "trigger_type": "固定FPS", "scope": "全部点位"},
        ).json()
        workflow = self.client.post(
            "/api/workflows",
            json={"name": "截帧策略引用测试", "definition": {"nodes": [{"id": "capture", "type": "capture", "config": {"capture_policy_id": referenced["id"]}}], "edges": []}},
        )
        self.assertEqual(workflow.status_code, 201, workflow.text)
        blocked = self.client.delete("/api/capture-policies/{}".format(referenced["id"]))
        self.assertEqual(blocked.status_code, 409, blocked.text)

    def test_extract_frames_from_uploaded_video(self) -> None:
        video_path = Path(self.temp_dir.name) / "sample.avi"
        writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (320, 180))
        self.assertTrue(writer.isOpened())
        random = np.random.RandomState(42)
        for index in range(40):
            frame = random.randint(0, 255, (180, 320, 3), dtype=np.uint8)
            cv2.putText(frame, "frame {}".format(index), (30, 90), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2)
            writer.write(frame)
        writer.release()
        configured = self.client.patch(
            "/api/capture-policies/FCP-0001",
            json={"trigger_type": "固定FPS", "output_target": "数据集候选池", "config": {"dataset_id": "DS-0241", "retention_days": 30}},
        )
        self.assertEqual(configured.status_code, 200, configured.text)
        with video_path.open("rb") as handle:
            response = self.client.post(
                "/api/capture-policies/FCP-0001/extract-video",
                data={"camera_id": "CAM-10023", "workflow_version_id": "WF-0001:v14"},
                files={"file": ("sample.avi", handle, "video/x-msvideo")},
            )
        self.assertEqual(response.status_code, 201, response.text)
        payload = response.json()
        self.assertGreater(payload["kept"], 0)
        self.assertTrue(payload["preview"][0]["uri"].startswith("/captures/"))
        self.assertEqual(payload["preview"][0]["camera_id"], "CAM-10023")
        self.assertEqual(payload["preview"][0]["workflow_version_id"], "WF-0001:v14")
        self.assertEqual(payload["dataset_result"]["dataset_id"], "DS-0241")
        dataset_samples = self.client.get("/api/datasets/DS-0241/samples").json()
        self.assertEqual(dataset_samples["total"], payload["kept"])
        self.assertEqual(dataset_samples["split_counts"]["unassigned"], payload["kept"])
        metadata_path = Path(self.temp_dir.name) / payload["metadata_uri"].lstrip("/captures/")
        self.assertTrue((Path(self.temp_dir.name) / "captures" / payload["id"] / "metadata.json").exists())

    def test_capture_trigger_modes_execute_distinct_sampling_rules(self) -> None:
        video_path = Path(self.temp_dir.name) / "trigger-modes.avi"
        writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (160, 96))
        self.assertTrue(writer.isOpened())
        for index in range(40):
            value = 35 if index < 20 else 220
            frame = np.full((96, 160, 3), value, dtype=np.uint8)
            writer.write(frame)
        writer.release()
        created = self.client.post(
            "/api/capture-policies",
            json={
                "name": "真实触发模式测试",
                "trigger_type": "时间间隔",
                "scope": "测试点位",
                "scope_count": 1,
                "fps": 0.5,
                "quality_filter": False,
                "dedup": False,
                "output_target": "对象存储",
                "config": {"interval_seconds": 2, "retention_days": 7},
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        policy_id = created.json()["id"]

        camera = self.client.post(
            "/api/cameras",
            json={"name": "截帧效果测试点位", "group_name": "测试分组", "protocol": "本地文件", "stream_uri": str(video_path), "algorithms": []},
        )
        self.assertEqual(camera.status_code, 201, camera.text)
        preview = self.client.post(
            "/api/capture-policies/{}/preview-run".format(policy_id),
            json={
                "source_id": camera.json()["id"],
                "seconds": 5,
                "trigger_type": "时间间隔",
                "fps": 0.5,
                "quality_filter": False,
                "dedup": False,
                "privacy_mask": False,
                "config": {"interval_seconds": 2, "retention_days": 7},
            },
        )
        self.assertEqual(preview.status_code, 201, preview.text)
        self.assertEqual(preview.json()["execution_mode"], "capture_preview")
        self.assertEqual(preview.json()["source_fps"], 10)
        self.assertEqual(preview.json()["decoded_frames"], 40)
        self.assertEqual(preview.json()["tested_seconds"], 4)
        self.assertEqual(preview.json()["target_fps"], 0.5)
        self.assertEqual(preview.json()["actual_fps"], 0.5)
        self.assertEqual(preview.json()["kept"], 2)
        self.assertEqual(len(preview.json()["preview"]), 2)
        preview_policy = next(item for item in self.client.get("/api/capture-policies").json()["items"] if item["id"] == policy_id)
        self.assertEqual(preview_policy["total_saved"], 0)

        rejected_preview = self.client.post(
            "/api/capture-policies/{}/preview-run".format(policy_id),
            json={
                "source_id": camera.json()["id"],
                "seconds": 5,
                "trigger_type": "时间间隔",
                "fps": 0.5,
                "quality_filter": True,
                "dedup": False,
                "privacy_mask": False,
                "config": {"interval_seconds": 2, "retention_days": 7},
            },
        )
        self.assertEqual(rejected_preview.status_code, 201, rejected_preview.text)
        self.assertEqual(rejected_preview.json()["kept"], 0)
        self.assertEqual(rejected_preview.json()["quality_filtered"], 2)
        self.assertEqual(len(rejected_preview.json()["preview"]), 2)
        self.assertTrue(all(frame["disposition"] == "quality_filtered" for frame in rejected_preview.json()["preview"]))
        self.assertTrue(all(frame["rejection_reason"] for frame in rejected_preview.json()["preview"]))
        rejected_artifact = self.client.get(rejected_preview.json()["preview"][0]["uri"])
        self.assertEqual(rejected_artifact.status_code, 200)

        with video_path.open("rb") as handle:
            interval_run = self.client.post(
                "/api/capture-policies/{}/extract-video".format(policy_id),
                files={"file": ("trigger-modes.avi", handle, "video/x-msvideo")},
            )
        self.assertEqual(interval_run.status_code, 201, interval_run.text)
        self.assertEqual(interval_run.json()["kept"], 2)
        self.assertTrue(all(frame["confidence"] is None for frame in interval_run.json()["preview"]))

        scene_config = {
            "trigger_type": "场景变化",
            "fps": 1,
            "config": {"scene_change_threshold": 0.12, "min_interval_seconds": 1, "retention_days": 7},
        }
        scene_update = self.client.patch("/api/capture-policies/{}".format(policy_id), json=scene_config)
        self.assertEqual(scene_update.status_code, 200, scene_update.text)
        with video_path.open("rb") as handle:
            scene_run = self.client.post(
                "/api/capture-policies/{}/extract-video".format(policy_id),
                files={"file": ("trigger-modes.avi", handle, "video/x-msvideo")},
            )
        self.assertEqual(scene_run.status_code, 201, scene_run.text)
        self.assertEqual(scene_run.json()["kept"], 1)
        self.assertGreater(scene_run.json()["preview"][0]["trigger_score"], 0.12)

        unsupported = self.client.patch("/api/capture-policies/{}".format(policy_id), json={"trigger_type": "低置信度"})
        self.assertEqual(unsupported.status_code, 200, unsupported.text)
        with video_path.open("rb") as handle:
            rejected = self.client.post(
                "/api/capture-policies/{}/extract-video".format(policy_id),
                files={"file": ("trigger-modes.avi", handle, "video/x-msvideo")},
            )
        self.assertEqual(rejected.status_code, 422)
        self.assertIn("模型推理", rejected.json()["detail"])

    def test_dataset_version_and_inspection(self) -> None:
        created = self.client.post("/api/datasets", json={"name": "测试数据集", "task_type": "目标检测"})
        dataset_id = created.json()["id"]
        versioned = self.client.post("/api/datasets/{}/versions".format(dataset_id), json={"added_samples": 100, "source": "单元测试"})
        self.assertEqual(versioned.json()["version"], 2)
        inspected = self.client.post("/api/datasets/{}/inspect".format(dataset_id))
        self.assertEqual(inspected.status_code, 200)
        self.assertIn("duplicate_rate", inspected.json()["report"])

    def test_dataset_archive_and_model_file_upload(self) -> None:
        image = np.full((64, 64, 3), 180, dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w") as archive:
            archive.writestr("images/train/sample.jpg", encoded.tobytes())
            archive.writestr("labels/train/sample.txt", "0 0.5 0.5 0.2 0.2")
        imported = self.import_archive("DS-0241", "dataset.zip", archive_buffer.getvalue())
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["imported"]["images"], 1)
        self.assertTrue(imported.json()["version"]["locked"])
        self.assertEqual(imported.json()["version"]["manifest"]["added_samples"], 1)
        versions = self.client.get("/api/datasets/DS-0241/versions")
        self.assertEqual(versions.status_code, 200, versions.text)
        self.assertGreaterEqual(versions.json()["total"], 2)
        samples = self.client.get("/api/datasets/DS-0241/samples")
        self.assertEqual(samples.status_code, 200, samples.text)
        imported_sample = samples.json()["items"][0]
        self.assertGreaterEqual(samples.json()["split_counts"]["train"], 1)
        self.assertEqual(imported_sample["media_type"], "image")
        self.assertTrue(imported_sample["label_uri"])
        sample_content = self.client.get(imported_sample["content_uri"])
        self.assertEqual(sample_content.status_code, 200)
        self.assertGreater(len(sample_content.content), 0)
        inspection = self.client.post("/api/datasets/DS-0241/inspect")
        self.assertTrue(inspection.json()["report"]["detail_available"])
        self.assertEqual(inspection.json()["report"]["analyzed_samples"], 1)
        uploaded = self.client.post(
            "/api/models/upload",
            data={"name": "UploadedDetector", "type": "目标检测", "version": "v1.0.0", "format": "ONNX"},
            files={"file": ("detector.onnx", b"fake-onnx-content", "application/octet-stream")},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        self.assertEqual(uploaded.json()["status"], "待评测")
        self.assertEqual(uploaded.json()["metadata"]["size_bytes"], len(b"fake-onnx-content"))

    def test_dataset_archive_class_conflict_is_previewed_and_cannot_mutate_dataset(self) -> None:
        created = self.client.post(
            "/api/datasets",
            json={"name": "类别冲突保护", "task_type": "目标检测", "labels": {"negative": 0}},
        )
        self.assertEqual(created.status_code, 201, created.text)
        dataset_id = created.json()["id"]
        with connection(self.db_path) as conn:
            before = dict(conn.execute(
                "SELECT version,sample_count FROM datasets WHERE id = ?", (dataset_id,),
            ).fetchone())
            before_versions = conn.execute(
                "SELECT COUNT(*) FROM dataset_versions WHERE dataset_id = ?", (dataset_id,),
            ).fetchone()[0]
            before_samples = conn.execute(
                "SELECT COUNT(*) FROM dataset_samples WHERE dataset_id = ?", (dataset_id,),
            ).fetchone()[0]

        image = np.full((64, 64, 3), 180, dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w") as archive:
            archive.writestr("data.yaml", "names:\n  0: fire\n")
            archive.writestr("images/train/sample.jpg", encoded.tobytes())
            archive.writestr("labels/train/sample.txt", "0 0.5 0.5 0.2 0.2")
        preview = self.client.post(
            "/api/datasets/{}/import-archive/preview".format(dataset_id),
            files={"file": ("conflict.zip", archive_buffer.getvalue(), "application/zip")},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_payload = preview.json()
        self.assertFalse(preview_payload["can_confirm"])
        self.assertIn("类别0冲突", "；".join(preview_payload["issues"]))
        rejected = self.client.post(
            "/api/datasets/{}/import-archive/confirm".format(dataset_id),
            json={"preview_token": preview_payload["preview_token"], "class_names": ["fire"], "confirmed": True},
        )
        self.assertEqual(rejected.status_code, 422, rejected.text)
        with connection(self.db_path) as conn:
            after = dict(conn.execute(
                "SELECT version,sample_count FROM datasets WHERE id = ?", (dataset_id,),
            ).fetchone())
            after_versions = conn.execute("SELECT COUNT(*) FROM dataset_versions WHERE dataset_id = ?", (dataset_id,)).fetchone()[0]
            after_samples = conn.execute("SELECT COUNT(*) FROM dataset_samples WHERE dataset_id = ?", (dataset_id,)).fetchone()[0]
        self.assertEqual(after, before)
        self.assertEqual(after_versions, before_versions)
        self.assertEqual(after_samples, before_samples)

    def test_dataset_direct_image_annotation_import(self) -> None:
        created = self.client.post(
            "/api/datasets",
            json={"name": "多格式标注导入", "task_type": "目标检测", "description": "接口回归"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        dataset_id = created.json()["id"]
        image = np.full((80, 120, 3), 160, dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        image_bytes = encoded.tobytes()
        voc = """<annotation><filename>voc.jpg</filename><size><width>120</width><height>80</height></size><object><name>smoke</name><bndbox><xmin>12</xmin><ymin>8</ymin><xmax>60</xmax><ymax>48</ymax></bndbox></object></annotation>"""
        coco = {
            "images": [{"id": 1, "file_name": "coco.jpg", "width": 120, "height": 80}],
            "categories": [{"id": 1, "name": "fire"}],
            "annotations": [{"id": 1, "image_id": 1, "category_id": 1, "bbox": [20, 10, 35, 40]}],
        }
        imported = self.client.post(
            "/api/datasets/{}/import-files".format(dataset_id),
            data={"split": "train", "class_names": "fire,smoke", "allow_unlabeled": "false"},
            files=[
                ("images", ("yolo.jpg", image_bytes, "image/jpeg")),
                ("images", ("voc.jpg", image_bytes, "image/jpeg")),
                ("images", ("coco.jpg", image_bytes, "image/jpeg")),
                ("annotations", ("yolo.txt", b"0 0.5 0.5 0.4 0.5", "text/plain")),
                ("annotations", ("voc.xml", voc.encode("utf-8"), "application/xml")),
                ("annotations", ("instances.json", json.dumps(coco).encode("utf-8"), "application/json")),
            ],
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        result = imported.json()
        self.assertEqual(result["imported"]["images"], 3)
        self.assertEqual(result["imported"]["matched"], 3)
        self.assertEqual(result["imported"]["format_counts"], {"yolo": 1, "voc": 1, "coco": 1})
        self.assertEqual(result["dataset"]["version"], 2)
        self.assertEqual(result["dataset"]["sample_count"], 3)
        self.assertEqual(result["dataset"]["labels"]["fire"], 2)
        self.assertEqual(result["dataset"]["labels"]["smoke"], 1)

        samples_response = self.client.get("/api/datasets/{}/samples".format(dataset_id))
        self.assertEqual(samples_response.status_code, 200, samples_response.text)
        samples = {item["metadata"]["filename"]: item for item in samples_response.json()["items"]}
        self.assertEqual(samples["yolo.jpg"]["annotation"]["format"], "yolo")
        self.assertEqual(samples["yolo.jpg"]["annotation"]["boxes"][0]["label"], "fire")
        self.assertEqual(samples["voc.jpg"]["annotation"]["format"], "voc")
        self.assertEqual(samples["voc.jpg"]["annotation"]["boxes"][0]["label"], "smoke")
        self.assertEqual(samples["coco.jpg"]["annotation"]["boxes"][0]["label"], "fire")

        rejected = self.client.post(
            "/api/datasets/{}/import-files".format(dataset_id),
            data={"split": "val", "allow_unlabeled": "false"},
            files=[("images", ("missing-label.jpg", image_bytes, "image/jpeg"))],
        )
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertIn("没有匹配标注", rejected.json()["detail"])

    def test_dataset_builtin_annotation_creates_immutable_versions(self) -> None:
        created = self.client.post(
            "/api/datasets",
            json={"name": "内置画框标注回归", "task_type": "目标检测", "description": "版本不可变验证"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        dataset_id = created.json()["id"]
        image = np.full((80, 120, 3), 160, dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        imported = self.client.post(
            "/api/datasets/{}/import-files".format(dataset_id),
            data={"split": "train", "allow_unlabeled": "true"},
            files=[("images", ("manual.jpg", encoded.tobytes(), "image/jpeg"))],
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["dataset"]["version"], 2)
        version_two = self.client.get("/api/datasets/{}/samples?version=2".format(dataset_id)).json()
        sample_id = version_two["items"][0]["id"]
        self.assertEqual(version_two["items"][0]["annotation"]["boxes"], [])
        self.assertEqual(version_two["items"][0]["label_uri"], "")

        annotated = self.client.put(
            "/api/datasets/{}/samples/{}/annotation".format(dataset_id, sample_id),
            json={
                "image_width": 120,
                "image_height": 80,
                "source_version": 2,
                "boxes": [{"class_id": 0, "label": "fire", "bbox": [12, 8, 48, 32], "normalized": False}],
            },
        )
        self.assertEqual(annotated.status_code, 200, annotated.text)
        self.assertEqual(annotated.json()["dataset"]["version"], 3)
        self.assertEqual(annotated.json()["dataset"]["labels"]["fire"], 1)

        historical = self.client.get("/api/datasets/{}/samples?version=2".format(dataset_id)).json()["items"][0]
        current = self.client.get("/api/datasets/{}/samples?version=3".format(dataset_id)).json()["items"][0]
        self.assertEqual(historical["annotation"]["boxes"], [])
        self.assertEqual(historical["label_uri"], "")
        self.assertEqual(current["annotation"]["boxes"][0]["label"], "fire")
        self.assertEqual(current["annotation"]["boxes"][0]["bbox"], [12.0, 8.0, 48.0, 32.0])
        self.assertEqual(self.client.get("/api/datasets/{}/samples/{}/label?version=2".format(dataset_id, sample_id)).status_code, 404)
        self.assertEqual(self.client.get("/api/datasets/{}/samples/{}/label?version=3".format(dataset_id, sample_id)).status_code, 200)

        revised = self.client.put(
            "/api/datasets/{}/samples/{}/annotation".format(dataset_id, sample_id),
            json={
                "image_width": 120,
                "image_height": 80,
                "source_version": 3,
                "boxes": [{"class_id": 1, "label": "smoke", "bbox": [20, 10, 30, 20], "normalized": False}],
            },
        )
        self.assertEqual(revised.status_code, 200, revised.text)
        self.assertEqual(revised.json()["dataset"]["version"], 4)
        version_three = self.client.get("/api/datasets/{}/samples?version=3".format(dataset_id)).json()["items"][0]
        version_four = self.client.get("/api/datasets/{}/samples?version=4".format(dataset_id)).json()["items"][0]
        self.assertEqual(version_three["annotation"]["boxes"][0]["label"], "fire")
        self.assertEqual(version_four["annotation"]["boxes"][0]["label"], "smoke")

        pending_v4 = self.client.get(
            "/api/datasets/{}/samples".format(dataset_id),
            params={"version": 4, "review_status": "pending"},
        )
        self.assertEqual(pending_v4.status_code, 200, pending_v4.text)
        self.assertEqual(pending_v4.json()["total"], 1)
        self.assertEqual(
            pending_v4.json()["review_counts"],
            {"all": 1, "pending": 1, "approved": 0, "rejected": 0},
        )
        self.assertEqual(pending_v4.json()["review_filter"], "pending")

        approved = self.client.post(
            "/api/datasets/{}/reviews".format(dataset_id),
            json={
                "sample_ids": [sample_id],
                "decision": "approved",
                "note": "immutable review history regression",
                "source_version": 4,
            },
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["version"]["version"], 5)
        approved_v5 = self.client.get(
            "/api/datasets/{}/samples".format(dataset_id),
            params={"version": 5, "review_status": "approved"},
        )
        self.assertEqual(approved_v5.status_code, 200, approved_v5.text)
        self.assertEqual(approved_v5.json()["total"], 1)
        self.assertEqual(approved_v5.json()["review_counts"]["pending"], 0)
        self.assertEqual(approved_v5.json()["review_counts"]["approved"], 1)

        rejected = self.client.post(
            "/api/datasets/{}/reviews".format(dataset_id),
            json={
                "sample_ids": [sample_id],
                "decision": "rejected",
                "note": "return annotation for correction",
                "source_version": 5,
            },
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["version"]["version"], 6)
        rejected_v6 = self.client.get(
            "/api/datasets/{}/samples".format(dataset_id),
            params={"version": 6, "review_status": "rejected"},
        )
        self.assertEqual(rejected_v6.status_code, 200, rejected_v6.text)
        self.assertEqual(rejected_v6.json()["total"], 1)
        self.assertEqual(rejected_v6.json()["review_counts"]["approved"], 0)
        self.assertEqual(rejected_v6.json()["review_counts"]["rejected"], 1)

        historical_v5 = self.client.get(
            "/api/datasets/{}/samples".format(dataset_id),
            params={"version": 5, "review_status": "approved"},
        )
        historical_v4 = self.client.get(
            "/api/datasets/{}/samples".format(dataset_id),
            params={"version": 4, "review_status": "pending"},
        )
        self.assertEqual(historical_v5.json()["total"], 1)
        self.assertEqual(historical_v5.json()["items"][0]["review"]["status"], "approved")
        self.assertEqual(historical_v4.json()["total"], 1)
        self.assertEqual(historical_v4.json()["items"][0]["review"]["status"], "pending")

        invalid_filter = self.client.get(
            "/api/datasets/{}/samples".format(dataset_id),
            params={"review_status": "unknown"},
        )
        self.assertEqual(invalid_filter.status_code, 422, invalid_filter.text)

    def test_dataset_multimodal_annotation_preserves_boxes_and_rejects_stale_edits(self) -> None:
        created = self.client.post(
            "/api/datasets",
            json={"name": "内置图文标注回归", "task_type": "目标检测 / 多模态", "description": "图文与画框互不覆盖"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        dataset_id = created.json()["id"]
        image = np.full((80, 120, 3), 180, dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        imported = self.client.post(
            "/api/datasets/{}/import-files".format(dataset_id),
            data={"split": "train", "allow_unlabeled": "true"},
            files=[("images", ("multimodal.jpg", encoded.tobytes(), "image/jpeg"))],
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        sample_id = self.client.get("/api/datasets/{}/samples?version=2".format(dataset_id)).json()["items"][0]["id"]

        multimodal = self.client.put(
            "/api/datasets/{}/samples/{}/annotation".format(dataset_id, sample_id),
            json={
                "image_width": 120, "image_height": 80, "source_version": 2,
                "prompt": "判断图中是否存在火焰，仅返回JSON。",
                "response": {"fire": False, "smoke": False, "risk_level": "none", "description": "未见火情"},
            },
        )
        self.assertEqual(multimodal.status_code, 200, multimodal.text)
        self.assertEqual(multimodal.json()["dataset"]["version"], 3)
        version_three = self.client.get("/api/datasets/{}/samples?version=3".format(dataset_id)).json()["items"][0]
        self.assertEqual(version_three["annotation"]["prompt"], "判断图中是否存在火焰，仅返回JSON。")
        self.assertEqual(json.loads(version_three["annotation"]["response"])["fire"], False)
        self.assertEqual(version_three["annotation"]["boxes"], [])

        boxed = self.client.put(
            "/api/datasets/{}/samples/{}/annotation".format(dataset_id, sample_id),
            json={
                "image_width": 120, "image_height": 80, "source_version": 3,
                "boxes": [{"class_id": 0, "label": "fire", "bbox": [12, 8, 48, 32], "normalized": False}],
            },
        )
        self.assertEqual(boxed.status_code, 200, boxed.text)
        version_four = self.client.get("/api/datasets/{}/samples?version=4".format(dataset_id)).json()["items"][0]
        self.assertEqual(version_four["annotation"]["boxes"][0]["label"], "fire")
        self.assertEqual(version_four["annotation"]["prompt"], version_three["annotation"]["prompt"])
        self.assertEqual(json.loads(version_four["annotation"]["response"])["risk_level"], "none")

        revised_text = self.client.put(
            "/api/datasets/{}/samples/{}/annotation".format(dataset_id, sample_id),
            json={
                "image_width": 120, "image_height": 80, "source_version": 4,
                "prompt": "判断火焰和烟雾，返回结构化JSON。",
                "response": {"fire": True, "smoke": False, "risk_level": "high", "description": "存在明火"},
            },
        )
        self.assertEqual(revised_text.status_code, 200, revised_text.text)
        version_five = self.client.get("/api/datasets/{}/samples?version=5".format(dataset_id)).json()["items"][0]
        self.assertEqual(version_five["annotation"]["boxes"][0]["label"], "fire")
        self.assertEqual(json.loads(version_five["annotation"]["response"])["fire"], True)

        stale = self.client.put(
            "/api/datasets/{}/samples/{}/annotation".format(dataset_id, sample_id),
            json={"image_width": 120, "image_height": 80, "source_version": 4, "boxes": []},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertIn("已有新版本", stale.json()["detail"])

    def test_model_family_versions_card_lifecycle_and_soft_delete(self) -> None:
        class LifecycleInferenceHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/infer" or not payload.get("image_base64"):
                    self.send_response(422)
                    self.end_headers()
                    return
                response = json.dumps({
                    "detections": [{"class_id": 0, "label": "road_event", "confidence": 0.99, "bbox": [48, 29, 64, 38]}]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: object) -> None:
                return

        inference_server = ThreadingHTTPServer(("127.0.0.1", 0), LifecycleInferenceHandler)
        inference_thread = threading.Thread(target=inference_server.serve_forever, daemon=True)
        inference_thread.start()
        self.addCleanup(inference_thread.join, 2)
        self.addCleanup(inference_server.server_close)
        self.addCleanup(inference_server.shutdown)
        runtime = {
            "executor": "http_json",
            "endpoint": "http://127.0.0.1:{}/infer".format(inference_server.server_address[1]),
            "timeout_seconds": 5,
        }
        dataset = self.client.post("/api/datasets", json={"name": "道路事件生产门禁集", "task_type": "目标检测"})
        self.assertEqual(dataset.status_code, 201, dataset.text)
        image = np.full((96, 160, 3), 60, dtype=np.uint8)
        cv2.rectangle(image, (48, 29), (112, 67), (255, 255, 255), 2)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w") as archive:
            for index in range(50):
                archive.writestr("images/test/road-{:03d}.jpg".format(index), encoded.tobytes())
                archive.writestr("labels/test/road-{:03d}.txt".format(index), "0 0.5 0.5 0.4 0.4")
        imported = self.import_archive(dataset.json()["id"], "road-production-gate.zip", archive_buffer.getvalue(), ["road_event"])
        self.assertEqual(imported.status_code, 200, imported.text)
        pending_preflight = self.client.get("/api/datasets/{}/preflight".format(dataset.json()["id"]))
        self.assertEqual(pending_preflight.status_code, 200, pending_preflight.text)
        self.assertEqual(pending_preflight.json()["approved_review_count"], 0)
        self.assertEqual(pending_preflight.json()["production_evaluation_eligible_count"], 0)
        samples = self.client.get(
            "/api/datasets/{}/samples".format(dataset.json()["id"]), params={"page_size": 200},
        ).json()
        reviewed = self.client.post(
            "/api/datasets/{}/reviews".format(dataset.json()["id"]),
            json={
                "sample_ids": [item["id"] for item in samples["items"]],
                "decision": "approved",
                "note": "生产门禁回归人工复核",
                "source_version": samples["version"],
            },
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["reviewed_count"], 50)
        reviewed_preflight = self.client.get("/api/datasets/{}/preflight".format(dataset.json()["id"]))
        self.assertEqual(reviewed_preflight.status_code, 200, reviewed_preflight.text)
        self.assertEqual(reviewed_preflight.json()["approved_review_count"], 50)
        self.assertEqual(reviewed_preflight.json()["production_evaluation_eligible_count"], 50)
        self.assertTrue(reviewed_preflight.json()["can_production_evaluate"])

        family = self.client.post(
            "/api/model-families",
            json={"name": "RoadEvent-YOLO", "type": "目标检测", "owner": "算法研发部", "description": "道路事件检测", "tags": ["道路", "CV"]},
        )
        self.assertEqual(family.status_code, 201, family.text)
        family_id = family.json()["id"]
        version = self.client.post(
            "/api/model-families/{}/versions".format(family_id),
            json={
                "version": "v1.0.0",
                "format": "ONNX",
                "artifact_uri": "models://road-event/v1.0.0/model.onnx",
                "model_card": {"intended_use": "道路事件检测", "limitations": "夜间逆光需复测", "license": "内部"},
                "input_schema": {"type": "image", "shape": [1, 3, 640, 640]},
                "output_schema": {"type": "detections"},
                "runtime": {**runtime, "device": "GPU", "precision": "FP16"},
                "lineage": {"dataset_version": "DS-0198:v12", "git_commit": "abc123"},
            },
        )
        self.assertEqual(version.status_code, 201, version.text)
        model_id = version.json()["id"]
        self.assertEqual(version.json()["family_id"], family_id)
        self.assertEqual(version.json()["input_schema"]["shape"], [1, 3, 640, 640])
        duplicate = self.client.post(
            "/api/model-families/{}/versions".format(family_id),
            json={"version": "v1.0.0", "format": "ONNX"},
        )
        self.assertEqual(duplicate.status_code, 409)

        changed = self.client.post("/api/models/{}/actions".format(model_id), json={"action": "submit_evaluation"})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["status"], "待评测")
        production_evaluation = self.client.post(
            "/api/evaluations",
            json={
                "name": "道路事件 v1.0.0 生产门禁",
                "model_id": model_id,
                "dataset_id": dataset.json()["id"],
                "type": "综合评测",
                "max_samples": 50,
                "gate_profile": "production",
            },
        )
        self.assertEqual(production_evaluation.status_code, 201, production_evaluation.text)
        self.assertEqual(production_evaluation.json()["status"], "通过", production_evaluation.text)
        self.assertTrue(production_evaluation.json()["report"]["gate_summary"]["release_eligible"])
        requested = self.client.post(
            "/api/models/{}/actions".format(model_id),
            json={"action": "submit_approval", "note": "道路事件模型生产发布", "evaluation_id": production_evaluation.json()["id"]},
            headers={"X-User-Id": "USR-002"},
        )
        self.assertEqual(requested.status_code, 200, requested.text)
        self.assertEqual(requested.json()["status"], "待审批")
        approval = self.client.get("/api/release-approvals", params={"entity_id": model_id}).json()["items"][0]
        self.assertEqual(approval["requested_by_id"], "USR-002")
        self.assertEqual(approval["status"], "待审批")
        self_review = self.client.post(
            "/api/release-approvals/{}/decision".format(approval["id"]),
            json={"decision": "approve", "note": "本人审批"},
            headers={"X-User-Id": "USR-002"},
        )
        self.assertEqual(self_review.status_code, 403)
        approved = self.client.post(
            "/api/release-approvals/{}/decision".format(approval["id"]),
            json={"decision": "approve", "note": "模型卡、评测与产物均满足生产要求"},
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["status"], "已通过")
        self.assertEqual(approved.json()["reviewer_id"], "USR-001")
        published_model = next(item for item in self.client.get("/api/models").json()["items"] if item["id"] == model_id)
        self.assertEqual(published_model["status"], "已发布")

        second_version = self.client.post(
            "/api/model-families/{}/versions".format(family_id),
            json={
                "version": "v1.1.0", "format": "HTTP", "artifact_uri": "remote://road-event/v1.1.0",
                "model_card": {"intended_use": "道路事件检测", "limitations": "夜间逆光需复测"},
                "output_schema": {"type": "detections"}, "runtime": runtime,
                "lineage": {"parent_model_version": model_id},
            },
        )
        self.assertEqual(second_version.status_code, 201, second_version.text)
        second_id = second_version.json()["id"]
        self.client.post("/api/models/{}/actions".format(second_id), json={"action": "submit_evaluation"})
        second_evaluation = self.client.post(
            "/api/evaluations",
            json={
                "name": "道路事件 v1.1.0 生产门禁", "model_id": second_id,
                "dataset_id": dataset.json()["id"], "type": "综合评测",
                "max_samples": 50, "gate_profile": "production",
            },
        )
        self.assertEqual(second_evaluation.status_code, 201, second_evaluation.text)
        self.assertEqual(second_evaluation.json()["status"], "通过", second_evaluation.text)
        self.client.post(
            "/api/models/{}/actions".format(second_id),
            json={"action": "submit_approval", "note": "申请发布", "evaluation_id": second_evaluation.json()["id"]},
            headers={"X-User-Id": "USR-002"},
        )
        second_approval = self.client.get("/api/release-approvals", params={"entity_id": second_id}).json()["items"][0]
        rejected = self.client.post("/api/release-approvals/{}/decision".format(second_approval["id"]), json={"decision": "reject", "note": "缺少夜间回放报告"})
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["status"], "已驳回")
        self.assertEqual(rejected.json()["entity_status"], "评测通过")
        versions = self.client.get("/api/model-families/{}/versions".format(family_id)).json()
        self.assertEqual(versions["total"], 2)
        protected = self.client.delete("/api/models/{}".format(second_id))
        self.assertEqual(protected.status_code, 409, protected.text)
        protected_evaluation = self.client.delete("/api/evaluations/{}".format(second_evaluation.json()["id"]))
        self.assertEqual(protected_evaluation.status_code, 409, protected_evaluation.text)
        third_version = self.client.post(
            "/api/model-families/{}/versions".format(family_id),
            json={"version": "v1.2.0-draft", "format": "ONNX", "lineage": {"parent_model_version": second_id}},
        )
        self.assertEqual(third_version.status_code, 201, third_version.text)
        deleted = self.client.delete("/api/models/{}".format(third_version.json()["id"]))
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.client.get("/api/model-families/{}/versions".format(family_id)).json()["total"], 2)
        blocked_delete = self.client.delete("/api/models/{}".format(model_id))
        self.assertEqual(blocked_delete.status_code, 409)

    def test_model_workflow_and_event_lifecycle(self) -> None:
        self.create_active_on_call_shift()
        model = self.client.post("/api/models", json={"name": "TestDetector", "type": "目标检测", "version": "v1.0.0", "format": "ONNX"})
        self.assertEqual(model.status_code, 201, model.text)
        workflow = self.client.get("/api/workflows/WF-0001").json()
        saved = self.client.put("/api/workflows/WF-0001", json={"name": workflow["name"] + " 回归版本", "definition": workflow["definition"]})
        self.assertEqual(saved.status_code, 200)
        self.assertTrue(saved.json()["changed"])
        published = self.client.post("/api/workflows/WF-0001/publish")
        self.assertEqual(published.status_code, 200)
        run = self.client.post("/api/workflows/WF-0001/runs")
        self.assertEqual(run.status_code, 201)
        event = self.client.post(
            "/api/events/EV-260718-1038/transition",
            json={"action": "confirm_and_dispatch", "assignee_user_id": "USR-003", "note": "单元测试"},
        )
        self.assertEqual(event.status_code, 200, event.text)
        self.assertEqual(event.json()["state"], "待接单")
        self.assertTrue(event.json()["work_order_id"].startswith("WO-"))
        self.assertTrue(event.json()["acceptance_deadline_at"])
        self.assertIsNone(event.json()["resolution_deadline_at"])
        accepted = self.client.post(
            "/api/events/EV-260718-1038/transition",
            headers={"X-User-Id": "USR-003"},
            json={"action": "accept", "note": "确认接单并开始处置"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["state"], "处置中")
        self.assertTrue(accepted.json()["accepted_at"])
        self.assertTrue(accepted.json()["resolution_deadline_at"])
        audit = self.client.get("/api/audit-logs").json()
        self.assertGreater(audit["total"], 0)

    def test_workflow_validation_immutable_versions_rollback_and_node_trace(self) -> None:
        invalid_definition = {
            "nodes": [
                {"id": "source", "data": {"title": "视频源", "kind": "source", "meta": "CAM-10023"}},
                {"id": "event", "data": {"title": "事件输出", "kind": "output", "meta": "统一事件"}},
            ],
            "edges": [],
        }
        saved_invalid = self.client.put(
            "/api/workflows/WF-0001",
            json={"name": "校验测试流程", "definition": invalid_definition},
        )
        self.assertEqual(saved_invalid.status_code, 200, saved_invalid.text)
        self.assertFalse(saved_invalid.json()["validation"]["valid"])
        validation = self.client.post("/api/workflows/WF-0001/validate")
        self.assertEqual(validation.status_code, 200, validation.text)
        self.assertIn("NO_EDGES", {item["code"] for item in validation.json()["errors"]})
        rejected_publish = self.client.post("/api/workflows/WF-0001/publish")
        self.assertEqual(rejected_publish.status_code, 409)

        condition_definition = {
            "nodes": [
                {"id": "source", "data": {"title": "检测结果", "kind": "source", "meta": "CAM-10023", "outputType": "Detection[]"}},
                {"id": "threshold", "data": {"title": "阈值判断", "kind": "logic", "meta": "置信度 0.4", "inputType": "Detection[]", "outputType": "Detection[]", "config": {"operation": "threshold", "confidence": 0.4}}},
                {"id": "alarm", "data": {"title": "生成告警", "kind": "output", "meta": "满足分支", "inputType": "Detection[]", "outputType": "Event"}},
                {"id": "ignore", "data": {"title": "记录未命中", "kind": "output", "meta": "不满足分支", "inputType": "Detection[]", "outputType": "JSON"}},
            ],
            "edges": [
                {"id": "source-threshold", "source": "source", "target": "threshold", "data": {"dataType": "Detection[]"}},
                {"id": "threshold-alarm", "source": "threshold", "sourceHandle": "true", "target": "alarm", "data": {"dataType": "Detection[]"}},
            ],
        }
        branch_validation = self.client.put(
            "/api/workflows/WF-0001",
            json={"name": "条件分支校验", "definition": condition_definition},
        ).json()["validation"]
        self.assertIn("MISSING_FALSE_BRANCH", {item["code"] for item in branch_validation["errors"]})
        self.assertEqual(branch_validation["branch_coverage"]["coverage_rate"], 0.5)
        condition_definition["edges"].append(
            {"id": "threshold-ignore", "source": "threshold", "sourceHandle": "false", "target": "ignore", "data": {"dataType": "Detection[]"}}
        )
        branch_validation = self.client.put(
            "/api/workflows/WF-0001",
            json={"name": "条件分支校验", "definition": condition_definition},
        ).json()["validation"]
        self.assertTrue(branch_validation["valid"], branch_validation)
        self.assertEqual(branch_validation["branch_coverage"]["fully_connected"], 1)

        valid_definition = {
            "nodes": [
                {"id": "source", "data": {"title": "视频源", "kind": "source", "meta": "CAM-10023", "outputType": "Frame"}},
                {"id": "event", "data": {"title": "事件输出", "kind": "output", "meta": "统一事件", "inputType": "Frame", "outputType": "Event"}},
            ],
            "edges": [{"id": "source-event", "source": "source", "target": "event", "data": {"dataType": "Frame"}}],
        }
        self.client.put("/api/workflows/WF-0001", json={"name": "校验测试流程", "definition": valid_definition})
        first_publish = self.client.post("/api/workflows/WF-0001/publish")
        self.assertEqual(first_publish.status_code, 200, first_publish.text)
        first_version = first_publish.json()["published_version"]
        versions = self.client.get("/api/workflows/WF-0001/versions").json()
        self.assertEqual(versions["items"][0]["version"], first_version)
        self.assertTrue(versions["items"][0]["validation"]["valid"])

        run = self.client.post(
            "/api/workflows/WF-0001/runs",
            json={"mode": "dry_run", "input": {"frame_count": 42, "candidate_events": 2}},
        )
        self.assertEqual(run.status_code, 201, run.text)
        self.assertEqual(run.json()["processed_frames"], 42)
        self.assertTrue(run.json()["summary"]["trace_complete"])
        node_trace = self.client.get(
            "/api/workflows/WF-0001/runs/{}/nodes".format(run.json()["id"])
        )
        self.assertEqual(node_trace.status_code, 200, node_trace.text)
        self.assertEqual(node_trace.json()["total"], 2)
        self.assertEqual([item["node_id"] for item in node_trace.json()["items"]], ["source", "event"])

        created_case = self.client.post(
            "/api/workflows/WF-0001/test-cases",
            json={
                "name": "固定录像回归",
                "mode": "replay",
                "input": {"camera_id": "CAM-10023", "observation_seconds": 12, "persist_events": False},
                "expected": {"require_success": True, "min_candidate_events": 1},
            },
        )
        self.assertEqual(created_case.status_code, 201, created_case.text)
        case_id = created_case.json()["id"]
        listed_cases = self.client.get("/api/workflows/WF-0001/test-cases").json()
        self.assertEqual(listed_cases["total"], 1)
        self.assertEqual(listed_cases["items"][0]["input"]["observation_seconds"], 12)
        updated_case = self.client.put(
            "/api/workflows/WF-0001/test-cases/{}".format(case_id),
            json={
                "name": "固定控制面回归",
                "mode": "dry_run",
                "input": {"frame_count": 80, "candidate_events": 0},
                "expected": {"require_success": True, "min_candidate_events": 0},
            },
        )
        self.assertEqual(updated_case.status_code, 200, updated_case.text)
        self.assertEqual(updated_case.json()["input"]["frame_count"], 80)
        deleted_case = self.client.delete("/api/workflows/WF-0001/test-cases/{}".format(case_id))
        self.assertEqual(deleted_case.status_code, 200, deleted_case.text)

        changed_definition = dict(valid_definition)
        changed_definition["nodes"] = [dict(item) for item in valid_definition["nodes"]]
        changed_definition["nodes"][1] = {
            **changed_definition["nodes"][1],
            "data": {**changed_definition["nodes"][1]["data"], "meta": "统一事件 v2"},
        }
        self.client.put("/api/workflows/WF-0001", json={"definition": changed_definition})
        second_publish = self.client.post("/api/workflows/WF-0001/publish").json()["published_version"]
        rollback = self.client.post("/api/workflows/WF-0001/rollback", json={"version": first_version})
        self.assertEqual(rollback.status_code, 200, rollback.text)
        self.assertGreater(rollback.json()["published_version"], second_publish)
        self.assertEqual(rollback.json()["rolled_back_from"], first_version)

    def test_real_dataset_evaluation_ab_metrics_and_release_gates(self) -> None:
        class EvaluationHandler(BaseHTTPRequestHandler):
            calls = 0

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/infer" or not payload.get("image_base64"):
                    self.send_response(422)
                    self.end_headers()
                    return
                EvaluationHandler.calls += 1
                detections = [] if "弱基线" in str(payload.get("model", "")) else [
                    {"class_id": 0, "label": "smoke", "confidence": 0.97, "bbox": [48, 29, 64, 38]}
                ]
                response = json.dumps({"detections": detections}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), EvaluationHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            dataset = self.client.post("/api/datasets", json={"name": "真实评测集", "task_type": "目标检测"})
            self.assertEqual(dataset.status_code, 201, dataset.text)
            image = np.full((96, 160, 3), 60, dtype=np.uint8)
            cv2.rectangle(image, (48, 29), (112, 67), (255, 255, 255), 2)
            ok, encoded = cv2.imencode(".jpg", image)
            self.assertTrue(ok)
            archive_buffer = io.BytesIO()
            with zipfile.ZipFile(archive_buffer, "w") as archive:
                archive.writestr("images/test/smoke.jpg", encoded.tobytes())
                archive.writestr("labels/test/smoke.txt", "0 0.5 0.5 0.4 0.4")
            imported = self.import_archive(dataset.json()["id"], "evaluation.zip", archive_buffer.getvalue(), ["smoke"])
            self.assertEqual(imported.status_code, 200, imported.text)
            runtime = {"executor": "http_json", "endpoint": "http://127.0.0.1:{}/infer".format(server.server_address[1]), "timeout_seconds": 5}
            card = {"intended_use": "烟火检测", "limitations": "仅用于测试场景"}
            primary = self.client.post(
                "/api/models",
                json={"name": "真实评测主模型", "type": "目标检测", "version": "v1", "format": "HTTP", "status": "待评测", "artifact_uri": "remote://evaluation-primary", "runtime": runtime, "model_card": card},
            )
            baseline = self.client.post(
                "/api/models",
                json={"name": "弱基线模型", "type": "目标检测", "version": "v1", "format": "HTTP", "status": "待评测", "artifact_uri": "remote://evaluation-baseline", "runtime": runtime, "model_card": card},
            )
            self.assertEqual(primary.status_code, 201, primary.text)
            self.assertEqual(baseline.status_code, 201, baseline.text)
            evaluation = self.client.post(
                "/api/evaluations",
                json={
                    "name": "主模型与弱基线真实对比",
                    "model_id": primary.json()["id"],
                    "baseline_model_id": baseline.json()["id"],
                    "dataset_id": dataset.json()["id"],
                    "type": "综合评测",
                    "max_samples": 10,
                    "gate_profile": "exploratory",
                    "gates": {"min_samples": 1, "min_success_rate": 1, "max_p95_latency_ms": 5000, "min_precision": 0.9, "min_recall": 0.9},
                },
            )
            self.assertEqual(evaluation.status_code, 201, evaluation.text)
            payload = evaluation.json()
            self.assertEqual(payload["status"], "通过", payload)
            self.assertGreater(payload["score"], 95)
            self.assertEqual(payload["data_size"], "1 帧")
            report = payload["report"]
            self.assertEqual(report["execution_mode"], "real_inference")
            self.assertEqual(report["primary"]["metrics"]["precision"], 1)
            self.assertEqual(report["primary"]["metrics"]["recall"], 1)
            self.assertEqual(report["primary"]["metrics"]["labeled_inputs"], 1)
            self.assertEqual(report["baseline"]["metrics"]["recall"], 0)
            self.assertEqual(report["comparison"]["deltas"]["f1"], 1)
            self.assertTrue(report["gate_summary"]["required_passed"])
            self.assertFalse(report["gate_summary"]["release_eligible"])
            self.assertEqual(report["gate_summary"]["passed"], 6)
            preview = report["primary"]["previews"][0]
            self.assertTrue(preview["input_image_uri"])
            self.assertTrue(preview["annotated_image_uri"])
            self.assertEqual(len(preview["detections"]), 1)
            preview_image = self.client.get(preview["annotated_image_uri"])
            self.assertEqual(preview_image.status_code, 200, preview_image.text)
            self.assertEqual(preview_image.headers["content-type"], "image/jpeg")
            self.assertEqual(EvaluationHandler.calls, 2)
            detail = self.client.get("/api/evaluations/{}".format(payload["id"]))
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["report"]["bindings"]["dataset_id"], dataset.json()["id"])
            samples = self.client.get("/api/evaluations/{}/samples".format(payload["id"]), params={"page": 1, "page_size": 1})
            self.assertEqual(samples.status_code, 200, samples.text)
            self.assertEqual(samples.json()["total"], 1)
            self.assertEqual(samples.json()["pages"], 1)
            self.assertEqual(samples.json()["summary"]["true_positives"], 1)
            self.assertEqual(samples.json()["items"][0]["true_positives"], 1)
            self.assertEqual(samples.json()["items"][0]["false_positives"], 0)
            self.assertTrue(samples.json()["items"][0]["input_image_uri"])
            self.assertTrue(samples.json()["items"][0]["annotated_image_uri"])
            self.assertEqual(samples.json()["artifact_available_total"], 1)
            self.assertEqual(len(samples.json()["items"][0]["detections"]), 1)
            queued = self.client.post(
                "/api/evaluations",
                json={
                    "name": "后台任务式真实评测", "model_id": primary.json()["id"],
                    "dataset_id": dataset.json()["id"], "type": "性能评测", "max_samples": 1,
                    "task_mode": True, "gate_profile": "exploratory", "gates": {"min_samples": 1, "min_success_rate": 1, "max_p95_latency_ms": 5000},
                },
            )
            self.assertEqual(queued.status_code, 201, queued.text)
            self.assertEqual(queued.json()["status"], "排队中")
            self.assertEqual(queued.json()["progress"], 0)
            started = self.client.post("/api/evaluations/{}/actions".format(queued.json()["id"]), json={"action": "start"})
            self.assertEqual(started.status_code, 200, started.text)
            self.assertEqual(started.json()["status"], "运行中")
            task_result = started.json()
            for _ in range(100):
                task_result = self.client.get("/api/evaluations/{}".format(queued.json()["id"])).json()
                if task_result["status"] not in {"排队中", "运行中"}:
                    break
                time.sleep(0.02)
            self.assertEqual(task_result["status"], "通过", task_result)
            self.assertEqual(task_result["progress"], 100)
            self.assertTrue(task_result["started_at"])
            self.assertTrue(task_result["completed_at"])
            promoted = self.client.get("/api/models/{}".format(primary.json()["id"]))
            self.assertEqual(promoted.json()["status"], "待评测")
            deleted_evaluation = self.client.delete("/api/evaluations/{}".format(payload["id"]))
            self.assertEqual(deleted_evaluation.status_code, 200, deleted_evaluation.text)
            self.assertEqual(self.client.get("/api/evaluations/{}".format(payload["id"])).status_code, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_evaluation_failure_samples_feedback_creates_one_locked_dataset_version(self) -> None:
        target = self.client.post(
            "/api/datasets",
            json={"name": "评测难例回流集", "task_type": "目标检测", "labels": {"fire": 0}},
        )
        self.assertEqual(target.status_code, 201, target.text)
        target_id = target.json()["id"]
        evaluation_id = "EVAL-FEEDBACK-01"
        artifact_root = Path(self.client.app.state.storage_root) / "evaluation_artifacts" / evaluation_id
        artifact_root.mkdir(parents=True, exist_ok=True)
        image = np.full((80, 120, 3), 75, dtype=np.uint8)
        cv2.rectangle(image, (30, 18), (82, 66), (255, 255, 255), 2)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        source_path = artifact_root / "input-000.jpg"
        source_path.write_bytes(encoded.tobytes())
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        config = {"model_id": "MODEL-0244", "dataset_id": "DS-INDEPENDENT-BENCHMARK", "prompt": "识别火焰"}
        report = {"bindings": config, "executed_at": timestamp}
        ground_truth = [{"class_id": 0, "label": "fire", "bbox": [30, 18, 52, 48]}]
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO evaluations
                   (id,project_id,name,model_version,type,data_size,score,status,data_origin,report_json,progress,phase,error,config_json,
                    created_by,started_at,completed_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (evaluation_id, DEFAULT_PROJECT_ID, "失败样本回流回归", "FireModel v1", "综合评测", "2 帧", 40, "未通过", "real",
                 json.dumps(report, ensure_ascii=False), 100, "报告已生成", "", json.dumps(config, ensure_ascii=False),
                 "平台管理员", timestamp, timestamp, timestamp, timestamp),
            )
            for index, (false_positive, false_negative) in enumerate(((0, 1), (1, 0))):
                conn.execute(
                    """INSERT INTO evaluation_samples
                       (id,project_id,evaluation_id,model_role,sequence,input_id,timestamp_ms,status,latency_ms,
                        true_positives,false_positives,false_negatives,true_negatives,detections_json,ground_truth_json,
                        semantic_ground_truth_json,semantic_json,result_json,input_image_uri,annotated_image_uri,error,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("EVS-FEEDBACK-0{}".format(index + 1), DEFAULT_PROJECT_ID, evaluation_id, "primary", index,
                     "frame-{}".format(index + 1), index * 1000, "completed", 32.5, 0, false_positive, false_negative, 0,
                     "[]", json.dumps(ground_truth if false_negative else [], ensure_ascii=False), "null", "{}",
                     json.dumps({"detections": []}, ensure_ascii=False),
                     "/api/evaluations/{}/artifacts/input-000.jpg".format(evaluation_id), "", "", timestamp),
                )

        feedback = self.client.post(
            "/api/evaluations/{}/samples/feedback".format(evaluation_id),
            json={
                "sample_ids": ["EVS-FEEDBACK-01", "EVS-FEEDBACK-02"],
                "dataset_id": target_id,
                "note": "漏报与误报进入难例复核",
            },
        )
        self.assertEqual(feedback.status_code, 200, feedback.text)
        feedback_payload = feedback.json()
        self.assertEqual(feedback_payload["dataset_version"], 2)
        self.assertEqual(feedback_payload["created_count"], 1)
        self.assertEqual(feedback_payload["duplicate_count"], 1)
        self.assertEqual(feedback_payload["already_feedback_count"], 0)
        self.assertEqual(feedback_payload["dataset"]["status"], "待质检")
        versions = self.client.get("/api/datasets/{}/versions".format(target_id)).json()["items"]
        self.assertEqual(versions[0]["version"], 2)
        self.assertTrue(versions[0]["locked"])
        self.assertEqual(versions[0]["manifest"]["added_samples"], 1)
        samples = self.client.get("/api/datasets/{}/samples".format(target_id)).json()
        self.assertEqual(samples["total"], 1)
        self.assertEqual(samples["items"][0]["annotation"]["boxes"][0]["label"], "fire")
        returned_image = self.client.get(samples["items"][0]["content_uri"])
        self.assertEqual(returned_image.status_code, 200, returned_image.text)
        self.assertEqual(hashlib.sha256(returned_image.content).hexdigest(), hashlib.sha256(source_path.read_bytes()).hexdigest())
        failed_page = self.client.get(
            "/api/evaluations/{}/samples".format(evaluation_id),
            params={"failure_only": "true", "page_size": 10},
        ).json()
        self.assertEqual(failed_page["failure_total"], 2)
        self.assertEqual(failed_page["feedback_total"], 2)
        self.assertEqual(len({item["feedback_sample_id"] for item in failed_page["items"]}), 1)

        repeated = self.client.post(
            "/api/evaluations/{}/samples/feedback".format(evaluation_id),
            json={"sample_ids": ["EVS-FEEDBACK-01", "EVS-FEEDBACK-02"], "dataset_id": target_id},
        )
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["created_count"], 0)
        self.assertEqual(repeated.json()["already_feedback_count"], 2)
        self.assertEqual(repeated.json()["dataset_version"], 2)
        retry = self.client.post("/api/evaluations/{}/actions".format(evaluation_id), json={"action": "retry"})
        self.assertEqual(retry.status_code, 409, retry.text)
        deleted = self.client.delete("/api/evaluations/{}".format(evaluation_id))
        self.assertEqual(deleted.status_code, 409, deleted.text)
        target_deleted = self.client.delete("/api/datasets/{}".format(target_id))
        self.assertEqual(target_deleted.status_code, 409, target_deleted.text)

    def test_label_studio_annotation_task_sync_and_dataset_return(self) -> None:
        class LabelStudioHandler(BaseHTTPRequestHandler):
            imported_tasks = []
            updated_project = {}
            deleted_projects = []

            def do_POST(self) -> None:
                if self.headers.get("Authorization") != "Token label-token":
                    self.send_response(401)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/api/projects":
                    self.assert_project(payload)
                    response = {"id": 77, "title": payload["title"]}
                elif self.path == "/api/projects/77/import":
                    LabelStudioHandler.imported_tasks = payload
                    response = [1001]
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                encoded = json.dumps(response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_PATCH(self) -> None:
                if self.headers.get("Authorization") != "Token label-token" or self.path != "/api/projects/77":
                    self.send_response(401)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                LabelStudioHandler.updated_project = json.loads(self.rfile.read(length).decode("utf-8"))
                encoded = json.dumps({"id": 77, **LabelStudioHandler.updated_project}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_DELETE(self) -> None:
                if self.headers.get("Authorization") != "Token label-token" or self.path != "/api/projects/77":
                    self.send_response(401)
                    self.end_headers()
                    return
                LabelStudioHandler.deleted_projects.append("77")
                self.send_response(204)
                self.end_headers()

            def assert_project(self, payload: object) -> None:
                if not isinstance(payload, dict) or "RectangleLabels" not in str(payload.get("label_config", "")):
                    raise AssertionError("invalid Label Studio project payload")

            def do_GET(self) -> None:
                if self.headers.get("Authorization") != "Token label-token":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/api/projects/77":
                    response = {"id": 77, "task_number": 1, "finished_task_number": 1}
                elif self.path == "/api/projects/77/export?exportType=JSON":
                    task = LabelStudioHandler.imported_tasks[0]
                    response = [{
                        **task,
                        "annotations": [{"result": [{"type": "rectanglelabels", "value": {"x": 10, "y": 12, "width": 30, "height": 25, "rectanglelabels": ["smoke"]}}]}],
                    }]
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                encoded = json.dumps(response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), LabelStudioHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            dataset = self.client.post("/api/datasets", json={"name": "标注回流集", "task_type": "目标检测", "labels": {"smoke": 0}})
            self.assertEqual(dataset.status_code, 201, dataset.text)
            image = np.full((80, 120, 3), 85, dtype=np.uint8)
            ok, encoded_image = cv2.imencode(".jpg", image)
            self.assertTrue(ok)
            archive_buffer = io.BytesIO()
            with zipfile.ZipFile(archive_buffer, "w") as archive:
                archive.writestr("images/train/input.jpg", encoded_image.tobytes())
            imported = self.import_archive(dataset.json()["id"], "annotation.zip", archive_buffer.getvalue(), [])
            self.assertEqual(imported.status_code, 200, imported.text)
            secret = self.client.post("/api/secrets", json={"namespace": "annotation", "name": "label-studio", "value": "label-token"})
            self.assertEqual(secret.status_code, 201, secret.text)
            integration = self.client.post("/api/integrations", json={
                "name": "本地 Label Studio", "kind": "标注服务", "provider": "Label Studio",
                "endpoint": "http://127.0.0.1:{}".format(server.server_address[1]), "secret_ref": secret.json()["ref"],
                "config": {"public_base_url": "http://cvops.internal"},
            })
            self.assertEqual(integration.status_code, 201, integration.text)
            task = self.client.post("/api/annotation-tasks", json={
                "dataset_id": dataset.json()["id"], "integration_id": integration.json()["id"],
                "name": "烟火样本精标", "labels": ["smoke"], "sample_limit": 10,
            })
            self.assertEqual(task.status_code, 201, task.text)
            self.assertEqual(task.json()["external_id"], "77")
            self.assertEqual(task.json()["item_count"], 1)
            self.assertIn("cvops.internal/api/datasets", LabelStudioHandler.imported_tasks[0]["data"]["image"])
            updated = self.client.patch("/api/annotation-tasks/{}".format(task.json()["id"]), json={
                "name": "烟火样本精标 v2", "instructions": "统一框选可见烟雾边界",
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(updated.json()["name"], "烟火样本精标 v2")
            self.assertEqual(updated.json()["config"]["instructions"], "统一框选可见烟雾边界")
            self.assertEqual(LabelStudioHandler.updated_project["title"], "烟火样本精标 v2")
            synced = self.client.post("/api/annotation-tasks/{}/sync".format(task.json()["id"]), json={"import_annotations": True})
            self.assertEqual(synced.status_code, 200, synced.text)
            self.assertEqual(synced.json()["status"], "已回流")
            self.assertEqual(synced.json()["imported_annotations"], 1)
            self.assertEqual(synced.json()["dataset_version"], 3)
            samples = self.client.get("/api/datasets/{}/samples".format(dataset.json()["id"])).json()
            self.assertTrue(samples["items"][0]["label_uri"])
            self.assertEqual(samples["items"][0]["annotation"]["format"], "json")
            self.assertEqual(samples["items"][0]["annotation"]["boxes"][0]["label"], "smoke")
            label_file = self.client.get(samples["items"][0]["label_content_uri"])
            self.assertEqual(label_file.status_code, 200, label_file.text)
            versions = self.client.get("/api/datasets/{}/versions".format(dataset.json()["id"])).json()
            self.assertEqual(versions["items"][0]["lineage"]["annotation_task_id"], task.json()["id"])
            listed = self.client.get("/api/annotation-tasks", params={"dataset_id": dataset.json()["id"]}).json()
            self.assertEqual(listed["total"], 1)
            self.assertEqual(listed["items"][0]["integration_name"], "本地 Label Studio")
            self.assertEqual(self.client.post("/api/annotation-tasks/{}/cancel".format(task.json()["id"])).status_code, 409)
            self.assertEqual(self.client.delete("/api/annotation-tasks/{}".format(task.json()["id"])).status_code, 409)

            removable = self.client.post("/api/annotation-tasks", json={
                "dataset_id": dataset.json()["id"], "integration_id": integration.json()["id"],
                "name": "可取消标注任务", "labels": ["smoke"], "sample_limit": 10,
            })
            self.assertEqual(removable.status_code, 201, removable.text)
            cancelled = self.client.post("/api/annotation-tasks/{}/cancel".format(removable.json()["id"]))
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            self.assertEqual(cancelled.json()["status"], "已取消")
            self.assertEqual(cancelled.json()["remote_url"], "")
            self.assertIn("77", LabelStudioHandler.deleted_projects)
            deleted = self.client.delete("/api/annotation-tasks/{}".format(removable.json()["id"]))
            self.assertEqual(deleted.status_code, 204, deleted.text)
            self.assertEqual(self.client.get("/api/annotation-tasks/{}".format(removable.json()["id"])).status_code, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_argo_training_submission_sync_metrics_and_artifacts(self) -> None:
        class ArgoHandler(BaseHTTPRequestHandler):
            submitted = {}

            def do_POST(self) -> None:
                if self.path != "/api/v1/workflows/cvops" or self.headers.get("Authorization") != "Bearer argo-token":
                    self.send_response(401)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                ArgoHandler.submitted = json.loads(self.rfile.read(length).decode("utf-8"))
                response = json.dumps({"metadata": {"name": "smoke-train-abc12"}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def do_GET(self) -> None:
                if self.path != "/api/v1/workflows/cvops/smoke-train-abc12" or self.headers.get("Authorization") != "Bearer argo-token":
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = {
                    "status": {
                        "phase": "Succeeded", "progress": "4/4",
                        "startedAt": "2026-07-21T08:00:00Z", "finishedAt": "2026-07-21T08:12:30Z",
                        "outputs": {
                            "parameters": [{"name": "metrics", "value": "{\"mAP50\":0.932,\"precision\":0.918}"}],
                            "artifacts": [{"name": "best-model", "s3": {"key": "models/smoke/best.onnx"}}],
                        },
                    }
                }
                response = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), ArgoHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            secret = self.client.post("/api/secrets", json={"namespace": "training", "name": "argo", "value": "argo-token"})
            integration = self.client.post("/api/integrations", json={
                "name": "本地 Argo", "kind": "训练编排", "provider": "Argo Workflows",
                "endpoint": "http://127.0.0.1:{}".format(server.server_address[1]), "secret_ref": secret.json()["ref"],
                "config": {"namespace": "cvops"},
            })
            self.assertEqual(integration.status_code, 201, integration.text)
            model = self.client.get("/api/models").json()["items"][0]
            dataset_created = self.client.post(
                "/api/datasets",
                json={"name": "烟火训练编排数据", "task_type": "目标检测", "description": "训练提交回归"},
            )
            self.assertEqual(dataset_created.status_code, 201, dataset_created.text)
            train_image = np.full((64, 96, 3), 90, dtype=np.uint8)
            val_image = np.full((64, 96, 3), 180, dtype=np.uint8)
            train_ok, train_encoded = cv2.imencode(".jpg", train_image)
            val_ok, val_encoded = cv2.imencode(".jpg", val_image)
            self.assertTrue(train_ok and val_ok)
            training_archive = io.BytesIO()
            with zipfile.ZipFile(training_archive, "w") as archive:
                archive.writestr("data.yaml", "names:\n  0: smoke\n")
                archive.writestr("images/train/train.jpg", train_encoded.tobytes())
                archive.writestr("labels/train/train.txt", "0 0.5 0.5 0.4 0.4")
                archive.writestr("images/val/val.jpg", val_encoded.tobytes())
                archive.writestr("labels/val/val.txt", "0 0.5 0.5 0.4 0.4")
            imported_dataset = self.import_archive(
                dataset_created.json()["id"], "training.zip", training_archive.getvalue(), ["smoke"],
            )
            dataset = imported_dataset.json()["dataset"]
            created = self.client.post("/api/training-jobs", json={
                "name": "烟火模型真实训练", "model_id": model["id"], "dataset_id": dataset["id"],
                "integration_id": integration.json()["id"], "gpu": "A800 x 1",
                "config": {"image": "registry.local/cv-trainer:v2", "command": ["python", "train.py"], "epochs": 80, "batch": 8, "gpu_count": 1, "output_uri": "s3://models/smoke"},
            })
            self.assertEqual(created.status_code, 201, created.text)
            self.assertEqual(created.json()["executor"], "Argo Workflows")
            started = self.client.post("/api/training-jobs/{}/actions".format(created.json()["id"]), json={"action": "start"})
            self.assertEqual(started.status_code, 200, started.text)
            self.assertEqual(started.json()["external_id"], "smoke-train-abc12")
            container = ArgoHandler.submitted["spec"]["templates"][0]["container"]
            self.assertEqual(container["image"], "registry.local/cv-trainer:v2")
            environment = {entry["name"]: entry["value"] for entry in container["env"]}
            self.assertEqual(environment["CVOPS_MODEL_ID"], model["id"])
            self.assertEqual(environment["CVOPS_DATASET_ID"], dataset["id"])
            synced = self.client.post("/api/training-jobs/{}/sync".format(created.json()["id"]))
            self.assertEqual(synced.status_code, 200, synced.text)
            payload = synced.json()
            self.assertEqual(payload["status"], "已完成")
            self.assertEqual(payload["progress"], 100)
            self.assertEqual(payload["duration"], "12m 30s")
            self.assertEqual(payload["metrics"]["metrics"]["mAP50"], 0.932)
            self.assertEqual(payload["artifacts"][0]["name"], "best-model")
            services = self.client.get("/api/training-services").json()
            self.assertEqual(services["total"], 1)
            self.assertNotIn("secret_ref", services["items"][0])

            job_id = created.json()["id"]
            with connection(self.db_path) as conn:
                conn.execute("UPDATE training_jobs SET status = '失败' WHERE id = ?", (job_id,))
            missing_checkpoint = self.client.post(
                "/api/training-jobs/{}/actions".format(job_id), json={"action": "resume"},
            )
            self.assertEqual(missing_checkpoint.status_code, 409, missing_checkpoint.text)
            self.assertIn("没有返回可恢复检查点", missing_checkpoint.json()["detail"])

            checkpoint = {"name": "last-checkpoint", "s3": {"key": "models/smoke/checkpoints/epoch-40.pt"}}
            with connection(self.db_path) as conn:
                conn.execute(
                    "UPDATE training_jobs SET artifacts_json = ? WHERE id = ?",
                    (json.dumps(payload["artifacts"] + [checkpoint], ensure_ascii=False), job_id),
                )
            resumed = self.client.post(
                "/api/training-jobs/{}/actions".format(job_id), json={"action": "resume"},
            )
            self.assertEqual(resumed.status_code, 200, resumed.text)
            resume_environment = {
                entry["name"]: entry["value"]
                for entry in ArgoHandler.submitted["spec"]["templates"][0]["container"]["env"]
            }
            self.assertEqual(resume_environment["CVOPS_RESUME_CHECKPOINT"], "models/smoke/checkpoints/epoch-40.pt")
            self.assertEqual(resume_environment["CVOPS_RESUME_COUNT"], "1")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_dataset_preflight_blocks_split_and_independent_evaluation_leakage(self) -> None:
        def create_detection_dataset(name: str, split: str, image_bytes: bytes):
            created = self.client.post(
                "/api/datasets",
                json={"name": name, "task_type": "目标检测", "description": "数据泄漏门禁回归"},
            )
            self.assertEqual(created.status_code, 201, created.text)
            dataset_id = created.json()["id"]
            imported = self.client.post(
                "/api/datasets/{}/import-files".format(dataset_id),
                data={"split": split, "class_names": "fire", "allow_unlabeled": "false"},
                files=[
                    ("images", ("{}.jpg".format(split), image_bytes, "image/jpeg")),
                    ("annotations", ("{}.txt".format(split), b"0 0.5 0.5 0.4 0.4", "text/plain")),
                ],
            )
            self.assertEqual(imported.status_code, 200, imported.text)
            return imported.json()["dataset"]

        image = np.full((80, 120, 3), 145, dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        image_bytes = encoded.tobytes()
        training_dataset = create_detection_dataset("训练泄漏集", "train", image_bytes)
        second_import = self.client.post(
            "/api/datasets/{}/import-files".format(training_dataset["id"]),
            data={"split": "val", "class_names": "fire", "allow_unlabeled": "false"},
            files=[
                ("images", ("same-val.jpg", image_bytes, "image/jpeg")),
                ("annotations", ("same-val.txt", b"0 0.5 0.5 0.4 0.4", "text/plain")),
            ],
        )
        self.assertEqual(second_import.status_code, 200, second_import.text)
        preflight = self.client.get("/api/datasets/{}/preflight".format(training_dataset["id"]))
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertEqual(preflight.json()["duplicate_count"], 1)
        self.assertEqual(preflight.json()["leakage_count"], 1)
        self.assertFalse(preflight.json()["can_train"])

        base_model = self.create_local_pt_model("泄漏门禁YOLO基座")
        blocked_job = self.client.post(
            "/api/training-jobs",
            json={
                "name": "泄漏数据训练应阻止", "model_id": base_model["id"], "dataset_id": training_dataset["id"],
                "environment_id": "local-yolo", "gpu": "本机 GPU x 1", "config": {"trainer": "yolo"},
            },
        )
        self.assertEqual(blocked_job.status_code, 201, blocked_job.text)
        blocked_start = self.client.post(
            "/api/training-jobs/{}/actions".format(blocked_job.json()["id"]), json={"action": "start"},
        )
        self.assertEqual(blocked_start.status_code, 422, blocked_start.text)
        self.assertIn("跨训练/验证/测试", blocked_start.json()["detail"])

        independent_dataset = create_detection_dataset("伪独立测试集", "test", image_bytes)
        compared = self.client.get(
            "/api/datasets/{}/preflight".format(independent_dataset["id"]),
            params={"compare_dataset_id": training_dataset["id"]},
        )
        self.assertEqual(compared.status_code, 200, compared.text)
        self.assertEqual(compared.json()["comparison"]["overlap_count"], 1)
        lineage_model = self.client.post(
            "/api/models",
            json={
                "name": "训练产物泄漏门禁模型", "type": "目标检测", "version": "v1", "format": "HTTP",
                "runtime": {"executor": "http_json", "endpoint": "http://127.0.0.1:9/infer"},
                "lineage": {"dataset_id": training_dataset["id"]},
            },
        )
        self.assertEqual(lineage_model.status_code, 201, lineage_model.text)
        blocked_evaluation = self.client.post(
            "/api/evaluations",
            json={
                "name": "伪独立评测应阻止", "model_id": lineage_model.json()["id"],
                "dataset_id": independent_dataset["id"], "type": "综合评测", "max_samples": 1,
                "gate_profile": "exploratory", "task_mode": True,
            },
        )
        self.assertEqual(blocked_evaluation.status_code, 422, blocked_evaluation.text)
        self.assertIn("重复样本", blocked_evaluation.json()["detail"])

    def test_local_training_resume_requires_checkpoint_and_exposes_sample_prediction(self) -> None:
        created_dataset = self.client.post(
            "/api/datasets",
            json={"name": "断点续训回归集", "task_type": "目标检测", "description": "训练/验证各一张"},
        )
        self.assertEqual(created_dataset.status_code, 201, created_dataset.text)
        dataset_id = created_dataset.json()["id"]
        for split, pixel in (("train", 70), ("val", 180)):
            image = np.full((64, 96, 3), pixel, dtype=np.uint8)
            ok, encoded = cv2.imencode(".jpg", image)
            self.assertTrue(ok)
            imported = self.client.post(
                "/api/datasets/{}/import-files".format(dataset_id),
                data={"split": split, "class_names": "fire", "allow_unlabeled": "false"},
                files=[
                    ("images", ("{}.jpg".format(split), encoded.tobytes(), "image/jpeg")),
                    ("annotations", ("{}.txt".format(split), b"0 0.5 0.5 0.4 0.4", "text/plain")),
                ],
            )
            self.assertEqual(imported.status_code, 200, imported.text)
        model = self.create_local_pt_model("断点续训YOLO基座")
        created_job = self.client.post("/api/training-jobs", json={
            "name": "YOLO断点续训回归", "model_id": model["id"], "dataset_id": dataset_id,
            "environment_id": "local-yolo", "gpu": "本机 GPU x 1",
            "config": {"trainer": "yolo", "epochs": 5, "batch": 1, "imgsz": 320},
        })
        self.assertEqual(created_job.status_code, 201, created_job.text)
        job_id = created_job.json()["id"]
        with connection(self.db_path) as conn:
            conn.execute("UPDATE training_jobs SET status = '已停止', progress = 40 WHERE id = ?", (job_id,))

        missing = self.client.post("/api/training-jobs/{}/actions".format(job_id), json={"action": "resume"})
        self.assertEqual(missing.status_code, 409, missing.text)
        self.assertIn("没有可恢复检查点", missing.json()["detail"])

        storage_root = Path(self.client.app.state.storage_root)
        run_dir = storage_root / "training_runs" / job_id
        checkpoint = run_dir / "output" / "run" / "weights" / "last.pt"
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        checkpoint.write_bytes(b"checkpoint")
        source = storage_root / "dataset_artifacts" / dataset_id / "preview-source.jpg"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"source-image")
        annotated = run_dir / "output" / "previews" / "epoch-2.jpg"
        annotated.parent.mkdir(parents=True, exist_ok=True)
        annotated.write_bytes(b"annotated-image")
        (run_dir / "status.json").write_text(json.dumps({
            "phase": "已保存检查点 Epoch 2/5", "progress": 40,
            "checkpoint": {"path": str(checkpoint), "completed_units": 2, "total_units": 5},
            "sample_predictions": [{
                "id": "epoch-2", "stage": "Epoch 2/5", "source_path": str(source),
                "annotated_path": str(annotated), "detections": [{"label": "fire", "confidence": 0.86}],
            }],
        }), encoding="utf-8")
        manager = self.client.app.state.local_training_manager
        with patch.object(manager, "submit", return_value={
            "external_id": "local-9001", "executor": "YOLO / Ultralytics",
            "run_url": "/api/training-jobs/{}/logs".format(job_id), "status": "训练中", "resumed_from": "last.pt",
        }) as submit:
            resumed = self.client.post("/api/training-jobs/{}/actions".format(job_id), json={"action": "resume"})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["status"], "训练中")
        self.assertEqual(resumed.json()["progress"], 40)
        self.assertTrue(resumed.json()["checkpoint"]["available"])
        self.assertFalse(resumed.json()["checkpoint"]["resume_available"])
        self.assertEqual(resumed.json()["sample_predictions"][0]["detections"][0]["label"], "fire")
        self.assertTrue(submit.call_args.kwargs["resume"])
        preview = self.client.get("/api/training-jobs/{}/previews/epoch-2?kind=annotated".format(job_id))
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.content, b"annotated-image")
        with connection(self.db_path) as conn:
            stored = parse_training(dict(conn.execute("SELECT * FROM training_jobs WHERE id = ?", (job_id,)).fetchone()))
            action = conn.execute("SELECT action FROM audit_logs WHERE entity_id = ? ORDER BY created_at DESC LIMIT 1", (job_id,)).fetchone()["action"]
        self.assertEqual(stored["config"]["resume_count"], 1)
        self.assertEqual(action, "resume")

    def test_local_training_contract_and_multimodal_manifest_match_builtin_worker(self) -> None:
        catalog = self.client.app.state.training_environments.catalog()
        multimodal_environment = next(item for item in catalog if item["id"] == "local-vlm")
        self.assertEqual(multimodal_environment["name"], "多模态 / Transformers + PEFT")
        self.assertEqual(multimodal_environment["required_modules"], ["torch", "transformers", "peft", "PIL"])
        self.assertNotIn("llamafactory", multimodal_environment["required_modules"])

        missing_lineage = self.client.post("/api/training-jobs", json={
            "name": "缺少版本绑定", "environment_id": "local-yolo", "gpu": "本机 GPU x 1",
            "config": {"trainer": "yolo"},
        })
        self.assertEqual(missing_lineage.status_code, 422, missing_lineage.text)
        self.assertIn("可追踪", missing_lineage.json()["detail"])

        detection_model = self.create_local_pt_model("环境错配YOLO基座")
        detection_dataset = self.client.post("/api/datasets", json={
            "name": "环境错配检测集", "task_type": "目标检测", "description": "契约回归",
        }).json()
        mismatched_environment = self.client.post("/api/training-jobs", json={
            "name": "模板环境错配", "model_id": detection_model["id"], "dataset_id": detection_dataset["id"],
            "environment_id": "local-vlm", "gpu": "本机 GPU x 1", "config": {"trainer": "yolo"},
        })
        self.assertEqual(mismatched_environment.status_code, 422, mismatched_environment.text)
        self.assertIn("训练模板与所选环境不匹配", mismatched_environment.json()["detail"])

        vlm_model = self.client.post("/api/models", json={
            "name": "图文清单回归基座", "type": "多模态理解", "version": "test-v1", "format": "HuggingFace",
            "artifact_uri": "hf://HuggingFaceTB/SmolVLM-256M-Instruct",
            "runtime": {"trainer": "multimodal", "multimodal": True, "base_model": "HuggingFaceTB/SmolVLM-256M-Instruct"},
        })
        self.assertEqual(vlm_model.status_code, 201, vlm_model.text)
        vlm_dataset = self.client.post("/api/datasets", json={
            "name": "图文清单回归数据", "task_type": "多模态图文", "description": "图片、问题和JSON答案",
        })
        self.assertEqual(vlm_dataset.status_code, 201, vlm_dataset.text)
        image = np.full((48, 64, 3), 125, dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        annotation = json.dumps({
            "prompt": "图中是否存在火焰？仅返回JSON。",
            "response": {"fire": True, "smoke": False, "risk_level": "high"},
        }, ensure_ascii=False).encode("utf-8")
        imported = self.client.post(
            "/api/datasets/{}/import-files".format(vlm_dataset.json()["id"]),
            data={"split": "train", "class_names": "fire,smoke", "allow_unlabeled": "false"},
            files=[
                ("images", ("fire.jpg", encoded.tobytes(), "image/jpeg")),
                ("annotations", ("fire.json", annotation, "application/json")),
            ],
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        created_job = self.client.post("/api/training-jobs", json={
            "name": "图文清单生成回归", "model_id": vlm_model.json()["id"], "dataset_id": vlm_dataset.json()["id"],
            "environment_id": "local-vlm", "gpu": "本机 GPU x 1",
            "config": {"trainer": "multimodal", "recipe": "quick", "max_steps": 1},
        })
        self.assertEqual(created_job.status_code, 201, created_job.text)
        run_dir = Path(self.temp_dir.name) / "manifest-run"
        manifest = self.client.app.state.local_training_manager._prepare_multimodal_manifest(
            created_job.json(), imported.json()["dataset"], run_dir,
        )
        rows = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["prompt"], "图中是否存在火焰？仅返回JSON。")
        self.assertTrue(json.loads(rows[0]["response"])["fire"])

    def test_completed_training_artifact_registers_idempotent_pending_evaluation_model(self) -> None:
        model = next(item for item in self.client.get("/api/models").json()["items"] if "检测" in item["type"] or "YOLO" in item["type"])
        dataset = self.client.get("/api/datasets").json()["items"][0]
        job = self.client.get("/api/training-jobs").json()["items"][0]
        artifact_dir = Path(self.temp_dir.name) / "training_runs" / job["id"] / "output" / "run" / "weights"
        artifact_dir.mkdir(parents=True, exist_ok=True)
        best = artifact_dir / "best.pt"
        best.write_bytes(b"trained-weight")
        config = {
            "trainer": "yolo", "recipe": "quick", "class_names": ["fire", "smoke"],
            "resource_estimate": {"vram_gb": 3, "duration_minutes": 4, "disk_gb": 0.2, "estimated": True},
        }
        artifacts = [{"name": "best.pt", "type": "pt", "uri": str(best), "size": best.stat().st_size}]
        with connection(self.db_path) as conn:
            conn.execute(
                """UPDATE training_jobs SET status = '已完成', progress = 100, model = ?, dataset = ?, model_id = ?, dataset_id = ?,
                   config_json = ?, artifacts_json = ?, completed_at = ?, updated_at = ? WHERE id = ?""",
                (model["name"], dataset["name"], model["id"], dataset["id"], json.dumps(config, ensure_ascii=False), json.dumps(artifacts, ensure_ascii=False), "2026-07-28T10:00:00+08:00", "2026-07-28T10:00:00+08:00", job["id"]),
            )
        registered = self.client.post("/api/training-jobs/{}/register-model".format(job["id"]))
        self.assertEqual(registered.status_code, 201, registered.text)
        payload = registered.json()
        self.assertEqual(payload["status"], "待评测")
        self.assertEqual(payload["format"], "PT")
        self.assertEqual(payload["artifact_uri"], str(best.resolve()))
        self.assertEqual(payload["runtime"]["executor"], "pytorch-package")
        self.assertEqual(payload["lineage"]["training_job_id"], job["id"])
        repeated = self.client.post("/api/training-jobs/{}/register-model".format(job["id"]))
        self.assertEqual(repeated.status_code, 201, repeated.text)
        self.assertEqual(repeated.json()["id"], payload["id"])
        protected = self.client.delete("/api/training-jobs/{}".format(job["id"]))
        self.assertEqual(protected.status_code, 409, protected.text)
        self.assertIn("删除任务会破坏模型文件", protected.json()["detail"])

    def test_deployment_plan_cannot_execute_cluster_actions(self) -> None:
        model = next(item for item in self.client.get("/api/models").json()["items"] if item["format"] == "TensorRT")
        preflight = self.client.get("/api/deployments/preflight", params={"model_id": model["id"]})
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertEqual(preflight.json()["mode"], "plan")
        self.assertTrue(preflight.json()["can_save_plan"])
        self.assertFalse(preflight.json()["can_deploy"])
        self.assertIn("orchestrator.connected", [item["key"] for item in preflight.json()["checks"]])

        created = self.client.post("/api/deployments", json={
            "name": "火情模型上线计划", "kind": "模型服务", "model_id": model["id"],
            "runtime": "triton", "replicas": 2,
        })
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["status"], "待接入")
        self.assertFalse(created.json()["integration_id"])
        started = self.client.post("/api/deployments/{}/actions".format(created.json()["id"]), json={"action": "start"})
        self.assertEqual(started.status_code, 409, started.text)
        self.assertIn("上线计划", started.json()["detail"])

        integration = self.client.post("/api/integrations", json={
            "name": "未测试 Kubernetes", "kind": "部署编排", "provider": "Kubernetes",
            "endpoint": "http://127.0.0.1:9", "config": {},
        })
        self.assertEqual(integration.status_code, 201, integration.text)
        rejected = self.client.post("/api/deployments", json={
            "name": "不应创建的托管部署", "kind": "模型服务", "model_id": model["id"],
            "integration_id": integration.json()["id"], "runtime": "triton",
        })
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertIn("尚未连通", rejected.json()["detail"])

    def test_kubernetes_deployment_health_scale_canary_promote_and_rollback(self) -> None:
        class KubernetesHandler(BaseHTTPRequestHandler):
            deployments = {}
            services = {}

            def _read(self):
                length = int(self.headers.get("Content-Length", "0"))
                return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            def _write(self, payload, status=200):
                response = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def _authorized(self):
                return self.headers.get("Authorization") == "Bearer kube-token"

            def do_POST(self) -> None:
                if not self._authorized():
                    self._write({"message": "unauthorized"}, 401)
                    return
                payload = self._read()
                if self.path == "/apis/apps/v1/namespaces/cvops/deployments":
                    name = payload["metadata"]["name"]
                    KubernetesHandler.deployments[name] = payload
                    self._write({"metadata": {"name": name}})
                    return
                if self.path == "/api/v1/namespaces/cvops/services":
                    name = payload["metadata"]["name"]
                    KubernetesHandler.services[name] = payload
                    self._write({"metadata": {"name": name}, "spec": {"clusterIP": "10.96.8.21"}})
                    return
                self._write({"message": "not found"}, 404)

            def do_GET(self) -> None:
                if not self._authorized():
                    self._write({"message": "unauthorized"}, 401)
                    return
                if self.path == "/healthz":
                    self._write({"status": "ok"})
                    return
                prefix = "/apis/apps/v1/namespaces/cvops/deployments/"
                if not self.path.startswith(prefix):
                    self._write({"message": "not found"}, 404)
                    return
                name = self.path[len(prefix):]
                payload = KubernetesHandler.deployments.get(name)
                if not payload:
                    self._write({"message": "not found"}, 404)
                    return
                replicas = int(payload["spec"].get("replicas", 0))
                result = json.loads(json.dumps(payload))
                result.setdefault("metadata", {}).setdefault("annotations", {}).update({"cvops.ai/p95-latency-ms": "23.4", "cvops.ai/backlog": "7"})
                result["status"] = {"readyReplicas": replicas, "availableReplicas": replicas, "updatedReplicas": replicas, "conditions": [{"type": "Available", "status": "True"}]}
                self._write(result)

            def do_PATCH(self) -> None:
                if not self._authorized():
                    self._write({"message": "unauthorized"}, 401)
                    return
                prefix = "/apis/apps/v1/namespaces/cvops/deployments/"
                name = self.path[len(prefix):]
                deployment = KubernetesHandler.deployments.get(name)
                if not deployment:
                    self._write({"message": "not found"}, 404)
                    return
                patch = self._read()
                if "replicas" in patch.get("spec", {}):
                    deployment["spec"]["replicas"] = patch["spec"]["replicas"]
                template = patch.get("spec", {}).get("template")
                if template:
                    deployment["spec"]["template"] = template
                self._write(deployment)

            def do_DELETE(self) -> None:
                if not self._authorized():
                    self._write({"message": "unauthorized"}, 401)
                    return
                clean_path = self.path.split("?", 1)[0]
                deployment_prefix = "/apis/apps/v1/namespaces/cvops/deployments/"
                service_prefix = "/api/v1/namespaces/cvops/services/"
                if clean_path.startswith(deployment_prefix):
                    KubernetesHandler.deployments.pop(clean_path[len(deployment_prefix):], None)
                elif clean_path.startswith(service_prefix):
                    KubernetesHandler.services.pop(clean_path[len(service_prefix):], None)
                else:
                    self._write({"message": "not found"}, 404)
                    return
                self._write({"status": "Success"})

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), KubernetesHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            secret = self.client.post("/api/secrets", json={"namespace": "deployment", "name": "kube", "value": "kube-token"})
            integration = self.client.post("/api/integrations", json={
                "name": "本地 Kubernetes", "kind": "部署编排", "provider": "Kubernetes",
                "endpoint": "http://127.0.0.1:{}".format(server.server_address[1]), "secret_ref": secret.json()["ref"],
                "config": {"namespace": "cvops", "auth_scheme": "Bearer", "health_url": "http://127.0.0.1:{}/healthz".format(server.server_address[1])},
            })
            self.assertEqual(integration.status_code, 201, integration.text)
            tested_integration = self.client.post("/api/integrations/{}/test".format(integration.json()["id"]))
            self.assertEqual(tested_integration.status_code, 200, tested_integration.text)
            self.assertEqual(tested_integration.json()["status"], "已连接")
            model = next(item for item in self.client.get("/api/models").json()["items"] if item["format"] == "TensorRT")
            timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
            report = {
                "bindings": {"model_id": model["id"]},
                "gate_summary": {"release_eligible": True, "required_passed": True},
            }
            with connection(self.db_path) as conn:
                conn.execute(
                    """INSERT INTO model_inference_runs
                       (id,project_id,model_id,status,executor,input_sha256,output_json,latency_ms,schema_valid,schema_errors_json,created_by,created_at,completed_at)
                       VALUES ('INFER-DEPLOY-GATE','PRJ-CVOPS',?,'completed','triton','deploy-gate','{}',23,1,'[]','验收',?,?)""",
                    (model["id"], timestamp, timestamp),
                )
                conn.execute(
                    """INSERT INTO evaluations
                       (id,project_id,name,model_version,type,data_size,score,status,progress,phase,error,config_json,report_json,created_by,created_at,updated_at,completed_at)
                       VALUES ('EVAL-DEPLOY-GATE','PRJ-CVOPS','部署生产门禁','v1','生产评测','20 张',98,'通过',100,'报告已生成','','{}',?,'验收',?,?,?)""",
                    (json.dumps(report, ensure_ascii=False), timestamp, timestamp, timestamp),
                )
                conn.execute(
                    """INSERT INTO release_approvals
                       (id,project_id,entity_type,entity_id,entity_name,entity_version,evaluation_id,status,requested_by_id,requested_by_name,reviewer_id,reviewer_name,requested_at,reviewed_at,updated_at)
                       VALUES ('APR-DEPLOY-GATE','PRJ-CVOPS','model',?,?,?,'EVAL-DEPLOY-GATE','已通过','USR-002','申请人','USR-001','审批人',?,?,?)""",
                    (model["id"], model["name"], model["version"], timestamp, timestamp, timestamp),
                )
            preflight = self.client.get("/api/deployments/preflight", params={"model_id": model["id"], "integration_id": integration.json()["id"]})
            self.assertEqual(preflight.status_code, 200, preflight.text)
            self.assertTrue(preflight.json()["can_deploy"], preflight.text)
            created = self.client.post("/api/deployments", json={
                "name": "烟火检测生产服务", "kind": "模型服务", "model_id": model["id"], "integration_id": integration.json()["id"],
                "runtime": "triton", "replicas": 4, "config": {"image": "registry.local/triton:v3", "gpu_count": 1, "port": 8000},
            })
            self.assertEqual(created.status_code, 201, created.text)
            started = self.client.post("/api/deployments/{}/actions".format(created.json()["id"]), json={"action": "start"})
            self.assertEqual(started.status_code, 200, started.text)
            self.assertTrue(started.json()["external_name"])
            external_name = started.json()["external_name"]
            details = self.client.get("/api/deployments/{}".format(created.json()["id"]))
            self.assertEqual(details.status_code, 200, details.text)
            updated = self.client.patch("/api/deployments/{}".format(created.json()["id"]), json={"name": "烟火检测服务", "target": "生产集群 A"})
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertEqual(updated.json()["target"], "生产集群 A")
            immutable = self.client.patch("/api/deployments/{}".format(created.json()["id"]), json={"runtime": "vllm"})
            self.assertEqual(immutable.status_code, 409, immutable.text)
            manifest = KubernetesHandler.deployments[external_name]
            container = manifest["spec"]["template"]["spec"]["containers"][0]
            self.assertEqual(container["image"], "registry.local/triton:v3")
            self.assertEqual(container["resources"]["limits"]["nvidia.com/gpu"], "1")
            self.assertIn("/v2/health/ready", container["readinessProbe"]["httpGet"]["path"])
            synced = self.client.post("/api/deployments/{}/sync".format(created.json()["id"]))
            self.assertEqual(synced.status_code, 200, synced.text)
            self.assertEqual(synced.json()["status"], "健康")
            self.assertEqual(synced.json()["ready_replicas"], 4)
            self.assertEqual(synced.json()["p95_latency_ms"], 23.4)
            scaled = self.client.post("/api/deployments/{}/actions".format(created.json()["id"]), json={"action": "scale", "replicas": 6})
            self.assertEqual(scaled.json()["desired_replicas"], 6)
            self.assertEqual(KubernetesHandler.deployments[external_name]["spec"]["replicas"], 6)
            rollout = self.client.post("/api/deployments/{}/actions".format(created.json()["id"]), json={"action": "rollout", "version": "v3.5.0", "image": "registry.local/triton:v35", "canary_percent": 25})
            self.assertEqual(rollout.status_code, 200, rollout.text)
            self.assertEqual(rollout.json()["status"], "灰度中")
            self.assertEqual(rollout.json()["canary_percent"], 25)
            canary_name = rollout.json()["canary_name"]
            self.assertEqual(KubernetesHandler.deployments[canary_name]["spec"]["replicas"], 2)
            self.assertEqual(KubernetesHandler.deployments[external_name]["spec"]["replicas"], 4)
            gray_sync = self.client.post("/api/deployments/{}/sync".format(created.json()["id"]))
            self.assertEqual(gray_sync.json()["status"], "灰度中")
            self.assertEqual(gray_sync.json()["ready_replicas"], 6)
            promoted = self.client.post("/api/deployments/{}/actions".format(created.json()["id"]), json={"action": "promote"})
            self.assertEqual(promoted.status_code, 200, promoted.text)
            self.assertFalse(promoted.json()["canary_name"])
            self.assertNotIn(canary_name, KubernetesHandler.deployments)
            promoted_container = KubernetesHandler.deployments[external_name]["spec"]["template"]["spec"]["containers"][0]
            self.assertEqual(promoted_container["image"], "registry.local/triton:v35")
            rolled_back = self.client.post("/api/deployments/{}/actions".format(created.json()["id"]), json={"action": "rollback"})
            self.assertEqual(rolled_back.status_code, 200, rolled_back.text)
            self.assertEqual(rolled_back.json()["version"], model["version"])
            services = self.client.get("/api/deployment-services").json()
            self.assertEqual(services["total"], 1)
            self.assertNotIn("secret_ref", services["items"][0])
            stopped = self.client.post("/api/deployments/{}/actions".format(created.json()["id"]), json={"action": "stop"})
            self.assertEqual(stopped.status_code, 200, stopped.text)
            self.assertEqual(stopped.json()["desired_replicas"], 0)
            deleted = self.client.delete("/api/deployments/{}".format(created.json()["id"]))
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertNotIn(external_name, KubernetesHandler.deployments)
            self.assertNotIn(external_name, KubernetesHandler.services)
            self.assertEqual(self.client.get("/api/deployments/{}".format(created.json()["id"])).status_code, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
    def test_workflow_real_replay_executes_video_model_and_records_failure_trace(self) -> None:
        class WorkflowInferenceHandler(BaseHTTPRequestHandler):
            calls = 0

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/infer" or self.headers.get("Authorization") != "Bearer workflow-token" or not payload.get("image_base64"):
                    self.send_response(401)
                    self.end_headers()
                    return
                WorkflowInferenceHandler.calls += 1
                response = json.dumps({"detections": [{"label": "smoke", "confidence": 0.93, "bbox": [4, 5, 20, 12]}, {"label": "steam", "confidence": 0.4, "bbox": [2, 3, 8, 6]}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), WorkflowInferenceHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            video_path = Path(self.temp_dir.name) / "workflow-replay.avi"
            writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (160, 96))
            self.assertTrue(writer.isOpened())
            for index in range(8):
                frame = np.full((96, 160, 3), 30 + index * 12, dtype=np.uint8)
                cv2.putText(frame, "smoke {}".format(index), (12, 54), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
                writer.write(frame)
            writer.release()
            camera = self.client.post(
                "/api/cameras",
                json={"name": "工作流真实回放", "group_name": "测试分组", "protocol": "本地文件", "stream_uri": str(video_path), "algorithms": []},
            )
            self.assertEqual(camera.status_code, 201, camera.text)
            camera_id = camera.json()["id"]
            secret = self.client.post("/api/secrets", json={"namespace": "workflow", "name": "http-infer", "value": "workflow-token"}).json()
            model = self.client.post(
                "/api/models",
                json={
                    "name": "工作流烟雾HTTP模型",
                    "type": "目标检测",
                    "version": "v1",
                    "format": "HTTP",
                    "artifact_uri": "remote://workflow-http",
                    "runtime": {
                        "executor": "http_json",
                        "endpoint": "http://127.0.0.1:{}/infer".format(server.server_address[1]),
                        "secret_ref": secret["ref"],
                        "timeout_seconds": 5,
                    },
                },
            )
            self.assertEqual(model.status_code, 201, model.text)
            definition = {
                "nodes": [
                    {"id": "source", "data": {"title": "视频源", "kind": "source", "meta": camera_id, "outputType": "VideoStream", "config": {"camera_id": camera_id}}},
                    {"id": "sample", "data": {"title": "抽帧采样", "kind": "process", "meta": "每2帧", "inputType": "VideoStream", "outputType": "Frame", "config": {"operation": "sample", "every_n_frames": 2}}},
                    {"id": "detect", "data": {"title": "烟雾检测", "kind": "model", "meta": "工作流烟雾HTTP模型 v1", "inputType": "Frame", "outputType": "Detection[]", "config": {"model_id": model.json()["id"], "max_inference_frames": 3}}},
                    {"id": "threshold", "data": {"title": "阈值判断", "kind": "logic", "meta": "0.9", "inputType": "Detection[]", "outputType": "Detection[]", "config": {"operation": "threshold", "confidence": 0.9}}},
                    {"id": "event", "data": {"title": "生成标准事件", "kind": "output", "meta": "smoke", "inputType": "Detection[]", "outputType": "Event", "config": {"event_type": "smoke"}}},
                    {"id": "ignore", "data": {"title": "记录未命中", "kind": "output", "meta": "低于阈值留痕", "inputType": "Detection[]", "outputType": "JSON", "config": {"operation": "trace", "trace_action": "review_sample", "trace_label": "低于阈值留痕"}}},
                ],
                "edges": [
                    {"id": "source-sample", "source": "source", "target": "sample", "data": {"dataType": "VideoStream"}},
                    {"id": "sample-detect", "source": "sample", "target": "detect", "data": {"dataType": "Frame"}},
                    {"id": "detect-threshold", "source": "detect", "target": "threshold", "data": {"dataType": "Detection[]"}},
                    {"id": "threshold-event", "source": "threshold", "sourceHandle": "true", "target": "event", "data": {"dataType": "Detection[]"}},
                    {"id": "threshold-ignore", "source": "threshold", "sourceHandle": "false", "target": "ignore", "data": {"dataType": "Detection[]"}},
                ],
            }
            saved = self.client.put("/api/workflows/WF-0001", json={"name": "真实回放工作流", "definition": definition})
            self.assertTrue(saved.json()["validation"]["valid"], saved.text)
            published = self.client.post("/api/workflows/WF-0001/publish")
            self.assertEqual(published.status_code, 200, published.text)
            events_before = self.client.get("/api/events").json()["total"]
            with patch("server.app.assert_write_allowed", return_value={"state": "severe"}):
                run = self.client.post(
                    "/api/workflows/WF-0001/runs",
                    json={"mode": "replay", "input": {"camera_id": camera_id, "max_frames": 5, "persist_events": True}},
                )
            self.assertEqual(run.status_code, 201, run.text)
            payload = run.json()
            self.assertEqual(payload["status"], "已完成", payload)
            self.assertEqual(payload["processed_frames"], 5)
            self.assertEqual(payload["candidate_events"], 3)
            self.assertTrue(payload["summary"]["real_media_decoded"])
            self.assertEqual(payload["summary"]["events_persisted"], 3)
            self.assertEqual(payload["summary"]["events_created"], 1)
            self.assertEqual(payload["summary"]["events_merged"], 2)
            self.assertEqual(payload["summary"]["artifact_retention_mode"], "space_saving")
            self.assertEqual(payload["summary"]["artifact_limit_per_node"], 1)
            self.assertEqual(payload["summary"]["storage_state"], "severe")
            self.assertLessEqual(payload["summary"]["artifact_unique_count"], payload["summary"]["artifact_count"])
            self.assertEqual(WorkflowInferenceHandler.calls, 3)
            trace = self.client.get("/api/workflows/WF-0001/runs/{}/nodes".format(payload["id"])).json()["items"]
            self.assertEqual([item["node_id"] for item in trace], ["source", "sample", "detect", "threshold", "event", "ignore"])
            self.assertTrue(all(item["status"] == "已完成" for item in trace))
            self.assertEqual(trace[0]["output_summary"]["records"], 5)
            self.assertEqual(trace[1]["output_summary"]["records"], 3)
            self.assertEqual(trace[2]["output_summary"]["executor"], "http_json")
            self.assertEqual(trace[2]["output_summary"]["detections"], 6)
            self.assertEqual(trace[3]["output_summary"]["media_type"], "Branch")
            self.assertEqual(trace[3]["output_summary"]["detections"], 3)
            self.assertEqual(trace[3]["output_summary"]["matched"], 3)
            self.assertEqual(trace[3]["output_summary"]["unmatched"], 3)
            self.assertEqual(trace[3]["output_summary"]["outputs"], {"true": "满足条件", "false": "不满足"})
            self.assertEqual(trace[5]["input_summary"]["detections"], 3)
            self.assertEqual(trace[5]["output_summary"]["records"], 3)
            self.assertGreaterEqual(payload["summary"]["artifact_count"], 4)
            self.assertTrue(all(len(item["output_summary"].get("artifacts", [])) <= 1 for item in trace))
            detection_artifact = trace[3]["output_summary"]["artifacts"][0]
            artifact_response = self.client.get(detection_artifact["uri"])
            self.assertEqual(artifact_response.status_code, 200, artifact_response.text)
            self.assertEqual(artifact_response.headers["content-type"], "image/jpeg")
            self.assertEqual(self.client.get("/api/events").json()["total"], events_before + 1)
            newest_event = self.client.get("/api/events").json()["items"][0]
            self.assertTrue(newest_event["evidence_uri"])
            self.assertEqual(newest_event["occurrence_count"], 3)
            occurrences = self.client.get("/api/events/{}/occurrences".format(newest_event["id"]))
            self.assertEqual(occurrences.status_code, 200, occurrences.text)
            self.assertEqual(occurrences.json()["total"], 3)

            broken_definition = json.loads(json.dumps(definition))
            broken_definition["nodes"][2]["data"]["config"]["model_id"] = "MODEL-MISSING"
            self.client.put("/api/workflows/WF-0001", json={"definition": broken_definition})
            self.client.post("/api/workflows/WF-0001/publish")
            failed = self.client.post(
                "/api/workflows/WF-0001/runs",
                json={"mode": "replay", "input": {"camera_id": camera_id, "max_frames": 2}},
            )
            self.assertEqual(failed.status_code, 201, failed.text)
            self.assertEqual(failed.json()["status"], "失败")
            self.assertEqual(failed.json()["processed_frames"], 2)
            self.assertEqual(failed.json()["summary"]["failed_node"], "detect")
            failed_trace = self.client.get("/api/workflows/WF-0001/runs/{}/nodes".format(failed.json()["id"])).json()["items"]
            self.assertEqual([item["status"] for item in failed_trace], ["已完成", "已完成", "失败"])
            self.assertIn("未绑定可执行模型版本", failed_trace[-1]["error"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
    def test_role_based_access_and_actor_audit(self) -> None:
        operator_headers = {"X-User-Id": "USR-003"}
        session = self.client.get("/api/session", headers=operator_headers)
        self.assertEqual(session.status_code, 200)
        self.assertEqual(session.json()["user"]["role"], "运营研判员")
        self.assertIn("event.manage", session.json()["permissions"])
        self.assertIn("event.view", session.json()["permissions"])
        denied = self.client.post(
            "/api/models",
            headers=operator_headers,
            json={"name": "ForbiddenModel", "type": "目标检测", "version": "v1", "format": "ONNX"},
        )
        self.assertEqual(denied.status_code, 403)
        allowed = self.client.post(
            "/api/events/EV-260718-1038/transition",
            headers=operator_headers,
            json={"action": "confirm", "note": "运营员确认"},
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        audit = self.client.get("/api/audit-logs").json()["items"]
        event_log = next(item for item in audit if item["entity_id"] == "EV-260718-1038")
        self.assertEqual(event_log["actor"], "陈子安")

    def test_audit_chain_records_request_context_and_detects_persistent_tampering(self) -> None:
        request_id = "REQ-AUDIT-INTEGRITY-001"
        headers = {
            "X-Request-Id": request_id,
            "X-Forwarded-For": "198.51.100.24",
            "User-Agent": "CVOPS-Audit-Regression/1.0",
        }
        with patch.dict(os.environ, {"CVOPS_TRUST_PROXY_HEADERS": "1"}):
            created = self.client.post("/api/resources", headers=headers, json={
                "name": "审计链回归节点",
                "type": "边缘计算节点",
                "region": "审计测试区",
                "memory": "8 GB",
            })
            self.assertEqual(created.status_code, 201, created.text)
            self.assertEqual(created.headers.get("X-Request-Id"), request_id)
            resource_id = created.json()["id"]
            updated = self.client.patch(
                "/api/resources/{}".format(resource_id),
                headers={
                    "X-Request-Id": "REQ-AUDIT-INTEGRITY-002",
                    "X-Forwarded-For": "198.51.100.24",
                    "User-Agent": "CVOPS-Audit-Regression/1.0",
                },
                json={"name": "审计链回归节点-A"},
            )
        self.assertEqual(updated.status_code, 200, updated.text)

        integrity = self.client.get("/api/audit-logs/integrity")
        self.assertEqual(integrity.status_code, 200, integrity.text)
        self.assertEqual(integrity.json()["status"], "verified")
        self.assertGreaterEqual(integrity.json()["checked_entries"], 2)

        listed = self.client.get("/api/audit-logs", params={"query": resource_id}).json()
        self.assertEqual(listed["total"], 2)
        create_log = next(item for item in listed["items"] if item["action"] == "create")
        self.assertEqual(create_log["request_id"], request_id)
        self.assertEqual(create_log["client_ip"], "198.51.100.24")
        self.assertEqual(create_log["user_agent"], "CVOPS-Audit-Regression/1.0")
        self.assertEqual(create_log["request_method"], "POST")
        self.assertEqual(create_log["request_path"], "/api/resources")
        self.assertEqual(create_log["result"], "success")
        self.assertEqual(len(create_log["entry_hash"]), 64)

        detail = self.client.get("/api/audit-logs/{}".format(create_log["id"]))
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["entity_id"], resource_id)
        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE audit_logs SET details_json = ? WHERE id = ?",
                (json.dumps({"tampered": True}), create_log["id"]),
            )

        broken = self.client.get("/api/audit-logs/integrity")
        self.assertEqual(broken.status_code, 200, broken.text)
        self.assertEqual(broken.json()["status"], "broken")
        self.assertEqual(broken.json()["broken_at"], create_log["id"])
        self.assertEqual(broken.json()["reason"], "entry_hash_mismatch")

        restarted_client = TestClient(create_app(self.db_path, allow_test_identity=True))
        try:
            after_restart = restarted_client.get("/api/audit-logs/integrity")
            self.assertEqual(after_restart.status_code, 200, after_restart.text)
            self.assertEqual(after_restart.json()["status"], "broken")
            self.assertEqual(after_restart.json()["broken_at"], create_log["id"])
        finally:
            restarted_client.close()

    def test_export_approval_binds_permission_hash_reviewer_and_one_time_download(self) -> None:
        with connection(self.db_path) as conn:
            conn.execute("UPDATE users SET status = '启用' WHERE id = 'USR-005'")
        visitor = {"X-User-Id": "USR-005"}
        admin_request = self.client.post("/api/export-requests", json={
            "resource_key": "system",
            "filename": "system-users.csv",
            "reason": "管理员自审阻断回归",
            "content": '"用户","角色"\r\n"平台管理员","平台管理员"',
        })
        self.assertEqual(admin_request.status_code, 201, admin_request.text)
        self.assertEqual(admin_request.json()["status"], "待审批")
        self_review = self.client.post(
            "/api/export-requests/{}/decision".format(admin_request.json()["id"]),
            json={"decision": "approve", "note": "不应通过"},
        )
        self.assertEqual(self_review.status_code, 409, self_review.text)

        created = self.client.post("/api/export-requests", headers=visitor, json={
            "resource_key": "data",
            "filename": "fire-dataset.csv",
            "reason": "复核火情数据集样本",
            "content": '\ufeff"名称","数量","公式"\r\n"火情样本","1","=1+1"',
        })
        self.assertEqual(created.status_code, 201, created.text)
        export_request = created.json()
        self.assertEqual(export_request["status"], "待审批")
        self.assertTrue(export_request["approval_required"])
        self.assertEqual(export_request["fields"], ["名称", "数量", "公式"])
        self.assertEqual(export_request["row_count"], 1)
        self.assertEqual(len(export_request["content_sha256"]), 64)
        self.assertNotIn("content", export_request)

        duplicate = self.client.post("/api/export-requests", headers=visitor, json={
            "resource_key": "data",
            "filename": "fire-dataset.csv",
            "reason": "复核火情数据集样本",
            "content": '\ufeff"名称","数量","公式"\r\n"火情样本","1","=1+1"',
        })
        self.assertEqual(duplicate.status_code, 201, duplicate.text)
        self.assertTrue(duplicate.json()["reused"])
        self.assertEqual(duplicate.json()["id"], export_request["id"])

        forbidden_resource = self.client.post("/api/export-requests", headers=visitor, json={
            "resource_key": "system",
            "filename": "users.csv",
            "reason": "无权导出系统用户",
            "content": '"用户"\r\n"访客"',
        })
        self.assertEqual(forbidden_resource.status_code, 403, forbidden_resource.text)
        visitor_list = self.client.get("/api/export-requests", headers=visitor).json()
        self.assertEqual(visitor_list["total"], 1)
        self.assertEqual(visitor_list["items"][0]["requested_by_id"], "USR-005")
        denied_decision = self.client.post(
            "/api/export-requests/{}/decision".format(export_request["id"]),
            headers=visitor,
            json={"decision": "approve", "note": "越权审批"},
        )
        self.assertEqual(denied_decision.status_code, 403, denied_decision.text)
        pending_token = self.client.post(
            "/api/export-requests/{}/download-token".format(export_request["id"]), headers=visitor,
        )
        self.assertEqual(pending_token.status_code, 409, pending_token.text)

        approved = self.client.post(
            "/api/export-requests/{}/decision".format(export_request["id"]),
            json={"decision": "approve", "note": "用途和字段范围已核对"},
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["status"], "已批准")
        admin_download = self.client.post("/api/export-requests/{}/download-token".format(export_request["id"]))
        self.assertEqual(admin_download.status_code, 403, admin_download.text)
        authorized = self.client.post(
            "/api/export-requests/{}/download-token".format(export_request["id"]), headers=visitor,
        )
        self.assertEqual(authorized.status_code, 200, authorized.text)
        token = authorized.json()["token"]
        invalid = self.client.post(
            "/api/export-requests/{}/download".format(export_request["id"]),
            headers=visitor,
            json={"token": "invalid-token-that-is-long-enough-000000"},
        )
        self.assertEqual(invalid.status_code, 403, invalid.text)
        downloaded = self.client.post(
            "/api/export-requests/{}/download".format(export_request["id"]),
            headers=visitor,
            json={"token": token},
        )
        self.assertEqual(downloaded.status_code, 200, downloaded.text)
        self.assertEqual(downloaded.headers["X-Content-SHA256"], hashlib.sha256(downloaded.content).hexdigest())
        decoded = downloaded.content.decode("utf-8-sig")
        self.assertIn("火情样本", decoded)
        self.assertIn("'=1+1", decoded)
        replay = self.client.post(
            "/api/export-requests/{}/download".format(export_request["id"]),
            headers=visitor,
            json={"token": token},
        )
        self.assertEqual(replay.status_code, 409, replay.text)
        detail = self.client.get("/api/export-requests/{}".format(export_request["id"]), headers=visitor).json()
        self.assertEqual(detail["status"], "已下载")
        self.assertFalse(detail["download_ready"])
        with connection(self.db_path) as conn:
            stored = conn.execute("SELECT length(content_blob) FROM export_requests WHERE id = ?", (export_request["id"],)).fetchone()[0]
        self.assertEqual(stored, 0)

        disabled_policy = self.client.put("/api/settings/security", json={
            "value": {"mfa_required": False, "export_approval": False, "external_model_policy": "审批后允许"},
        })
        self.assertEqual(disabled_policy.status_code, 200, disabled_policy.text)
        direct = self.client.post("/api/export-requests", headers=visitor, json={
            "resource_key": "video",
            "filename": "cameras.csv",
            "reason": "现场点位核对",
            "content": '"点位","状态"\r\n"CAM-10109","在线"',
        })
        self.assertEqual(direct.status_code, 201, direct.text)
        self.assertEqual(direct.json()["status"], "已批准")
        self.assertFalse(direct.json()["approval_required"])

        enabled_policy = self.client.put("/api/settings/security", json={
            "value": {"mfa_required": False, "export_approval": True, "external_model_policy": "审批后允许"},
        })
        self.assertEqual(enabled_policy.status_code, 200, enabled_policy.text)
        tampered = self.client.post("/api/export-requests", headers=visitor, json={
            "resource_key": "models",
            "filename": "models.csv",
            "reason": "验证审批前哈希门禁",
            "content": '"模型","状态"\r\n"MODEL-1","待评测"',
        }).json()
        with connection(self.db_path) as conn:
            conn.execute("UPDATE export_requests SET content_blob = ? WHERE id = ?", (b"tampered", tampered["id"]))
        blocked = self.client.post(
            "/api/export-requests/{}/decision".format(tampered["id"]),
            json={"decision": "approve", "note": "应被哈希校验阻断"},
        )
        self.assertEqual(blocked.status_code, 409, blocked.text)
        frozen = self.client.get("/api/export-requests/{}".format(tampered["id"]), headers=visitor).json()
        self.assertEqual(frozen["status"], "完整性异常")

        with connection(self.db_path) as conn:
            actions = [row[0] for row in conn.execute(
                "SELECT action FROM audit_logs WHERE entity_type = 'export_request' ORDER BY id"
            ).fetchall()]
        for action in ["request_export", "approve_export", "authorize_export_download", "download_export", "approve_export_blocked"]:
            self.assertIn(action, actions)

    def test_business_visitor_can_browse_operations_but_not_sensitive_or_mutating_apis(self) -> None:
        with connection(self.db_path) as conn:
            conn.execute("UPDATE users SET status = '启用' WHERE id = 'USR-005'")
        visitor = {"X-User-Id": "USR-005"}
        session = self.client.get("/api/session", headers=visitor)
        self.assertEqual(session.status_code, 200, session.text)
        self.assertIn("video.view", session.json()["permissions"])
        self.assertNotIn("video.manage", session.json()["permissions"])
        self.assertEqual(self.client.get("/api/cameras", headers=visitor).status_code, 200)
        self.assertEqual(self.client.get("/api/datasets", headers=visitor).status_code, 200)
        for path in ["/api/users", "/api/settings", "/api/integrations", "/api/audit-logs", "/api/audit-logs/integrity", "/api/audit-logs/1", "/api/secrets", "/api/resources", "/api/resource-telemetry", "/api/deployments"]:
            denied = self.client.get(path, headers=visitor)
            self.assertEqual(denied.status_code, 403, "{}: {}".format(path, denied.text))
        denied_write = self.client.post(
            "/api/cameras", headers=visitor,
            json={"name": "访客不应创建", "group_name": "测试", "protocol": "RTSP", "algorithms": []},
        )
        self.assertEqual(denied_write.status_code, 403, denied_write.text)

    def test_camera_scope_filters_devices_tasks_alarms_and_overview(self) -> None:
        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE project_members SET camera_scope_json = ? WHERE project_id = 'PRJ-CVOPS' AND user_id = 'USR-003'",
                (json.dumps(["CAM-10109"]),),
            )
        operator = {"X-User-Id": "USR-003"}
        cameras = self.client.get("/api/cameras", headers=operator).json()
        self.assertEqual([item["id"] for item in cameras["items"]], ["CAM-10109"])
        self.assertTrue(all(item["camera_id"] == "CAM-10109" for item in self.client.get("/api/alarms", headers=operator).json()["items"]))
        self.assertTrue(all(item["camera_id"] == "CAM-10109" for item in self.client.get("/api/alarm-tasks", headers=operator).json()["items"]))
        self.assertEqual(self.client.get("/api/video-devices", headers=operator).json()["total"], 1)
        self.assertEqual(self.client.get("/api/overview", headers=operator).json()["cameras"]["total"], 1)

    def test_startup_quarantines_enabled_tasks_without_published_version(self) -> None:
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO alarm_tasks (id,name,camera_id,workflow_id,workflow_version,status,created_at,updated_at)
                   VALUES ('ALMTASK-0001','旧草稿任务','CAM-10109','WF-0001',0,'已启用','2026-07-27T00:00:00+08:00','2026-07-27T00:00:00+08:00')"""
            )
        with LifespanTestClient(create_app(self.db_path, allow_test_identity=True)) as startup_client:
            health = startup_client.get("/api/health").json()
            self.assertGreaterEqual(health["quarantined_alarm_tasks"], 1)
            with connection(self.db_path) as conn:
                row = conn.execute("SELECT status,last_run_status,last_error FROM alarm_tasks WHERE id = 'ALMTASK-0001'").fetchone()
            self.assertEqual(row["status"], "已停用")
            self.assertEqual(row["last_run_status"], "已阻止")
            self.assertIn("自动停用", row["last_error"])

    def test_startup_marks_interrupted_workflow_runs_as_failed(self) -> None:
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO workflow_runs
                   (id,project_id,workflow_id,version,status,execution_mode,processed_frames,candidate_events,
                    definition_snapshot_json,summary_json,error,started_at,completed_at)
                   VALUES ('WFRUN-INTERRUPTED','PRJ-CVOPS','WF-0001',1,'运行中','replay',0,0,
                           '{}','{}','','2026-07-27T00:00:00+08:00',NULL)"""
            )
        with LifespanTestClient(create_app(self.db_path, allow_test_identity=True)) as startup_client:
            health = startup_client.get("/api/health").json()
            self.assertGreaterEqual(health["recovered_workflow_runs"], 1)
            with connection(self.db_path) as conn:
                row = conn.execute(
                    "SELECT status,error,summary_json,completed_at FROM workflow_runs WHERE id = 'WFRUN-INTERRUPTED'"
                ).fetchone()
            self.assertEqual(row["status"], "失败")
            self.assertIn("服务进程已重启", row["error"])
            self.assertTrue(json.loads(row["summary_json"])["interrupted"])
            self.assertTrue(row["completed_at"])

    def test_workflow_run_history_is_paginated(self) -> None:
        workflow = self.client.post("/api/workflows", json={"name": "运行记录分页测试"}).json()
        with connection(self.db_path) as conn:
            for index in range(3):
                conn.execute(
                    """INSERT INTO workflow_runs
                       (id,project_id,workflow_id,version,status,execution_mode,processed_frames,candidate_events,
                        definition_snapshot_json,summary_json,error,started_at,completed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "WFRUN-PAGE-{}".format(index), DEFAULT_PROJECT_ID, workflow["id"], 1, "已完成", "dry_run",
                        index, 0, "{}", "{}", "", "2026-07-30T00:00:0{}+08:00".format(index),
                        "2026-07-30T00:00:0{}+08:00".format(index),
                    ),
                )

        first_page = self.client.get("/api/workflows/{}/runs?page=1&page_size=2".format(workflow["id"]))
        second_page = self.client.get("/api/workflows/{}/runs?page=2&page_size=2".format(workflow["id"]))

        self.assertEqual(first_page.status_code, 200, first_page.text)
        self.assertEqual(first_page.json()["total"], 3)
        self.assertEqual(first_page.json()["pages"], 2)
        self.assertEqual([item["id"] for item in first_page.json()["items"]], ["WFRUN-PAGE-2", "WFRUN-PAGE-1"])
        self.assertEqual([item["id"] for item in second_page.json()["items"]], ["WFRUN-PAGE-0"])

    def test_event_assignment_resolution_review_and_timeline(self) -> None:
        event_id = "EV-260718-1038"
        shift = self.create_active_on_call_shift()
        confirmed = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "confirm", "note": "确认存在明火"},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["state"], "待派单")

        missing_owner = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "dispatch", "note": "立即处置"},
        )
        self.assertEqual(missing_owner.status_code, 422, missing_owner.text)

        dispatched = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "dispatch", "assignee_user_id": "USR-003", "note": "10分钟内到场核验"},
        )
        self.assertEqual(dispatched.status_code, 200, dispatched.text)
        self.assertEqual(dispatched.json()["state"], "待接单")
        self.assertEqual(dispatched.json()["assignee_team"], "消防应急组")
        self.assertEqual(dispatched.json()["assignee"], "陈子安")
        self.assertEqual(dispatched.json()["assignee_user_id"], "USR-003")
        self.assertEqual(dispatched.json()["on_call_shift_id"], shift["id"])
        self.assertTrue(dispatched.json()["work_order_id"].startswith("WO-"))
        self.assertTrue(dispatched.json()["acceptance_deadline_at"])
        self.assertIsNone(dispatched.json()["resolution_deadline_at"])
        work_order_id = dispatched.json()["work_order_id"]

        premature_resolution = self.client.post(
            "/api/events/{}/transition".format(event_id),
            headers={"X-User-Id": "USR-003"},
            json={"action": "resolve", "note": "尚未接单就提交处置"},
        )
        self.assertEqual(premature_resolution.status_code, 409, premature_resolution.text)
        wrong_acceptor = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "accept", "note": "管理员代接单"},
        )
        self.assertEqual(wrong_acceptor.status_code, 403, wrong_acceptor.text)
        same_owner = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "reassign", "assignee_user_id": "USR-003", "note": "尝试重复派单"},
        )
        self.assertEqual(same_owner.status_code, 422, same_owner.text)
        reassigned = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "reassign", "assignee_user_id": "USR-001", "note": "原责任人临时离岗，改派备班"},
        )
        self.assertEqual(reassigned.status_code, 200, reassigned.text)
        self.assertEqual(reassigned.json()["state"], "待接单")
        self.assertEqual(reassigned.json()["work_order_id"], work_order_id)
        self.assertEqual(reassigned.json()["assignee_user_id"], "USR-001")
        self.assertEqual(reassigned.json()["assignee"], "平台管理员")
        old_owner_accept = self.client.post(
            "/api/events/{}/transition".format(event_id),
            headers={"X-User-Id": "USR-003"},
            json={"action": "accept", "note": "原责任人尝试接单"},
        )
        self.assertEqual(old_owner_accept.status_code, 403, old_owner_accept.text)
        accepted = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "accept", "note": "新责任人确认接单"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["state"], "处置中")
        self.assertTrue(accepted.json()["accepted_at"])
        self.assertTrue(accepted.json()["resolution_deadline_at"])

        arrived, attachment, _ = self.arrive_and_upload_event(event_id, user_id="USR-001")
        self.assertEqual(arrived["arrival_note"], "已到达告警点位，确认现场位置并开始处置")
        self.assertTrue(attachment["available"])
        resolved = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "resolve", "note": "现场明火已扑灭并完成复查"},
        )
        self.assertEqual(resolved.json()["state"], "待复核")
        closed = self.client.post(
            "/api/events/{}/transition".format(event_id),
            headers={"X-User-Id": "USR-003"},
            json={"action": "close", "note": "证据完整，风险已解除"},
        )
        payload = closed.json()
        self.assertEqual(payload["state"], "已闭环")
        self.assertEqual(payload["resolution_note"], "现场明火已扑灭并完成复查")
        self.assertEqual(payload["review_note"], "证据完整，风险已解除")
        self.assertEqual(
            [item["action"] for item in payload["timeline"]][-6:],
            ["dispatch", "reassign", "accept", "arrive", "upload_attachment", "resolve", "close"][-6:],
        )

    def test_event_disposition_requires_current_round_image_evidence(self) -> None:
        event_id = "EV-260718-1038"
        self.create_active_on_call_shift()
        self.assertEqual(self.client.post(
            "/api/events/{}/transition".format(event_id), json={"action": "confirm", "note": "确认有效"},
        ).status_code, 200)
        self.assertEqual(self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "dispatch", "assignee_user_id": "USR-003", "note": "立即到场"},
        ).status_code, 200)
        self.assertEqual(self.client.post(
            "/api/events/{}/transition".format(event_id), headers={"X-User-Id": "USR-003"},
            json={"action": "accept", "note": "确认接单"},
        ).status_code, 200)

        no_arrival = self.client.post(
            "/api/events/{}/transition".format(event_id), headers={"X-User-Id": "USR-003"},
            json={"action": "resolve", "note": "仅填写文字"},
        )
        self.assertEqual(no_arrival.status_code, 409, no_arrival.text)
        self.assertIn("到场反馈", no_arrival.text)
        wrong_arrival = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "arrive", "note": "管理员代替责任人反馈"},
        )
        self.assertEqual(wrong_arrival.status_code, 403, wrong_arrival.text)
        arrived = self.client.post(
            "/api/events/{}/transition".format(event_id), headers={"X-User-Id": "USR-003"},
            json={"action": "arrive", "note": "已到场，确认火点位于设备东侧"},
        )
        self.assertEqual(arrived.status_code, 200, arrived.text)
        self.assertFalse(arrived.json()["disposition_evidence_ready"])

        fake_image = self.client.post(
            "/api/events/{}/attachments".format(event_id), headers={"X-User-Id": "USR-003"},
            files=[("files", ("伪造.jpg", b"not-an-image", "image/jpeg"))],
        )
        self.assertEqual(fake_image.status_code, 422, fake_image.text)
        no_image = self.client.post(
            "/api/events/{}/transition".format(event_id), headers={"X-User-Id": "USR-003"},
            json={"action": "resolve", "note": "仍然只有文字"},
        )
        self.assertEqual(no_image.status_code, 409, no_image.text)
        self.assertIn("现场照片", no_image.text)

        image = np.zeros((18, 28, 3), dtype=np.uint8)
        image[:, :, 1] = 180
        encoded_ok, encoded = cv2.imencode(".png", image)
        self.assertTrue(encoded_ok)
        image_bytes = encoded.tobytes()
        uploaded = self.client.post(
            "/api/events/{}/attachments".format(event_id), headers={"X-User-Id": "USR-003"},
            files=[("files", ("现场.png", image_bytes, "image/png"))],
            data={"caption": "火点处置前现场"},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        attachment = uploaded.json()["items"][0]
        self.assertTrue(attachment["available"])
        downloaded = self.client.get(attachment["download_uri"], headers={"X-User-Id": "USR-003"})
        self.assertEqual(downloaded.status_code, 200, downloaded.text)
        self.assertEqual(downloaded.headers["content-type"], "image/png")
        self.assertEqual(downloaded.content, image_bytes)

        duplicate = self.client.post(
            "/api/events/{}/attachments".format(event_id), headers={"X-User-Id": "USR-003"},
            files=[("files", ("重复.png", image_bytes, "image/png"))],
        )
        self.assertEqual(duplicate.status_code, 201, duplicate.text)
        self.assertEqual(duplicate.json()["uploaded"], 0)
        self.assertEqual(duplicate.json()["duplicates"], 1)

        resolved = self.client.post(
            "/api/events/{}/transition".format(event_id), headers={"X-User-Id": "USR-003"},
            json={"action": "resolve", "note": "完成灭火并清理周边可燃物"},
        )
        self.assertEqual(resolved.status_code, 200, resolved.text)
        self.assertTrue(resolved.json()["disposition_evidence_ready"])
        attachment_path = Path(self.temp_dir.name) / "event_artifacts" / event_id / attachment["uri"]
        attachment_path.unlink()
        missing_file = self.client.post(
            "/api/events/{}/transition".format(event_id), json={"action": "close", "note": "复核通过"},
        )
        self.assertEqual(missing_file.status_code, 409, missing_file.text)
        self.assertIn("文件缺失", missing_file.text)
        attachment_path.write_bytes(image_bytes)
        closed = self.client.post(
            "/api/events/{}/transition".format(event_id), json={"action": "close", "note": "证据可读，复核通过"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        blocked_delete = self.client.delete("/api/events/{}".format(event_id))
        self.assertEqual(blocked_delete.status_code, 409, blocked_delete.text)
        self.assertIn("现场图片证据", blocked_delete.text)

    def test_external_work_order_connector_event_sync_retry_and_secret_redaction(self) -> None:
        class WorkOrderHandler(BaseHTTPRequestHandler):
            requests = []
            fail_next = False
            sequence = 0

            def handle_request(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                self.__class__.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "authorization": self.headers.get("Authorization", ""),
                    "body": body,
                })
                if self.__class__.fail_next:
                    self.__class__.fail_next = False
                    payload = json.dumps({"error": "temporary unavailable"}).encode("utf-8")
                    self.send_response(500)
                elif self.command == "POST":
                    self.__class__.sequence += 1
                    ticket_id = "EXT-{:03d}".format(self.__class__.sequence)
                    payload = json.dumps({
                        "data": {"id": ticket_id, "url": "http://work-orders.local/tickets/{}".format(ticket_id)}
                    }).encode("utf-8")
                    self.send_response(201)
                else:
                    ticket_id = self.path.rsplit("/", 1)[-1]
                    payload = json.dumps({
                        "data": {"id": ticket_id, "url": "http://work-orders.local/tickets/{}".format(ticket_id)},
                        "updated": True,
                    }).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:
                self.handle_request()

            def do_PATCH(self) -> None:
                self.handle_request()

            def log_message(self, *_: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), WorkOrderHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        credential = "work-order-token-must-stay-encrypted"
        endpoint = "http://127.0.0.1:{}/tickets".format(server.server_address[1])
        try:
            created = self.client.post("/api/work-order-connectors", json={
                "name": "本机工单闭环验收",
                "provider": "generic_rest",
                "endpoint": endpoint,
                "auth_mode": "bearer",
                "credential": credential,
                "create_method": "POST",
                "update_method": "PATCH",
                "update_url_template": endpoint + "/{ticket_id}",
                "ticket_id_field": "data.id",
                "ticket_url_field": "data.url",
                "max_attempts": 3,
                "timeout_seconds": 3,
            })
            self.assertEqual(created.status_code, 201, created.text)
            connector = created.json()
            connector_id = connector["id"]
            self.assertTrue(connector["has_credential"])
            self.assertNotIn("secret_ref", connector)
            self.assertNotIn(credential, created.text)

            tested = self.client.post("/api/work-order-connectors/{}/test".format(connector_id))
            self.assertEqual(tested.status_code, 200, tested.text)
            self.assertEqual(tested.json()["status"], "delivered")
            self.assertTrue(tested.json()["remote_ticket_id"].startswith("EXT-"))
            self.assertEqual(WorkOrderHandler.requests[-1]["authorization"], "Bearer {}".format(credential))

            self.create_active_on_call_shift()
            event_id = "EV-260718-1038"
            confirmed = self.client.post(
                "/api/events/{}/transition".format(event_id), json={"action": "confirm", "note": "确认有效"},
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            dispatched = self.client.post(
                "/api/events/{}/transition".format(event_id),
                json={"action": "dispatch", "assignee_user_id": "USR-003", "note": "立即到场处置"},
            )
            self.assertEqual(dispatched.status_code, 200, dispatched.text)
            create_sync = next(item for item in dispatched.json()["external_work_orders"] if item["operation"] == "create")
            self.assertEqual(create_sync["status"], "pending")
            delivered_create = self.client.post("/api/work-order-syncs/{}/retry".format(create_sync["id"]))
            self.assertEqual(delivered_create.status_code, 200, delivered_create.text)
            self.assertEqual(delivered_create.json()["status"], "delivered")
            remote_ticket_id = delivered_create.json()["remote_ticket_id"]

            reassigned = self.client.post(
                "/api/events/{}/transition".format(event_id),
                json={"action": "reassign", "assignee_user_id": "USR-001", "note": "改派当前备班继续处置"},
            )
            self.assertEqual(reassigned.status_code, 200, reassigned.text)
            reassign_sync = next(item for item in reassigned.json()["external_work_orders"] if item["operation"] == "reassign")
            delivered_reassign = self.client.post("/api/work-order-syncs/{}/retry".format(reassign_sync["id"]))
            self.assertEqual(delivered_reassign.status_code, 200, delivered_reassign.text)
            self.assertEqual(delivered_reassign.json()["status"], "delivered")
            self.assertEqual(delivered_reassign.json()["remote_ticket_id"], remote_ticket_id)

            accepted = self.client.post(
                "/api/events/{}/transition".format(event_id),
                json={"action": "accept", "note": "确认接单"},
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            accept_sync = next(item for item in accepted.json()["external_work_orders"] if item["operation"] == "accept")
            delivered_accept = self.client.post("/api/work-order-syncs/{}/retry".format(accept_sync["id"]))
            self.assertEqual(delivered_accept.status_code, 200, delivered_accept.text)
            self.assertEqual(delivered_accept.json()["status"], "delivered")
            self.assertEqual(delivered_accept.json()["remote_ticket_id"], remote_ticket_id)

            arrived, attachment, _ = self.arrive_and_upload_event(event_id, user_id="USR-001")
            self.assertTrue(attachment["available"])
            arrive_sync = next(item for item in arrived["external_work_orders"] if item["operation"] == "arrive")
            delivered_arrive = self.client.post("/api/work-order-syncs/{}/retry".format(arrive_sync["id"]))
            self.assertEqual(delivered_arrive.status_code, 200, delivered_arrive.text)
            self.assertEqual(delivered_arrive.json()["status"], "delivered")
            self.assertEqual(delivered_arrive.json()["remote_ticket_id"], remote_ticket_id)

            resolved = self.client.post(
                "/api/events/{}/transition".format(event_id),
                json={"action": "resolve", "note": "现场明火已扑灭"},
            )
            resolve_sync = next(item for item in resolved.json()["external_work_orders"] if item["operation"] == "resolve")
            WorkOrderHandler.fail_next = True
            event_retry_path = "/api/events/{}/work-order-syncs/{}/retry".format(event_id, resolve_sync["id"])
            failed_once = self.client.post(event_retry_path, headers={"X-User-Id": "USR-003"})
            self.assertEqual(failed_once.status_code, 200, failed_once.text)
            self.assertEqual(failed_once.json()["status"], "retrying")
            recovered = self.client.post(event_retry_path, headers={"X-User-Id": "USR-003"})
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.json()["status"], "delivered")
            self.assertEqual(WorkOrderHandler.requests[-1]["method"], "PATCH")
            self.assertEqual(WorkOrderHandler.requests[-1]["path"], "/tickets/{}".format(remote_ticket_id))

            closed = self.client.post(
                "/api/events/{}/transition".format(event_id),
                headers={"X-User-Id": "USR-003"},
                json={"action": "close", "note": "复核通过并闭环"},
            )
            close_sync = next(item for item in closed.json()["external_work_orders"] if item["operation"] == "close")
            delivered_close = self.client.post("/api/work-order-syncs/{}/retry".format(close_sync["id"]))
            self.assertEqual(delivered_close.json()["status"], "delivered")
            self.assertEqual(delivered_close.json()["remote_ticket_id"], remote_ticket_id)

            detail = self.client.get("/api/events/{}".format(event_id)).json()
            self.assertEqual(
                [item["operation"] for item in detail["external_work_orders"][:6]],
                ["close", "resolve", "arrive", "accept", "reassign", "create"],
            )
            blocked_delete = self.client.delete("/api/events/{}".format(event_id))
            self.assertEqual(blocked_delete.status_code, 409, blocked_delete.text)
            self.assertIn("外部工单同步证据", blocked_delete.text)

            with connection(self.db_path) as conn:
                secret = conn.execute(
                    "SELECT encrypted_value,status FROM secrets WHERE project_id = ? AND namespace = 'work-order'",
                    (DEFAULT_PROJECT_ID,),
                ).fetchone()
                self.assertIsNotNone(secret)
                self.assertNotIn(credential, str(secret["encrypted_value"]))
            syncs = self.client.get("/api/work-order-syncs?connector_id={}".format(connector_id)).json()
            self.assertGreaterEqual(syncs["total"], 6)
            self.assertNotIn(credential, json.dumps(syncs, ensure_ascii=False))

            stale_timestamp = (datetime.now().astimezone() - timedelta(minutes=2)).isoformat(timespec="seconds")
            stale_payload = json.dumps({
                "source": "cv-operations-platform", "operation": "test", "test": True,
                "internal_work_order_id": "TEST-RESTART-RECOVERY", "title": "重启恢复验收工单",
            }, ensure_ascii=False)
            with connection(self.db_path) as conn:
                conn.execute(
                    """INSERT INTO work_order_syncs
                       (id,project_id,event_id,connector_id,internal_work_order_id,operation,operation_key,payload_json,
                        status,attempt_count,max_attempts,next_attempt_at,lease_owner,lease_expires_at,created_at,updated_at)
                       VALUES ('WOS-STALE-LEASE',?,NULL,?,'TEST-RESTART-RECOVERY','test','test:restart-recovery',?,
                               'sending',0,3,?,'stopped-process',?,?,?)""",
                    (DEFAULT_PROJECT_ID, connector_id, stale_payload, stale_timestamp, stale_timestamp, stale_timestamp, stale_timestamp),
                )
            with LifespanTestClient(create_app(self.db_path, allow_test_identity=True)) as restarted_client:
                deadline = time.time() + 8
                recovered_status = "sending"
                while time.time() < deadline:
                    recovered_status = restarted_client.get("/api/work-order-syncs/WOS-STALE-LEASE").json()["status"]
                    if recovered_status == "delivered":
                        break
                    time.sleep(0.2)
                self.assertEqual(recovered_status, "delivered")

            deleted = self.client.delete("/api/work-order-connectors/{}".format(connector_id))
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertEqual(self.client.get("/api/work-order-connectors").json()["total"], 0)
            with connection(self.db_path) as conn:
                self.assertEqual(
                    conn.execute("SELECT status FROM secrets WHERE namespace = 'work-order'").fetchone()["status"],
                    "已停用",
                )
                self.assertGreaterEqual(
                    conn.execute("SELECT COUNT(*) FROM work_order_syncs WHERE connector_id = ?", (connector_id,)).fetchone()[0],
                    4,
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_on_call_roster_sla_escalation_and_review_separation(self) -> None:
        shift = self.create_active_on_call_shift()
        roster = self.client.get("/api/on-call-shifts")
        self.assertEqual(roster.status_code, 200, roster.text)
        self.assertEqual(roster.json()["active"][0]["id"], shift["id"])
        self.assertEqual(roster.json()["active"][0]["user_name"], "陈子安")

        duplicate = self.client.post("/api/on-call-shifts", json={
            "team_name": "消防应急组",
            "user_id": "USR-003",
            "starts_at": shift["starts_at"],
            "ends_at": shift["ends_at"],
        })
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

        event_id = "EV-260718-1038"
        confirmed = self.client.post(
            "/api/events/{}/transition".format(event_id), json={"action": "confirm", "note": "确认有效"},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertTrue(confirmed.json()["dispatch_deadline_at"])
        expired = (datetime.now().astimezone() - timedelta(minutes=1)).isoformat(timespec="seconds")
        with connection(self.db_path) as conn:
            conn.execute("UPDATE events SET dispatch_deadline_at = ? WHERE id = ?", (expired, event_id))
        escalated = process_event_sla_escalations(self.db_path)
        self.assertEqual(escalated["dispatch"], 1)
        self.assertGreaterEqual(escalated["notifications"], 1)

        dispatched = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "dispatch", "assignee_user_id": "USR-003", "note": "立即现场核验"},
        )
        self.assertEqual(dispatched.status_code, 200, dispatched.text)
        self.assertEqual(dispatched.json()["state"], "待接单")
        self.assertTrue(dispatched.json()["acceptance_deadline_at"])
        self.assertIsNone(dispatched.json()["resolution_deadline_at"])
        handover = self.client.get("/api/on-call-shifts/handover?hours=24")
        self.assertEqual(handover.status_code, 200, handover.text)
        handover_body = handover.json()
        self.assertGreaterEqual(handover_body["summary"]["active_shift_count"], 1)
        self.assertGreaterEqual(handover_body["summary"]["open_events"], 1)
        shift_report = next(item for item in handover_body["shifts"] if item["id"] == shift["id"])
        self.assertGreaterEqual(shift_report["linked_events"], 1)
        handover_event = next(item for item in handover_body["handover_items"] if item["id"] == event_id)
        self.assertEqual(handover_event["state"], "待接单")
        self.assertEqual(handover_event["assignee"], "陈子安")
        self.assertTrue(handover_event["work_order_id"])
        self.assertEqual(handover_event["stage_label"], "等待接单")
        with connection(self.db_path) as conn:
            conn.execute("UPDATE events SET acceptance_deadline_at = ? WHERE id = ?", (expired, event_id))
        acceptance_escalated = process_event_sla_escalations(self.db_path)
        self.assertEqual(acceptance_escalated["acceptance"], 1)
        accepted = self.client.post(
            "/api/events/{}/transition".format(event_id), headers={"X-User-Id": "USR-003"},
            json={"action": "accept", "note": "确认接单并开始现场处置"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["state"], "处置中")
        self.assertTrue(accepted.json()["accepted_at"])
        self.assertTrue(accepted.json()["resolution_deadline_at"])
        accepted_handover = self.client.get("/api/on-call-shifts/handover?hours=24").json()
        accepted_event = next(item for item in accepted_handover["handover_items"] if item["id"] == event_id)
        self.assertEqual(accepted_event["state"], "处置中")
        self.assertEqual(accepted_event["stage_label"], "等待到场反馈")
        arrived, attachment, _ = self.arrive_and_upload_event(event_id, user_id="USR-003")
        self.assertTrue(arrived["disposition_evidence_ready"] is False)
        self.assertTrue(attachment["available"])
        arrived_handover = self.client.get("/api/on-call-shifts/handover?hours=24").json()
        arrived_event = next(item for item in arrived_handover["handover_items"] if item["id"] == event_id)
        self.assertEqual(arrived_event["stage_label"], "现场处置")
        resolved = self.client.post(
            "/api/events/{}/transition".format(event_id), headers={"X-User-Id": "USR-003"},
            json={"action": "resolve", "note": "已完成现场处置并上传证据"},
        )
        self.assertEqual(resolved.status_code, 200, resolved.text)
        self.assertTrue(resolved.json()["review_deadline_at"])
        self_review = self.client.post(
            "/api/events/{}/transition".format(event_id), headers={"X-User-Id": "USR-003"},
            json={"action": "close", "note": "自行复核"},
        )
        self.assertEqual(self_review.status_code, 409, self_review.text)
        closed = self.client.post(
            "/api/events/{}/transition".format(event_id), json={"action": "close", "note": "管理员复核通过"},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(closed.json()["reviewer_id"], "USR-001")
        self.assertEqual(closed.json()["reviewer"], "平台管理员")

    def test_event_history_migration_is_previewed_hashed_and_traceable(self) -> None:
        camera_id = self.client.get("/api/cameras").json()["items"][0]["id"]
        baseline = self.client.get("/api/events").json()["total"]
        rows = [
            ("EV-MIG-001", "2026-07-20T10:00:00+08:00", 0.55),
            ("EV-MIG-002", "2026-07-20T10:04:00+08:00", 0.82),
            ("EV-MIG-003", "2026-07-20T10:08:00+08:00", 0.71),
            ("EV-MIG-004", "2026-07-20T10:20:00+08:00", 0.63),
        ]
        with connection(self.db_path) as conn:
            conn.execute("UPDATE events SET migration_run_id = 'TEST-EXCLUDED' WHERE migration_run_id = ''")
            conn.executemany(
                """INSERT INTO events
                   (id,project_id,type,place,camera_id,detected_at,confidence,level,state,model_version,workflow_version,
                    vlm_result,evidence_uri,created_at,updated_at)
                   VALUES (?,'PRJ-CVOPS','测试火情历史聚合','迁移测试点位',?,?,?,?,'待研判','YOLO Test v1','WF-MIG v1','{}','',?,?)""",
                [
                    (event_id, camera_id, detected_at, confidence, "高" if confidence >= 0.8 else "中", detected_at, detected_at)
                    for event_id, detected_at, confidence in rows
                ],
            )
        self.assertEqual(self.client.get("/api/events").json()["total"], baseline + 4)

        preview = self.client.post("/api/events/migrations/preview", json={"window_seconds": 300})
        self.assertEqual(preview.status_code, 201, preview.text)
        plan = preview.json()
        self.assertEqual(plan["eligible_count"], 4)
        self.assertEqual(plan["canonical_count"], 2)
        self.assertEqual(plan["alias_count"], 2)
        self.assertEqual(plan["occurrence_count"], 4)
        self.assertFalse(plan["policy"]["physical_delete"])

        wrong_hash = self.client.post(
            "/api/events/migrations/{}/execute".format(plan["id"]), json={"plan_hash": "0" * 64},
        )
        self.assertEqual(wrong_hash.status_code, 409, wrong_hash.text)
        with connection(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE id LIKE 'EV-MIG-%'").fetchone()[0], 4)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE id LIKE 'EV-MIG-%' AND merged_into_event_id IS NOT NULL").fetchone()[0], 0)

        executed = self.client.post(
            "/api/events/migrations/{}/execute".format(plan["id"]), json={"plan_hash": plan["plan_hash"]},
        )
        self.assertEqual(executed.status_code, 200, executed.text)
        result = executed.json()["result"]
        self.assertEqual(result["canonical_count"], 2)
        self.assertEqual(result["alias_count"], 2)
        self.assertEqual(result["occurrence_count"], 4)
        self.assertEqual(result["physical_deleted"], 0)
        self.assertEqual(self.client.get("/api/events").json()["total"], baseline + 2)

        alias = self.client.get("/api/events/EV-MIG-002")
        self.assertEqual(alias.status_code, 200, alias.text)
        self.assertEqual(alias.json()["id"], "EV-MIG-001")
        self.assertEqual(alias.json()["requested_event_id"], "EV-MIG-002")
        self.assertTrue(alias.json()["migrated_alias"])
        occurrences = self.client.get("/api/events/EV-MIG-002/occurrences")
        self.assertEqual(occurrences.status_code, 200, occurrences.text)
        self.assertEqual(occurrences.json()["canonical_event_id"], "EV-MIG-001")
        self.assertEqual(occurrences.json()["total"], 3)
        self.assertEqual({item["source_event_id"] for item in occurrences.json()["items"]}, {"EV-MIG-001", "EV-MIG-002", "EV-MIG-003"})
        with connection(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE id LIKE 'EV-MIG-%'").fetchone()[0], 4)
            migration = conn.execute("SELECT status FROM event_migration_runs WHERE id = ?", (plan["id"],)).fetchone()
            actions = {row["action"] for row in conn.execute(
                "SELECT action FROM audit_logs WHERE entity_id = ?", (plan["id"],)
            ).fetchall()}
        self.assertEqual(migration["status"], "已执行")
        self.assertEqual(actions, {"preview_migration", "execute_migration"})

        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO events
                   (id,project_id,type,place,camera_id,detected_at,confidence,level,state,model_version,workflow_version,
                    vlm_result,evidence_uri,created_at,updated_at)
                   VALUES ('EV-MIG-STALE','PRJ-CVOPS','测试变更失效','迁移测试点位',?,'2026-07-21T10:00:00+08:00',
                           0.5,'中','待研判','YOLO Test v1','WF-MIG v1','{}','','2026-07-21T10:00:00+08:00','2026-07-21T10:00:00+08:00')""",
                (camera_id,),
            )
        stale_preview = self.client.post("/api/events/migrations/preview", json={"window_seconds": 300}).json()
        with connection(self.db_path) as conn:
            conn.execute("UPDATE events SET confidence = 0.9 WHERE id = 'EV-MIG-STALE'")
        stale_execute = self.client.post(
            "/api/events/migrations/{}/execute".format(stale_preview["id"]),
            json={"plan_hash": stale_preview["plan_hash"]},
        )
        self.assertEqual(stale_execute.status_code, 409, stale_execute.text)
        with connection(self.db_path) as conn:
            stale_run = conn.execute("SELECT status FROM event_migration_runs WHERE id = ?", (stale_preview["id"],)).fetchone()
            stale_event = conn.execute("SELECT merged_into_event_id,migration_run_id FROM events WHERE id = 'EV-MIG-STALE'").fetchone()
        self.assertEqual(stale_run["status"], "已失效")
        self.assertFalse(stale_event["merged_into_event_id"])
        self.assertFalse(stale_event["migration_run_id"])

    def test_event_rejection_persists_real_feedback_sample_and_dataset_version(self) -> None:
        event_id = "EV-260718-1038"
        dataset = self.client.get("/api/datasets").json()["items"][0]
        node_id = "feedback-node"
        run_id = "WFRUN-FEEDBACK"
        node_key = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:16]
        artifact_dir = Path(self.temp_dir.name) / "workflow_artifacts" / run_id
        artifact_dir.mkdir(parents=True)
        image = np.full((120, 200, 3), 80, dtype=np.uint8)
        cv2.putText(image, "false alarm", (18, 64), cv2.FONT_HERSHEY_SIMPLEX, .55, (255, 255, 255), 2)
        self.assertTrue(cv2.imwrite(str(artifact_dir / "{}-00.jpg".format(node_key)), image))
        evidence_uri = "/api/workflow-runs/{}/artifacts/{}/0".format(run_id, node_id)
        with connection(self.db_path) as conn:
            conn.execute("UPDATE events SET evidence_uri = ? WHERE id = ?", (evidence_uri, event_id))
            actual_before = int(conn.execute("SELECT COUNT(*) FROM dataset_samples WHERE dataset_id = ?", (dataset["id"],)).fetchone()[0])

        rejected = self.client.post(
            "/api/events/{}/transition".format(event_id),
            json={"action": "reject", "note": "反光被误识别为明火", "feedback_dataset_id": dataset["id"]},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["state"], "已驳回")
        with connection(self.db_path) as conn:
            updated = conn.execute("SELECT version,sample_count FROM datasets WHERE id = ?", (dataset["id"],)).fetchone()
            actual_after = int(conn.execute("SELECT COUNT(*) FROM dataset_samples WHERE dataset_id = ?", (dataset["id"],)).fetchone()[0])
            sample = conn.execute("SELECT * FROM dataset_samples WHERE dataset_id = ? ORDER BY created_at DESC LIMIT 1", (dataset["id"],)).fetchone()
        self.assertEqual(actual_after, actual_before + 1)
        self.assertEqual(int(updated["sample_count"]), actual_after)
        self.assertEqual(int(updated["version"]), int(dataset["version"]) + 1)
        self.assertEqual(sample["source"], "event:{}".format(event_id))
        self.assertTrue((Path(self.temp_dir.name) / "dataset_artifacts" / dataset["id"] / sample["uri"]).is_file())

    def test_single_management_space_ignores_legacy_project_header(self) -> None:
        default_overview = self.client.get("/api/overview")
        legacy_header_overview = self.client.get("/api/overview", headers={"X-Project-Id": "PRJ-LEGACY"})
        self.assertEqual(default_overview.status_code, 200, default_overview.text)
        self.assertEqual(legacy_header_overview.status_code, 200, legacy_header_overview.text)
        self.assertEqual(default_overview.json()["cameras"], legacy_header_overview.json()["cameras"])
        self.assertEqual(default_overview.json()["assets"], legacy_header_overview.json()["assets"])
        session = self.client.get("/api/session", headers={"X-Project-Id": "PRJ-LEGACY"})
        self.assertEqual(session.status_code, 200, session.text)
        self.assertEqual(session.json()["project"]["id"], "PRJ-CVOPS")
        self.assertEqual(len(session.json()["projects"]), 1)
        project_create = self.client.post(
            "/api/projects",
            json={"workspace_id": "WKS-CITY", "name": "不应创建", "code": "NO-SPLIT", "environment": "测试"},
        )
        self.assertEqual(project_create.status_code, 409, project_create.text)
        self.assertIn("统一管理空间", project_create.json()["detail"])

    def test_alarm_task_binds_camera_and_saved_workflow(self) -> None:
        camera = self.client.get("/api/cameras").json()["items"][0]
        workflow = self.client.get("/api/workflows").json()["items"][0]
        created = self.client.post("/api/alarm-tasks", json={
            "name": "单元测试视频告警任务",
            "camera_id": camera["id"],
            "workflow_id": workflow["id"],
            "severity": "高",
            "status": "已停用",
            "schedule_mode": "manual",
            "min_interval_seconds": 60,
            "config": {
                "max_frames": 5, "max_inference_frames": 2,
                "max_consecutive_failures": 2, "circuit_recovery_seconds": 60,
                "max_retries": 2, "retry_base_seconds": 1, "retry_max_seconds": 4,
            },
        })
        self.assertEqual(created.status_code, 201, created.text)
        task_id = created.json()["id"]
        listed = self.client.get("/api/alarm-tasks").json()["items"]
        task = next(item for item in listed if item["id"] == task_id)
        self.assertEqual(task["camera_name"], camera["name"])
        self.assertEqual(task["workflow_name"], workflow["name"])
        bound_version = task["workflow_version"]
        current = self.client.get("/api/workflows/{}".format(workflow["id"])).json()
        saved = self.client.put(
            "/api/workflows/{}".format(workflow["id"]),
            json={"name": current["name"] + " 新草稿", "definition": current["definition"]},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        republished = self.client.post("/api/workflows/{}/publish".format(workflow["id"]))
        self.assertEqual(republished.status_code, 200, republished.text)
        self.assertGreater(republished.json()["published_version"], bound_version)
        pinned = next(item for item in self.client.get("/api/alarm-tasks").json()["items"] if item["id"] == task_id)
        self.assertEqual(pinned["workflow_version"], bound_version)
        exact_run = self.client.post(
            "/api/workflows/{}/runs".format(workflow["id"]),
            json={"mode": "dry_run", "input": {"task_id": task_id, "workflow_version": bound_version}},
        )
        self.assertEqual(exact_run.status_code, 201, exact_run.text)
        self.assertEqual(exact_run.json()["version"], bound_version)
        rejected_draft = self.client.post(
            "/api/workflows/{}/runs".format(workflow["id"]),
            json={"mode": "dry_run", "input": {"task_id": task_id, "use_draft": True}},
        )
        self.assertEqual(rejected_draft.status_code, 409, rejected_draft.text)
        enabled = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "enable"})
        self.assertEqual(enabled.status_code, 409, enabled.text)
        self.assertIn("识别节点未绑定可追踪模型", enabled.json()["detail"])
        disabled = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "disable"})
        self.assertEqual(disabled.status_code, 200, disabled.text)

        idempotent_input = {
            "task_id": task_id, "workflow_version": bound_version,
            "idempotency_key": "scheduled-regression-slot", "task_trigger": "scheduled",
        }
        first_slot = self.client.post(
            "/api/workflows/{}/runs".format(workflow["id"]),
            json={"mode": "dry_run", "input": idempotent_input},
        )
        repeated_slot = self.client.post(
            "/api/workflows/{}/runs".format(workflow["id"]),
            json={"mode": "dry_run", "input": idempotent_input},
        )
        self.assertEqual(first_slot.status_code, 201, first_slot.text)
        self.assertEqual(repeated_slot.status_code, 201, repeated_slot.text)
        self.assertEqual(repeated_slot.json()["id"], first_slot.json()["id"])

        successful_execution = WorkflowExecutionResult(
            traces=[], processed_frames=1, candidate_events=0,
            summary={"trace_complete": True, "real_media_decoded": True}, events=[],
        )
        with patch.object(
            self.client.app.state.workflow_executor,
            "execute",
            side_effect=[RuntimeError("连接超时"), successful_execution],
        ), patch("server.app.time.sleep") as retry_sleep:
            recovered = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "run_once"})
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["run"]["status"], "已完成")
        self.assertEqual(recovered.json()["run"]["attempt_number"], 2)
        self.assertEqual(recovered.json()["run"]["attempt_limit"], 3)
        retry_summary = recovered.json()["run"]["summary"]["retry"]
        self.assertEqual(retry_summary["attempts_made"], 2)
        self.assertTrue(retry_summary["recovered"])
        self.assertFalse(retry_summary["exhausted"])
        self.assertEqual(len(retry_summary["attempts"]), 2)
        retry_sleep.assert_called_once_with(1)

        with patch.object(self.client.app.state.workflow_executor, "execute", side_effect=RuntimeError("强制任务失败")):
            first_failure = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "run_once"})
            second_failure = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "run_once"})
        self.assertEqual(first_failure.status_code, 200, first_failure.text)
        self.assertEqual(first_failure.json()["run"]["status"], "失败")
        self.assertEqual(second_failure.status_code, 200, second_failure.text)
        protected = next(item for item in self.client.get("/api/alarm-tasks").json()["items"] if item["id"] == task_id)
        self.assertEqual(protected["circuit_state"], "open")
        self.assertEqual(protected["last_run_status"], "已熔断")
        self.assertEqual(protected["consecutive_failures"], 2)
        self.assertEqual(protected["slo"]["runs"], 5)
        self.assertEqual(protected["slo"]["successful_runs"], 3)
        self.assertEqual(protected["slo"]["failed_runs"], 2)
        self.assertEqual(protected["slo"]["success_rate"], 60.0)
        self.assertEqual(protected["slo"]["retried_runs"], 1)
        self.assertEqual(protected["slo"]["retry_attempts"], 1)
        self.assertEqual(protected["slo"]["recovered_runs"], 1)
        self.assertEqual(protected["slo"]["retry_rate"], 20.0)
        history = self.client.get("/api/alarm-tasks/{}/runs?limit=10".format(task_id))
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json()["total"], 5)
        self.assertTrue(all(item["task_id"] == task_id for item in history.json()["items"]))
        reset = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "reset_circuit"})
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(reset.json()["circuit_state"], "closed")
        self.assertEqual(reset.json()["consecutive_failures"], 0)

        deleted = self.client.delete("/api/alarm-tasks/{}".format(task_id))
        self.assertEqual(deleted.status_code, 200, deleted.text)
        with connection(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM workflow_runs WHERE task_id = ?", (task_id,)).fetchone()[0], 6)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM workflow_runs WHERE task_id = ? AND is_final_attempt = 0", (task_id,)).fetchone()[0], 1)
        unpublished = self.client.post("/api/workflows", json={"name": "未发布工作流"})
        rejected_task = self.client.post("/api/alarm-tasks", json={
            "name": "不应创建的草稿任务", "camera_id": camera["id"], "workflow_id": unpublished.json()["id"],
            "status": "已停用", "schedule_mode": "manual",
        })
        self.assertEqual(rejected_task.status_code, 409, rejected_task.text)

    def test_alarm_task_stability_requires_complete_24_hour_evidence(self) -> None:
        camera = self.client.get("/api/cameras").json()["items"][0]
        workflow = next(
            item for item in self.client.get("/api/workflows").json()["items"]
            if item["published_version"] > 0
        )
        created = self.client.post("/api/alarm-tasks", json={
            "name": "24小时长稳门禁回归任务",
            "camera_id": camera["id"],
            "workflow_id": workflow["id"],
            "workflow_version": workflow["published_version"],
            "severity": "高",
            "status": "已停用",
            "schedule_mode": "manual",
            "min_interval_seconds": 21600,
        })
        self.assertEqual(created.status_code, 201, created.text)
        task_id = created.json()["id"]
        manual = next(item for item in self.client.get("/api/alarm-tasks").json()["items"] if item["id"] == task_id)
        self.assertEqual(manual["slo"]["stability"]["status"], "not_applicable")

        current = datetime.now().astimezone()
        run_offsets = [
            timedelta(hours=23, minutes=59),
            timedelta(hours=18),
            timedelta(hours=12),
            timedelta(hours=6),
            timedelta(minutes=1),
        ]
        with connection(self.db_path) as conn:
            conn.execute(
                """UPDATE alarm_tasks SET status = '已启用', schedule_mode = 'continuous',
                   min_interval_seconds = 21600, circuit_state = 'closed' WHERE id = ?""",
                (task_id,),
            )
            for index, offset in enumerate(run_offsets, start=1):
                started_at = (current - offset).isoformat(timespec="seconds")
                completed_at = (current - offset + timedelta(seconds=1)).isoformat(timespec="seconds")
                conn.execute(
                    """INSERT INTO workflow_runs
                       (id,project_id,workflow_id,task_id,version,status,execution_mode,
                        processed_frames,candidate_events,duration_ms,definition_snapshot_json,
                        summary_json,error,started_at,completed_at)
                       VALUES (?,?,?,?,?,'已完成','scheduled',1,0,1000,'{}','{}','',?,?)""",
                    (
                        "RUN-STABILITY-{}".format(index), DEFAULT_PROJECT_ID, workflow["id"],
                        task_id, workflow["published_version"], started_at, completed_at,
                    ),
                )

        passed = next(item for item in self.client.get("/api/alarm-tasks").json()["items"] if item["id"] == task_id)
        stability = passed["slo"]["stability"]
        self.assertEqual(stability["status"], "passed")
        self.assertTrue(stability["qualified"])
        self.assertEqual(stability["actual_runs"], 5)
        self.assertEqual(stability["expected_runs"], 4)
        self.assertEqual(stability["required_runs"], 4)
        self.assertEqual(passed["slo"]["success_rate"], 100.0)

        with connection(self.db_path) as conn:
            conn.execute("UPDATE workflow_runs SET status = '失败' WHERE id = 'RUN-STABILITY-5'")
        failed = next(item for item in self.client.get("/api/alarm-tasks").json()["items"] if item["id"] == task_id)
        failed_stability = failed["slo"]["stability"]
        self.assertEqual(failed_stability["status"], "failed")
        self.assertFalse(failed_stability["qualified"])
        failed_labels = [check["label"] for check in failed_stability["checks"] if not check["passed"]]
        self.assertIn("执行成功率不低于99%", failed_labels)

    def test_alarm_runtime_controls_preserve_evidence_and_separate_signal_recovery(self) -> None:
        camera = self.client.get("/api/cameras").json()["items"][0]
        workflow = next(item for item in self.client.get("/api/workflows").json()["items"] if item["published_version"] > 0)
        task_response = self.client.post("/api/alarm-tasks", json={
            "name": "告警运行控制回归任务",
            "camera_id": camera["id"],
            "workflow_id": workflow["id"],
            "workflow_version": workflow["published_version"],
            "severity": "高",
            "status": "已停用",
            "schedule_mode": "manual",
            "min_interval_seconds": 60,
            "config": {
                "max_frames": 2,
                "max_inference_frames": 1,
                "max_retries": 0,
                "incident_merge_window_seconds": 300,
                "alert_window_seconds": 300,
                "max_alerts_per_window": 1,
                "alert_sla_minutes": 5,
                "recovery_after_seconds": 30,
            },
        })
        self.assertEqual(task_response.status_code, 201, task_response.text)
        task = task_response.json()
        task_id = task["id"]
        self.assertEqual(task["rule"]["max_alerts_per_window"], 1)

        hit = WorkflowExecutionResult(
            traces=[], processed_frames=2, candidate_events=1,
            summary={"trace_complete": True, "real_media_decoded": True},
            events=[{
                "event_type": "火焰", "confidence": 0.91, "model_id": "MODEL-0248",
                "result": {"fire": True, "confidence": 0.91},
            }],
        )
        with patch.object(self.client.app.state.workflow_executor, "execute", return_value=hit):
            first = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "run_once"})
            second = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "run_once"})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)

        event = next(item for item in self.client.get("/api/alarms").json()["items"] if item["task_id"] == task_id)
        self.assertEqual(event["occurrence_count"], 2)
        self.assertEqual(event["model_id"], "MODEL-0248")
        self.assertEqual(event["suppression_state"], "normal")
        self.assertEqual(event["sla_status"], "pending")
        occurrences = self.client.get("/api/events/{}/occurrences".format(event["id"])).json()["items"]
        self.assertEqual({item["suppression_state"] for item in occurrences}, {"normal", "rate_limited"})
        self.assertEqual({item["model_id"] for item in occurrences}, {"MODEL-0248"})

        missing_reason = self.client.post(
            "/api/alarm-tasks/{}/actions".format(task_id), json={"action": "silence", "duration_minutes": 30},
        )
        self.assertEqual(missing_reason.status_code, 422, missing_reason.text)
        silenced = self.client.post(
            "/api/alarm-tasks/{}/actions".format(task_id),
            json={"action": "silence", "duration_minutes": 30, "reason": "计划内现场动火测试"},
        )
        self.assertEqual(silenced.status_code, 200, silenced.text)
        self.assertTrue(silenced.json()["rule"]["is_silenced"])
        with patch.object(self.client.app.state.workflow_executor, "execute", return_value=hit):
            third = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "run_once"})
        self.assertEqual(third.status_code, 200, third.text)
        occurrences = self.client.get("/api/events/{}/occurrences".format(event["id"])).json()["items"]
        self.assertEqual(len(occurrences), 3)
        self.assertEqual(sum(1 for item in occurrences if item["suppression_state"] != "normal"), 2)

        rules = self.client.get("/api/alarms/rules")
        self.assertEqual(rules.status_code, 200, rules.text)
        rule = next(item for item in rules.json()["items"] if item["id"] == task_id)
        self.assertEqual(rule["effect_24h"]["raw_occurrences"], 3)
        self.assertEqual(rule["effect_24h"]["suppressed"], 2)
        self.assertEqual(rule["effect_24h"]["rate_limited"], 1)
        self.assertEqual(rule["effect_24h"]["silenced"], 1)

        confirmed = self.client.post(
            "/api/events/{}/transition".format(event["id"]), json={"action": "confirm", "note": "确认有效"},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["state"], "待派单")
        self.assertEqual(confirmed.json()["sla_status"], "met")
        self.assertTrue(confirmed.json()["acknowledged_at"])

        old_time = (datetime.now().astimezone() - timedelta(minutes=2)).isoformat(timespec="seconds")
        with connection(self.db_path) as conn:
            conn.execute("UPDATE events SET last_detected_at = ? WHERE id = ?", (old_time, event["id"]))
        no_hit = WorkflowExecutionResult(
            traces=[], processed_frames=2, candidate_events=0,
            summary={"trace_complete": True, "real_media_decoded": True}, events=[],
        )
        with patch.object(self.client.app.state.workflow_executor, "execute", return_value=no_hit):
            recovered = self.client.post("/api/alarm-tasks/{}/actions".format(task_id), json={"action": "run_once"})
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["run"]["summary"]["signals_recovered"], 1)
        recovered_event = self.client.get("/api/events/{}".format(event["id"])).json()
        self.assertEqual(recovered_event["signal_state"], "recovered")
        self.assertEqual(recovered_event["state"], "待派单")
        self.assertTrue(recovered_event["recovered_at"])

        unsilenced = self.client.post(
            "/api/alarm-tasks/{}/actions".format(task_id), json={"action": "unsilence"},
        )
        self.assertEqual(unsilenced.status_code, 200, unsilenced.text)
        self.assertFalse(unsilenced.json()["rule"]["is_silenced"])

    def test_model_operations_uses_real_windows_lineage_and_human_labels(self) -> None:
        created = self.client.post("/api/models", json={
            "name": "线上退化监控回归模型", "type": "目标检测", "version": "v1", "format": "HTTP",
            "artifact_uri": "remote://operations-regression",
            "runtime": {"executor": "http_json", "endpoint": "http://127.0.0.1:9/infer"},
        })
        self.assertEqual(created.status_code, 201, created.text)
        model_id = created.json()["id"]
        now = datetime.now().astimezone()
        baseline_times = [
            (now - timedelta(days=2, minutes=index)).isoformat(timespec="seconds")
            for index in range(30)
        ]
        recent_times = [
            (now - timedelta(hours=1, minutes=index)).isoformat(timespec="seconds")
            for index in range(10)
        ]
        with connection(self.db_path) as conn:
            for index, created_at in enumerate(baseline_times):
                conn.execute(
                    """INSERT INTO model_inference_runs
                       (id,project_id,model_id,status,executor,input_sha256,output_json,latency_ms,schema_valid,
                        schema_errors_json,created_by,created_at,completed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "INFRUN-OPS-BASE-{}".format(index), DEFAULT_PROJECT_ID, model_id, "completed", "unit-test",
                        "base-{}".format(index), "{}", 100.0, 1, "[]", "平台管理员", created_at, created_at,
                    ),
                )
            for index, created_at in enumerate(recent_times):
                completed = index < 7
                conn.execute(
                    """INSERT INTO model_inference_runs
                       (id,project_id,model_id,status,executor,input_sha256,output_json,latency_ms,schema_valid,
                        schema_errors_json,error,created_by,created_at,completed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "INFRUN-OPS-RECENT-{}".format(index), DEFAULT_PROJECT_ID, model_id,
                        "completed" if completed else "failed", "unit-test", "recent-{}".format(index), "{}",
                        230.0 if completed else 0.0, 0 if index < 2 else 1, '["contract mismatch"]' if index < 2 else "[]",
                        "upstream timeout" if not completed else "", "平台管理员", created_at, created_at,
                    ),
                )
            for index, state in enumerate(["待派单", "已驳回"]):
                event_id = "EV-OPS-{}".format(index)
                detected_at = recent_times[index]
                conn.execute(
                    """INSERT INTO events
                       (id,project_id,type,place,camera_id,detected_at,confidence,level,state,model_id,model_version,
                        workflow_version,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        event_id, DEFAULT_PROJECT_ID, "火焰", "回归点位", "CAM-OPS", detected_at,
                        0.92 - index * 0.1, "高", state, model_id, "线上退化监控回归模型 v1", "WF-OPS v1",
                        detected_at, detected_at,
                    ),
                )
                conn.execute(
                    """INSERT INTO event_occurrences
                       (id,project_id,event_id,detected_at,confidence,model_id,model_version,workflow_version,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        "EVOCC-OPS-{}".format(index), DEFAULT_PROJECT_ID, event_id, detected_at,
                        0.92 - index * 0.1, model_id, "线上退化监控回归模型 v1", "WF-OPS v1", detected_at,
                    ),
                )

        response = self.client.get("/api/models/{}/operations".format(model_id))
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["model_id"], model_id)
        self.assertTrue(payload["data_sufficiency"]["service"]["sufficient"])
        self.assertFalse(payload["data_sufficiency"]["outcome"]["sufficient"])
        self.assertEqual(payload["current"]["inference"]["terminal_calls"], 10)
        self.assertEqual(payload["current"]["inference"]["success_rate"], 70.0)
        self.assertEqual(payload["comparison"]["success_rate_delta_pp"], -30.0)
        self.assertEqual(payload["status"]["state"], "critical")
        self.assertEqual(payload["current"]["outcomes"]["confirmed_occurrences"], 1)
        self.assertEqual(payload["current"]["outcomes"]["rejected_occurrences"], 1)
        self.assertEqual({item["event_id"] for item in payload["evidence"]["event_occurrences"]}, {"EV-OPS-0", "EV-OPS-1"})
        self.assertIn("不按模型名称模糊回填", payload["lineage"]["backfill_policy"])

    def test_alarm_task_capacity_budget_blocks_overload_and_unapproved_models(self) -> None:
        camera = next(item for item in self.client.get("/api/cameras").json()["items"] if item["status"] == "在线")
        model = next(item for item in self.client.get("/api/models").json()["items"] if item["id"] == "MODEL-0248")
        timestamp = "2026-07-28T16:30:00+08:00"
        report = {
            "bindings": {"model_id": model["id"]},
            "gate_summary": {"release_eligible": True, "required_passed": True},
        }
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO model_inference_runs
                   (id,project_id,model_id,status,executor,input_sha256,output_json,latency_ms,schema_valid,
                    schema_errors_json,created_by,created_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INFRUN-CAPACITY", DEFAULT_PROJECT_ID, model["id"], "completed", "unit-test", "capacity",
                 "{}", 20.0, 1, "[]", "平台管理员", timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO evaluations
                   (id,project_id,name,model_version,type,data_size,score,status,data_origin,report_json,created_at,updated_at,completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVAL-CAPACITY", DEFAULT_PROJECT_ID, "吞吐预算准入评测", model["version"], "准确率评测", "20 张",
                 0.95, "通过", "real", json.dumps(report, ensure_ascii=False), timestamp, timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO release_approvals
                   (id,project_id,entity_type,entity_id,entity_name,entity_version,evaluation_id,status,
                    requested_by_id,requested_by_name,reviewer_id,reviewer_name,requested_at,reviewed_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("APR-CAPACITY", DEFAULT_PROJECT_ID, "model", model["id"], model["name"], model["version"],
                 "EVAL-CAPACITY", "已通过", "USR-001", "平台管理员", "USR-001", "平台管理员",
                 timestamp, timestamp, timestamp),
            )

        definition = {
            "nodes": [
                {"id": "source", "data": {"title": "视频源", "kind": "source", "meta": camera["id"], "outputType": "Frame", "config": {"camera_id": camera["id"]}}},
                {"id": "detect", "data": {"title": "火情检测", "kind": "model", "meta": "{} {}".format(model["name"], model["version"]), "inputType": "Frame", "outputType": "Detection[]", "config": {"model_id": model["id"]}}},
                {"id": "event", "data": {"title": "事件输出", "kind": "output", "meta": "火情事件", "inputType": "Detection[]", "outputType": "Event"}},
            ],
            "edges": [
                {"source": "source", "target": "detect", "data": {"dataType": "Frame"}},
                {"source": "detect", "target": "event", "data": {"dataType": "Detection[]"}},
            ],
        }
        workflow = self.client.post("/api/workflows", json={"name": "吞吐预算测试工作流", "definition": definition})
        self.assertEqual(workflow.status_code, 201, workflow.text)
        published = self.client.post("/api/workflows/{}/publish".format(workflow.json()["id"]))
        self.assertEqual(published.status_code, 200, published.text)
        workflow_version = published.json()["published_version"]

        safe_request = {
            "workflow_id": workflow.json()["id"],
            "workflow_version": workflow_version,
            "schedule_mode": "continuous",
            "min_interval_seconds": 60,
            "config": {"observation_seconds": 10, "capture_interval_seconds": 1, "images_per_interval": 1, "max_inference_frames": 10},
        }
        safe = self.client.post("/api/alarm-tasks/capacity/preflight", json=safe_request)
        self.assertEqual(safe.status_code, 200, safe.text)
        self.assertTrue(safe.json()["can_enable"], safe.text)
        self.assertEqual(safe.json()["state"], "safe")
        self.assertEqual(safe.json()["model_p95_per_image_ms"], 20.0)
        self.assertLess(safe.json()["schedule_utilization_percent"], 80)
        enabled = self.client.post("/api/alarm-tasks", json={
            "name": "安全吞吐持续任务", "camera_id": camera["id"], "workflow_id": workflow.json()["id"],
            "workflow_version": workflow_version, "status": "已启用", "schedule_mode": "continuous",
            "min_interval_seconds": 60, "config": safe_request["config"],
        })
        self.assertEqual(enabled.status_code, 201, enabled.text)
        self.assertEqual(enabled.json()["config"]["capacity_snapshot"]["state"], "safe")

        overloaded_request = dict(safe_request)
        overloaded_request["min_interval_seconds"] = 5
        overloaded_request["config"] = {
            "observation_seconds": 5, "capture_interval_seconds": 0.1,
            "images_per_interval": 1, "max_inference_frames": 50,
        }
        overloaded = self.client.post("/api/alarm-tasks/capacity/preflight", json=overloaded_request)
        self.assertEqual(overloaded.status_code, 200, overloaded.text)
        self.assertFalse(overloaded.json()["can_enable"])
        self.assertEqual(overloaded.json()["state"], "blocked")
        self.assertGreater(overloaded.json()["schedule_utilization_percent"], 100)
        self.assertTrue(any("超过" in reason for reason in overloaded.json()["blocking_reasons"]))
        rejected = self.client.post("/api/alarm-tasks", json={
            "name": "不应启用的过载任务", "camera_id": camera["id"], "workflow_id": workflow.json()["id"],
            "workflow_version": workflow_version, "status": "已启用", "schedule_mode": "continuous",
            "min_interval_seconds": 5, "config": overloaded_request["config"],
        })
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertIn("超过", rejected.json()["detail"])
        saved_disabled = self.client.post("/api/alarm-tasks", json={
            "name": "待调整的过载任务", "camera_id": camera["id"], "workflow_id": workflow.json()["id"],
            "workflow_version": workflow_version, "status": "已停用", "schedule_mode": "continuous",
            "min_interval_seconds": 5, "config": overloaded_request["config"],
        })
        self.assertEqual(saved_disabled.status_code, 201, saved_disabled.text)
        self.assertEqual(saved_disabled.json()["config"]["capacity_snapshot"]["state"], "blocked")

    def test_alarm_task_acceptance_is_idempotent_and_persists_evidence(self) -> None:
        cameras = self.client.get("/api/cameras").json()["items"]
        camera = next((item for item in cameras if item.get("stream_uri")), cameras[0])
        camera_update = self.client.patch("/api/cameras/{}".format(camera["id"]), json={"stream_uri": "rtsp://127.0.0.1:8554/acceptance"})
        self.assertEqual(camera_update.status_code, 200, camera_update.text)
        camera = camera_update.json()
        model = self.client.get("/api/models").json()["items"][0]
        definition = {
            "nodes": [
                {"id": "source", "data": {"title": "验收视频源", "kind": "source", "meta": camera["id"], "config": {"camera_id": camera["id"]}}},
                {"id": "sample", "data": {"title": "抽帧采样", "kind": "process", "meta": "每秒一张"}},
                {"id": "detect", "data": {"title": "烟火目标检测", "kind": "model", "meta": "{} {}".format(model["name"], model["version"]), "config": {"model_id": model["id"]}}},
                {"id": "event", "data": {"title": "事件输出", "kind": "output", "meta": "标准事件", "inputType": "Detection[]", "outputType": "Event"}},
            ],
            "edges": [["source", "sample"], ["sample", "detect"], ["detect", "event"]],
        }
        workflow = self.client.post("/api/workflows", json={"name": "端到端验收测试工作流", "definition": definition})
        self.assertEqual(workflow.status_code, 201, workflow.text)
        workflow_id = workflow.json()["id"]
        published = self.client.post("/api/workflows/{}/publish".format(workflow_id))
        self.assertEqual(published.status_code, 200, published.text)
        task = self.client.post("/api/alarm-tasks", json={
            "name": "端到端验收测试任务",
            "camera_id": camera["id"],
            "workflow_id": workflow_id,
            "workflow_version": published.json()["published_version"],
            "severity": "高",
            "status": "已停用",
            "schedule_mode": "manual",
            "min_interval_seconds": 60,
            "config": {"max_frames": 5, "max_inference_frames": 1, "max_retries": 0},
        })
        self.assertEqual(task.status_code, 201, task.text)
        task_id = task.json()["id"]
        preflight = self.client.get("/api/alarm-tasks/{}/acceptance/preflight?mode=functional".format(task_id))
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertTrue(preflight.json()["can_execute"], preflight.text)
        self.assertEqual(next(item for item in preflight.json()["checks"] if item["key"] == "models.bound")["status"], "passed")
        production_preflight = self.client.get("/api/alarm-tasks/{}/acceptance/preflight?mode=production".format(task_id))
        self.assertEqual(production_preflight.status_code, 200, production_preflight.text)
        self.assertFalse(production_preflight.json()["can_execute"])
        self.assertEqual(next(item for item in production_preflight.json()["checks"] if item["key"] == "models.production_ready")["status"], "failed")
        blocked_production = self.client.post("/api/alarm-tasks/{}/acceptance".format(task_id), json={"mode": "production", "expected_alarm": True})
        self.assertEqual(blocked_production.status_code, 409, blocked_production.text)

        now = "2026-07-28T15:30:00+08:00"
        ok, jpeg = cv2.imencode(".jpg", np.full((90, 140, 3), 96, dtype=np.uint8))
        self.assertTrue(ok)
        artifact = {"jpeg": jpeg.tobytes(), "frame_index": 1, "timestamp_ms": 1000, "width": 140, "height": 90, "detections": [{"label": "fire", "confidence": 0.91, "bbox": [20, 18, 45, 40]}]}
        traces = []
        for index, (node_id, title) in enumerate([
            ("source", "验收视频源"), ("sample", "抽帧采样"),
            ("detect", "烟火目标检测"), ("event", "事件输出"),
        ]):
            traces.append({
                "node_id": node_id,
                "node_title": title,
                "status": "已完成",
                "input_summary": {"records": 0 if index == 0 else 1},
                "output_summary": {"records": 1, "executor": "mock" if node_id == "detect" else ""},
                "duration_ms": 12.5,
                "error": "",
                "started_at": now,
                "completed_at": now,
                "artifacts": [dict(artifact)] if node_id in {"sample", "detect"} else [],
            })
        execution = WorkflowExecutionResult(
            traces=traces,
            processed_frames=5,
            candidate_events=1,
            summary={
                "trace_complete": True,
                "real_media_decoded": True,
                "sampled_images": 1,
                "inference_images": 1,
            },
            events=[{
                "event_type": "火焰",
                "confidence": 0.91,
                "model_id": model["id"],
                "result": {"fire": True, "confidence": 0.91},
            }],
        )
        request_body = {"mode": "functional", "expected_alarm": True, "idempotency_key": "acceptance-regression-fixed"}
        with patch.object(self.client.app.state.workflow_executor, "execute", return_value=execution) as executor:
            first = self.client.post("/api/alarm-tasks/{}/acceptance".format(task_id), json=request_body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(executor.call_count, 1)
        self.assertFalse(first.json()["reused"])
        self.assertEqual(first.json()["report"]["verdict"], "通过")
        self.assertEqual(first.json()["report"]["failed_count"], 0)
        self.assertEqual(first.json()["run"]["task_trigger"], "acceptance")
        self.assertEqual(first.json()["run"]["summary"]["events_persisted"], 1)
        self.assertGreater(first.json()["run"]["summary"]["artifact_count"], 0)

        repeated = self.client.post("/api/alarm-tasks/{}/acceptance".format(task_id), json=request_body)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertTrue(repeated.json()["reused"])
        self.assertEqual(repeated.json()["run"]["id"], first.json()["run"]["id"])
        with connection(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM workflow_runs WHERE task_id = ? AND retry_group_key = ?", (task_id, "acceptance-regression-fixed")).fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM event_occurrences WHERE run_id = ?", (first.json()["run"]["id"],)).fetchone()[0], 1)

    def test_integration_registry_and_safe_configuration_test(self) -> None:
        created = self.client.post(
            "/api/integrations",
            json={"name": "测试对象存储", "kind": "对象存储", "provider": "S3", "endpoint": "s3://cvops-test", "secret_ref": "secret://storage/test"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        integration_id = created.json()["id"]
        tested = self.client.post("/api/integrations/{}/test".format(integration_id))
        self.assertEqual(tested.status_code, 200, tested.text)
        self.assertEqual(tested.json()["status"], "配置有效")
        self.assertFalse(tested.json()["test_note"].startswith("已向外部"))

    def test_integration_real_network_probe(self) -> None:
        class HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/v2/health/ready":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ready":true}')
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = "http://127.0.0.1:{}".format(server.server_address[1])
            created = self.client.post(
                "/api/integrations",
                json={"name": "本地Triton探针", "kind": "推理服务", "provider": "Triton", "endpoint": endpoint},
            )
            self.assertEqual(created.status_code, 201, created.text)
            tested = self.client.post("/api/integrations/{}/test".format(created.json()["id"]))
            self.assertEqual(tested.status_code, 200, tested.text)
            payload = tested.json()
            self.assertEqual(payload["status"], "已连接")
            self.assertTrue(payload["probe"]["network_probe"])
            self.assertTrue(payload["probe"]["connected"])
            self.assertEqual(payload["probe"]["status_code"], 200)
            self.assertGreaterEqual(payload["latency_ms"], 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_auth_login_refresh_logout_and_mfa(self) -> None:
        secure_client = TestClient(create_app(self.db_path, allow_test_identity=False))
        try:
            self.assertEqual(secure_client.get("/api/session").status_code, 401)
            wrong = secure_client.post("/api/auth/login", json={"email": DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "password": "incorrect-password"})
            self.assertEqual(wrong.status_code, 401)
            logged_in = secure_client.post("/api/auth/login", json={"email": DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "password": TEST_BOOTSTRAP_ADMIN_PASSWORD})
            self.assertEqual(logged_in.status_code, 200, logged_in.text)
            self.assertEqual(logged_in.json()["status"], "authenticated")
            self.assertTrue(logged_in.json()["mfa_enrollment_required"])
            self.assertEqual(secure_client.get("/api/session").status_code, 200)
            self.assertEqual(secure_client.get("/api/users").status_code, 403)

            enrollment = secure_client.post("/api/auth/mfa/enroll")
            self.assertEqual(enrollment.status_code, 200, enrollment.text)
            secret = enrollment.json()["secret"]
            confirmed = secure_client.post("/api/auth/mfa/confirm", json={"code": totp_code(secret)})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertTrue(confirmed.json()["enabled"])
            sessions = secure_client.get("/api/session/sessions")
            self.assertEqual(sessions.status_code, 200, sessions.text)
            self.assertTrue(any(item["current"] for item in sessions.json()["items"]))
            disable = secure_client.post("/api/auth/mfa/disable", json={"password": TEST_BOOTSTRAP_ADMIN_PASSWORD})
            self.assertEqual(disable.status_code, 409, disable.text)

            self.assertEqual(secure_client.post("/api/auth/logout").status_code, 200)
            self.assertEqual(secure_client.get("/api/session").status_code, 401)
            challenged = secure_client.post("/api/auth/login", json={"email": DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "password": TEST_BOOTSTRAP_ADMIN_PASSWORD})
            self.assertEqual(challenged.json()["status"], "mfa_required")
            verified = secure_client.post(
                "/api/auth/mfa/verify",
                json={"challenge_id": challenged.json()["challenge_id"], "code": totp_code(secret)},
            )
            self.assertEqual(verified.status_code, 200, verified.text)
            refreshed = secure_client.post("/api/auth/refresh")
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertEqual(secure_client.get("/api/session").status_code, 200)
            secure_client.cookies.delete("cvops_access")
            secure_client.post("/api/auth/logout")
            self.assertEqual(secure_client.get("/api/session").status_code, 401)
            self.assertEqual(secure_client.post("/api/auth/refresh").status_code, 401)
        finally:
            secure_client.close()

    def test_expired_access_cookie_preserves_refresh_session(self) -> None:
        secure_client = TestClient(create_app(self.db_path, allow_test_identity=False))
        try:
            logged_in = secure_client.post(
                "/api/auth/login",
                json={"email": DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "password": TEST_BOOTSTRAP_ADMIN_PASSWORD},
            )
            self.assertEqual(logged_in.status_code, 200, logged_in.text)
            with connection(self.db_path) as conn:
                conn.execute(
                    "UPDATE auth_sessions SET access_expires_at = ? WHERE revoked_at IS NULL",
                    ((datetime.now().astimezone() - timedelta(minutes=1)).isoformat(timespec="seconds"),),
                )

            expired = secure_client.get("/api/session")
            self.assertEqual(expired.status_code, 401, expired.text)
            self.assertIsNotNone(secure_client.cookies.get("cvops_refresh"))
            with connection(self.db_path) as conn:
                active = conn.execute(
                    "SELECT COUNT(*) AS count FROM auth_sessions WHERE revoked_at IS NULL"
                ).fetchone()
            self.assertEqual(active["count"], 1)

            refreshed = secure_client.post("/api/auth/refresh")
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertEqual(secure_client.get("/api/session").status_code, 200)
        finally:
            secure_client.close()

    def test_local_production_login_uses_password_without_forced_mfa(self) -> None:
        production_db = Path(self.temp_dir.name) / "production-auth.db"
        with patch.dict(os.environ, {"CVOPS_SEED_DEMO": "0"}):
            with LifespanTestClient(create_app(production_db, allow_test_identity=False)) as secure_client:
                logged_in = secure_client.post(
                    "/api/auth/login",
                    json={"email": DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "password": TEST_BOOTSTRAP_ADMIN_PASSWORD},
                )
                self.assertEqual(logged_in.status_code, 200, logged_in.text)
                self.assertEqual(logged_in.json()["status"], "authenticated")
                self.assertFalse(logged_in.json()["mfa_enrollment_required"])
                session = secure_client.get("/api/session")
                self.assertEqual(session.status_code, 200, session.text)
                self.assertFalse(session.json()["user"]["mfa_enrollment_required"])
                self.assertEqual(secure_client.get("/api/users").status_code, 200)

                enrollment = secure_client.post("/api/auth/mfa/enroll")
                self.assertEqual(enrollment.status_code, 200, enrollment.text)
                secret = enrollment.json()["secret"]
                confirmed = secure_client.post(
                    "/api/auth/mfa/confirm",
                    json={"code": totp_code(secret)},
                )
                self.assertEqual(confirmed.status_code, 200, confirmed.text)
                self.assertEqual(secure_client.post("/api/auth/logout").status_code, 200)

                challenged = secure_client.post(
                    "/api/auth/login",
                    json={"email": DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "password": TEST_BOOTSTRAP_ADMIN_PASSWORD},
                )
                self.assertEqual(challenged.json()["status"], "mfa_required")
                verified = secure_client.post(
                    "/api/auth/mfa/verify",
                    json={
                        "challenge_id": challenged.json()["challenge_id"],
                        "code": totp_code(secret),
                    },
                )
                self.assertEqual(verified.status_code, 200, verified.text)
                disabled = secure_client.post(
                    "/api/auth/mfa/disable",
                    json={"password": TEST_BOOTSTRAP_ADMIN_PASSWORD},
                )
                self.assertEqual(disabled.status_code, 200, disabled.text)

    def test_untouched_legacy_mfa_policy_is_migrated_but_explicit_choice_is_preserved(self) -> None:
        legacy_db = Path(self.temp_dir.name) / "legacy-security.db"
        with patch.dict(os.environ, {"CVOPS_SEED_DEMO": "0"}):
            with LifespanTestClient(create_app(legacy_db, allow_test_identity=False)):
                pass
            with connection(legacy_db) as conn:
                seeded_at = conn.execute(
                    "SELECT updated_at FROM settings WHERE key = 'platform'"
                ).fetchone()["updated_at"]
                conn.execute(
                    "DELETE FROM schema_migrations WHERE version = ?",
                    ("2026.07.28.optional-mfa-default",),
                )
                conn.execute(
                    "UPDATE settings SET value_json = ?, updated_at = ? WHERE key = 'security'",
                    (
                        json.dumps({
                            "mfa_required": True,
                            "export_approval": True,
                            "external_model_policy": "审批后允许",
                        }, ensure_ascii=False),
                        seeded_at,
                    ),
                )
                conn.execute(
                    "UPDATE users SET mfa_pending_secret_enc = 'legacy-pending' WHERE id = 'USR-001'"
                )
            with LifespanTestClient(create_app(legacy_db, allow_test_identity=False)) as migrated_client:
                login = migrated_client.post(
                    "/api/auth/login",
                    json={"email": DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "password": TEST_BOOTSTRAP_ADMIN_PASSWORD},
                )
                self.assertFalse(login.json()["mfa_enrollment_required"])
            with connection(legacy_db) as conn:
                policy = json.loads(conn.execute(
                    "SELECT value_json FROM settings WHERE key = 'security'"
                ).fetchone()["value_json"])
                pending = conn.execute(
                    "SELECT mfa_pending_secret_enc FROM users WHERE id = 'USR-001'"
                ).fetchone()["mfa_pending_secret_enc"]
                self.assertFalse(policy["mfa_required"])
                self.assertEqual(pending, "")

            explicit_db = Path(self.temp_dir.name) / "explicit-security.db"
            with LifespanTestClient(create_app(explicit_db, allow_test_identity=False)):
                pass
            with connection(explicit_db) as conn:
                conn.execute(
                    "DELETE FROM schema_migrations WHERE version = ?",
                    ("2026.07.28.optional-mfa-default",),
                )
                conn.execute(
                    "UPDATE settings SET value_json = ?, updated_at = ? WHERE key = 'security'",
                    (
                        json.dumps({
                            "mfa_required": True,
                            "export_approval": True,
                            "external_model_policy": "审批后允许",
                        }, ensure_ascii=False),
                        "2099-01-01T00:00:00+08:00",
                    ),
                )
                conn.execute(
                    "UPDATE users SET mfa_pending_secret_enc = 'manual-pending' WHERE id = 'USR-001'"
                )
            with LifespanTestClient(create_app(explicit_db, allow_test_identity=False)) as explicit_client:
                login = explicit_client.post(
                    "/api/auth/login",
                    json={"email": DEFAULT_BOOTSTRAP_ADMIN_EMAIL, "password": TEST_BOOTSTRAP_ADMIN_PASSWORD},
                )
                self.assertTrue(login.json()["mfa_enrollment_required"])
            with connection(explicit_db) as conn:
                policy = json.loads(conn.execute(
                    "SELECT value_json FROM settings WHERE key = 'security'"
                ).fetchone()["value_json"])
                pending = conn.execute(
                    "SELECT mfa_pending_secret_enc FROM users WHERE id = 'USR-001'"
                ).fetchone()["mfa_pending_secret_enc"]
                self.assertTrue(policy["mfa_required"])
                self.assertEqual(pending, "manual-pending")

    def test_oidc_settings_secret_reference_and_discovery_probe(self) -> None:
        class OidcHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/.well-known/openid-configuration":
                    issuer = "http://127.0.0.1:{}".format(self.server.server_address[1])
                    payload = json.dumps({
                        "issuer": issuer,
                        "authorization_endpoint": issuer + "/authorize",
                        "token_endpoint": issuer + "/token",
                        "userinfo_endpoint": issuer + "/userinfo",
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), OidcHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            secret = self.client.post(
                "/api/secrets",
                json={"namespace": "oidc", "name": "client-secret", "value": "oidc-secret"},
            )
            self.assertEqual(secret.status_code, 201, secret.text)
            issuer = "http://127.0.0.1:{}".format(server.server_address[1])
            saved = self.client.put(
                "/api/settings/oidc",
                json={"value": {
                    "enabled": True,
                    "issuer": issuer + "/",
                    "client_id": "cvops-console",
                    "client_secret_ref": secret.json()["ref"],
                    "scopes": ["profile", "email"],
                }},
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["value"]["issuer"], issuer)
            self.assertEqual(saved.json()["value"]["scopes"][0], "openid")
            public_config = self.client.get("/api/auth/oidc/config")
            self.assertEqual(public_config.status_code, 200, public_config.text)
            self.assertTrue(public_config.json()["enabled"])
            self.assertNotIn("client_secret_ref", public_config.json())
            self.assertNotIn("scopes", public_config.json())
            probe = self.client.post("/api/settings/oidc/test")
            self.assertEqual(probe.status_code, 200, probe.text)
            self.assertTrue(probe.json()["connected"])
            self.assertEqual(probe.json()["token_endpoint"], issuer + "/token")
            invalid = self.client.put(
                "/api/settings/oidc",
                json={"value": {
                    "enabled": True,
                    "issuer": issuer,
                    "client_id": "cvops-console",
                    "client_secret_ref": "plaintext-secret",
                }},
            )
            self.assertEqual(invalid.status_code, 422, invalid.text)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_secret_rotation_and_integration_resolution(self) -> None:
        class AuthorizedHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/v1/models" and self.headers.get("Authorization") == "Bearer token-v2":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"data":[]}')
                    return
                self.send_response(401)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        created_secret = self.client.post(
            "/api/secrets",
            json={"namespace": "qa", "name": "llm", "value": "token-v1", "description": "自动化探针密钥"},
        )
        self.assertEqual(created_secret.status_code, 201, created_secret.text)
        secret = created_secret.json()
        self.assertEqual(secret["ref"], "secret://qa/llm")
        self.assertNotIn("value", secret)
        self.assertNotIn("encrypted_value", secret)
        rotated = self.client.post("/api/secrets/{}/rotate".format(secret["id"]), json={"value": "token-v2"})
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertEqual(rotated.json()["version"], 2)
        versions = self.client.get("/api/secrets/{}/versions".format(secret["id"])).json()
        self.assertEqual(versions["total"], 2)
        self.assertNotIn("encrypted_value", versions["items"][0])

        server = ThreadingHTTPServer(("127.0.0.1", 0), AuthorizedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = "http://127.0.0.1:{}/v1".format(server.server_address[1])
            integration = self.client.post(
                "/api/integrations",
                json={"name": "密钥解析验证", "kind": "大模型", "provider": "OpenAI Compatible", "endpoint": endpoint, "secret_ref": secret["ref"]},
            )
            tested = self.client.post("/api/integrations/{}/test".format(integration.json()["id"]))
            self.assertEqual(tested.status_code, 200, tested.text)
            self.assertEqual(tested.json()["status"], "已连接")
            self.client.post("/api/secrets/{}/disable".format(secret["id"]))
            failed = self.client.post("/api/integrations/{}/test".format(integration.json()["id"]))
            self.assertEqual(failed.json()["status"], "连接失败")
            self.assertEqual(failed.json()["probe"]["status_code"], 401)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_real_http_model_inference_and_run_audit(self) -> None:
        class InferenceHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                payload = json.loads(body.decode("utf-8"))
                if self.path != "/infer" or self.headers.get("Authorization") != "Bearer inference-token" or not payload.get("image_base64"):
                    self.send_response(401)
                    self.end_headers()
                    return
                response = json.dumps({"detections": [{"label": "smoke", "confidence": 0.93}], "prompt": payload.get("prompt")}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), InferenceHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            secret = self.client.post("/api/secrets", json={"namespace": "model", "name": "http-infer", "value": "inference-token"}).json()
            model = self.client.post(
                "/api/models",
                json={
                    "name": "HTTP视觉推理测试",
                    "type": "多模态",
                    "version": "v1",
                    "format": "HTTP",
                    "artifact_uri": "remote://http-infer",
                    "runtime": {"executor": "http_json", "endpoint": "http://127.0.0.1:{}/infer".format(server.server_address[1]), "secret_ref": secret["ref"], "timeout_seconds": 5},
                },
            )
            self.assertEqual(model.status_code, 201, model.text)
            image = np.zeros((96, 160, 3), dtype=np.uint8)
            cv2.putText(image, "smoke", (20, 55), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
            ok, encoded = cv2.imencode(".jpg", image)
            self.assertTrue(ok)
            inferred = self.client.post(
                "/api/models/{}/infer".format(model.json()["id"]),
                data={"prompt": "识别烟雾", "parameters_json": '{"threshold":0.5}'},
                files={"file": ("frame.jpg", encoded.tobytes(), "image/jpeg")},
            )
            self.assertEqual(inferred.status_code, 201, inferred.text)
            payload = inferred.json()
            self.assertEqual(payload["executor"], "http_json")
            self.assertEqual(payload["result"]["detections"][0]["label"], "smoke")
            self.assertGreaterEqual(payload["latency_ms"], 0)
            runs = self.client.get("/api/models/{}/inference-runs".format(model.json()["id"])).json()
            self.assertEqual(runs["total"], 1)
            self.assertEqual(runs["items"][0]["status"], "completed")
            self.assertEqual(runs["items"][0]["output"]["result"]["detections"][0]["confidence"], 0.93)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_triton_and_openai_compatible_inference_adapters(self) -> None:
        class AdapterHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.headers.get("Authorization") != "Bearer adapter-token":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/v2/models/smoke-detector/infer" and payload.get("inputs", [{}])[0].get("datatype") == "BYTES":
                    response_payload = {"model_name": "smoke-detector", "outputs": [{"name": "detections", "datatype": "FP32", "shape": [1, 2], "data": [0.91, 1]}]}
                elif self.path == "/v1/chat/completions" and payload.get("messages", [{}])[0].get("content"):
                    response_payload = {"id": "chatcmpl-test", "choices": [{"message": {"content": '{"event":"smoke","risk":"high"}'}}], "usage": {"prompt_tokens": 128, "completion_tokens": 16}}
                else:
                    self.send_response(400)
                    self.end_headers()
                    return
                response = json.dumps(response_payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), AdapterHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            secret = self.client.post("/api/secrets", json={"namespace": "model", "name": "adapters", "value": "adapter-token"}).json()
            base = "http://127.0.0.1:{}".format(server.server_address[1])
            triton_model = self.client.post(
                "/api/models",
                json={"name": "Triton烟雾测试", "type": "目标检测", "version": "v1", "format": "TensorRT", "artifact_uri": "triton://smoke-detector", "runtime": {"executor": "triton", "endpoint": base, "model": "smoke-detector", "input_name": "IMAGE", "input_mode": "bytes", "secret_ref": secret["ref"]}},
            ).json()
            vlm_model = self.client.post(
                "/api/models",
                json={"name": "vLLM多模态测试", "type": "多模态", "version": "v1", "format": "vLLM", "artifact_uri": "openai://urban-vlm", "runtime": {"executor": "openai", "endpoint": base + "/v1", "model": "urban-vlm", "secret_ref": secret["ref"], "multimodal": True}},
            ).json()
            ok, encoded = cv2.imencode(".jpg", np.full((64, 96, 3), 127, dtype=np.uint8))
            self.assertTrue(ok)
            file_payload = {"file": ("frame.jpg", encoded.tobytes(), "image/jpeg")}
            triton_result = self.client.post("/api/models/{}/infer".format(triton_model["id"]), files=file_payload)
            self.assertEqual(triton_result.status_code, 201, triton_result.text)
            self.assertEqual(triton_result.json()["result"]["model_name"], "smoke-detector")
            openai_result = self.client.post(
                "/api/models/{}/infer".format(vlm_model["id"]),
                data={"prompt": "输出城市事件JSON", "parameters_json": '{"temperature":0}'},
                files=file_payload,
            )
            self.assertEqual(openai_result.status_code, 201, openai_result.text)
            self.assertIn('"event":"smoke"', openai_result.json()["result"]["text"])
            self.assertEqual(openai_result.json()["result"]["usage"]["completion_tokens"], 16)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_local_onnx_inference_adapter(self) -> None:
        model_path = Path(self.temp_dir.name) / "identity.onnx"
        input_info = helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, 4, 4])
        output_info = helper.make_tensor_value_info("output", TensorProto.FLOAT, [1, 3, 4, 4])
        graph = helper.make_graph([helper.make_node("Identity", ["images"], ["output"])], "identity-image", [input_info], [output_info])
        onnx_model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
        onnx_model.ir_version = 8
        onnx.save(onnx_model, str(model_path))
        registered = self.client.post(
            "/api/models",
            json={"name": "本地ONNX执行测试", "type": "图像分类", "version": "v1", "format": "ONNX", "artifact_uri": str(model_path), "runtime": {"executor": "onnx", "input_name": "images", "input_size": [4, 4], "layout": "NCHW", "output_parser": "raw", "providers": ["CPUExecutionProvider"]}},
        )
        self.assertEqual(registered.status_code, 201, registered.text)
        image = np.full((12, 16, 3), 200, dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        inferred = self.client.post(
            "/api/models/{}/infer".format(registered.json()["id"]),
            files={"file": ("frame.jpg", encoded.tobytes(), "image/jpeg")},
        )
        self.assertEqual(inferred.status_code, 201, inferred.text)
        output = inferred.json()["result"]["outputs"][0]
        self.assertEqual(output["name"], "output")
        self.assertEqual(output["shape"], [1, 3, 4, 4])
        self.assertEqual(len(output["sample"]), 48)


if __name__ == "__main__":
    unittest.main()
