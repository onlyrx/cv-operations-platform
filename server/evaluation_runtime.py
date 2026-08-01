import json
import math
import statistics
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .inference import InferenceExecutionError, InferenceExecutor
from .db import now_iso
from .video_runtime import is_local_file_source


class EvaluationExecutionError(RuntimeError):
    pass


def detection_box_iou(first: List[float], second: List[float]) -> float:
    first_x2, first_y2 = first[0] + first[2], first[1] + first[3]
    second_x2, second_y2 = second[0] + second[2], second[1] + second[3]
    intersection_width = max(0.0, min(first_x2, second_x2) - max(first[0], second[0]))
    intersection_height = max(0.0, min(first_y2, second_y2) - max(first[1], second[1]))
    intersection = intersection_width * intersection_height
    union = first[2] * first[3] + second[2] * second[3] - intersection
    return intersection / union if union > 0 else 0.0


def match_detection_outcome(predictions: List[Dict[str, Any]], truth: List[Dict[str, Any]]) -> Tuple[int, int, int]:
    remaining = set(range(len(truth)))
    matched = 0
    for prediction in sorted(predictions, key=lambda item: item.get("confidence", 0), reverse=True):
        bbox = prediction.get("bbox")
        if not isinstance(bbox, list) or len(bbox) < 4:
            continue
        best_index = -1
        best_iou = 0.0
        for index in remaining:
            expected = truth[index]
            expected_bbox = expected.get("bbox")
            if not isinstance(expected_bbox, list) or len(expected_bbox) < 4:
                continue
            prediction_class = int(prediction.get("class_id", -1))
            expected_class = int(expected.get("class_id", -1))
            if prediction_class >= 0 and expected_class >= 0 and prediction_class != expected_class:
                continue
            overlap = detection_box_iou(bbox, expected_bbox)
            if overlap > best_iou:
                best_iou = overlap
                best_index = index
        if best_index >= 0 and best_iou >= 0.5:
            remaining.remove(best_index)
            matched += 1
    return matched, max(0, len(predictions) - matched), len(remaining)


def evaluation_release_eligible(passed: bool, gate_profile: str, metrics: Dict[str, Any]) -> bool:
    """A performance-only run is evidence, but cannot approve model accuracy."""
    return bool(passed and gate_profile == "production" and metrics.get("accuracy_available"))


