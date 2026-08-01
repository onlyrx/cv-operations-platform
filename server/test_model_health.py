import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from server.app import create_app, validate_model_output_contract
from server.db import connection, now_iso


class ModelHealthTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "model-health.db"
        with patch.dict(os.environ, {
            "CVOPS_SEED_DEMO": "0",
            "CVOPS_BOOTSTRAP_ADMIN_PASSWORD": "Cvops-test-only!",
        }):
            self.client = TestClient(create_app(self.db_path, allow_test_identity=True))

    def tearDown(self) -> None:
        self.client.close()
        self.temp_dir.cleanup()

    def create_model(self, status: str = "待评测") -> str:
        response = self.client.post("/api/models", json={
            "name": "火情健康验收模型",
            "type": "目标检测",
            "version": "v1.0.0",
            "format": "ONNX",
            "status": status,
            "artifact_uri": "s3://models/fire-health.onnx",
            "model_card": {"intended_use": "火情识别", "limitations": "仅用于固定监控点位"},
            "output_schema": {"type": "object", "required": ["detections"], "properties": {"detections": {"type": "array"}}},
            "runtime": {"executor": "onnx", "runnable": True},
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def test_contract_validation_reports_field_errors(self) -> None:
        schema = {"type": "object", "required": ["detections"], "properties": {"detections": {"type": "array"}}}
        self.assertEqual(validate_model_output_contract({"detections": []}, schema), (True, []))
        valid, errors = validate_model_output_contract({"detections": "fire"}, schema)
        self.assertFalse(valid)
        self.assertIn("字段 detections 应为 array", errors)

    def test_model_health_aggregates_runtime_evaluation_and_approval_evidence(self) -> None:
        model_id = self.create_model("评测通过")
        timestamp = now_iso()
        report = {
            "bindings": {"model_id": model_id},
            "gate_summary": {"release_eligible": True, "required_passed": True},
        }
        with connection(self.db_path) as conn:
            conn.execute(
                """INSERT INTO model_inference_runs
                   (id,project_id,model_id,status,executor,input_sha256,output_json,latency_ms,schema_valid,schema_errors_json,created_by,created_at,completed_at)
                   VALUES ('INFER-OK','PRJ-CVOPS',?,'completed','onnx','hash-ok','{}',82,1,'[]','验收',?,?)""",
                (model_id, timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO model_inference_runs
                   (id,project_id,model_id,status,executor,input_sha256,error,created_by,created_at,completed_at)
                   VALUES ('INFER-FAIL','PRJ-CVOPS',?,'failed','onnx','hash-fail','decode failed','验收',?,?)""",
                (model_id, timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO evaluations
                   (id,project_id,name,model_version,type,data_size,score,status,progress,phase,error,config_json,report_json,created_by,created_at,updated_at,completed_at)
                   VALUES ('EVAL-HEALTH','PRJ-CVOPS','健康门禁','v1','生产评测','20 张',98,'通过',100,'报告已生成','','{}',?,'验收',?,?,?)""",
                (json.dumps(report, ensure_ascii=False), timestamp, timestamp, timestamp),
            )
            conn.execute(
                """INSERT INTO release_approvals
                   (id,project_id,entity_type,entity_id,entity_name,entity_version,evaluation_id,status,requested_by_id,requested_by_name,reviewer_id,reviewer_name,requested_at,reviewed_at,updated_at)
                   VALUES ('APR-HEALTH','PRJ-CVOPS','model',?,'火情健康验收模型','v1.0.0','EVAL-HEALTH','已通过','USR-002','申请人','USR-001','审批人',?,?,?)""",
                (model_id, timestamp, timestamp, timestamp),
            )
        model = self.client.get("/api/models/{}".format(model_id)).json()
        health = model["health"]
        self.assertTrue(health["registered"])
        self.assertTrue(health["configured_callable"])
        self.assertTrue(health["callable_verified"])
        self.assertTrue(health["evaluation_passed"])
        self.assertTrue(health["production_approved"])
        self.assertFalse(health["reliability_ready"])
        self.assertFalse(health["production_ready"])
        self.assertEqual(health["success_rate"], 50.0)
        self.assertEqual(health["p95_latency_ms"], 82.0)
        self.assertEqual(health["schema_state"], "valid")

        with connection(self.db_path) as conn:
            conn.execute(
                """UPDATE model_inference_runs
                   SET status = 'completed', latency_ms = 91, schema_valid = 1,
                       schema_errors_json = '[]', output_json = '{"detections": []}', error = ''
                   WHERE id = 'INFER-FAIL'"""
            )
        recovered = self.client.get("/api/models/{}".format(model_id)).json()["health"]
        self.assertTrue(recovered["reliability_ready"])
        self.assertTrue(recovered["production_ready"])
        self.assertEqual(recovered["success_rate"], 100.0)

    def test_manual_evaluation_pass_and_unbound_approval_are_rejected(self) -> None:
        model_id = self.create_model("待评测")
        manual = self.client.post("/api/models/{}/actions".format(model_id), json={"action": "evaluation_pass"})
        self.assertEqual(manual.status_code, 409, manual.text)
        with connection(self.db_path) as conn:
            conn.execute("UPDATE models SET status = '评测通过' WHERE id = ?", (model_id,))
        approval = self.client.post("/api/models/{}/actions".format(model_id), json={"action": "submit_approval"})
        self.assertEqual(approval.status_code, 422, approval.text)
        self.assertIn("评测报告", approval.json()["detail"])


if __name__ == "__main__":
    unittest.main()
