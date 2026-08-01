import json
import tempfile
import unittest
from pathlib import Path

from .train_worker import multimodal_samples, status


class MultimodalSampleTests(unittest.TestCase):
    def test_reads_jsonl_messages_and_relative_image(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = root / "images" / "sample.jpg"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"image-placeholder")
            row = {
                "images": ["images/sample.jpg"],
                "messages": [
                    {"role": "user", "content": "<image>\nIs there fire?"},
                    {"role": "assistant", "content": '{"fire":true}'},
                ],
            }
            (root / "train.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

            samples = multimodal_samples(root, "")

            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0]["image"], str(image))
            self.assertEqual(samples[0]["prompt"], "<image>\nIs there fire?")
            self.assertEqual(samples[0]["response"], '{"fire":true}')

    def test_rejects_missing_image(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "train.jsonl").write_text(
                json.dumps({"image": "missing.jpg", "prompt": "prompt", "response": "response"}) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(RuntimeError, "图片不存在"):
                multimodal_samples(root, "")

    def test_rejects_missing_manifest_instead_of_forging_fallback_sample(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = root / "sample.jpg"
            image.write_bytes(b"image-placeholder")

            with self.assertRaisesRegex(RuntimeError, "训练清单不存在"):
                multimodal_samples(root, "")

    def test_status_keeps_checkpoint_and_sample_predictions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            status_path = Path(temporary) / "status.json"
            config = {"status_path": str(status_path)}
            status(config, "已保存检查点", 40, checkpoint={"path": "last.pt"}, sample_predictions=[{"id": "epoch-1"}])
            status(config, "继续训练", 50, metrics={"loss": 0.4})

            payload = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["checkpoint"]["path"], "last.pt")
            self.assertEqual(payload["sample_predictions"][0]["id"], "epoch-1")
            self.assertEqual(payload["metrics"]["loss"], 0.4)


if __name__ == "__main__":
    unittest.main()