class EvaluationExecutor:
    def __init__(self, inference_executor: InferenceExecutor) -> None:
        self.inference_executor = inference_executor

    def execute(
        self,
        model: Dict[str, Any],
        media: List[Dict[str, Any]],
        evaluation_type: str,
        gates: Optional[Dict[str, Any]] = None,
        baseline_model: Optional[Dict[str, Any]] = None,
        max_video_frames: int = 30,
        prompt: str = "",
        secret_resolver: Optional[Callable[[str], Optional[str]]] = None,
        progress_callback: Optional[Callable[[str, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        artifact_dir: Optional[Path] = None,
        artifact_url_prefix: str = "",
    ) -> Dict[str, Any]:
        def progress(phase: str, value: int) -> None:
            if cancel_check and cancel_check():
                raise EvaluationExecutionError("评测任务已取消")
            if progress_callback:
                progress_callback(phase, value)

        if not media:
            raise EvaluationExecutionError("评测输入中没有可执行的图片或视频样本")
        progress("解码评测输入", 12)
        frames = self._load_frames(media, max(1, min(300, int(max_video_frames))))
        if not frames:
            raise EvaluationExecutionError("评测输入无法解码出有效图像")

        progress("主模型推理", 32)
        primary = self._evaluate_model(model, frames, prompt, secret_resolver, artifact_dir, artifact_url_prefix, "primary")
        progress("基线模型推理" if baseline_model else "计算评测指标", 66)
        baseline = self._evaluate_model(baseline_model, frames, prompt, secret_resolver, artifact_dir, artifact_url_prefix, "baseline") if baseline_model else None
        primary_samples = primary.pop("samples", [])
        baseline_samples = baseline.pop("samples", []) if baseline else []
        progress("执行发布门禁", 86)
        gate_checks = self._gate_checks(model, primary, evaluation_type, gates or {})
        passed = all(item["passed"] for item in gate_checks if item["required"])
        gate_profile = str((gates or {}).get("_profile", "production"))
        score = self._score(primary, evaluation_type)
        comparison = self._comparison(primary, baseline) if baseline else None
        progress("生成评测报告", 96)
        split_distribution: Dict[str, int] = {}
        for frame in frames:
            split = str(frame.get("split", "unassigned"))
            split_distribution[split] = split_distribution.get(split, 0) + 1
        return {
            "score": score,
            "status": "通过" if passed else "未通过",
            "data_size": "{} 帧".format(primary["metrics"]["total_inputs"]),
            "sample_results": {"primary": primary_samples, "baseline": baseline_samples},
            "report": {
                "schema_version": 1,
                "execution_mode": "real_inference",
                "evaluation_type": evaluation_type,
                "input": {
                    "media_assets": len(media),
                    "decoded_frames": len(frames),
                    "labeled_frames": sum(1 for frame in frames if frame.get("ground_truth") is not None or frame.get("semantic_ground_truth") is not None),
                    "split_distribution": split_distribution,
                    "max_video_frames": max_video_frames,
                },
                "primary": primary,
                "baseline": baseline,
                "comparison": comparison,
                "gate_checks": gate_checks,
                "gate_summary": {
                    "passed": sum(1 for item in gate_checks if item["passed"]),
                    "total": len(gate_checks),
                    "required_passed": passed,
                    "profile": gate_profile,
                    "release_eligible": evaluation_release_eligible(passed, gate_profile, primary["metrics"]),
                },
                "executed_at": now_iso(),
            },
        }

    def _load_frames(self, media: List[Dict[str, Any]], max_video_frames: int) -> List[Dict[str, Any]]:
        frames: List[Dict[str, Any]] = []
        for asset in media:
            media_type = str(asset.get("media_type", "image")).lower()
            source = str(asset.get("path", "")).strip()
            if not source:
                continue
            if media_type == "image":
                path = Path(source)
                if not path.is_file():
                    continue
                image_bytes = path.read_bytes()
                image = cv2.imread(str(path))
                if image is None:
                    continue
                frames.append({
                    "id": str(asset.get("id", path.name)),
                    "image_bytes": image_bytes,
                    "width": int(image.shape[1]),
                    "height": int(image.shape[0]),
                    "ground_truth": self._read_ground_truth(str(asset.get("label_path", "")), int(image.shape[1]), int(image.shape[0])),
                    "semantic_ground_truth": self._semantic_ground_truth(asset.get("metadata")),
                    "source": source,
                    "split": str(asset.get("split", "unassigned")),
                    "timestamp_ms": 0.0,
                })
                continue

            capture = self._open_video(source)
            if not capture.isOpened():
                capture.release()
                continue
            input_fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
            decoded = 0
            try:
                while decoded < max_video_frames:
                    ok, frame = capture.read()
                    if not ok or frame is None:
                        break
                    frame_index = int(capture.get(cv2.CAP_PROP_POS_FRAMES) or decoded) - 1
                    timestamp_ms = float(capture.get(cv2.CAP_PROP_POS_MSEC) or 0)
                    if timestamp_ms <= 0 and input_fps > 0:
                        timestamp_ms = frame_index * 1000.0 / input_fps
                    encoded_ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
                    if not encoded_ok:
                        continue
                    frames.append({
                        "id": "{}:frame-{}".format(asset.get("id", "video"), frame_index),
                        "image_bytes": encoded.tobytes(),
                        "width": int(frame.shape[1]),
                        "height": int(frame.shape[0]),
                        "ground_truth": None,
                        "source": source,
                        "timestamp_ms": round(timestamp_ms, 2),
                    })
                    decoded += 1
            finally:
                capture.release()
        return frames

    def _semantic_ground_truth(self, metadata: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(metadata, dict):
            return None
        response = metadata.get("response", metadata.get("answer", metadata.get("output")))
        semantic = self._semantic_result(response if isinstance(response, dict) else {"text": response} if response else {})
        if semantic:
            return semantic
        class_name = str(metadata.get("class", metadata.get("label", ""))).strip().lower()
        if class_name in {"fire", "flame", "明火", "火焰"}:
            return {"fire": True, "smoke": False, "risk_level": "high", "description": "", "evidence": []}
        if class_name in {"smoke", "烟雾", "烟"}:
            return {"fire": False, "smoke": True, "risk_level": "medium", "description": "", "evidence": []}
        if class_name in {"normal", "none", "negative", "正常", "无火"}:
            return {"fire": False, "smoke": False, "risk_level": "none", "description": "", "evidence": []}
        return None

    def _open_video(self, source: str) -> Any:
        if is_local_file_source(source):
            return cv2.VideoCapture(source)
        try:
            return cv2.VideoCapture(
                source,
                cv2.CAP_FFMPEG,
                [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000],
            )
        except (AttributeError, TypeError):
            return cv2.VideoCapture(source)

    def _read_ground_truth(self, label_path: str, width: int, height: int) -> Optional[List[Dict[str, Any]]]:
        if not label_path:
            return None
        path = Path(label_path)
        if not path.is_file():
            return None
        try:
            if path.suffix.lower() == ".txt":
                labels: List[Dict[str, Any]] = []
                for raw_line in path.read_text(encoding="utf-8").splitlines():
                    parts = raw_line.strip().split()
                    if len(parts) < 5:
                        continue
                    class_id, center_x, center_y, box_width, box_height = [float(value) for value in parts[:5]]
                    pixel_width = box_width * width
                    pixel_height = box_height * height
                    labels.append({
                        "class_id": int(class_id),
                        "bbox": [
                            center_x * width - pixel_width / 2,
                            center_y * height - pixel_height / 2,
                            pixel_width,
                            pixel_height,
                        ],
                    })
                return labels
            if path.suffix.lower() == ".json":
                payload = json.loads(path.read_text(encoding="utf-8"))
                candidates = payload.get("detections", payload.get("annotations", [])) if isinstance(payload, dict) else payload
                return [item for item in candidates if isinstance(item, dict) and isinstance(item.get("bbox"), list)]
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        return None

    def _evaluate_model(
        self,
        model: Optional[Dict[str, Any]],
        frames: List[Dict[str, Any]],
        prompt: str,
        secret_resolver: Optional[Callable[[str], Optional[str]]],
        artifact_dir: Optional[Path],
        artifact_url_prefix: str,
        artifact_group: str,
    ) -> Dict[str, Any]:
        if not model:
            raise EvaluationExecutionError("A/B基线模型不存在")
        latencies: List[float] = []
        errors: List[Dict[str, Any]] = []
        successes = detections_total = detection_labeled_frames = true_positives = false_positives = false_negatives = 0
        semantic_outputs = semantic_positive_inputs = fire_positive_inputs = smoke_positive_inputs = 0
        semantic_labeled_inputs = semantic_true_positives = semantic_false_positives = semantic_false_negatives = semantic_true_negatives = 0
        fire_true_positives = fire_false_negatives = smoke_true_positives = smoke_false_negatives = 0
        previews: List[Dict[str, Any]] = []
        samples: List[Dict[str, Any]] = []
        executor = self.inference_executor.executor_kind(model)
        for frame in frames:
            try:
                execution = self.inference_executor.infer(model, frame["image_bytes"], prompt, {}, secret_resolver)
                latencies.append(float(execution["latency_ms"]))
                detections = self._detections(execution.get("result"))
                semantic = self._semantic_result(execution.get("result"))
                detections_total += len(detections)
                if semantic:
                    semantic_outputs += 1
                    fire_detected = bool(semantic.get("fire", False))
                    smoke_detected = bool(semantic.get("smoke", False))
                    fire_positive_inputs += int(fire_detected)
                    smoke_positive_inputs += int(smoke_detected)
                    semantic_positive_inputs += int(fire_detected or smoke_detected)
                successes += 1
                ground_truth = frame.get("ground_truth")
                detection_outcome = {"true_positives": 0, "false_positives": 0, "false_negatives": 0}
                if ground_truth is not None:
                    detection_labeled_frames += 1
                    matched, unmatched_predictions, unmatched_truth = self._match(detections, ground_truth)
                    true_positives += matched
                    false_positives += unmatched_predictions
                    false_negatives += unmatched_truth
                    detection_outcome = {
                        "true_positives": matched,
                        "false_positives": unmatched_predictions,
                        "false_negatives": unmatched_truth,
                    }
                semantic_truth = frame.get("semantic_ground_truth")
                semantic_outcome = {"true_positives": 0, "false_positives": 0, "false_negatives": 0, "true_negatives": 0}
                if isinstance(semantic_truth, dict):
                    semantic_labeled_inputs += 1
                    predicted_positive = bool(semantic.get("fire", False) or semantic.get("smoke", False)) if semantic else False
                    expected_positive = bool(semantic_truth.get("fire", False) or semantic_truth.get("smoke", False))
                    if predicted_positive and expected_positive:
                        semantic_true_positives += 1
                        semantic_outcome["true_positives"] = 1
                    elif predicted_positive:
                        semantic_false_positives += 1
                        semantic_outcome["false_positives"] = 1
                    elif expected_positive:
                        semantic_false_negatives += 1
                        semantic_outcome["false_negatives"] = 1
                    else:
                        semantic_true_negatives += 1
                        semantic_outcome["true_negatives"] = 1
                    fire_expected = bool(semantic_truth.get("fire", False))
                    smoke_expected = bool(semantic_truth.get("smoke", False))
                    fire_true_positives += int(fire_expected and bool(semantic.get("fire", False)) if semantic else False)
                    fire_false_negatives += int(fire_expected and not bool(semantic.get("fire", False)) if semantic else fire_expected)
                    smoke_true_positives += int(smoke_expected and bool(semantic.get("smoke", False)) if semantic else False)
                    smoke_false_negatives += int(smoke_expected and not bool(semantic.get("smoke", False)) if semantic else smoke_expected)
                sample = {
                    "sequence": len(samples),
                    "input_id": frame["id"],
                    "timestamp_ms": frame["timestamp_ms"],
                    "status": "completed",
                    "detections": detections,
                    "latency_ms": execution["latency_ms"],
                    "ground_truth": frame.get("ground_truth") or [],
                    "ground_truth_available": frame.get("ground_truth") is not None,
                    "semantic_ground_truth": frame.get("semantic_ground_truth"),
                    "result": execution.get("result") if isinstance(execution.get("result"), dict) else {"value": execution.get("result")},
                    "semantic": semantic,
                    "detection_outcome": detection_outcome,
                    "semantic_outcome": semantic_outcome,
                    "error": "",
                }
                if artifact_dir is not None:
                    sample.update(self._write_preview_artifacts(
                        artifact_dir, artifact_url_prefix, artifact_group, len(samples), frame, detections
                    ))
                samples.append(sample)
                if len(previews) < 20:
                    previews.append(dict(sample))
            except (InferenceExecutionError, ValueError, OSError) as exc:
                errors.append({"input_id": frame["id"], "error": str(exc)[:300]})
                samples.append({
                    "sequence": len(samples),
                    "input_id": frame["id"],
                    "timestamp_ms": frame["timestamp_ms"],
                    "status": "failed",
                    "detections": [],
                    "latency_ms": 0,
                    "ground_truth": frame.get("ground_truth") or [],
                    "ground_truth_available": frame.get("ground_truth") is not None,
                    "semantic_ground_truth": frame.get("semantic_ground_truth"),
                    "result": {},
                    "semantic": {},
                    "detection_outcome": {"true_positives": 0, "false_positives": 0, "false_negatives": 0},
                    "semantic_outcome": {"true_positives": 0, "false_positives": 0, "false_negatives": 0, "true_negatives": 0},
                    "error": str(exc)[:300],
                })

        total = len(frames)
        detection_precision = true_positives / (true_positives + false_positives) if true_positives + false_positives else 0.0
        detection_recall = true_positives / (true_positives + false_negatives) if true_positives + false_negatives else 0.0
        semantic_precision = semantic_true_positives / (semantic_true_positives + semantic_false_positives) if semantic_true_positives + semantic_false_positives else 0.0
        semantic_recall = semantic_true_positives / (semantic_true_positives + semantic_false_negatives) if semantic_true_positives + semantic_false_negatives else 0.0
        model_type = str(model.get("type", "")).lower()
        semantic_metric_mode = semantic_labeled_inputs > 0 and (semantic_outputs > 0 or any(token in model_type for token in ["多模态", "视觉语言", "vlm", "语言"]))
        precision = semantic_precision if semantic_metric_mode else detection_precision
        recall = semantic_recall if semantic_metric_mode else detection_recall
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        metrics = {
            "total_inputs": total,
            "successful_inputs": successes,
            "failed_inputs": total - successes,
            "success_rate": round(successes / total, 6) if total else 0.0,
            "detections": detections_total,
            "detections_per_input": round(detections_total / successes, 4) if successes else 0.0,
            "semantic_outputs": semantic_outputs,
            "semantic_positive_inputs": semantic_positive_inputs,
            "semantic_positive_rate": round(semantic_positive_inputs / semantic_outputs, 6) if semantic_outputs else 0.0,
            "fire_positive_inputs": fire_positive_inputs,
            "smoke_positive_inputs": smoke_positive_inputs,
            "mean_latency_ms": round(statistics.mean(latencies), 2) if latencies else 0.0,
            "p50_latency_ms": round(self._percentile(latencies, 50), 2),
            "p95_latency_ms": round(self._percentile(latencies, 95), 2),
            "metric_mode": "semantic" if semantic_metric_mode else "detection",
            "labeled_inputs": semantic_labeled_inputs if semantic_metric_mode else detection_labeled_frames,
            "detection_labeled_inputs": detection_labeled_frames,
            "semantic_labeled_inputs": semantic_labeled_inputs,
            "accuracy_available": semantic_labeled_inputs > 0 if semantic_metric_mode else detection_labeled_frames > 0,
            "true_positives": semantic_true_positives if semantic_metric_mode else true_positives,
            "false_positives": semantic_false_positives if semantic_metric_mode else false_positives,
            "false_negatives": semantic_false_negatives if semantic_metric_mode else false_negatives,
            "true_negatives": semantic_true_negatives if semantic_metric_mode else 0,
            "detection_precision": round(detection_precision, 6),
            "detection_recall": round(detection_recall, 6),
            "semantic_precision": round(semantic_precision, 6),
            "semantic_recall": round(semantic_recall, 6),
            "semantic_contract_rate": round(semantic_outputs / successes, 6) if successes else 0.0,
            "fire_recall": round(fire_true_positives / (fire_true_positives + fire_false_negatives), 6) if fire_true_positives + fire_false_negatives else None,
            "smoke_recall": round(smoke_true_positives / (smoke_true_positives + smoke_false_negatives), 6) if smoke_true_positives + smoke_false_negatives else None,
            "precision": round(precision, 6),
            "recall": round(recall, 6),
            "f1": round(f1, 6),
        }
        return {
            "model_id": model.get("id", ""),
            "model_name": model.get("name", ""),
            "model_version": model.get("version", ""),
            "executor": executor,
            "metrics": metrics,
            "errors": errors[:50],
            "previews": previews,
            "samples": samples,
        }

    def _write_preview_artifacts(
        self,
        artifact_dir: Path,
        url_prefix: str,
        group: str,
        index: int,
        frame: Dict[str, Any],
        detections: List[Dict[str, Any]],
    ) -> Dict[str, str]:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        image = cv2.imdecode(np.frombuffer(frame["image_bytes"], dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return {}
        annotated = image.copy()
        height, width = annotated.shape[:2]
        for detection in detections[:100]:
            bbox = detection.get("bbox")
            if not isinstance(bbox, list) or len(bbox) < 4:
                continue
            left, top, box_width, box_height = [float(value) for value in bbox[:4]]
            x1, y1 = max(0, int(left)), max(0, int(top))
            x2, y2 = min(width - 1, int(left + box_width)), min(height - 1, int(top + box_height))
            color = (54, 188, 94) if str(detection.get("label", "")).lower() == "fire" else (36, 137, 230)
            cv2.rectangle(annotated, (x1, y1), (max(x1 + 1, x2), max(y1 + 1, y2)), color, 2)
            caption = "{} {:.1f}%".format(detection.get("label", detection.get("class_id", "object")), float(detection.get("confidence", 0)) * 100)
            cv2.putText(annotated, caption, (x1, max(18, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.52, color, 2, cv2.LINE_AA)
        input_name = "{}-{:03d}-input.jpg".format(group, index)
        annotated_name = "{}-{:03d}-annotated.jpg".format(group, index)
        if not cv2.imwrite(str(artifact_dir / input_name), image, [cv2.IMWRITE_JPEG_QUALITY, 92]):
            return {}
        if not cv2.imwrite(str(artifact_dir / annotated_name), annotated, [cv2.IMWRITE_JPEG_QUALITY, 92]):
            return {}
        prefix = url_prefix.rstrip("/")
        return {
            "input_image_uri": "{}/{}".format(prefix, input_name),
            "annotated_image_uri": "{}/{}".format(prefix, annotated_name),
        }

    def _detections(self, result: Any) -> List[Dict[str, Any]]:
        if not isinstance(result, dict):
            return []
        candidates = result.get("detections", result.get("predictions", []))
        if not isinstance(candidates, list):
            return []
        normalized = []
        for item in candidates:
            if not isinstance(item, dict):
                continue
            confidence = float(item.get("confidence", item.get("score", 0)))
            if confidence < 0.25:
                continue
            bbox = item.get("bbox")
            if not isinstance(bbox, list) or len(bbox) < 4:
                bbox = None
            normalized.append({
                "class_id": int(item.get("class_id", -1)),
                "label": str(item.get("label", item.get("class_id", "unknown"))),
                "confidence": round(confidence, 6),
                "bbox": [round(float(value), 3) for value in bbox[:4]] if bbox else None,
            })
        return normalized

    def _semantic_result(self, result: Any) -> Dict[str, Any]:
        if not isinstance(result, dict):
            return {}
        candidates: List[Dict[str, Any]] = []
        if isinstance(result.get("structured"), dict):
            candidates.append(result["structured"])
        candidates.append(result)
        text = result.get("text")
        if isinstance(text, str) and text.strip():
            cleaned = text.strip()
            if cleaned.startswith("```"):
                lines = cleaned.splitlines()
                if lines and lines[0].strip().lower() in {"```", "```json"}:
                    lines = lines[1:]
                if lines and lines[-1].strip() == "```":
                    lines = lines[:-1]
                cleaned = "\n".join(lines).strip()
            start, end = cleaned.find("{"), cleaned.rfind("}")
            if start >= 0 and end > start:
                try:
                    parsed = json.loads(cleaned[start:end + 1])
                    if isinstance(parsed, dict):
                        candidates.append(parsed)
                except json.JSONDecodeError:
                    pass
        for candidate in candidates:
            if not any(key in candidate for key in ("fire", "smoke", "risk_level", "description", "evidence")):
                continue
            semantic: Dict[str, Any] = {}
            for key in ("fire", "smoke"):
                value = candidate.get(key, False)
                semantic[key] = value if isinstance(value, bool) else str(value).strip().lower() in {"true", "1", "yes", "是", "有"}
            semantic["risk_level"] = str(candidate.get("risk_level", "none")).lower()
            semantic["description"] = str(candidate.get("description", ""))
            evidence = candidate.get("evidence", [])
            semantic["evidence"] = [str(item) for item in evidence] if isinstance(evidence, list) else [str(evidence)] if evidence else []
            return semantic
        return {}

    def _match(self, predictions: List[Dict[str, Any]], truth: List[Dict[str, Any]]) -> Tuple[int, int, int]:
        return match_detection_outcome(predictions, truth)

    def _iou(self, first: List[float], second: List[float]) -> float:
        return detection_box_iou(first, second)

    def _percentile(self, values: List[float], percentile: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        position = (len(ordered) - 1) * percentile / 100.0
        lower = int(math.floor(position))
        upper = int(math.ceil(position))
        if lower == upper:
            return ordered[lower]
        return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)

    def _score(self, result: Dict[str, Any], evaluation_type: str) -> float:
        metrics = result["metrics"]
        success = float(metrics["success_rate"])
        latency = float(metrics["p95_latency_ms"])
        latency_score = max(0.0, min(1.0, 1.0 - latency / 5000.0))
        if metrics["accuracy_available"]:
            accuracy = float(metrics["f1"])
            score = accuracy * 60 + success * 25 + latency_score * 15
        elif int(metrics.get("semantic_outputs", 0)) > 0:
            contract_rate = int(metrics.get("semantic_outputs", 0)) / max(1, int(metrics.get("successful_inputs", 0)))
            score = success * 45 + contract_rate * 35 + latency_score * 20
        elif "性能" in evaluation_type:
            score = success * 65 + latency_score * 35
        else:
            score = success * 55 + latency_score * 25
        return round(max(0.0, min(100.0, score)), 2)

    def _gate_checks(self, model: Dict[str, Any], result: Dict[str, Any], evaluation_type: str, gates: Dict[str, Any]) -> List[Dict[str, Any]]:
        metrics = result["metrics"]
        min_samples = int(gates.get("min_samples", 1))
        min_success_rate = float(gates.get("min_success_rate", 0.99))
        max_p95_latency = float(gates.get("max_p95_latency_ms", 2000))
        min_precision = float(gates.get("min_precision", 0.8))
        min_recall = float(gates.get("min_recall", 0.8))
        accuracy_required = "性能" not in evaluation_type or bool(gates.get("require_accuracy", False))
        semantic_mode = metrics.get("metric_mode") == "semantic"
        model_card = model.get("model_card") if isinstance(model.get("model_card"), dict) else {}
        checks = [
            self._gate("样本数量", metrics["total_inputs"] >= min_samples, metrics["total_inputs"], ">={}".format(min_samples), True),
            self._gate("推理成功率", metrics["success_rate"] >= min_success_rate, metrics["success_rate"], ">={}".format(min_success_rate), True),
            self._gate("P95延迟", metrics["p95_latency_ms"] <= max_p95_latency, metrics["p95_latency_ms"], "<={}ms".format(max_p95_latency), True),
            self._gate("精确率", bool(metrics["accuracy_available"]) and metrics["precision"] >= min_precision, metrics["precision"] if metrics["accuracy_available"] else None, ">={}".format(min_precision), accuracy_required),
            self._gate("召回率", bool(metrics["accuracy_available"]) and metrics["recall"] >= min_recall, metrics["recall"] if metrics["accuracy_available"] else None, ">={}".format(min_recall), accuracy_required),
            self._gate("模型卡完整", bool(model_card.get("intended_use")) and bool(model_card.get("limitations")), bool(model_card.get("intended_use")) and bool(model_card.get("limitations")), "intended_use + limitations", True),
        ]
        if semantic_mode:
            min_contract_rate = float(gates.get("min_semantic_contract_rate", 0.99))
            checks.insert(3, self._gate(
                "JSON契约率", metrics.get("semantic_contract_rate", 0) >= min_contract_rate,
                metrics.get("semantic_contract_rate", 0), ">={}".format(min_contract_rate), True,
            ))
            if metrics.get("fire_recall") is not None:
                min_fire_recall = float(gates.get("min_fire_recall", min_recall))
                checks.insert(-1, self._gate("明火召回率", metrics["fire_recall"] >= min_fire_recall, metrics["fire_recall"], ">={}".format(min_fire_recall), True))
            if metrics.get("smoke_recall") is not None:
                min_smoke_recall = float(gates.get("min_smoke_recall", min_recall))
                checks.insert(-1, self._gate("烟雾召回率", metrics["smoke_recall"] >= min_smoke_recall, metrics["smoke_recall"], ">={}".format(min_smoke_recall), True))
        return checks

    def _gate(self, name: str, passed: bool, actual: Any, threshold: str, required: bool) -> Dict[str, Any]:
        return {"name": name, "passed": bool(passed) if required else True, "actual": actual, "threshold": threshold, "required": required}

    def _comparison(self, primary: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Any]:
        primary_metrics = primary["metrics"]
        baseline_metrics = baseline["metrics"]
        fields = ["success_rate", "precision", "recall", "f1", "p50_latency_ms", "p95_latency_ms", "detections_per_input"]
        deltas = {}
        for field in fields:
            primary_value = float(primary_metrics.get(field, 0) or 0)
            baseline_value = float(baseline_metrics.get(field, 0) or 0)
            deltas[field] = round(primary_value - baseline_value, 6)
        return {"primary_model_id": primary["model_id"], "baseline_model_id": baseline["model_id"], "deltas": deltas}
