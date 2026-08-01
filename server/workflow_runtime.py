import copy
import json
import math
import time
import urllib.error as urlerror
import urllib.request as urlrequest
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .inference import InferenceExecutionError, InferenceExecutor
from .db import now_iso
from .video_runtime import is_local_file_source


@dataclass
class FramePacket:
    jpeg: bytes
    index: int
    timestamp_ms: float
    width: int
    height: int
    source_uri: str
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkflowExecutionResult:
    traces: List[Dict[str, Any]]
    processed_frames: int
    candidate_events: int
    summary: Dict[str, Any]
    events: List[Dict[str, Any]]


class WorkflowExecutionError(RuntimeError):
    def __init__(
        self,
        message: str,
        traces: Optional[List[Dict[str, Any]]] = None,
        processed_frames: int = 0,
        candidate_events: int = 0,
        events: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        super().__init__(message)
        self.traces = traces or []
        self.processed_frames = processed_frames
        self.candidate_events = candidate_events
        self.events = events or []


def _node_data(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    data = raw.get("data")
    return dict(data) if isinstance(data, dict) else dict(raw)


def _definition_node_map(definition: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for index, raw in enumerate(definition.get("nodes", [])):
        if isinstance(raw, str):
            result[raw] = {"id": raw, "data": {}}
        elif isinstance(raw, dict):
            node_id = str(raw.get("id", "node-{}".format(index)))
            result[node_id] = {"id": node_id, "data": _node_data(raw)}
    return result


def _predecessors(definition: Dict[str, Any], node_ids: List[str]) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = {node_id: [] for node_id in node_ids}
    for raw in definition.get("edges", []):
        if isinstance(raw, list) and len(raw) >= 2:
            source, target = str(raw[0]), str(raw[1])
        elif isinstance(raw, dict):
            source, target = str(raw.get("source", "")), str(raw.get("target", ""))
        else:
            continue
        if target in result and source:
            result[target].append(source)
    return result


def _incoming_edges(definition: Dict[str, Any], node_ids: List[str]) -> Dict[str, List[Tuple[str, str]]]:
    result: Dict[str, List[Tuple[str, str]]] = {node_id: [] for node_id in node_ids}
    for raw in definition.get("edges", []):
        if isinstance(raw, list) and len(raw) >= 2:
            source, target, source_handle = str(raw[0]), str(raw[1]), ""
        elif isinstance(raw, dict):
            source = str(raw.get("source", ""))
            target = str(raw.get("target", ""))
            source_handle = str(raw.get("sourceHandle", raw.get("source_handle", "")) or "")
        else:
            continue
        if target in result and source:
            result[target].append((source, source_handle))
    return result


class WorkflowExecutor:
    def __init__(self, inference_executor: InferenceExecutor) -> None:
        self.inference_executor = inference_executor

    def execute(
        self,
        definition: Dict[str, Any],
        validation: Dict[str, Any],
        mode: str,
        input_payload: Dict[str, Any],
        source: Optional[Dict[str, Any]] = None,
        models: Optional[Dict[str, Dict[str, Any]]] = None,
        secret_resolver: Optional[Callable[[str], Optional[str]]] = None,
    ) -> WorkflowExecutionResult:
        if mode == "dry_run":
            return self._dry_run(definition, validation, input_payload)
        if mode != "replay":
            raise WorkflowExecutionError("不支持的工作流执行模式：{}".format(mode))

        node_ids = list(validation.get("topological_order") or [])
        normalized_nodes = {item["id"]: item for item in validation.get("nodes", [])}
        raw_nodes = _definition_node_map(definition)
        incoming_edges = _incoming_edges(definition, node_ids)
        values: Dict[str, Any] = {}
        traces: List[Dict[str, Any]] = []
        processed_frames = 0
        events: List[Dict[str, Any]] = []
        executor_counts: Dict[str, int] = {}

        for node_id in node_ids:
            normalized = normalized_nodes[node_id]
            data = raw_nodes.get(node_id, {}).get("data", {})
            upstream_edges = incoming_edges.get(node_id, [])
            if not upstream_edges:
                node_input: Any = input_payload
            elif len(upstream_edges) == 1:
                upstream_id, source_handle = upstream_edges[0]
                node_input = self._edge_value(values.get(upstream_id), source_handle)
            else:
                node_input = {
                    upstream_id: self._edge_value(values.get(upstream_id), source_handle)
                    for upstream_id, source_handle in upstream_edges
                }
            input_summary = self._summarize(node_input)
            node_started = now_iso()
            started_perf = time.perf_counter()
            try:
                output = self._execute_node(
                    normalized,
                    data,
                    node_input,
                    input_payload,
                    source or {},
                    (models or {}).get(node_id),
                    secret_resolver,
                )
                values[node_id] = output
                if normalized["kind"] == "source":
                    processed_frames = len(self._frames(output))
                if normalized["kind"] == "output":
                    events.extend(self._events(output))
                output_summary = self._summarize(output)
                artifacts = self._preview_artifacts(output)
                executor = str(output_summary.get("executor", ""))
                if executor:
                    executor_counts[executor] = executor_counts.get(executor, 0) + int(output_summary.get("records", 0))
                traces.append({
                    "node_id": node_id,
                    "node_title": normalized["title"],
                    "status": "已完成",
                    "input_summary": input_summary,
                    "output_summary": output_summary,
                    "artifacts": artifacts,
                    "duration_ms": round((time.perf_counter() - started_perf) * 1000, 2),
                    "error": "",
                    "started_at": node_started,
                    "completed_at": now_iso(),
                })
            except (WorkflowExecutionError, InferenceExecutionError, ValueError, OSError) as exc:
                traces.append({
                    "node_id": node_id,
                    "node_title": normalized["title"],
                    "status": "失败",
                    "input_summary": input_summary,
                    "output_summary": {},
                    "artifacts": [],
                    "duration_ms": round((time.perf_counter() - started_perf) * 1000, 2),
                    "error": str(exc)[:500],
                    "started_at": node_started,
                    "completed_at": now_iso(),
                })
                raise WorkflowExecutionError(str(exc), traces, processed_frames, len(events), events) from exc

        candidate_events = len(events)
        sampled_images = 0
        inference_images = 0
        for trace in traces:
            title = str(trace.get("node_title", ""))
            output_records = int(trace.get("output_summary", {}).get("records", 0) or 0)
            if sampled_images == 0 and ("抽帧" in title or "采样" in title):
                sampled_images = output_records
            if inference_images == 0 and str(trace.get("output_summary", {}).get("executor", "")):
                inference_images = output_records
        summary = {
            "node_count": validation.get("node_count", len(node_ids)),
            "edge_count": validation.get("edge_count", 0),
            "input": self._safe_input(input_payload),
            "trace_complete": len(traces) == len(node_ids),
            "real_media_decoded": True,
            "executors": executor_counts,
            "decoded_frames": processed_frames,
            "sampled_images": sampled_images,
            "inference_images": inference_images,
            "source": {
                "camera_id": source.get("id", "") if source else "",
                "name": source.get("name", "") if source else "",
                "protocol": source.get("protocol", "") if source else "",
            },
            "edge_transfers": self._edge_transfers(definition, values, normalized_nodes),
        }
        return WorkflowExecutionResult(traces, processed_frames, candidate_events, summary, events)

    def _dry_run(self, definition: Dict[str, Any], validation: Dict[str, Any], input_payload: Dict[str, Any]) -> WorkflowExecutionResult:
        processed_frames = max(0, min(100000, int(input_payload.get("frame_count", 300))))
        candidate_events = max(0, min(10000, int(input_payload.get("candidate_events", 3 if any(node["kind"] == "model" for node in validation.get("nodes", [])) else 0))))
        node_map = {node["id"]: node for node in validation.get("nodes", [])}
        node_ids = list(validation.get("topological_order") or [])
        predecessors = _predecessors(definition, node_ids)
        traces: List[Dict[str, Any]] = []
        for index, node_id in enumerate(node_ids):
            node = node_map[node_id]
            input_summary = self._safe_input(input_payload) if not predecessors[node_id] else {"from_nodes": predecessors[node_id], "simulated": True}
            output_summary = {
                "media_type": node.get("output_type") or "JSON",
                "records": candidate_events if node.get("kind") == "output" else processed_frames,
                "simulated": True,
            }
            if node.get("is_condition"):
                matched = min(processed_frames, candidate_events)
                output_summary.update({
                    "media_type": "Branch",
                    "records": processed_frames,
                    "matched": matched,
                    "unmatched": max(0, processed_frames - matched),
                })
            traces.append({
                "node_id": node_id,
                "node_title": node["title"],
                "status": "已完成",
                "input_summary": input_summary,
                "output_summary": output_summary,
                "artifacts": [],
                "duration_ms": round(4.5 + index * 3.7 + (18 if node.get("kind") in ["model", "ai"] else 0), 1),
                "error": "",
                "started_at": now_iso(),
                "completed_at": now_iso(),
            })
        trace_records = {trace["node_id"]: int(trace["output_summary"].get("records", 0) or 0) for trace in traces}
        transfer_overrides: Dict[Tuple[str, str, str], int] = {}
        for raw in definition.get("edges", []):
            if isinstance(raw, list) and len(raw) >= 2:
                source_id, target_id, source_handle = str(raw[0]), str(raw[1]), ""
            elif isinstance(raw, dict):
                source_id = str(raw.get("source", ""))
                target_id = str(raw.get("target", ""))
                source_handle = str(raw.get("sourceHandle", raw.get("source_handle", "")) or "")
            else:
                continue
            source_node = node_map.get(source_id, {})
            if source_node.get("is_condition"):
                matched = min(processed_frames, candidate_events)
                records = max(0, processed_frames - matched) if source_handle == "false" else matched
            else:
                records = trace_records.get(source_id, 0)
            transfer_overrides[(source_id, target_id, source_handle)] = records
        summary = {
            "node_count": validation.get("node_count", len(node_ids)),
            "edge_count": validation.get("edge_count", 0),
            "input": self._safe_input(input_payload),
            "trace_complete": True,
            "real_media_decoded": False,
            "edge_transfers": self._edge_transfers(definition, {}, node_map, True, transfer_overrides),
        }
        return WorkflowExecutionResult(traces, processed_frames, candidate_events, summary, [])

    def _execute_node(
        self,
        node: Dict[str, Any],
        data: Dict[str, Any],
        node_input: Any,
        input_payload: Dict[str, Any],
        source: Dict[str, Any],
        model: Optional[Dict[str, Any]],
        secret_resolver: Optional[Callable[[str], Optional[str]]],
    ) -> Any:
        kind = str(node.get("kind", "process"))
        config = data.get("config") if isinstance(data.get("config"), dict) else {}
        title = str(node.get("title", ""))
        operation = str(config.get("operation", "")).strip().lower()
        if kind == "source":
            return self._read_source(source, input_payload)
        if kind == "process":
            return self._process_node(title, operation, config, node_input, input_payload)
        if kind in ["model", "ai"]:
            if operation == "track" or "跟踪" in title:
                return self._track(node_input)
            return self._infer_node(node, config, node_input, input_payload, model, secret_resolver)
        if kind == "logic":
            return self._logic_node(title, operation, config, node_input)
        if kind == "output":
            return self._output_node(title, operation, config, node_input, input_payload)
        return node_input

    def _edge_value(self, value: Any, source_handle: str) -> Any:
        if not isinstance(value, dict) or "__branch_outputs__" not in value:
            return value
        branches = value.get("__branch_outputs__")
        if not isinstance(branches, dict):
            return value
        normalized_handle = source_handle.strip().lower()
        if normalized_handle in {"false", "no", "unmatched", "below"}:
            return branches.get("false", [])
        return branches.get("true", [])

    def _edge_transfers(
        self,
        definition: Dict[str, Any],
        values: Dict[str, Any],
        normalized_nodes: Dict[str, Dict[str, Any]],
        simulated: bool = False,
        record_overrides: Optional[Dict[Tuple[str, str, str], int]] = None,
    ) -> List[Dict[str, Any]]:
        transfers: List[Dict[str, Any]] = []
        for index, raw in enumerate(definition.get("edges", [])):
            if isinstance(raw, list) and len(raw) >= 2:
                source, target = str(raw[0]), str(raw[1])
                source_handle, target_handle, data_type = "", "", ""
            elif isinstance(raw, dict):
                source = str(raw.get("source", ""))
                target = str(raw.get("target", ""))
                source_handle = str(raw.get("sourceHandle", raw.get("source_handle", "")) or "")
                target_handle = str(raw.get("targetHandle", raw.get("target_handle", "")) or "")
                edge_data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
                data_type = str(edge_data.get("dataType", ""))
            else:
                continue
            source_node = normalized_nodes.get(source, {})
            key = (source, target, source_handle)
            if record_overrides is not None and key in record_overrides:
                records = max(0, int(record_overrides[key]))
            else:
                edge_summary = self._summarize(self._edge_value(values.get(source), source_handle))
                records = max(0, int(edge_summary.get("records", 0) or 0))
            transfers.append({
                "id": str(raw.get("id", "edge-{}".format(index))) if isinstance(raw, dict) else "edge-{}".format(index),
                "source": source,
                "target": target,
                "source_handle": source_handle,
                "target_handle": target_handle,
                "data_type": data_type or str(source_node.get("output_type", "")),
                "records": records,
                "simulated": simulated,
            })
        return transfers

    def _read_source(self, source: Dict[str, Any], input_payload: Dict[str, Any]) -> List[FramePacket]:
        snapshot = source.get("snapshot")
        source_uri = str(source.get("stream_uri", "")).strip()
        if isinstance(snapshot, bytes) and snapshot:
            image = cv2.imdecode(np.frombuffer(snapshot, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise WorkflowExecutionError("点位最新帧无法解码")
            return [FramePacket(snapshot, 0, 0.0, int(image.shape[1]), int(image.shape[0]), source_uri, {"source_mode": "snapshot"})]
        if not source_uri:
            raise WorkflowExecutionError("回放运行必须选择当前项目内配置了流地址的视频点位")

        local_source = is_local_file_source(source_uri)
        if local_source:
            capture = cv2.VideoCapture(source_uri)
        else:
            try:
                capture = cv2.VideoCapture(
                    source_uri,
                    cv2.CAP_FFMPEG,
                    [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000],
                )
            except (AttributeError, TypeError):
                capture = cv2.VideoCapture(source_uri)
        if not capture.isOpened():
            capture.release()
            raise WorkflowExecutionError("视频源无法打开：{}".format(source.get("name") or source.get("id") or "未命名点位"))

        input_fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
        observation_value = input_payload.get("observation_seconds")
        time_window_mode = observation_value is not None
        observation_seconds = max(0.2, min(300.0, float(observation_value or 10))) if time_window_mode else 0.0
        if time_window_mode:
            estimated_fps = input_fps if input_fps > 0 else 25.0
            max_frames = max(2, min(3000, int(math.ceil(estimated_fps * observation_seconds)) + 2))
        else:
            max_frames = max(1, min(300, int(input_payload.get("max_frames", 30))))
        frames: List[FramePacket] = []
        attempts = 0
        started_wall = time.monotonic()
        first_timestamp_ms: Optional[float] = None
        try:
            while len(frames) < max_frames and attempts < max_frames * 5:
                attempts += 1
                ok, frame = capture.read()
                if not ok or frame is None:
                    break
                frame_index = int(capture.get(cv2.CAP_PROP_POS_FRAMES) or len(frames)) - 1
                timestamp_ms = float(capture.get(cv2.CAP_PROP_POS_MSEC) or 0)
                if timestamp_ms <= 0 and input_fps > 0:
                    timestamp_ms = frame_index * 1000.0 / input_fps
                if first_timestamp_ms is None:
                    first_timestamp_ms = timestamp_ms
                if time_window_mode and frames:
                    media_elapsed_ms = max(0.0, timestamp_ms - first_timestamp_ms)
                    wall_elapsed_seconds = time.monotonic() - started_wall
                    if media_elapsed_ms >= observation_seconds * 1000.0 or wall_elapsed_seconds >= observation_seconds + 2.0:
                        break
                encoded_ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
                if not encoded_ok:
                    continue
                frames.append(FramePacket(
                    encoded.tobytes(), frame_index, round(timestamp_ms, 2), int(frame.shape[1]), int(frame.shape[0]), source_uri,
                    {
                        "source_mode": "replay",
                        "input_fps": round(input_fps, 3),
                        "observation_seconds": observation_seconds if time_window_mode else 0,
                    },
                ))
        finally:
            capture.release()
        if not frames:
            raise WorkflowExecutionError("视频源已打开但没有解码到有效帧")
        decoded_duration_seconds = max(0.0, (frames[-1].timestamp_ms - frames[0].timestamp_ms) / 1000.0)
        for packet in frames:
            packet.metadata["decoded_duration_seconds"] = round(decoded_duration_seconds, 3)
            packet.metadata["decoded_frames"] = len(frames)
        return frames

    def _process_node(self, title: str, operation: str, config: Dict[str, Any], node_input: Any, input_payload: Dict[str, Any]) -> Any:
        frames = self._frames(node_input)
        if operation in ["decode", "passthrough"] or "解码" in title or "证据" in title:
            return frames or node_input
        if operation == "sample" or "抽帧" in title or "采样" in title:
            interval_seconds = float(input_payload.get("capture_interval_seconds", config.get("capture_interval_seconds", 0)) or 0)
            images_per_interval = max(1, min(100, int(input_payload.get("images_per_interval", config.get("images_per_interval", 1)) or 1)))
            if interval_seconds > 0 and frames:
                spacing_ms = interval_seconds * 1000.0 / images_per_interval
                sampled = [frames[0]]
                last_timestamp = frames[0].timestamp_ms
                for frame in frames[1:]:
                    if frame.timestamp_ms - last_timestamp + 0.01 >= spacing_ms:
                        sampled.append(frame)
                        last_timestamp = frame.timestamp_ms
                return sampled
            every = max(1, min(300, int(config.get("every_n_frames", input_payload.get("sample_every", 1)))))
            return frames[::every]
        if operation == "roi" or "ROI" in title.upper() or "裁剪" in title:
            return [self._crop_frame(frame, config) for frame in frames]
        if operation == "quality" or "质量" in title:
            return self._quality_filter(frames, config)
        return node_input

    def _crop_frame(self, packet: FramePacket, config: Dict[str, Any]) -> FramePacket:
        image = self._decode(packet)
        roi = config.get("roi") if isinstance(config.get("roi"), list) else [0, 0, 1, 1]
        if len(roi) != 4:
            raise WorkflowExecutionError("ROI节点需要 [x,y,width,height] 配置")
        x, y, width, height = [float(value) for value in roi]
        if max(abs(x), abs(y), abs(width), abs(height)) <= 1.0:
            x, width = x * image.shape[1], width * image.shape[1]
            y, height = y * image.shape[0], height * image.shape[0]
        x1 = max(0, min(image.shape[1] - 1, int(x)))
        y1 = max(0, min(image.shape[0] - 1, int(y)))
        x2 = max(x1 + 1, min(image.shape[1], int(x + width)))
        y2 = max(y1 + 1, min(image.shape[0], int(y + height)))
        cropped = image[y1:y2, x1:x2]
        ok, encoded = cv2.imencode(".jpg", cropped, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        if not ok:
            raise WorkflowExecutionError("ROI裁剪结果无法编码")
        metadata = dict(packet.metadata)
        metadata["roi"] = [x1, y1, x2 - x1, y2 - y1]
        return FramePacket(encoded.tobytes(), packet.index, packet.timestamp_ms, int(cropped.shape[1]), int(cropped.shape[0]), packet.source_uri, metadata)

    def _quality_filter(self, frames: List[FramePacket], config: Dict[str, Any]) -> List[FramePacket]:
        min_sharpness = float(config.get("min_sharpness", 0))
        min_brightness = float(config.get("min_brightness", 0))
        max_brightness = float(config.get("max_brightness", 255))
        kept: List[FramePacket] = []
        for packet in frames:
            image = self._decode(packet)
            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
            brightness = float(gray.mean())
            if sharpness < min_sharpness or brightness < min_brightness or brightness > max_brightness:
                continue
            packet.metadata.update({"sharpness": round(sharpness, 2), "brightness": round(brightness, 2)})
            kept.append(packet)
        return kept

    def _infer_node(
        self,
        node: Dict[str, Any],
        config: Dict[str, Any],
        node_input: Any,
        input_payload: Dict[str, Any],
        model: Optional[Dict[str, Any]],
        secret_resolver: Optional[Callable[[str], Optional[str]]],
    ) -> List[Dict[str, Any]]:
        if not model:
            raise WorkflowExecutionError("模型节点“{}”未绑定可执行模型版本".format(node.get("title", node.get("id", ""))))
        frames = self._frames(node_input)
        if not frames:
            raise WorkflowExecutionError("模型节点没有收到可推理的视频帧")
        max_inference_frames = max(1, min(100, int(config.get("max_inference_frames", input_payload.get("max_inference_frames", len(frames))))))
        prompt = str(config.get("prompt", input_payload.get("prompt", "")))
        parameters = config.get("parameters") if isinstance(config.get("parameters"), dict) else {}
        packets: List[Dict[str, Any]] = []
        for frame in frames[:max_inference_frames]:
            execution = self.inference_executor.infer(model, frame.jpeg, prompt, parameters, secret_resolver)
            packets.append({
                "frame_index": frame.index,
                "timestamp_ms": frame.timestamp_ms,
                "width": frame.width,
                "height": frame.height,
                "model_id": model.get("id", ""),
                "model_version": model.get("version", ""),
                "executor": execution["executor"],
                "latency_ms": execution["latency_ms"],
                "result": execution["result"],
                "_frame": frame,
            })
        return packets

    def _track(self, node_input: Any) -> Any:
        packets = list(node_input) if isinstance(node_input, list) else []
        next_track = 1
        for packet in packets:
            for detection in self._detections(packet):
                detection.setdefault("track_id", next_track)
                next_track += 1
        return packets

    def _logic_node(self, title: str, operation: str, config: Dict[str, Any], node_input: Any) -> Any:
        packets = list(node_input) if isinstance(node_input, list) else node_input
        if operation == "threshold" or "阈值" in title:
            threshold = float(config.get("confidence", 0.5))
            operator = str(config.get("operator", ">=")).strip()
            if operator not in {">", ">=", "<", "<="}:
                raise WorkflowExecutionError("阈值判断不支持比较符：{}".format(operator))
            comparisons = {
                ">": lambda value: value > threshold,
                ">=": lambda value: value >= threshold,
                "<": lambda value: value < threshold,
                "<=": lambda value: value <= threshold,
            }
            if not isinstance(packets, list):
                return packets
            matched_packets: List[Any] = []
            unmatched_packets: List[Any] = []
            for packet in packets:
                detections = self._detections(packet)
                matched = [item for item in detections if comparisons[operator](float(item.get("confidence", item.get("score", 0))))]
                unmatched = [item for item in detections if not comparisons[operator](float(item.get("confidence", item.get("score", 0))))]
                if matched or not isinstance(packet, dict):
                    matched_packet = copy.deepcopy(packet)
                    self._replace_detections(matched_packet, matched)
                    matched_packets.append(matched_packet)
                if unmatched or not detections:
                    unmatched_packet = copy.deepcopy(packet)
                    self._replace_detections(unmatched_packet, unmatched)
                    unmatched_packets.append(unmatched_packet)
            return {
                "__branch_outputs__": {"true": matched_packets, "false": unmatched_packets},
                "condition": {"field": "confidence", "operator": operator, "threshold": threshold},
                "matched": len(matched_packets),
                "unmatched": len(unmatched_packets),
            }
        if operation == "window" or "窗口" in title or "连续" in title:
            min_hits = max(1, int(config.get("min_hits", 1)))
            if not isinstance(packets, list):
                return packets
            hit_count = sum(len(self._detections(packet)) or 1 for packet in packets)
            return packets if hit_count >= min_hits else []
        if operation == "dedup" or "去重" in title:
            if not isinstance(packets, list):
                return packets
            seen = set()
            unique = []
            for packet in packets:
                signature = json.dumps(self._public_value(packet), ensure_ascii=False, sort_keys=True)[:4000]
                if signature not in seen:
                    seen.add(signature)
                    unique.append(packet)
            return unique
        return node_input

    def _output_node(self, title: str, operation: str, config: Dict[str, Any], node_input: Any, input_payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        if operation == "trace":
            packets = node_input if isinstance(node_input, list) else [node_input]
            return [
                {
                    "trace_action": str(config.get("trace_action", "record")),
                    "trace_label": str(config.get("trace_label", title)),
                    "frame_index": packet.get("frame_index", 0) if isinstance(packet, dict) else getattr(packet, "index", 0),
                    "timestamp_ms": packet.get("timestamp_ms", 0) if isinstance(packet, dict) else getattr(packet, "timestamp_ms", 0),
                    "result": self._public_value(packet),
                }
                for packet in packets
                if packet is not None
            ]
        if isinstance(node_input, list) and node_input and isinstance(node_input[0], dict) and node_input[0].get("event_type"):
            events = [self._public_value(item) for item in node_input]
        else:
            packets = node_input if isinstance(node_input, list) else [node_input]
            events = []
            for packet in packets:
                if packet is None:
                    continue
                detections = self._detections(packet)
                if detections:
                    for detection in detections:
                        events.append({
                            "event_type": str(detection.get("label", title)),
                            "confidence": float(detection.get("confidence", detection.get("score", 0))),
                            "frame_index": packet.get("frame_index", 0) if isinstance(packet, dict) else getattr(packet, "index", 0),
                            "timestamp_ms": packet.get("timestamp_ms", 0) if isinstance(packet, dict) else getattr(packet, "timestamp_ms", 0),
                            "model_id": packet.get("model_id", "") if isinstance(packet, dict) else "",
                            "result": self._public_value(packet),
                        })
                else:
                    if self._has_detection_container(packet):
                        continue
                    events.append({
                        "event_type": str(config.get("event_type", title)),
                        "confidence": float(config.get("default_confidence", 0)),
                        "frame_index": packet.get("frame_index", 0) if isinstance(packet, dict) else getattr(packet, "index", 0),
                        "timestamp_ms": packet.get("timestamp_ms", 0) if isinstance(packet, dict) else getattr(packet, "timestamp_ms", 0),
                        "model_id": packet.get("model_id", "") if isinstance(packet, dict) else "",
                        "result": self._public_value(packet),
                    })
        endpoint = str(config.get("endpoint", "")).strip()
        if (operation == "webhook" or "Webhook" in title) and endpoint and bool(input_payload.get("allow_external_outputs", False)):
            self._send_webhook(endpoint, events, float(config.get("timeout_seconds", 10)))
        return events

    def _has_detection_container(self, value: Any) -> bool:
        if not isinstance(value, dict):
            return False
        result = value.get("result") if isinstance(value.get("result"), dict) else value
        return isinstance(result, dict) and (
            isinstance(result.get("detections"), list)
            or isinstance(result.get("predictions"), list)
        )

    def _send_webhook(self, endpoint: str, events: List[Dict[str, Any]], timeout: float) -> None:
        body = json.dumps({"events": events}, ensure_ascii=False).encode("utf-8")
        request = urlrequest.Request(endpoint, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlrequest.urlopen(request, timeout=timeout) as response:
                if int(response.status) >= 400:
                    raise WorkflowExecutionError("Webhook返回HTTP {}".format(response.status))
        except urlerror.HTTPError as exc:
            raise WorkflowExecutionError("Webhook返回HTTP {}".format(exc.code)) from exc
        except Exception as exc:
            raise WorkflowExecutionError("Webhook调用失败：{}".format(str(exc)[:180])) from exc

    def _frames(self, value: Any) -> List[FramePacket]:
        frames: List[FramePacket] = []
        seen = set()

        def collect(candidate: Any) -> None:
            if isinstance(candidate, FramePacket):
                identity = id(candidate)
                if identity not in seen:
                    seen.add(identity)
                    frames.append(candidate)
            elif isinstance(candidate, dict):
                if isinstance(candidate.get("_frame"), FramePacket):
                    collect(candidate["_frame"])
                else:
                    for nested in candidate.values():
                        collect(nested)
            elif isinstance(candidate, list):
                for nested in candidate:
                    collect(nested)

        collect(value)
        return frames

    def _events(self, value: Any) -> List[Dict[str, Any]]:
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, dict) and item.get("event_type")]

    def _detections(self, value: Any) -> List[Dict[str, Any]]:
        if not isinstance(value, dict):
            return []
        result = value.get("result") if isinstance(value.get("result"), dict) else value
        detections = result.get("detections") if isinstance(result, dict) else None
        if isinstance(detections, list):
            return [item for item in detections if isinstance(item, dict)]
        predictions = result.get("predictions") if isinstance(result, dict) else None
        if isinstance(predictions, list):
            return [item for item in predictions if isinstance(item, dict)]
        return []

    def _replace_detections(self, value: Any, detections: List[Dict[str, Any]]) -> None:
        if not isinstance(value, dict):
            return
        result = value.get("result") if isinstance(value.get("result"), dict) else value
        if "detections" in result:
            result["detections"] = detections
        elif "predictions" in result:
            result["predictions"] = detections

    def _decode(self, packet: FramePacket) -> np.ndarray:
        image = cv2.imdecode(np.frombuffer(packet.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise WorkflowExecutionError("工作流帧无法解码")
        return image

    def _summarize(self, value: Any) -> Dict[str, Any]:
        if isinstance(value, dict) and isinstance(value.get("__branch_outputs__"), dict):
            branches = value["__branch_outputs__"]
            matched = branches.get("true", []) if isinstance(branches, dict) else []
            unmatched = branches.get("false", []) if isinstance(branches, dict) else []
            matched_summary = self._summarize(matched)
            return {
                **matched_summary,
                "media_type": "Branch",
                "records": len(matched) + len(unmatched),
                "matched": len(matched),
                "unmatched": len(unmatched),
                "condition": self._public_value(value.get("condition", {})),
                "outputs": {"true": "满足条件", "false": "不满足"},
            }
        frames = self._frames(value)
        if frames and (isinstance(value, list) and all(isinstance(item, FramePacket) for item in value)):
            return {
                "media_type": "Frame",
                "records": len(frames),
                "first_frame": frames[0].index,
                "last_frame": frames[-1].index,
                "width": frames[0].width,
                "height": frames[0].height,
                "source_mode": frames[0].metadata.get("source_mode", ""),
                "input_fps": frames[0].metadata.get("input_fps", 0),
                "first_timestamp_ms": frames[0].timestamp_ms,
                "last_timestamp_ms": frames[-1].timestamp_ms,
                "decoded_duration_seconds": frames[0].metadata.get("decoded_duration_seconds", 0),
                "observation_seconds": frames[0].metadata.get("observation_seconds", 0),
            }
        if isinstance(value, list):
            executors = [str(item.get("executor")) for item in value if isinstance(item, dict) and item.get("executor")]
            model_ids = [str(item.get("model_id")) for item in value if isinstance(item, dict) and item.get("model_id")]
            detection_count = sum(len(self._detections(item)) for item in value)
            summary: Dict[str, Any] = {"media_type": "JSON", "records": len(value)}
            if self._events(value):
                summary["media_type"] = "Event"
                summary["items"] = [self._public_value(item) for item in value[:10]]
            elif detection_count:
                summary["media_type"] = "Detection[]"
                summary["detections"] = detection_count
                summary["items"] = [self._public_value(item) for item in value[:10]]
            if executors:
                summary["executor"] = executors[0] if len(set(executors)) == 1 else "mixed"
                latencies = [float(item.get("latency_ms", 0)) for item in value if isinstance(item, dict)]
                summary["mean_latency_ms"] = round(sum(latencies) / len(latencies), 2) if latencies else 0
                preview = self._public_value(value[0].get("result", value[0]) if isinstance(value[0], dict) else value[0])
                preview_text = json.dumps(preview, ensure_ascii=False)
                summary["preview"] = preview if len(preview_text) <= 4000 else {"truncated": True, "json": preview_text[:4000]}
            if model_ids:
                summary["model_id"] = model_ids[0] if len(set(model_ids)) == 1 else "mixed"
            return summary
        if isinstance(value, dict):
            return {"media_type": "JSON", "records": 1, "keys": [str(key) for key in list(value.keys())[:20] if not str(key).startswith("_")]}
        return {"media_type": type(value).__name__, "records": 0 if value is None else 1}

    def _preview_artifacts(self, value: Any) -> List[Dict[str, Any]]:
        candidates: List[Tuple[FramePacket, List[Dict[str, Any]]]] = []
        if isinstance(value, dict) and isinstance(value.get("__branch_outputs__"), dict):
            branch_values = value["__branch_outputs__"]
            value = list(branch_values.get("true", [])) + list(branch_values.get("false", []))
        if isinstance(value, list):
            for item in value:
                if isinstance(item, FramePacket):
                    candidates.append((item, []))
                elif isinstance(item, dict) and isinstance(item.get("_frame"), FramePacket):
                    candidates.append((item["_frame"], self._detections(item)))
        elif isinstance(value, FramePacket):
            candidates.append((value, []))

        ordered = sorted(candidates, key=lambda item: (0 if item[1] else 1, item[0].index))
        artifacts: List[Dict[str, Any]] = []
        seen = set()
        for frame, detections in ordered:
            if frame.index in seen:
                continue
            seen.add(frame.index)
            artifacts.append({
                "jpeg": frame.jpeg,
                "frame_index": frame.index,
                "timestamp_ms": frame.timestamp_ms,
                "width": frame.width,
                "height": frame.height,
                "detections": [self._public_value(item) for item in detections[:30]],
            })
            if len(artifacts) >= 4:
                break
        return artifacts

    def _safe_input(self, value: Dict[str, Any]) -> Dict[str, Any]:
        safe: Dict[str, Any] = {}
        for key, item in value.items():
            if "secret" in str(key).lower() or "token" in str(key).lower():
                safe[str(key)] = "***"
            else:
                safe[str(key)] = self._public_value(item)
        return safe

    def _public_value(self, value: Any) -> Any:
        if isinstance(value, FramePacket):
            return {"frame_index": value.index, "timestamp_ms": value.timestamp_ms, "width": value.width, "height": value.height}
        if isinstance(value, bytes):
            return {"bytes": len(value)}
        if isinstance(value, dict):
            return {str(key): self._public_value(item) for key, item in value.items() if not str(key).startswith("_")}
        if isinstance(value, list):
            return [self._public_value(item) for item in value[:100]]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        return str(value)
