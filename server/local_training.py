import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .db import connection, now_iso


class LocalTrainingError(RuntimeError):
    pass


def local_artifact_path(value: str) -> Path:
    raw = str(value or "").strip()
    if raw.lower().startswith("file:///") and len(raw) > 10 and raw[8:10] == ":/":
        raw = raw[8:]
    elif raw.lower().startswith("file://"):
        raw = raw[7:]
    return Path(raw)


class TrainingEnvironmentService:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        configured = os.environ.get("CVOPS_TRAINING_PYTHON", "").strip()
        default_python = project_root / ".venv-training" / "Scripts" / "python.exe"
        workspace_python = project_root.parent.parent / ".venv-fire" / "Scripts" / "python.exe"
        candidates = [Path(configured)] if configured else [default_python, workspace_python]
        candidates.append(Path(sys.executable))
        self.python_path = next(
            (
                candidate
                for candidate in candidates
                if candidate.is_file()
                and (
                    candidate == Path(configured)
                    or (candidate.parent.parent / "Lib" / "site-packages" / "torch").is_dir()
                )
            ),
            default_python,
        )
        self._environment_cache: Dict[str, Any] = {}
        self._environment_cache_ttl_seconds = 300
        self._environment_cache_lock = threading.Lock()
        self._environment_probe_lock = threading.Lock()

    def catalog(self) -> List[Dict[str, Any]]:
        shared = str(self.python_path)
        return [
            {
                "id": "local-yolo",
                "name": "YOLO / Ultralytics",
                "kind": "yolo",
                "description": "目标检测、分类、分割与姿态小模型训练",
                "python_path": shared,
                "required_modules": ["torch", "ultralytics", "cv2"],
                "recommended_model": "yolo11n.pt",
            },
            {
                "id": "local-vlm",
                "name": "多模态 / Transformers + PEFT",
                "kind": "multimodal",
                "description": "平台内置 VLM 图文指令 LoRA 训练",
                "python_path": shared,
                "required_modules": ["torch", "transformers", "peft", "PIL"],
                "recommended_model": "HuggingFaceTB/SmolVLM-256M-Instruct",
            },
        ]

    def inspect(self, environment_id: Optional[str] = None, force: bool = False) -> List[Dict[str, Any]]:
        environments = [item for item in self.catalog() if not environment_id or item["id"] == environment_id]
        if not environments:
            return []

        def cached_results() -> Dict[str, Dict[str, Any]]:
            now = time.monotonic()
            with self._environment_cache_lock:
                return {
                    definition["id"]: dict(self._environment_cache[definition["id"]][1])
                    for definition in environments
                    if not force
                    and definition["id"] in self._environment_cache
                    and now - self._environment_cache[definition["id"]][0] < self._environment_cache_ttl_seconds
                }

        results = cached_results()
        if len(results) == len(environments):
            return [results[definition["id"]] for definition in environments]

        with self._environment_probe_lock:
            results = cached_results()
            pending = [definition for definition in environments if definition["id"] not in results]
            if force:
                pending = environments
            if pending:
                required_modules = list(dict.fromkeys(
                    module for definition in pending for module in definition["required_modules"]
                ))
                payload = self._probe_python(Path(str(pending[0]["python_path"])), required_modules)
                timestamp = time.monotonic()
                inspected = {
                    definition["id"]: self._environment_result(definition, payload)
                    for definition in pending
                }
                with self._environment_cache_lock:
                    for item_id, item in inspected.items():
                        self._environment_cache[item_id] = (timestamp, dict(item))
                results.update(inspected)
        return [results[definition["id"]] for definition in environments]

    def _inspect_one(self, definition: Dict[str, Any]) -> Dict[str, Any]:
        python_path = Path(str(definition["python_path"]))
        payload = self._probe_python(python_path, list(definition["required_modules"]))
        return self._environment_result(definition, payload)

    def _probe_python(self, python_path: Path, required_modules: List[str]) -> Dict[str, Any]:
        if not python_path.is_file():
            return {
                "python": "", "cuda_available": False, "gpu_name": "", "versions": {},
                "missing": required_modules, "probe_error": "训练环境不存在，请执行环境安装",
            }
        probe = r'''
import importlib.metadata, importlib.util, json, platform
modules = __MODULES__
distributions = __DISTRIBUTIONS__
versions = {}
missing = []
for name in modules:
    if importlib.util.find_spec(name) is None:
        missing.append(name)
        continue
    versions[name] = "installed"
    for distribution in distributions.get(name, [name]):
        try:
            versions[name] = str(importlib.metadata.version(distribution))
            break
        except importlib.metadata.PackageNotFoundError:
            pass
try:
    if "torch" in missing:
        raise RuntimeError("torch is not installed")
    import torch
    cuda = bool(torch.cuda.is_available())
    gpu = torch.cuda.get_device_name(0) if cuda else ""
    capability = list(torch.cuda.get_device_capability(0)) if cuda else []
    torch_cuda = str(torch.version.cuda or "")
except Exception:
    cuda, gpu, capability, torch_cuda = False, "", [], ""
print(json.dumps({"python": platform.python_version(), "versions": versions, "missing": missing, "cuda_available": cuda, "gpu_name": gpu, "compute_capability": capability, "torch_cuda": torch_cuda}))
'''.replace("__MODULES__", json.dumps(required_modules)).replace("__DISTRIBUTIONS__", json.dumps({
            "torch": ["torch"], "ultralytics": ["ultralytics"],
            "cv2": ["opencv-python", "opencv-python-headless"],
            "transformers": ["transformers"], "peft": ["peft"], "PIL": ["Pillow"],
        }))
        try:
            completed = subprocess.run(
                [str(python_path), "-c", probe], cwd=str(self.project_root),
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            payload = json.loads(completed.stdout.strip().splitlines()[-1]) if completed.returncode == 0 else {
                "missing": required_modules,
                "probe_error": completed.stderr.strip() or "训练环境探测进程异常退出",
            }
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, IndexError) as exc:
            payload = {"missing": required_modules, "probe_error": str(exc)}
        return payload

    def _environment_result(self, definition: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        result = dict(definition)
        all_missing = payload.get("missing") if isinstance(payload.get("missing"), list) else definition["required_modules"]
        missing = [module for module in definition["required_modules"] if module in all_missing]
        versions = payload.get("versions") if isinstance(payload.get("versions"), dict) else {}
        cuda_available = bool(payload.get("cuda_available"))
        ready = not missing and cuda_available
        result.update({
            key: value for key, value in payload.items()
            if key not in {"missing", "versions"}
        })
        result.update({
            "versions": {module: versions[module] for module in definition["required_modules"] if module in versions},
            "missing": missing,
            "ready": ready,
            "status": "可用" if ready else "检查失败" if payload.get("probe_error") else "依赖缺失" if missing else "GPU不可用",
            "message": "环境与CUDA检查通过" if ready else "环境检查失败：{}".format(payload["probe_error"]) if payload.get("probe_error") else "缺少依赖：{}".format("、".join(missing)) if missing else "PyTorch未检测到CUDA GPU",
        })
        return result

    def get_ready(self, environment_id: str) -> Dict[str, Any]:
        matches = self.inspect(environment_id)
        if not matches:
            raise LocalTrainingError("训练环境 {} 不存在".format(environment_id))
        environment = matches[0]
        if not environment.get("ready"):
            raise LocalTrainingError("训练环境未就绪：{}".format(environment.get("message", "检查失败")))
        return environment


class LocalTrainingManager:
    def __init__(self, db_path: Path, storage_root: Path, project_root: Path, environments: TrainingEnvironmentService) -> None:
        self.db_path = db_path
        self.storage_root = storage_root
        self.project_root = project_root
        self.environments = environments
        self._processes: Dict[str, subprocess.Popen] = {}
        self._cancelled = set()
        self._lock = threading.Lock()

    def _prepare_multimodal_manifest(self, job: Dict[str, Any], dataset: Dict[str, Any], run_dir: Path) -> Path:
        dataset_id = str(job.get("dataset_id", ""))
        project_id = str(job.get("project_id", ""))
        dataset_version = int(dataset.get("version", 0) or 0)
        dataset_root = (self.storage_root / "dataset_artifacts" / dataset_id).resolve()
        with connection(self.db_path) as conn:
            sample_rows = [dict(row) for row in conn.execute(
                """SELECT * FROM dataset_samples
                   WHERE dataset_id = ? AND project_id = ? AND version <= ? AND media_type = 'image'
                   ORDER BY created_at, id""",
                (dataset_id, project_id, dataset_version),
            ).fetchall()]
            annotation_rows = [dict(row) for row in conn.execute(
                """SELECT sample_id,label_uri,metadata_json FROM dataset_sample_annotations
                   WHERE dataset_id = ? AND project_id = ? AND version <= ?
                   ORDER BY sample_id, version DESC""",
                (dataset_id, project_id, dataset_version),
            ).fetchall()]
        latest_annotations: Dict[str, Dict[str, Any]] = {}
        for annotation in annotation_rows:
            latest_annotations.setdefault(str(annotation["sample_id"]), annotation)
        training_rows = [row for row in sample_rows if str(row.get("split", "")) == "train"]
        if not training_rows:
            if str((job.get("config") or {}).get("recipe", "")) != "quick":
                raise LocalTrainingError("多模态标准训练必须至少包含一个 train 分组样本")
            training_rows = [row for row in sample_rows if str(row.get("split", "")) not in {"val", "validation", "test"}] or sample_rows

        manifest_rows = []
        for row in training_rows:
            try:
                metadata = json.loads(row.get("metadata_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            override = latest_annotations.get(str(row["id"]), {})
            try:
                override_metadata = json.loads(override.get("metadata_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                override_metadata = {}
            metadata.update(override_metadata if isinstance(override_metadata, dict) else {})
            prompt = str(metadata.get("prompt", "")).strip()
            response_value: Any = metadata.get("response", "")
            label_uri = str(override.get("label_uri") or row.get("label_uri") or "").strip()
            if label_uri and (not prompt or not response_value):
                label_path = (dataset_root / label_uri).resolve()
                try:
                    label_path.relative_to(dataset_root)
                except ValueError:
                    label_path = Path()
                if label_path.is_file() and label_path.suffix.lower() == ".json":
                    try:
                        annotation_payload = json.loads(label_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        annotation_payload = {}
                    if isinstance(annotation_payload, dict):
                        prompt = prompt or str(annotation_payload.get("prompt") or annotation_payload.get("question") or annotation_payload.get("instruction") or "").strip()
                        response_value = response_value or annotation_payload.get("response") or annotation_payload.get("answer") or annotation_payload.get("output") or ""
            response = json.dumps(response_value, ensure_ascii=False) if isinstance(response_value, (dict, list)) else str(response_value).strip()
            image_path = (dataset_root / str(row.get("uri", ""))).resolve()
            try:
                image_path.relative_to(dataset_root)
            except ValueError as exc:
                raise LocalTrainingError("图文样本路径越界：{}".format(row["id"])) from exc
            if not image_path.is_file():
                raise LocalTrainingError("图文样本图片不存在：{}".format(row.get("uri", row["id"])))
            if not prompt or not response:
                raise LocalTrainingError("图文样本 {} 缺少问题或标准回答".format(row["id"]))
            manifest_rows.append({
                "id": str(row["id"]), "image": str(image_path), "prompt": prompt,
                "response": response, "split": str(row.get("split", "unassigned")),
            })
        if not manifest_rows:
            raise LocalTrainingError("多模态数据集中没有可训练的图片与文字样本")
        manifest_path = run_dir / "input" / "train.jsonl"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in manifest_rows) + "\n",
            encoding="utf-8",
        )
        return manifest_path

    def submit(self, job: Dict[str, Any], model: Optional[Dict[str, Any]], dataset: Optional[Dict[str, Any]], resume: bool = False) -> Dict[str, Any]:
        config = job.get("config") if isinstance(job.get("config"), dict) else {}
        environment_id = str(config.get("environment_id", ""))
        environment = self.environments.get_ready(environment_id)
        trainer = str(config.get("trainer") or environment.get("kind", ""))
        if trainer not in {"yolo", "multimodal"}:
            raise LocalTrainingError("本地训练只允许 YOLO 或多模态受控模板")
        if trainer != environment.get("kind"):
            raise LocalTrainingError("训练模板与所选环境不匹配")
        run_dir = self.storage_root / "training_runs" / str(job["id"])
        run_dir.mkdir(parents=True, exist_ok=True)
        checkpoint = self._checkpoint(job)
        if resume and not checkpoint.get("available"):
            raise LocalTrainingError("当前任务没有可恢复的训练检查点，请选择从头重新训练")
        if not resume:
            shutil.rmtree(run_dir / "output", ignore_errors=True)
            for stale_path in (run_dir / "status.json", run_dir / "result.json"):
                stale_path.unlink(missing_ok=True)
        model_artifact = str(model.get("artifact_uri", "") if model else "").strip()
        model_runtime = model.get("runtime") if model and isinstance(model.get("runtime"), dict) else {}
        configured_base_model = str(config.get("base_model", "")).strip()
        if not configured_base_model:
            configured_base_model = str(model_runtime.get("base_model") or model_runtime.get("model") or "").strip()
        if configured_base_model.startswith("hf://"):
            configured_base_model = configured_base_model[5:]
        if not configured_base_model:
            configured_base_model = model_artifact[5:] if model_artifact.startswith("hf://") else model_artifact
        if not configured_base_model:
            selected_name = str(model.get("name", "") if model else "").strip()
            if selected_name:
                raise LocalTrainingError("基础模型 {} 没有可用的模型产物地址，已阻止用其他模型替代训练".format(selected_name))
            raise LocalTrainingError("本地训练必须明确配置基础模型产物，不能自动回退到默认模型")
        if trainer == "yolo":
            yolo_source = str(checkpoint.get("path", "")) if resume else configured_base_model
            yolo_source = str(local_artifact_path(yolo_source))
            try:
                is_local_model = Path(yolo_source).is_file()
            except OSError:
                is_local_model = False
            if not is_local_model:
                raise LocalTrainingError("YOLO基础模型不是可读取的本地PT文件：{}；请在模型中心上传真实 .pt 文件后再训练".format(yolo_source))
            configured_base_model = yolo_source
        multimodal_manifest = self._prepare_multimodal_manifest(job, dataset or {}, run_dir) if trainer == "multimodal" else None
        initial_adapter = ""
        if trainer == "multimodal" and model and (
            "lora" in str(model.get("format", "")).lower()
            or str(model_runtime.get("executor", "")).lower() == "transformers_lora"
        ):
            adapter_path = local_artifact_path(model_artifact)
            if adapter_path.is_dir() and (adapter_path / "adapter_config.json").is_file():
                initial_adapter = str(adapter_path.resolve())
        total_units = max(1, min(1000, int(config.get("epochs" if trainer == "yolo" else "max_steps", 1))))
        worker_config = {
            "job_id": job["id"],
            "trainer": trainer,
            "model_artifact": configured_base_model if trainer == "yolo" else model_artifact,
            "model_name": str(model.get("name", "") if model else ""),
            "dataset_root": str(self.storage_root / "dataset_artifacts" / str(job.get("dataset_id", ""))),
            "manifest_path": str(multimodal_manifest) if multimodal_manifest else "",
            "output_dir": str(run_dir / "output"),
            "status_path": str(run_dir / "status.json"),
            "result_path": str(run_dir / "result.json"),
            "epochs": max(1, min(1000, int(config.get("epochs", 1)))),
            "batch": max(1, min(256, int(config.get("batch", 1)))),
            "imgsz": max(64, min(2048, int(config.get("imgsz", 320)))),
            "max_steps": max(1, min(1000, int(config.get("max_steps", 1)))),
            "learning_rate": max(0.0000001, min(1.0, float(config.get("learning_rate", 0.0002)))),
            "lora_rank": max(1, min(256, int(config.get("lora_rank", 4)))),
            "base_model": configured_base_model,
            "initial_adapter": initial_adapter,
            "prompt": str(config.get("prompt", "请描述图像中的情况。"))[:2000],
            "response": str(config.get("response", "图像内容已完成识别。"))[:4000],
            "class_names": config.get("class_names") if isinstance(config.get("class_names"), list) else ["smoke"],
            "checkpoint_interval": max(1, min(100, int(config.get("checkpoint_interval", max(1, total_units // 5))))),
            "resume": checkpoint if resume else {},
        }
        config_path = run_dir / "worker-config.json"
        config_path.write_text(json.dumps(worker_config, ensure_ascii=False, indent=2), encoding="utf-8")
        log_path = run_dir / "train.log"
        log_handle = log_path.open("a" if resume else "w", encoding="utf-8")
        if resume:
            log_handle.write("\n[resume] 从检查点 {} 继续训练\n".format(checkpoint.get("name", "checkpoint")))
            log_handle.flush()
        command = [str(environment["python_path"]), "-m", "server.train_worker", "--config", str(config_path)]
        worker_environment = os.environ.copy()
        worker_environment.setdefault("PYTHONIOENCODING", "utf-8")
        worker_environment.setdefault("PYTHONUTF8", "1")
        worker_environment.setdefault("HF_HUB_DISABLE_XET", "1")
        try:
            process = subprocess.Popen(
                command, cwd=str(self.project_root), stdout=log_handle, stderr=subprocess.STDOUT,
                env=worker_environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            log_handle.close()
            raise LocalTrainingError("无法启动本地训练进程：{}".format(exc)) from exc
        with self._lock:
            self._processes[str(job["id"])] = process
        monitor = threading.Thread(
            target=self._monitor, args=(str(job["id"]), process, log_handle, run_dir),
            name="training-monitor-{}".format(job["id"]), daemon=True,
        )
        monitor.start()
        return {
            "external_id": "local-{}".format(process.pid),
            "executor": str(environment["name"]),
            "run_url": "/api/training-jobs/{}/logs".format(job["id"]),
            "status": "训练中",
            "resumed_from": checkpoint.get("name", "") if resume else "",
        }

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            process = self._processes.get(job_id)
            if not process or process.poll() is not None:
                return False
            self._cancelled.add(job_id)
        try:
            process.terminate()
        except OSError:
            with self._lock:
                self._cancelled.discard(job_id)
            return False
        return True

    def log_path(self, job_id: str) -> Path:
        return self.storage_root / "training_runs" / job_id / "train.log"

    def runtime_snapshot(self, job: Dict[str, Any]) -> Dict[str, Any]:
        job_id = str(job.get("id", ""))
        status_payload = self._read_json(self.storage_root / "training_runs" / job_id / "status.json")
        checkpoint = self._checkpoint(job)
        public_checkpoint = {key: value for key, value in checkpoint.items() if key != "path"}
        public_checkpoint["resume_available"] = bool(
            checkpoint.get("available") and str(job.get("status", "")) in {"已停止", "失败", "已暂停"}
        )
        predictions = []
        for item in self._prediction_records(job_id):
            preview_id = str(item.get("id", "")).strip()
            if not preview_id:
                continue
            public_item = {
                key: value for key, value in item.items()
                if key not in {"source_path", "annotated_path"}
            }
            if item.get("source_path"):
                public_item["source_uri"] = "/api/training-jobs/{}/previews/{}?kind=source".format(job_id, preview_id)
            if item.get("annotated_path"):
                public_item["annotated_uri"] = "/api/training-jobs/{}/previews/{}?kind=annotated".format(job_id, preview_id)
            predictions.append(public_item)
        return {
            "phase": str(status_payload.get("phase", "")),
            "checkpoint": public_checkpoint,
            "sample_predictions": predictions,
        }

    def resolve_preview(self, job_id: str, preview_id: str, kind: str) -> Path:
        record = next((item for item in self._prediction_records(job_id) if str(item.get("id", "")) == preview_id), None)
        if not record:
            raise LocalTrainingError("训练样本预测不存在")
        field = "annotated_path" if kind == "annotated" else "source_path"
        target = Path(str(record.get(field, ""))).resolve()
        try:
            target.relative_to(self.storage_root.resolve())
        except ValueError as exc:
            raise LocalTrainingError("训练样本预测路径越界") from exc
        if not target.is_file():
            raise LocalTrainingError("训练样本预测文件不存在")
        return target

    def _checkpoint(self, job: Dict[str, Any]) -> Dict[str, Any]:
        job_id = str(job.get("id", ""))
        run_dir = self.storage_root / "training_runs" / job_id
        status_payload = self._read_json(run_dir / "status.json")
        recorded = status_payload.get("checkpoint") if isinstance(status_payload.get("checkpoint"), dict) else {}
        trainer = str((job.get("config") or {}).get("trainer", "")) if isinstance(job.get("config"), dict) else ""
        candidates = [Path(str(recorded.get("path", "")))] if recorded.get("path") else []
        if trainer == "multimodal":
            candidates.append(run_dir / "output" / "checkpoint" / "trainer-state.pt")
        else:
            candidates.append(run_dir / "output" / "run" / "weights" / "last.pt")
        target = next((path.resolve() for path in candidates if path.is_file()), None)
        if not target:
            return {"available": False, "resume_available": False}
        stat = target.stat()
        return {
            "available": True,
            "path": str(target),
            "name": target.name if trainer != "multimodal" else target.parent.name,
            "trainer": trainer,
            "completed_units": int(recorded.get("completed_units", 0) or 0),
            "total_units": int(recorded.get("total_units", 0) or 0),
            "size_bytes": stat.st_size,
            "updated_at": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
        }

    def _prediction_records(self, job_id: str) -> List[Dict[str, Any]]:
        run_dir = self.storage_root / "training_runs" / job_id
        status_payload = self._read_json(run_dir / "status.json")
        result_payload = self._read_json(run_dir / "result.json")
        values = status_payload.get("sample_predictions")
        if not isinstance(values, list):
            values = result_payload.get("sample_predictions")
        return [item for item in values[-6:] if isinstance(item, dict)] if isinstance(values, list) else []

    def _monitor(self, job_id: str, process: subprocess.Popen, log_handle: Any, run_dir: Path) -> None:
        status_path = run_dir / "status.json"
        result_path = run_dir / "result.json"
        last_payload: Dict[str, Any] = {}
        while process.poll() is None:
            payload = self._read_json(status_path)
            if payload and payload != last_payload:
                last_payload = payload
                self._update_progress(job_id, payload)
            time.sleep(0.5)
        payload = self._read_json(status_path)
        result = self._read_json(result_path)
        log_handle.close()
        with self._lock:
            self._processes.pop(job_id, None)
            cancelled = job_id in self._cancelled
            self._cancelled.discard(job_id)
        completed_at = now_iso()
        if process.returncode == 0 and result:
            status = "已完成"
            progress = 100
            error = ""
        elif cancelled:
            status = "已停止"
            progress = int(payload.get("progress", 0))
            error = "用户停止训练"
        else:
            status = "失败"
            progress = int(payload.get("progress", 0))
            error = str(result.get("error") or payload.get("error") or "训练进程退出码 {}".format(process.returncode))[:500]
        started_at = ""
        with connection(self.db_path) as conn:
            row = conn.execute("SELECT started_at FROM training_jobs WHERE id = ?", (job_id,)).fetchone()
            started_at = str(row["started_at"] or "") if row else ""
            conn.execute(
                """UPDATE training_jobs SET status = ?, progress = ?, duration = ?, metrics_json = ?, artifacts_json = ?,
                   error = ?, completed_at = ?, updated_at = ? WHERE id = ?""",
                (status, progress, self._duration(started_at, completed_at), json.dumps(result.get("metrics", {}), ensure_ascii=False),
                 json.dumps(result.get("artifacts", []), ensure_ascii=False), error, completed_at, completed_at, job_id),
            )

    def _update_progress(self, job_id: str, payload: Dict[str, Any]) -> None:
        progress = max(1, min(99, int(payload.get("progress", 1))))
        metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
        with connection(self.db_path) as conn:
            conn.execute(
                "UPDATE training_jobs SET status = '训练中', progress = ?, metrics_json = ?, error = ?, updated_at = ? WHERE id = ?",
                (progress, json.dumps(metrics, ensure_ascii=False), str(payload.get("message", ""))[:500] if payload.get("status") == "error" else "", now_iso(), job_id),
            )

    def _read_json(self, path: Path) -> Dict[str, Any]:
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _duration(self, started: str, completed: str) -> str:
        try:
            start = datetime.fromisoformat(started.replace("Z", "+00:00"))
            end = datetime.fromisoformat(completed.replace("Z", "+00:00"))
            seconds = max(0, int((end - start).total_seconds()))
            minutes, seconds = divmod(seconds, 60)
            hours, minutes = divmod(minutes, 60)
            return "{}h {}m".format(hours, minutes) if hours else "{}m {}s".format(minutes, seconds)
        except (ValueError, TypeError):
            return "—"
