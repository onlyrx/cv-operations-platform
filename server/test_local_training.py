import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from .local_training import LocalTrainingError, LocalTrainingManager, TrainingEnvironmentService


class LocalTrainingManagerTests(unittest.TestCase):
    def manager_with_process(self, job_id: str, process: Mock) -> LocalTrainingManager:
        manager = LocalTrainingManager.__new__(LocalTrainingManager)
        manager._processes = {job_id: process}
        manager._cancelled = set()
        manager._lock = threading.Lock()
        return manager

    def test_cancel_does_not_overwrite_finished_process(self) -> None:
        process = Mock()
        process.poll.return_value = 0
        manager = self.manager_with_process("finished", process)

        self.assertFalse(manager.cancel("finished"))
        self.assertNotIn("finished", manager._cancelled)
        process.terminate.assert_not_called()

    def test_cancel_marks_and_terminates_running_process(self) -> None:
        process = Mock()
        process.poll.return_value = None
        manager = self.manager_with_process("running", process)

        self.assertTrue(manager.cancel("running"))
        self.assertIn("running", manager._cancelled)
        process.terminate.assert_called_once_with()

    def test_runtime_snapshot_exposes_checkpoint_and_sandboxed_previews(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            storage_root = Path(temporary)
            manager = LocalTrainingManager.__new__(LocalTrainingManager)
            manager.storage_root = storage_root
            job_id = "EXP-RESUME"
            run_dir = storage_root / "training_runs" / job_id
            checkpoint = run_dir / "output" / "run" / "weights" / "last.pt"
            checkpoint.parent.mkdir(parents=True)
            checkpoint.write_bytes(b"checkpoint")
            source = storage_root / "dataset_artifacts" / "DS-1" / "images" / "val" / "sample.jpg"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"source")
            annotated = run_dir / "output" / "previews" / "epoch-2.jpg"
            annotated.parent.mkdir(parents=True)
            annotated.write_bytes(b"annotated")
            (run_dir / "status.json").write_text(json.dumps({
                "phase": "已保存检查点 Epoch 2/5",
                "checkpoint": {"path": str(checkpoint), "completed_units": 2, "total_units": 5},
                "sample_predictions": [{
                    "id": "epoch-2", "stage": "Epoch 2/5", "source_path": str(source),
                    "annotated_path": str(annotated), "detections": [{"label": "fire", "confidence": 0.82}],
                }],
            }), encoding="utf-8")
            job = {"id": job_id, "status": "已停止", "config": {"trainer": "yolo"}}

            snapshot = manager.runtime_snapshot(job)

            self.assertTrue(snapshot["checkpoint"]["available"])
            self.assertTrue(snapshot["checkpoint"]["resume_available"])
            self.assertNotIn("path", snapshot["checkpoint"])
            self.assertEqual(snapshot["checkpoint"]["completed_units"], 2)
            self.assertEqual(snapshot["sample_predictions"][0]["annotated_uri"], "/api/training-jobs/EXP-RESUME/previews/epoch-2?kind=annotated")
            self.assertEqual(manager.resolve_preview(job_id, "epoch-2", "source"), source.resolve())
            self.assertEqual(manager.resolve_preview(job_id, "epoch-2", "annotated"), annotated.resolve())

    def test_submit_rejects_non_file_yolo_base_model(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            manager = LocalTrainingManager.__new__(LocalTrainingManager)
            manager.storage_root = Path(temporary)
            manager.project_root = Path(temporary)
            manager.environments = Mock()
            manager.environments.get_ready.return_value = {
                "kind": "yolo", "name": "YOLO / Ultralytics", "python_path": "python.exe",
            }
            manager._processes = {}
            manager._cancelled = set()
            manager._lock = threading.Lock()
            job = {"id": "EXP-BAD-BASE", "config": {"environment_id": "local-yolo", "trainer": "yolo"}}

            with self.assertRaisesRegex(LocalTrainingError, "本地PT文件"):
                manager.submit(job, {"name": "演示模型", "artifact_uri": "models://demo/v1"}, None)

    def test_environment_inspection_is_shared_cached_and_force_refreshable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project_root = Path(temporary)
            probe_python = project_root / "probe-python.exe"
            probe_python.write_bytes(b"python")
            service = TrainingEnvironmentService(project_root)
            service.python_path = probe_python
            completed = Mock(
                returncode=0,
                stdout=json.dumps({
                    "python": "3.11.9",
                    "versions": {
                        "torch": "2.7.0", "ultralytics": "8.3.0", "cv2": "4.11.0",
                        "transformers": "4.53.0", "peft": "0.16.0", "PIL": "11.2.1",
                    },
                    "missing": [], "cuda_available": True, "gpu_name": "QA GPU",
                    "compute_capability": [8, 9], "torch_cuda": "12.8",
                }),
                stderr="",
            )

            with patch("server.local_training.subprocess.run", return_value=completed) as run:
                initial = service.inspect()
                cached = service.inspect()
                refreshed = service.inspect("local-yolo", force=True)

            self.assertEqual(run.call_count, 2)
            self.assertEqual(len(initial), 2)
            self.assertEqual(len(cached), 2)
            self.assertTrue(all(item["ready"] for item in initial))
            self.assertEqual(refreshed[0]["gpu_name"], "QA GPU")
            self.assertEqual(initial[0]["versions"]["ultralytics"], "8.3.0")
            self.assertEqual(initial[1]["versions"]["transformers"], "4.53.0")


if __name__ == "__main__":
    unittest.main()
