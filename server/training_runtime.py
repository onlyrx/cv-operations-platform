import json
import re
import urllib.error as urlerror
import urllib.request as urlrequest
from datetime import datetime
from typing import Any, Dict, List, Optional


class TrainingExecutionError(RuntimeError):
    pass


class TrainingExecutor:
    def submit(
        self,
        integration: Dict[str, Any],
        job: Dict[str, Any],
        model: Optional[Dict[str, Any]],
        dataset: Optional[Dict[str, Any]],
        secret: Optional[str],
    ) -> Dict[str, Any]:
        provider = str(integration.get("provider", "")).lower()
        if "argo" in provider:
            return self._submit_argo(integration, job, model, dataset, secret)
        if "kubeflow" in provider:
            return self._submit_kubeflow(integration, job, model, dataset, secret)
        if "kubernetes" in provider or provider in {"k8s", "kubernetes job"}:
            return self._submit_kubernetes(integration, job, model, dataset, secret)
        raise TrainingExecutionError("仅支持 Argo Workflows、Kubeflow Pipelines 或 Kubernetes Job")

    def sync(self, integration: Dict[str, Any], external_id: str, secret: Optional[str]) -> Dict[str, Any]:
        provider = str(integration.get("provider", "")).lower()
        config = self._config(integration)
        if "argo" in provider:
            namespace = str(config.get("namespace", "cvops"))
            payload = self._request("GET", self._url(integration, "/api/v1/workflows/{}/{}".format(namespace, external_id)), self._headers(integration, secret))
            return self._argo_status(payload)
        if "kubeflow" in provider:
            status_path = str(config.get("status_path", "/apis/v2beta1/runs/{external_id}"))
            payload = self._request("GET", self._url(integration, status_path.format(external_id=external_id)), self._headers(integration, secret))
            return self._kubeflow_status(payload)
        if "kubernetes" in provider or provider in {"k8s", "kubernetes job"}:
            namespace = str(config.get("namespace", "cvops"))
            payload = self._request("GET", self._url(integration, "/apis/batch/v1/namespaces/{}/jobs/{}".format(namespace, external_id)), self._headers(integration, secret))
            return self._kubernetes_status(payload)
        raise TrainingExecutionError("训练执行器类型不受支持")

    def cancel(self, integration: Dict[str, Any], external_id: str, secret: Optional[str]) -> None:
        provider = str(integration.get("provider", "")).lower()
        config = self._config(integration)
        if "argo" in provider:
            namespace = str(config.get("namespace", "cvops"))
            path = "/api/v1/workflows/{}/{}".format(namespace, external_id)
        elif "kubeflow" in provider:
            path = str(config.get("cancel_path", "/apis/v2beta1/runs/{external_id}:terminate")).format(external_id=external_id)
        elif "kubernetes" in provider or provider in {"k8s", "kubernetes job"}:
            namespace = str(config.get("namespace", "cvops"))
            path = "/apis/batch/v1/namespaces/{}/jobs/{}?propagationPolicy=Background".format(namespace, external_id)
        else:
            raise TrainingExecutionError("训练执行器类型不受支持")
        method = "POST" if "kubeflow" in provider else "DELETE"
        self._request(method, self._url(integration, path), self._headers(integration, secret), {} if method == "POST" else None)

    def _config(self, integration: Dict[str, Any]) -> Dict[str, Any]:
        config = integration.get("config")
        return config if isinstance(config, dict) else {}

    def _headers(self, integration: Dict[str, Any], secret: Optional[str]) -> Dict[str, str]:
        config = self._config(integration)
        headers = {"Accept": "application/json"}
        if secret:
            scheme = str(config.get("auth_scheme", "Bearer")).strip()
            headers[str(config.get("auth_header", "Authorization"))] = "{} {}".format(scheme, secret).strip()
        return headers

    def _url(self, integration: Dict[str, Any], path: str) -> str:
        return "{}/{}".format(str(integration.get("endpoint", "")).rstrip("/"), path.lstrip("/"))

    def _request(self, method: str, url: str, headers: Dict[str, str], payload: Optional[Any] = None, timeout: float = 30.0) -> Any:
        request_headers = dict(headers)
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = urlrequest.Request(url, data=body, headers=request_headers, method=method)
        try:
            with urlrequest.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urlerror.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise TrainingExecutionError("训练编排服务返回 HTTP {}：{}".format(exc.code, detail or exc.reason)) from exc
        except (urlerror.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise TrainingExecutionError("训练编排请求失败：{}".format(exc)) from exc

    def _slug(self, value: str) -> str:
        slug = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
        return (slug or "cvops-training")[:48]

    def _runtime(self, job: Dict[str, Any]) -> Dict[str, Any]:
        config = job.get("config") if isinstance(job.get("config"), dict) else {}
        image = str(config.get("image", "cvops/training:latest"))
        command = config.get("command", ["python", "train.py"])
        if isinstance(command, str):
            command = [part for part in command.split(" ") if part]
        args = config.get("args", [])
        if not isinstance(args, list):
            args = []
        return {"config": config, "image": image, "command": command, "args": args}

    def _environment(self, job: Dict[str, Any], model: Optional[Dict[str, Any]], dataset: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
        config = job.get("config") if isinstance(job.get("config"), dict) else {}
        environment = {
            "CVOPS_JOB_ID": str(job.get("id", "")),
            "CVOPS_MODEL_ID": str(model.get("id", "") if model else job.get("model_id", "")),
            "CVOPS_MODEL_ARTIFACT": str(model.get("artifact_uri", "") if model else ""),
            "CVOPS_DATASET_ID": str(dataset.get("id", "") if dataset else job.get("dataset_id", "")),
            "CVOPS_DATASET_VERSION": str(dataset.get("version", "") if dataset else ""),
            "CVOPS_EPOCHS": str(config.get("epochs", 100)),
            "CVOPS_BATCH_SIZE": str(config.get("batch", 16)),
            "CVOPS_IMAGE_SIZE": str(config.get("imgsz", 640)),
            "CVOPS_OUTPUT_URI": str(config.get("output_uri", "")),
            "CVOPS_RESUME_CHECKPOINT": str((config.get("resume_checkpoint") or {}).get("uri", "")) if isinstance(config.get("resume_checkpoint"), dict) else "",
            "CVOPS_RESUME_COUNT": str(config.get("resume_count", 0)),
        }
        custom = config.get("env") if isinstance(config.get("env"), dict) else {}
        environment.update({str(key): str(value) for key, value in custom.items()})
        return [{"name": key, "value": value} for key, value in environment.items() if value]

    def _resources(self, job: Dict[str, Any]) -> Dict[str, Any]:
        config = job.get("config") if isinstance(job.get("config"), dict) else {}
        gpu_count = max(0, int(config.get("gpu_count", 1)))
        limits = {"cpu": str(config.get("cpu", "8")), "memory": str(config.get("memory", "32Gi"))}
        if gpu_count:
            limits["nvidia.com/gpu"] = str(gpu_count)
        return {"requests": dict(limits), "limits": limits}

    def _container(self, job: Dict[str, Any], model: Optional[Dict[str, Any]], dataset: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        runtime = self._runtime(job)
        return {
            "name": "train",
            "image": runtime["image"],
            "command": runtime["command"],
            "args": runtime["args"],
            "env": self._environment(job, model, dataset),
            "resources": self._resources(job),
        }

    def _submit_argo(self, integration: Dict[str, Any], job: Dict[str, Any], model: Optional[Dict[str, Any]], dataset: Optional[Dict[str, Any]], secret: Optional[str]) -> Dict[str, Any]:
        config = self._config(integration)
        namespace = str(config.get("namespace", "cvops"))
        slug = self._slug(str(job.get("name", "training")))
        manifest = {
            "apiVersion": "argoproj.io/v1alpha1",
            "kind": "Workflow",
            "metadata": {"generateName": "{}-".format(slug), "namespace": namespace, "labels": {"cvops-job-id": str(job.get("id", ""))}},
            "spec": {"entrypoint": "train", "templates": [{"name": "train", "container": self._container(job, model, dataset)}]},
        }
        payload = self._request("POST", self._url(integration, "/api/v1/workflows/{}".format(namespace)), self._headers(integration, secret), manifest, timeout=60)
        metadata = payload.get("metadata", {}) if isinstance(payload, dict) else {}
        external_id = str(metadata.get("name", ""))
        if not external_id:
            raise TrainingExecutionError("Argo 未返回 Workflow 名称")
        return {"external_id": external_id, "executor": "Argo Workflows", "run_url": self._url(integration, "/workflows/{}/{}".format(namespace, external_id)), "status": "排队中"}

    def _submit_kubernetes(self, integration: Dict[str, Any], job: Dict[str, Any], model: Optional[Dict[str, Any]], dataset: Optional[Dict[str, Any]], secret: Optional[str]) -> Dict[str, Any]:
        config = self._config(integration)
        namespace = str(config.get("namespace", "cvops"))
        name = "{}-{}".format(self._slug(str(job.get("name", "training"))), str(job.get("id", ""))[-6:].lower())[:63].strip("-")
        manifest = {
            "apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": name, "namespace": namespace, "labels": {"cvops-job-id": str(job.get("id", ""))}},
            "spec": {"backoffLimit": int(config.get("backoff_limit", 1)), "template": {"metadata": {"labels": {"cvops-job-id": str(job.get("id", ""))}}, "spec": {"restartPolicy": "Never", "containers": [self._container(job, model, dataset)]}}},
        }
        payload = self._request("POST", self._url(integration, "/apis/batch/v1/namespaces/{}/jobs".format(namespace)), self._headers(integration, secret), manifest, timeout=60)
        metadata = payload.get("metadata", {}) if isinstance(payload, dict) else {}
        external_id = str(metadata.get("name", name))
        return {"external_id": external_id, "executor": "Kubernetes Job", "run_url": self._url(integration, "/apis/batch/v1/namespaces/{}/jobs/{}".format(namespace, external_id)), "status": "排队中"}

    def _submit_kubeflow(self, integration: Dict[str, Any], job: Dict[str, Any], model: Optional[Dict[str, Any]], dataset: Optional[Dict[str, Any]], secret: Optional[str]) -> Dict[str, Any]:
        config = self._config(integration)
        pipeline_version_id = str(config.get("pipeline_version_id", ""))
        if not pipeline_version_id:
            raise TrainingExecutionError("Kubeflow 接入必须配置 pipeline_version_id")
        runtime = self._runtime(job)
        parameters = {item["name"]: item["value"] for item in self._environment(job, model, dataset)}
        payload = self._request("POST", self._url(integration, str(config.get("create_path", "/apis/v2beta1/runs"))), self._headers(integration, secret), {
            "display_name": str(job.get("name", "training")),
            "pipeline_version_reference": {"pipeline_version_id": pipeline_version_id},
            "runtime_config": {"parameters": parameters, "pipeline_root": str(runtime["config"].get("pipeline_root", config.get("pipeline_root", "")))},
        }, timeout=60)
        external_id = str(payload.get("run_id", payload.get("run", {}).get("run_id", payload.get("id", "")))) if isinstance(payload, dict) else ""
        if not external_id:
            raise TrainingExecutionError("Kubeflow 未返回 Run ID")
        return {"external_id": external_id, "executor": "Kubeflow Pipelines", "run_url": self._url(integration, "/#/runs/details/{}".format(external_id)), "status": "排队中"}

    def _duration(self, started: str, completed: str) -> str:
        if not started:
            return "—"
        try:
            start = datetime.fromisoformat(started.replace("Z", "+00:00"))
            end = datetime.fromisoformat(completed.replace("Z", "+00:00")) if completed else datetime.now(start.tzinfo)
            seconds = max(0, int((end - start).total_seconds()))
            hours, remainder = divmod(seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            return "{}h {}m".format(hours, minutes) if hours else "{}m {}s".format(minutes, seconds)
        except (ValueError, TypeError):
            return "—"

    def _argo_status(self, payload: Any) -> Dict[str, Any]:
        status = payload.get("status", {}) if isinstance(payload, dict) else {}
        phase = str(status.get("phase", "Pending"))
        mapped = {"Pending": "排队中", "Running": "训练中", "Succeeded": "已完成", "Failed": "失败", "Error": "失败", "Suspended": "已暂停"}.get(phase, phase)
        raw_progress = str(status.get("progress", "0/1"))
        try:
            done, total = [float(value) for value in raw_progress.split("/", 1)]
            progress = round(done / total * 100) if total else 0
        except (ValueError, TypeError):
            progress = 100 if mapped == "已完成" else 1 if mapped == "训练中" else 0
        outputs = status.get("outputs", {}) if isinstance(status.get("outputs"), dict) else {}
        metrics: Dict[str, Any] = {}
        for parameter in outputs.get("parameters", []) if isinstance(outputs.get("parameters"), list) else []:
            if isinstance(parameter, dict):
                value = parameter.get("value")
                try:
                    value = json.loads(value) if isinstance(value, str) else value
                except json.JSONDecodeError:
                    pass
                metrics[str(parameter.get("name", "metric"))] = value
        artifacts = [artifact for artifact in outputs.get("artifacts", []) if isinstance(artifact, dict)] if isinstance(outputs.get("artifacts"), list) else []
        return {"status": mapped, "progress": progress, "duration": self._duration(str(status.get("startedAt", "")), str(status.get("finishedAt", ""))), "metrics": metrics, "artifacts": artifacts, "error": str(status.get("message", "")), "started_at": status.get("startedAt"), "completed_at": status.get("finishedAt")}

    def _kubernetes_status(self, payload: Any) -> Dict[str, Any]:
        status = payload.get("status", {}) if isinstance(payload, dict) else {}
        failed = int(status.get("failed", 0) or 0)
        succeeded = int(status.get("succeeded", 0) or 0)
        active = int(status.get("active", 0) or 0)
        mapped = "失败" if failed else "已完成" if succeeded else "训练中" if active else "排队中"
        conditions = status.get("conditions", []) if isinstance(status.get("conditions"), list) else []
        message = next((str(item.get("message", "")) for item in conditions if isinstance(item, dict) and item.get("status") == "True" and item.get("type") == "Failed"), "")
        return {"status": mapped, "progress": 100 if succeeded else 1 if active else 0, "duration": self._duration(str(status.get("startTime", "")), str(status.get("completionTime", ""))), "metrics": {}, "artifacts": [], "error": message, "started_at": status.get("startTime"), "completed_at": status.get("completionTime")}

    def _kubeflow_status(self, payload: Any) -> Dict[str, Any]:
        run = payload.get("run", payload) if isinstance(payload, dict) else {}
        state = str(run.get("state", run.get("status", "PENDING"))).upper()
        mapped = {"PENDING": "排队中", "RUNNING": "训练中", "SUCCEEDED": "已完成", "SUCCESS": "已完成", "FAILED": "失败", "ERROR": "失败", "CANCELED": "已停止", "CANCELLED": "已停止"}.get(state, state)
        progress = float(run.get("progress", 100 if mapped == "已完成" else 1 if mapped == "训练中" else 0) or 0)
        metrics = run.get("metrics", {}) if isinstance(run.get("metrics"), dict) else {}
        artifacts = run.get("artifacts", []) if isinstance(run.get("artifacts"), list) else []
        started = str(run.get("created_at", run.get("start_time", "")))
        completed = str(run.get("finished_at", run.get("end_time", "")))
        return {"status": mapped, "progress": round(progress), "duration": self._duration(started, completed), "metrics": metrics, "artifacts": artifacts, "error": str(run.get("error", run.get("message", ""))), "started_at": started or None, "completed_at": completed or None}
