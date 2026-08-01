import json
import math
import re
import urllib.error as urlerror
import urllib.request as urlrequest
from typing import Any, Dict, List, Optional


class DeploymentExecutionError(RuntimeError):
    pass


class DeploymentExecutor:
    def _config(self, integration: Dict[str, Any]) -> Dict[str, Any]:
        value = integration.get("config")
        return value if isinstance(value, dict) else {}

    def _headers(self, integration: Dict[str, Any], secret: Optional[str]) -> Dict[str, str]:
        config = self._config(integration)
        headers = {"Accept": "application/json"}
        if secret:
            scheme = str(config.get("auth_scheme", "Bearer")).strip()
            headers[str(config.get("auth_header", "Authorization"))] = "{} {}".format(scheme, secret).strip()
        return headers

    def _url(self, integration: Dict[str, Any], path: str) -> str:
        return "{}/{}".format(str(integration.get("endpoint", "")).rstrip("/"), path.lstrip("/"))

    def _request(self, method: str, url: str, headers: Dict[str, str], payload: Optional[Any] = None, allow_not_found: bool = False) -> Any:
        request_headers = dict(headers)
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/merge-patch+json" if method == "PATCH" else "application/json"
        request = urlrequest.Request(url, data=body, headers=request_headers, method=method)
        try:
            with urlrequest.urlopen(request, timeout=40) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urlerror.HTTPError as exc:
            if allow_not_found and exc.code == 404:
                return None
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise DeploymentExecutionError("部署编排服务返回 HTTP {}：{}".format(exc.code, detail or exc.reason)) from exc
        except (urlerror.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise DeploymentExecutionError("部署编排请求失败：{}".format(exc)) from exc

    def _slug(self, value: str) -> str:
        slug = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
        return (slug or "cvops-deployment")[:45].rstrip("-")

    def _namespace(self, integration: Dict[str, Any]) -> str:
        return str(self._config(integration).get("namespace", "cvops"))

    def _provider(self, integration: Dict[str, Any]) -> str:
        provider = str(integration.get("provider", "")).lower()
        if "kubernetes" not in provider and provider not in {"k8s", "triton", "vllm"}:
            raise DeploymentExecutionError("当前仅支持 Kubernetes、Triton on Kubernetes 或 vLLM on Kubernetes")
        return provider

    def _runtime(self, deployment: Dict[str, Any], model: Optional[Dict[str, Any]], workflow: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        config = deployment.get("config") if isinstance(deployment.get("config"), dict) else {}
        requested = str(deployment.get("runtime", config.get("runtime", "auto"))).lower()
        model_format = str(model.get("format", "") if model else "").lower()
        model_type = str(model.get("type", "") if model else "").lower()
        if workflow:
            runtime = "workflow"
        elif requested != "auto":
            runtime = requested
        elif "vllm" in model_format or "语言" in model_type or "多模态" in model_type:
            runtime = "vllm"
        else:
            runtime = "triton"

        artifact = str(model.get("artifact_uri", "") if model else "")
        if runtime == "triton":
            image = str(config.get("image", "nvcr.io/nvidia/tritonserver:24.06-py3"))
            command = config.get("command", ["tritonserver"])
            args = config.get("args", ["--model-repository={}".format(artifact or "/models")])
            port = int(config.get("port", 8000))
        elif runtime == "vllm":
            image = str(config.get("image", "vllm/vllm-openai:latest"))
            command = config.get("command", ["python", "-m", "vllm.entrypoints.openai.api_server"])
            args = config.get("args", ["--model", artifact or str(model.get("name", "") if model else "model"), "--port", str(config.get("port", 8000))])
            port = int(config.get("port", 8000))
        else:
            image = str(config.get("image", "cvops/workflow-runtime:latest"))
            command = config.get("command", [])
            args = config.get("args", [])
            port = int(config.get("port", 8080))
        if isinstance(command, str):
            command = [part for part in command.split(" ") if part]
        if isinstance(args, str):
            args = [part for part in args.split(" ") if part]
        return {"runtime": runtime, "image": image, "command": command, "args": args, "port": port, "config": config}

    def _resources(self, config: Dict[str, Any]) -> Dict[str, Any]:
        limits = {"cpu": str(config.get("cpu", "2")), "memory": str(config.get("memory", "8Gi"))}
        gpu_count = max(0, int(config.get("gpu_count", 1)))
        if gpu_count:
            limits["nvidia.com/gpu"] = str(gpu_count)
        return {"requests": dict(limits), "limits": limits}

    def _container(self, deployment: Dict[str, Any], model: Optional[Dict[str, Any]], workflow: Optional[Dict[str, Any]], version: Optional[str] = None, image: Optional[str] = None) -> Dict[str, Any]:
        runtime = self._runtime(deployment, model, workflow)
        config = runtime["config"]
        environment = {
            "CVOPS_DEPLOYMENT_ID": str(deployment.get("id", "")),
            "CVOPS_MODEL_ID": str(model.get("id", "") if model else deployment.get("model_id", "")),
            "CVOPS_MODEL_VERSION": str(version or (model.get("version", "") if model else deployment.get("version", ""))),
            "CVOPS_MODEL_ARTIFACT": str(model.get("artifact_uri", "") if model else ""),
            "CVOPS_WORKFLOW_ID": str(workflow.get("id", "") if workflow else deployment.get("workflow_id", "")),
            "CVOPS_WORKFLOW_VERSION": str(workflow.get("published_version", "") if workflow else ""),
        }
        custom = config.get("env") if isinstance(config.get("env"), dict) else {}
        environment.update({str(key): str(value) for key, value in custom.items()})
        container = {
            "name": "inference",
            "image": image or runtime["image"],
            "ports": [{"name": "http", "containerPort": runtime["port"]}],
            "env": [{"name": key, "value": value} for key, value in environment.items() if value],
            "resources": self._resources(config),
            "readinessProbe": {"httpGet": {"path": str(config.get("readiness_path", "/v2/health/ready" if runtime["runtime"] == "triton" else "/health")), "port": runtime["port"]}, "initialDelaySeconds": int(config.get("initial_delay_seconds", 10)), "periodSeconds": 10},
            "livenessProbe": {"httpGet": {"path": str(config.get("liveness_path", "/v2/health/live" if runtime["runtime"] == "triton" else "/health")), "port": runtime["port"]}, "initialDelaySeconds": int(config.get("initial_delay_seconds", 10)) + 10, "periodSeconds": 20},
        }
        if runtime["command"]:
            container["command"] = runtime["command"]
        if runtime["args"]:
            container["args"] = runtime["args"]
        return container

    def _deployment_manifest(self, name: str, deployment: Dict[str, Any], model: Optional[Dict[str, Any]], workflow: Optional[Dict[str, Any]], replicas: int, version: Optional[str] = None, image: Optional[str] = None, track: str = "stable") -> Dict[str, Any]:
        namespace = str(deployment.get("namespace", "cvops"))
        selector = self._slug(str(deployment.get("id", name)))
        labels = {"app.kubernetes.io/name": selector, "cvops.ai/deployment": selector, "cvops.ai/track": track}
        config = deployment.get("config") if isinstance(deployment.get("config"), dict) else {}
        return {
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": namespace, "labels": labels, "annotations": {"cvops.ai/version": str(version or deployment.get("version", ""))}},
            "spec": {
                "replicas": replicas,
                "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": int(config.get("max_unavailable", 0)), "maxSurge": int(config.get("max_surge", 1))}},
                "selector": {"matchLabels": {"cvops.ai/deployment": selector, "cvops.ai/track": track}},
                "template": {"metadata": {"labels": labels, "annotations": {"cvops.ai/version": str(version or deployment.get("version", ""))}}, "spec": {"containers": [self._container(deployment, model, workflow, version, image)]}},
            },
        }

    def submit(self, integration: Dict[str, Any], deployment: Dict[str, Any], model: Optional[Dict[str, Any]], workflow: Optional[Dict[str, Any]], secret: Optional[str]) -> Dict[str, Any]:
        self._provider(integration)
        namespace = self._namespace(integration)
        external_name = "{}-{}".format(self._slug(str(deployment.get("name", "service"))), str(deployment.get("id", ""))[-6:].lower())[:63].rstrip("-")
        replicas = max(1, int(deployment.get("desired_replicas", 1) or 1))
        runtime = self._runtime(deployment, model, workflow)
        bound = dict(deployment)
        bound["namespace"] = namespace
        manifest = self._deployment_manifest(external_name, bound, model, workflow, replicas)
        headers = self._headers(integration, secret)
        self._request("POST", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments".format(namespace)), headers, manifest)
        selector = self._slug(str(deployment.get("id", external_name)))
        service_manifest = {
            "apiVersion": "v1", "kind": "Service",
            "metadata": {"name": external_name, "namespace": namespace, "labels": {"cvops.ai/deployment": selector}},
            "spec": {"type": str(runtime["config"].get("service_type", "ClusterIP")), "selector": {"app.kubernetes.io/name": selector}, "ports": [{"name": "http", "port": int(runtime["config"].get("service_port", 80)), "targetPort": runtime["port"]}]},
        }
        service = self._request("POST", self._url(integration, "/api/v1/namespaces/{}/services".format(namespace)), headers, service_manifest)
        cluster_ip = str((service.get("spec", {}) if isinstance(service, dict) else {}).get("clusterIP", ""))
        endpoint = "http://{}:{}".format(cluster_ip, runtime["config"].get("service_port", 80)) if cluster_ip and cluster_ip != "None" else "k8s://{}/{}".format(namespace, external_name)
        return {"external_name": external_name, "service_name": external_name, "namespace": namespace, "runtime": runtime["runtime"], "endpoint": endpoint, "status": "部署中", "desired_replicas": replicas}

    def _deployment_status(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        spec = payload.get("spec", {}) if isinstance(payload, dict) else {}
        status = payload.get("status", {}) if isinstance(payload, dict) else {}
        annotations = (payload.get("metadata", {}) or {}).get("annotations", {}) if isinstance(payload, dict) else {}
        desired = int(spec.get("replicas", 0) or 0)
        ready = int(status.get("readyReplicas", 0) or 0)
        available = int(status.get("availableReplicas", 0) or 0)
        updated = int(status.get("updatedReplicas", 0) or 0)
        unavailable = int(status.get("unavailableReplicas", max(0, desired - available)) or 0)
        conditions = status.get("conditions", []) if isinstance(status.get("conditions"), list) else []
        failure = next((item for item in conditions if isinstance(item, dict) and item.get("status") == "True" and item.get("type") in {"ReplicaFailure", "ProgressDeadlineExceeded"}), None)
        p95 = float(annotations.get("cvops.ai/p95-latency-ms", 0) or 0)
        backlog = int(float(annotations.get("cvops.ai/backlog", 0) or 0))
        alerts: List[Dict[str, str]] = []
        if failure:
            alerts.append({"level": "严重", "message": str(failure.get("message", failure.get("reason", "Deployment 副本失败")))})
        if desired and ready < desired:
            alerts.append({"level": "警告", "message": "Ready 副本 {}/{}".format(ready, desired)})
        if backlog > 100:
            alerts.append({"level": "警告", "message": "推理积压 {}，超过默认阈值 100".format(backlog)})
        health_status = "已停止" if desired == 0 else "降级" if failure or (available < desired and unavailable > 0 and updated >= desired) else "健康" if ready >= desired and available >= desired else "部署中"
        return {"status": health_status, "desired_replicas": desired, "ready_replicas": ready, "available_replicas": available, "updated_replicas": updated, "p95_latency_ms": p95, "backlog": backlog, "alerts": alerts, "conditions": conditions}

    def sync(self, integration: Dict[str, Any], external_name: str, canary_name: str, secret: Optional[str]) -> Dict[str, Any]:
        self._provider(integration)
        namespace = self._namespace(integration)
        headers = self._headers(integration, secret)
        stable = self._request("GET", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments/{}".format(namespace, external_name)), headers)
        outcome = self._deployment_status(stable)
        if canary_name:
            canary = self._request("GET", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments/{}".format(namespace, canary_name)), headers, allow_not_found=True)
            if canary:
                canary_status = self._deployment_status(canary)
                for field in ["desired_replicas", "ready_replicas", "available_replicas", "updated_replicas", "backlog"]:
                    outcome[field] += canary_status[field]
                outcome["alerts"].extend(canary_status["alerts"])
                outcome["status"] = "灰度中" if not outcome["alerts"] else "降级"
        return outcome

    def scale(self, integration: Dict[str, Any], external_name: str, replicas: int, secret: Optional[str]) -> None:
        self._provider(integration)
        namespace = self._namespace(integration)
        self._request("PATCH", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments/{}".format(namespace, external_name)), self._headers(integration, secret), {"spec": {"replicas": max(0, replicas)}})

    def stop(self, integration: Dict[str, Any], deployment: Dict[str, Any], secret: Optional[str]) -> None:
        self.scale(integration, str(deployment["external_name"]), 0, secret)
        self._delete_canary(integration, str(deployment.get("canary_name", "")), secret)

    def delete(self, integration: Dict[str, Any], deployment: Dict[str, Any], secret: Optional[str]) -> None:
        self._provider(integration)
        namespace = self._namespace(integration)
        headers = self._headers(integration, secret)
        self._delete_canary(integration, str(deployment.get("canary_name", "")), secret)
        external_name = str(deployment.get("external_name", ""))
        service_name = str(deployment.get("service_name", ""))
        if external_name:
            self._request("DELETE", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments/{}?propagationPolicy=Background".format(namespace, external_name)), headers, allow_not_found=True)
        if service_name:
            self._request("DELETE", self._url(integration, "/api/v1/namespaces/{}/services/{}?propagationPolicy=Background".format(namespace, service_name)), headers, allow_not_found=True)

    def rollout(self, integration: Dict[str, Any], deployment: Dict[str, Any], model: Optional[Dict[str, Any]], workflow: Optional[Dict[str, Any]], version: str, image: str, canary_percent: int, secret: Optional[str]) -> Dict[str, Any]:
        self._provider(integration)
        namespace = self._namespace(integration)
        total = max(1, int(deployment.get("desired_replicas", 1) or 1))
        percent = min(90, max(1, canary_percent))
        canary_replicas = max(1, int(math.ceil(total * percent / 100.0)))
        stable_replicas = max(1, total - canary_replicas) if total > 1 else 1
        self.scale(integration, str(deployment["external_name"]), stable_replicas, secret)
        canary_name = "{}-canary".format(str(deployment["external_name"]))[:63].rstrip("-")
        bound = dict(deployment)
        bound["namespace"] = namespace
        manifest = self._deployment_manifest(canary_name, bound, model, workflow, canary_replicas, version=version, image=image or None, track="canary")
        self._request("POST", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments".format(namespace)), self._headers(integration, secret), manifest)
        return {"canary_name": canary_name, "canary_replicas": canary_replicas, "stable_replicas": stable_replicas, "canary_percent": percent, "version": version, "image": image or self._runtime(deployment, model, workflow)["image"]}

    def promote(self, integration: Dict[str, Any], deployment: Dict[str, Any], model: Optional[Dict[str, Any]], workflow: Optional[Dict[str, Any]], secret: Optional[str]) -> None:
        namespace = self._namespace(integration)
        runtime = self._runtime(deployment, model, workflow)
        config = deployment.get("config") if isinstance(deployment.get("config"), dict) else {}
        image = str(config.get("pending_image", runtime["image"]))
        version = str(config.get("pending_version", deployment.get("version", "")))
        container = self._container(deployment, model, workflow, version=version, image=image)
        self._request("PATCH", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments/{}".format(namespace, deployment["external_name"])), self._headers(integration, secret), {"spec": {"replicas": int(deployment.get("desired_replicas", 1) or 1), "template": {"metadata": {"annotations": {"cvops.ai/version": version}}, "spec": {"containers": [container]}}}})
        self._delete_canary(integration, str(deployment.get("canary_name", "")), secret)

    def rollback(self, integration: Dict[str, Any], deployment: Dict[str, Any], model: Optional[Dict[str, Any]], workflow: Optional[Dict[str, Any]], secret: Optional[str]) -> None:
        namespace = self._namespace(integration)
        snapshot = deployment.get("previous_snapshot") if isinstance(deployment.get("previous_snapshot"), dict) else {}
        replicas = int(snapshot.get("replicas", deployment.get("desired_replicas", 1)) or 1)
        patch: Dict[str, Any] = {"spec": {"replicas": replicas}}
        if not deployment.get("canary_name") and snapshot:
            version = str(snapshot.get("version", deployment.get("previous_version", "")))
            image = str(snapshot.get("image", "")) or None
            patch["spec"]["template"] = {"metadata": {"annotations": {"cvops.ai/version": version}}, "spec": {"containers": [self._container(deployment, model, workflow, version=version, image=image)]}}
        self._request("PATCH", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments/{}".format(namespace, deployment["external_name"])), self._headers(integration, secret), patch)
        self._delete_canary(integration, str(deployment.get("canary_name", "")), secret)

    def _delete_canary(self, integration: Dict[str, Any], canary_name: str, secret: Optional[str]) -> None:
        if not canary_name:
            return
        namespace = self._namespace(integration)
        self._request("DELETE", self._url(integration, "/apis/apps/v1/namespaces/{}/deployments/{}?propagationPolicy=Background".format(namespace, canary_name)), self._headers(integration, secret), allow_not_found=True)
