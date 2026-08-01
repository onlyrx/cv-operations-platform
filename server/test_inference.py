import unittest
from unittest.mock import patch

from server.inference import InferenceExecutor


class InferenceExecutorTestCase(unittest.TestCase):
    def test_huggingface_models_use_generic_transformers_executor(self) -> None:
        executor = InferenceExecutor()
        model = {
            "name": "SmolVLM-256M-Instruct",
            "format": "HuggingFace",
            "artifact_uri": "local-model",
            "runtime": {"executor": "transformers"},
        }
        self.assertEqual(executor.executor_kind(model), "transformers")
        with patch.object(executor, "_infer_transformers", return_value={"text": "ok", "architecture": "idefics3"}) as mocked:
            result = executor.infer(model, b"image", "识别火情", {"temperature": 0})
        self.assertEqual(result["executor"], "transformers")
        self.assertEqual(result["result"]["architecture"], "idefics3")
        mocked.assert_called_once()

    def test_transformers_uses_isolated_worker_when_api_environment_has_no_vlm_runtime(self) -> None:
        executor = InferenceExecutor()
        model = {"name": "SmolVLM", "format": "HuggingFace", "artifact_uri": "local-model"}
        with patch.object(executor, "_supports_transformers_in_process", return_value=False), patch.object(
            executor,
            "_infer_transformers_worker",
            return_value={"text": "worker-ok", "device": "cuda:0"},
        ) as worker:
            result = executor._infer_transformers(model, {}, b"image", "识别火情", {})
        self.assertEqual(result["text"], "worker-ok")
        worker.assert_called_once()


if __name__ == "__main__":
    unittest.main()
