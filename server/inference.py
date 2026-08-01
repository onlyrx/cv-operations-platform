import base64
import json
import os
import subprocess
import threading
import time
import urllib.error as urlerror
import urllib.request as urlrequest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np


class InferenceExecutionError(RuntimeError):
    pass


class InferenceExecutor:
    def __init__(self) -> None:
        self._session_lock = threading.Lock()
        self._onnx_sessions: Dict[str, Any] = {}
        self._torchscript_models: Dict[str, Any] = {}
        self._ultralytics_models: Dict[str, Any] = {}
        self._ultralytics_locks: Dict[str, threading.Lock] = {}
        self._transformers_models: Dict[str, Tuple[Any, Any]] = {}
        self._transformers_locks: Dict[str, threading.Lock] = {}

    def supports_ultralytics(self) -> bool:
        try:
            import torch  # noqa: F401
            from ultralytics import YOLO  # noqa: F401
        except ImportError:
            return False
        return True

    def _supports_transformers_in_process(self) -> bool:
        try:
            import torch
            from PIL import Image  # noqa: F401
            from transformers import AutoProcessor  # noqa: F401
            try:
                from transformers import AutoModelForImageTextToText  # noqa: F401
            except ImportError:
                from transformers import AutoModelForVision2Seq  # noqa: F401
        except ImportError:
            return False
        return bool(torch.cuda.is_available())

    def _transformers_worker_python(self) -> Path:
        configured = os.environ.get("CVOPS_TRANSFORMERS_PYTHON", "").strip()
        if configured:
            return Path(configured)
        return Path(__file__).resolve().parents[3] / ".venv-fire" / "Scripts" / "python.exe"

    def supports_transformers(self) -> bool:
        return self._supports_transformers_in_process() or self._transformers_worker_python().is_file()

    def executor_kind(self, model: Dict[str, Any]) -> str:
        runtime = model.get("runtime") if isinstance(model.get("runtime"), dict) else {}
        configured = str(runtime.get("executor", "")).strip().lower()
        if configured:
            return "ultralytics" if configured in {"pytorch-package", "pytorch", "yolo"} else configured
        model_format = str(model.get("format", "")).strip().lower()
        if model_format in {"pt", "pth", "pytorch"}:
            return "ultralytics"
        if model_format == "onnx":
            return "onnx"
        if model_format in {"tensorrt", "triton"}:
            return "triton"
        if model_format in {"vllm", "openai", "openai compatible"}:
            return "openai"
        if model_format in {"transformers", "huggingface"}:
            return "transformers"
        return "http_json"

    def infer(
        self,
        model: Dict[str, Any],
        image_bytes: bytes,
        prompt: str = "",
        parameters: Optional[Dict[str, Any]] = None,
        secret_resolver: Optional[Callable[[str], Optional[str]]] = None,
    ) -> Dict[str, Any]:
        runtime = model.get("runtime") if isinstance(model.get("runtime"), dict) else {}
        kind = self.executor_kind(model)
        started = time.perf_counter()
        if kind == "onnx":
            configured_parameters = runtime.get("parameters") if isinstance(runtime.get("parameters"), dict) else {}
            request_parameters = parameters if isinstance(parameters, dict) else {}
            allowed_overrides = {
                key: value
                for key, value in {**configured_parameters, **request_parameters}.items()
                if key in {"confidence_threshold", "nms_threshold", "input_size"}
            }
            result = self._infer_onnx(model, {**runtime, **allowed_overrides}, image_bytes)
        elif kind == "ultralytics":
            result = self._infer_ultralytics(model, runtime, image_bytes, parameters or {})
        elif kind == "torchscript":
            result = self._infer_torchscript(model, runtime, image_bytes)
        elif kind in {"triton", "tensorrt"}:
            result = self._infer_triton(model, runtime, image_bytes, parameters or {}, secret_resolver)
        elif kind in {"openai", "vllm", "tgi"}:
            result = self._infer_openai(model, runtime, image_bytes, prompt, parameters or {}, secret_resolver)
        elif kind in {"qwen_transformers", "transformers"}:
            result = self._infer_transformers(model, runtime, image_bytes, prompt, parameters or {})
        elif kind == "transformers_lora":
            result = self._infer_transformers_lora(model, runtime, image_bytes, prompt, parameters or {})
        elif kind in {"http", "http_json"}:
            result = self._infer_http_json(model, runtime, image_bytes, prompt, parameters or {}, secret_resolver)
        else:
            raise InferenceExecutionError("不支持的推理执行器：{}".format(kind))
        return {"executor": kind, "latency_ms": round((time.perf_counter() - started) * 1000, 2), "result": result}

    def _transformers_model(self, artifact_uri: str, runtime: Dict[str, Any]) -> Tuple[Any, Any, threading.Lock]:
        path = str(Path(artifact_uri).resolve())
        if not Path(path).is_dir():
            raise InferenceExecutionError("本地多模态模型目录不存在")
        with self._session_lock:
            cached = self._transformers_models.get(path)
            if cached is not None:
                return cached[0], cached[1], self._transformers_locks[path]
            try:
                import torch
                from transformers import AutoProcessor
                try:
                    from transformers import AutoModelForImageTextToText as AutoVisionModel
                except ImportError:
                    from transformers import AutoModelForVision2Seq as AutoVisionModel
                configured_device = str(runtime.get("device", "cuda")).strip().lower() or "cuda"
                if configured_device.startswith("cuda") and not torch.cuda.is_available():
                    raise InferenceExecutionError("本地多模态模型配置为CUDA推理，但当前PyTorch没有检测到GPU")
                device = configured_device if configured_device.startswith("cuda") else "cpu"
                if device.startswith("cuda"):
                    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
                else:
                    dtype = torch.float32
                processor = AutoProcessor.from_pretrained(path, local_files_only=True)
                loaded = AutoVisionModel.from_pretrained(
                    path,
                    dtype=dtype,
                    device_map="auto" if device.startswith("cuda") else "cpu",
                    local_files_only=True,
                    low_cpu_mem_usage=True,
                )
                loaded.eval()
            except InferenceExecutionError:
                raise
            except ImportError as exc:
                raise InferenceExecutionError("缺少Transformers、Accelerate或Pillow，无法执行本地多模态模型") from exc
            except Exception as exc:
                raise InferenceExecutionError("本地多模态模型加载失败：{}".format(str(exc)[:300])) from exc
            inference_lock = threading.Lock()
            self._transformers_models[path] = (loaded, processor)
            self._transformers_locks[path] = inference_lock
            return loaded, processor, inference_lock

    def _infer_transformers(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes, prompt: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
        if not self._supports_transformers_in_process():
            return self._infer_transformers_worker(model, runtime, image_bytes, prompt, parameters)
        try:
            import io
            import torch
            from PIL import Image
        except ImportError as exc:
            raise InferenceExecutionError("本地多模态运行依赖未安装完整") from exc
        loaded, processor, inference_lock = self._transformers_model(str(model.get("artifact_uri", "")), runtime)
        try:
            image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        except Exception as exc:
            raise InferenceExecutionError("多模态输入图片无法解码：{}".format(str(exc)[:160])) from exc
        instruction = prompt.strip() or str(runtime.get("default_prompt", "")).strip() or (
            "判断图片中是否存在真实火焰或烟雾。请只输出JSON："
            "{\"summary\":\"中文结论\",\"fire\":true或false,\"smoke\":true或false,"
            "\"confidence\":0到1,\"risk_level\":\"高/中/低\",\"evidence\":[\"依据\"]}"
        )
        messages = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": instruction}]}]
        max_new_tokens = max(32, min(512, int(parameters.get("max_new_tokens", runtime.get("max_new_tokens", 256)))))
        temperature = max(0.0, min(2.0, float(parameters.get("temperature", runtime.get("temperature", 0.1)))))
        try:
            text_prompt = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            if isinstance(text_prompt, str):
                processor_text = [text_prompt]
            elif isinstance(text_prompt, list) and all(isinstance(item, str) for item in text_prompt):
                processor_text = text_prompt
            else:
                raise ValueError("聊天模板没有返回文本提示词")
            inputs = processor(text=processor_text, images=[image], padding=True, return_tensors="pt")
            device = next(loaded.parameters()).device
            inputs = {key: value.to(device) if hasattr(value, "to") else value for key, value in inputs.items()}
            generation: Dict[str, Any] = {"max_new_tokens": max_new_tokens, "do_sample": temperature > 0}
            if temperature > 0:
                generation["temperature"] = temperature
            with inference_lock, torch.inference_mode():
                generated = loaded.generate(**inputs, **generation)
            trimmed = [output[len(input_ids):] for input_ids, output in zip(inputs["input_ids"], generated)]
            text = processor.batch_decode(trimmed, skip_special_tokens=True, clean_up_tokenization_spaces=False)[0].strip()
        except Exception as exc:
            raise InferenceExecutionError("本地多模态推理失败：{}".format(str(exc)[:300])) from exc
        parsed: Any = None
        candidate = text
        if "```" in candidate:
            blocks = candidate.split("```")
            candidate = next((block.removeprefix("json").strip() for block in blocks if "{" in block and "}" in block), candidate)
        try:
            start, end = candidate.find("{"), candidate.rfind("}")
            if start >= 0 and end > start:
                parsed = json.loads(candidate[start:end + 1])
        except json.JSONDecodeError:
            parsed = None
        architecture = str(getattr(getattr(loaded, "config", None), "model_type", ""))
        result: Dict[str, Any] = {"text": text, "model": model.get("name", ""), "device": str(device), "architecture": architecture}
        if isinstance(parsed, dict):
            result["structured"] = parsed
            if isinstance(parsed.get("detections"), list):
                result["detections"] = parsed["detections"]
            if isinstance(parsed.get("confidence"), (int, float)):
                result["predictions"] = [{"label": "fire_or_smoke", "score": float(parsed["confidence"])}]
        return result

    def _infer_transformers_worker(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes, prompt: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
        python_path = self._transformers_worker_python()
        if not python_path.is_file():
            raise InferenceExecutionError("本地多模态推理环境不存在")
        payload = {
            "model": model,
            "runtime": runtime,
            "image_base64": base64.b64encode(image_bytes).decode("ascii"),
            "prompt": prompt,
            "parameters": parameters,
        }
        timeout_seconds = max(30, min(600, int(runtime.get("timeout_seconds", 180) or 180)))
        try:
            completed = subprocess.run(
                [str(python_path), "-m", "server.transformers_inference_worker"],
                input=json.dumps(payload, ensure_ascii=False),
                cwd=str(Path(__file__).resolve().parents[1]),
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise InferenceExecutionError("本地多模态推理超时（{}秒）".format(timeout_seconds)) from exc
        except OSError as exc:
            raise InferenceExecutionError("无法启动本地多模态推理环境：{}".format(str(exc)[:240])) from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip().splitlines()
            raise InferenceExecutionError("本地多模态推理进程失败：{}".format((detail[-1] if detail else "未知错误")[:500]))
        lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        try:
            result = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError as exc:
            raise InferenceExecutionError("本地多模态推理返回的JSON无法解析") from exc
        if not isinstance(result, dict):
            raise InferenceExecutionError("本地多模态推理没有返回JSON对象")
        return result

    def _transformers_lora_model(self, model: Dict[str, Any], runtime: Dict[str, Any]) -> Tuple[Any, Any, threading.Lock]:
        adapter_uri = str(runtime.get("adapter_uri") or model.get("artifact_uri", "")).strip()
        base_model = str(runtime.get("base_model", "")).strip()
        adapter_path = str(Path(adapter_uri).resolve())
        if not Path(adapter_path).is_dir():
            raise InferenceExecutionError("LoRA适配器目录不存在")
        if not base_model:
            raise InferenceExecutionError("LoRA模型没有记录基础模型地址")
        cache_key = "lora|{}|{}".format(base_model, adapter_path)
        with self._session_lock:
            cached = self._transformers_models.get(cache_key)
            if cached is not None:
                return cached[0], cached[1], self._transformers_locks[cache_key]
            try:
                import torch
                from peft import PeftModel
                from transformers import AutoProcessor
                try:
                    from transformers import AutoModelForImageTextToText as AutoVisionModel
                except ImportError:
                    from transformers import AutoModelForVision2Seq as AutoVisionModel
                if not torch.cuda.is_available():
                    raise InferenceExecutionError("多模态LoRA本地推理需要CUDA；当前PyTorch没有检测到GPU")
                dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
                processor = AutoProcessor.from_pretrained(adapter_path, local_files_only=True)
                loaded_base = AutoVisionModel.from_pretrained(base_model, dtype=dtype, low_cpu_mem_usage=True, local_files_only=True)
                loaded = PeftModel.from_pretrained(loaded_base, adapter_path, local_files_only=True).to("cuda")
                loaded.eval()
            except InferenceExecutionError:
                raise
            except ImportError as exc:
                raise InferenceExecutionError("缺少Transformers、PEFT或Pillow，无法加载多模态LoRA模型") from exc
            except Exception as exc:
                raise InferenceExecutionError("多模态LoRA模型加载失败：{}".format(str(exc)[:300])) from exc
            inference_lock = threading.Lock()
            self._transformers_models[cache_key] = (loaded, processor)
            self._transformers_locks[cache_key] = inference_lock
            return loaded, processor, inference_lock

    def _infer_transformers_lora(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes, prompt: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
        try:
            import io
            import torch
            from PIL import Image
        except ImportError as exc:
            raise InferenceExecutionError("多模态LoRA运行依赖未安装完整") from exc
        loaded, processor, inference_lock = self._transformers_lora_model(model, runtime)
        try:
            image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        except Exception as exc:
            raise InferenceExecutionError("多模态输入图片无法解码：{}".format(str(exc)[:160])) from exc
        instruction = prompt.strip() or str(runtime.get("default_prompt", "")).strip() or "判断图片中是否存在明火或烟雾，仅输出JSON。"
        messages = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": instruction}]}]
        max_new_tokens = max(32, min(512, int(parameters.get("max_new_tokens", runtime.get("max_new_tokens", 256)))))
        try:
            text_prompt = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = processor(text=[text_prompt], images=[image], return_tensors="pt")
            device = next(loaded.parameters()).device
            inputs = {key: value.to(device) if hasattr(value, "to") else value for key, value in inputs.items()}
            with inference_lock, torch.inference_mode():
                generated = loaded.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False)
            trimmed = [output[len(input_ids):] for input_ids, output in zip(inputs["input_ids"], generated)]
            text = processor.batch_decode(trimmed, skip_special_tokens=True, clean_up_tokenization_spaces=False)[0].strip()
        except Exception as exc:
            raise InferenceExecutionError("多模态LoRA推理失败：{}".format(str(exc)[:300])) from exc
        parsed: Any = None
        candidate = text
        if "```" in candidate:
            blocks = candidate.split("```")
            candidate = next((block.removeprefix("json").strip() for block in blocks if "{" in block and "}" in block), candidate)
        try:
            start, end = candidate.find("{"), candidate.rfind("}")
            if start >= 0 and end > start:
                parsed = json.loads(candidate[start:end + 1])
        except json.JSONDecodeError:
            parsed = None
        result: Dict[str, Any] = {"text": text, "model": model.get("name", ""), "device": str(device)}
        if isinstance(parsed, dict):
            result["structured"] = parsed
            if isinstance(parsed.get("confidence"), (int, float)):
                result["predictions"] = [{"label": "fire_or_smoke", "confidence": float(parsed["confidence"])}]
        return result

    def _ultralytics_model(self, artifact_uri: str) -> Tuple[Any, threading.Lock]:
        path = str(Path(artifact_uri).resolve())
        if not Path(path).is_file():
            raise InferenceExecutionError("PT模型文件不存在")
        with self._session_lock:
            cached = self._ultralytics_models.get(path)
            if cached is not None:
                return cached, self._ultralytics_locks[path]
            try:
                from ultralytics import YOLO

                loaded = YOLO(path)
            except ImportError as exc:
                raise InferenceExecutionError("当前节点未安装Ultralytics与PyTorch，无法直接执行PT模型") from exc
            except Exception as exc:
                raise InferenceExecutionError("Ultralytics PT模型加载失败：{}".format(str(exc)[:240])) from exc
            inference_lock = threading.Lock()
            self._ultralytics_models[path] = loaded
            self._ultralytics_locks[path] = inference_lock
            return loaded, inference_lock

    def _infer_ultralytics(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes, parameters: Dict[str, Any]) -> Dict[str, Any]:
        try:
            import torch
        except ImportError as exc:
            raise InferenceExecutionError("当前节点未安装PyTorch，无法直接执行PT模型") from exc
        loaded, inference_lock = self._ultralytics_model(str(model.get("artifact_uri", "")))
        image = self._decode_image(image_bytes)
        device = str(parameters.get("device", runtime.get("device", "cpu"))).strip().lower() or "cpu"
        if device.startswith("cuda") and not torch.cuda.is_available():
            raise InferenceExecutionError("PT模型配置了CUDA设备，但当前节点没有可用CUDA运行时；请改用cpu或安装匹配的CUDA版PyTorch")
        configured_size = parameters.get("input_size", parameters.get("imgsz", runtime.get("input_size", [640, 640])))
        if isinstance(configured_size, (list, tuple)):
            image_size: Any = [int(value) for value in configured_size[:2]]
        else:
            image_size = int(configured_size)
        confidence = max(0.0, min(float(parameters.get("confidence_threshold", parameters.get("conf", runtime.get("confidence_threshold", 0.25)))), 1.0))
        iou = max(0.0, min(float(parameters.get("nms_threshold", parameters.get("iou", runtime.get("nms_threshold", 0.45)))), 1.0))
        max_detections = max(1, min(int(parameters.get("max_detections", parameters.get("max_det", runtime.get("max_detections", 300)))), 3000))
        try:
            with inference_lock:
                predictions = loaded.predict(
                    source=image,
                    imgsz=image_size,
                    conf=confidence,
                    iou=iou,
                    max_det=max_detections,
                    device=device,
                    verbose=False,
                    save=False,
                )
        except Exception as exc:
            raise InferenceExecutionError("Ultralytics PT推理失败：{}".format(str(exc)[:240])) from exc
        if not predictions:
            return {"detections": [], "image_width": int(image.shape[1]), "image_height": int(image.shape[0])}
        result = predictions[0]
        names = getattr(result, "names", None) or getattr(loaded, "names", None) or runtime.get("class_names") or {}

        def label_for(class_id: int) -> str:
            if isinstance(names, dict):
                return str(names.get(class_id, class_id))
            if isinstance(names, (list, tuple)) and class_id < len(names):
                return str(names[class_id])
            return str(class_id)

        detections: List[Dict[str, Any]] = []
        boxes = getattr(result, "boxes", None)
        if boxes is not None and getattr(boxes, "xyxy", None) is not None:
            xyxy = boxes.xyxy.detach().to("cpu").numpy()
            scores = boxes.conf.detach().to("cpu").numpy()
            classes = boxes.cls.detach().to("cpu").numpy()
            polygons = getattr(getattr(result, "masks", None), "xy", None)
            for index, coordinates in enumerate(xyxy):
                left, top, right, bottom = [float(value) for value in coordinates[:4]]
                class_id = int(classes[index])
                detection: Dict[str, Any] = {
                    "class_id": class_id,
                    "label": label_for(class_id),
                    "confidence": round(float(scores[index]), 6),
                    "bbox": [round(left, 2), round(top, 2), round(max(0.0, right - left), 2), round(max(0.0, bottom - top), 2)],
                }
                if isinstance(polygons, list) and index < len(polygons):
                    detection["polygon"] = np.asarray(polygons[index], dtype=float).round(2).tolist()
                detections.append(detection)
        probabilities = getattr(result, "probs", None)
        response: Dict[str, Any] = {"detections": detections, "image_width": int(image.shape[1]), "image_height": int(image.shape[0])}
        if probabilities is not None and getattr(probabilities, "top5", None) is not None:
            top_ids = [int(value) for value in probabilities.top5]
            top_scores = probabilities.top5conf.detach().to("cpu").numpy()
            response["predictions"] = [{"class_id": class_id, "label": label_for(class_id), "score": round(float(top_scores[index]), 6)} for index, class_id in enumerate(top_ids)]
        return response

    def _decode_image(self, image_bytes: bytes) -> np.ndarray:
        image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise InferenceExecutionError("输入不是可解码的图片")
        return image

    def _image_tensor(self, image: np.ndarray, runtime: Dict[str, Any], fallback_size: Tuple[int, int]) -> np.ndarray:
        configured_size = runtime.get("input_size") or list(fallback_size)
        width, height = int(configured_size[0]), int(configured_size[1])
        resized = cv2.resize(image, (width, height), interpolation=cv2.INTER_LINEAR)
        if bool(runtime.get("swap_rb", True)):
            resized = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        tensor = resized.astype(np.float32)
        scale = float(runtime.get("scale", 1.0 / 255.0))
        tensor *= scale
        mean = runtime.get("mean")
        std = runtime.get("std")
        if isinstance(mean, list) and len(mean) == tensor.shape[2]:
            tensor -= np.asarray(mean, dtype=np.float32)
        if isinstance(std, list) and len(std) == tensor.shape[2]:
            tensor /= np.asarray(std, dtype=np.float32)
        layout = str(runtime.get("layout", "NCHW")).upper()
        if layout == "NCHW":
            tensor = np.transpose(tensor, (2, 0, 1))
        return np.expand_dims(tensor, axis=0)

    def _onnx_session(self, artifact_uri: str, providers: List[str]) -> Any:
        path = str(Path(artifact_uri).resolve())
        if not Path(path).is_file():
            raise InferenceExecutionError("ONNX模型文件不存在")
        with self._session_lock:
            cached = self._onnx_sessions.get(path)
            if cached is not None:
                return cached
            try:
                import onnxruntime as ort

                available = set(ort.get_available_providers())
                selected = [provider for provider in providers if provider in available] or ["CPUExecutionProvider"]
                session = ort.InferenceSession(path, providers=selected)
            except Exception as exc:
                raise InferenceExecutionError("ONNX模型加载失败：{}".format(str(exc)[:180])) from exc
            self._onnx_sessions[path] = session
            return session

    def _infer_onnx(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes) -> Dict[str, Any]:
        session = self._onnx_session(str(model.get("artifact_uri", "")), list(runtime.get("providers") or ["CUDAExecutionProvider", "CPUExecutionProvider"]))
        input_info = session.get_inputs()[0]
        shape = input_info.shape
        fallback_width = int(shape[-1]) if len(shape) == 4 and isinstance(shape[-1], int) and shape[-1] > 0 else 640
        fallback_height = int(shape[-2]) if len(shape) == 4 and isinstance(shape[-2], int) and shape[-2] > 0 else 640
        image = self._decode_image(image_bytes)
        tensor = self._image_tensor(image, runtime, (fallback_width, fallback_height))
        try:
            outputs = session.run(None, {str(runtime.get("input_name") or input_info.name): tensor})
        except Exception as exc:
            raise InferenceExecutionError("ONNX推理失败：{}".format(str(exc)[:180])) from exc
        parser = str(runtime.get("output_parser", "raw")).lower()
        if parser == "classification":
            logits = np.asarray(outputs[0]).reshape(-1)
            top_k = max(1, min(int(runtime.get("top_k", 5)), logits.size))
            indices = np.argpartition(-logits, top_k - 1)[:top_k]
            indices = indices[np.argsort(-logits[indices])]
            labels = runtime.get("class_names") if isinstance(runtime.get("class_names"), list) else []
            return {"predictions": [{"class_id": int(index), "label": str(labels[index]) if index < len(labels) else str(index), "score": round(float(logits[index]), 6)} for index in indices]}
        if parser == "yolo":
            return self._parse_yolo(np.asarray(outputs[0]), image.shape[1], image.shape[0], runtime)
        return {"outputs": [{"name": session.get_outputs()[index].name, "shape": list(np.asarray(value).shape), "sample": np.asarray(value).reshape(-1)[:100].tolist()} for index, value in enumerate(outputs)]}

    def _torchscript_model(self, artifact_uri: str, device: str) -> Any:
        path = str(Path(artifact_uri).resolve())
        if not Path(path).is_file():
            raise InferenceExecutionError("TorchScript模型文件不存在")
        cache_key = "{}|{}".format(path, device)
        with self._session_lock:
            cached = self._torchscript_models.get(cache_key)
            if cached is not None:
                return cached
            try:
                import torch

                if device.startswith("cuda") and not torch.cuda.is_available():
                    raise InferenceExecutionError("TorchScript配置了CUDA设备，但当前节点没有可用CUDA运行时")
                loaded = torch.jit.load(path, map_location=device)
                loaded.eval()
            except InferenceExecutionError:
                raise
            except Exception as exc:
                raise InferenceExecutionError("TorchScript模型加载失败：{}".format(str(exc)[:180])) from exc
            self._torchscript_models[cache_key] = loaded
            return loaded

    def _torchscript_arrays(self, value: Any) -> List[np.ndarray]:
        try:
            import torch
        except Exception as exc:
            raise InferenceExecutionError("当前节点未安装PyTorch，无法执行TorchScript") from exc
        arrays: List[np.ndarray] = []
        if isinstance(value, torch.Tensor):
            arrays.append(value.detach().to("cpu").numpy())
        elif isinstance(value, dict):
            for item in list(value.values())[:16]:
                arrays.extend(self._torchscript_arrays(item))
        elif isinstance(value, (list, tuple)):
            for item in list(value)[:16]:
                arrays.extend(self._torchscript_arrays(item))
        return arrays

    def _infer_torchscript(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes) -> Dict[str, Any]:
        try:
            import torch
        except Exception as exc:
            raise InferenceExecutionError("当前节点未安装PyTorch，无法执行TorchScript") from exc
        device = str(runtime.get("device", "cpu")).strip().lower() or "cpu"
        loaded = self._torchscript_model(str(model.get("artifact_uri", "")), device)
        image = self._decode_image(image_bytes)
        tensor = torch.from_numpy(self._image_tensor(image, runtime, (640, 640))).to(device)
        try:
            with torch.inference_mode():
                output = loaded(tensor)
        except Exception as exc:
            raise InferenceExecutionError("TorchScript推理失败：{}".format(str(exc)[:180])) from exc
        arrays = self._torchscript_arrays(output)
        if not arrays:
            raise InferenceExecutionError("TorchScript输出不包含可解析的Tensor")
        parser = str(runtime.get("output_parser", "raw")).lower()
        if parser == "classification":
            logits = arrays[0].reshape(-1)
            top_k = max(1, min(int(runtime.get("top_k", 5)), logits.size))
            indices = np.argpartition(-logits, top_k - 1)[:top_k]
            indices = indices[np.argsort(-logits[indices])]
            labels = runtime.get("class_names") if isinstance(runtime.get("class_names"), list) else []
            return {"predictions": [{"class_id": int(index), "label": str(labels[index]) if index < len(labels) else str(index), "score": round(float(logits[index]), 6)} for index in indices]}
        if parser == "yolo":
            return self._parse_yolo(arrays[0], image.shape[1], image.shape[0], runtime)
        return {"outputs": [{"index": index, "shape": list(value.shape), "dtype": str(value.dtype), "sample": value.reshape(-1)[:100].tolist()} for index, value in enumerate(arrays[:16])]}

    def _parse_yolo(self, output: np.ndarray, image_width: int, image_height: int, runtime: Dict[str, Any]) -> Dict[str, Any]:
        predictions = np.squeeze(output)
        if predictions.ndim != 2:
            raise InferenceExecutionError("YOLO输出维度无法解析")
        if predictions.shape[0] < predictions.shape[1] and predictions.shape[0] <= 128:
            predictions = predictions.T
        threshold = float(runtime.get("confidence_threshold", 0.25))
        nms_threshold = float(runtime.get("nms_threshold", 0.45))
        input_size = runtime.get("input_size") or [640, 640]
        scale_x = image_width / float(input_size[0])
        scale_y = image_height / float(input_size[1])
        boxes: List[List[int]] = []
        scores: List[float] = []
        class_ids: List[int] = []
        for row in predictions:
            if row.size < 6:
                continue
            class_scores = row[4:]
            class_id = int(np.argmax(class_scores))
            score = float(class_scores[class_id])
            if score < threshold:
                continue
            center_x, center_y, width, height = [float(value) for value in row[:4]]
            boxes.append([int((center_x - width / 2) * scale_x), int((center_y - height / 2) * scale_y), int(width * scale_x), int(height * scale_y)])
            scores.append(score)
            class_ids.append(class_id)
        selected = cv2.dnn.NMSBoxes(boxes, scores, threshold, nms_threshold) if boxes else []
        labels = runtime.get("class_names") if isinstance(runtime.get("class_names"), list) else []
        detections = []
        for raw_index in selected:
            index = int(raw_index)
            x, y, width, height = boxes[index]
            class_id = class_ids[index]
            detections.append({"class_id": class_id, "label": str(labels[class_id]) if class_id < len(labels) else str(class_id), "confidence": round(scores[index], 6), "bbox": [x, y, width, height]})
        return {"detections": detections}

    def _secret_header(self, runtime: Dict[str, Any], secret_resolver: Optional[Callable[[str], Optional[str]]]) -> Dict[str, str]:
        secret_ref = str(runtime.get("secret_ref", ""))
        if not secret_ref:
            return {}
        secret = secret_resolver(secret_ref) if secret_resolver else None
        if not secret:
            raise InferenceExecutionError("推理服务密钥引用不可用")
        header_name = str(runtime.get("auth_header", "Authorization"))
        prefix = str(runtime.get("auth_prefix", "Bearer "))
        return {header_name: prefix + secret}

    def _post_json(self, endpoint: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: float) -> Dict[str, Any]:
        request_headers = {"Accept": "application/json", "Content-Type": "application/json", **headers}
        request = urlrequest.Request(endpoint, data=json.dumps(payload).encode("utf-8"), headers=request_headers, method="POST")
        try:
            with urlrequest.urlopen(request, timeout=timeout) as response:
                body = response.read(10 * 1024 * 1024)
            return json.loads(body.decode("utf-8"))
        except urlerror.HTTPError as exc:
            detail = exc.read(4096).decode("utf-8", errors="replace")
            raise InferenceExecutionError("推理服务返回HTTP {}：{}".format(exc.code, detail[:180])) from exc
        except Exception as exc:
            raise InferenceExecutionError("推理服务调用失败：{}".format(str(exc)[:180])) from exc

    def _infer_http_json(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes, prompt: str, parameters: Dict[str, Any], secret_resolver: Optional[Callable[[str], Optional[str]]]) -> Dict[str, Any]:
        endpoint = str(runtime.get("endpoint", "")).strip()
        if not endpoint:
            raise InferenceExecutionError("HTTP推理执行器缺少endpoint")
        payload = {"model": runtime.get("model") or model.get("name"), "version": model.get("version"), "image_base64": base64.b64encode(image_bytes).decode("ascii"), "prompt": prompt, "parameters": parameters}
        return self._post_json(endpoint, payload, self._secret_header(runtime, secret_resolver), float(runtime.get("timeout_seconds", 30)))

    def _infer_triton(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes, parameters: Dict[str, Any], secret_resolver: Optional[Callable[[str], Optional[str]]]) -> Dict[str, Any]:
        endpoint = str(runtime.get("endpoint", "")).rstrip("/")
        model_name = str(runtime.get("model") or model.get("name", ""))
        if not endpoint or not model_name:
            raise InferenceExecutionError("Triton执行器缺少endpoint或model")
        target = endpoint if endpoint.endswith("/infer") else "{}/v2/models/{}/infer".format(endpoint, model_name)
        input_name = str(runtime.get("input_name", "INPUT"))
        if str(runtime.get("input_mode", "bytes")) == "tensor":
            image = self._decode_image(image_bytes)
            tensor = self._image_tensor(image, runtime, (640, 640))
            inference_input = {"name": input_name, "shape": list(tensor.shape), "datatype": "FP32", "data": tensor.reshape(-1).tolist()}
        else:
            inference_input = {"name": input_name, "shape": [1], "datatype": "BYTES", "data": ["b64:" + base64.b64encode(image_bytes).decode("ascii")]}
        payload = {"inputs": [inference_input], "parameters": parameters}
        return self._post_json(target, payload, self._secret_header(runtime, secret_resolver), float(runtime.get("timeout_seconds", 30)))

    def _infer_openai(self, model: Dict[str, Any], runtime: Dict[str, Any], image_bytes: bytes, prompt: str, parameters: Dict[str, Any], secret_resolver: Optional[Callable[[str], Optional[str]]]) -> Dict[str, Any]:
        endpoint = str(runtime.get("endpoint", "")).rstrip("/")
        if not endpoint:
            raise InferenceExecutionError("OpenAI兼容执行器缺少endpoint")
        target = endpoint if endpoint.endswith("/chat/completions") else endpoint + "/chat/completions"
        image_url = "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii")
        instruction = prompt.strip() or str(runtime.get("default_prompt", "")).strip() or "请分析图片并输出结构化结果"
        content: Any = [{"type": "text", "text": instruction}, {"type": "image_url", "image_url": {"url": image_url}}]
        if runtime.get("multimodal") is False:
            content = instruction
        configured_parameters = runtime.get("parameters") if isinstance(runtime.get("parameters"), dict) else {}
        request_parameters = {**configured_parameters, **parameters}
        request_parameters.setdefault("temperature", float(runtime.get("temperature", 0.1)))
        request_parameters.setdefault("max_tokens", int(runtime.get("max_tokens", 1024)))
        payload = {"model": runtime.get("model") or model.get("name"), "messages": [{"role": "user", "content": content}], **request_parameters}
        response = self._post_json(target, payload, self._secret_header(runtime, secret_resolver), float(runtime.get("timeout_seconds", 60)))
        choices = response.get("choices") if isinstance(response, dict) else None
        text = choices[0].get("message", {}).get("content", "") if isinstance(choices, list) and choices else ""
        result: Dict[str, Any] = {"text": text, "usage": response.get("usage", {}), "raw_id": response.get("id", "")}
        candidate = str(text).strip()
        if candidate.startswith("```"):
            lines = candidate.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            candidate = "\n".join(lines).strip()
        try:
            structured = json.loads(candidate)
        except (TypeError, ValueError):
            structured = None
        if isinstance(structured, dict):
            result["structured"] = structured
            for key, value in structured.items():
                if key not in result:
                    result[key] = value
        return result
