import json
import mimetypes
import uuid
import urllib.error as urlerror
import urllib.request as urlrequest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class AnnotationExecutionError(RuntimeError):
    pass


class AnnotationExecutor:
    def create_task(
        self,
        integration: Dict[str, Any],
        name: str,
        samples: List[Dict[str, Any]],
        labels: List[str],
        instructions: str,
        secret: Optional[str],
    ) -> Dict[str, Any]:
        provider = str(integration.get("provider", "")).strip().lower()
        if provider == "label studio":
            return self._create_label_studio(integration, name, samples, labels, instructions, secret)
        if provider == "cvat":
            return self._create_cvat(integration, name, samples, labels, instructions, secret)
        raise AnnotationExecutionError("仅支持 Label Studio 或 CVAT 标注服务")

    def sync_task(
        self,
        integration: Dict[str, Any],
        external_id: str,
        sample_ids: List[str],
        secret: Optional[str],
        import_annotations: bool,
    ) -> Dict[str, Any]:
        provider = str(integration.get("provider", "")).strip().lower()
        if provider == "label studio":
            return self._sync_label_studio(integration, external_id, secret, import_annotations)
        if provider == "cvat":
            return self._sync_cvat(integration, external_id, sample_ids, secret, import_annotations)
        raise AnnotationExecutionError("仅支持 Label Studio 或 CVAT 标注服务")

    def update_task(
        self,
        integration: Dict[str, Any],
        external_id: str,
        name: str,
        instructions: str,
        secret: Optional[str],
    ) -> None:
        if not external_id:
            return
        provider = str(integration.get("provider", "")).strip().lower()
        headers = self._headers(integration, secret)
        if provider == "label studio":
            self._request_json("PATCH", self._url(integration, "/api/projects/{}".format(external_id)), headers, {
                "title": name,
                "description": instructions,
            })
            return
        if provider == "cvat":
            self._request_json("PATCH", self._url(integration, "/api/tasks/{}".format(external_id)), headers, {
                "name": name,
                "bug_tracker": instructions[:2000],
            })
            return
        raise AnnotationExecutionError("仅支持 Label Studio 或 CVAT 标注服务")

    def delete_task(
        self,
        integration: Dict[str, Any],
        external_id: str,
        secret: Optional[str],
    ) -> None:
        if not external_id:
            return
        provider = str(integration.get("provider", "")).strip().lower()
        headers = self._headers(integration, secret)
        if provider == "label studio":
            self._request_json("DELETE", self._url(integration, "/api/projects/{}".format(external_id)), headers)
            return
        if provider == "cvat":
            self._request_json("DELETE", self._url(integration, "/api/tasks/{}".format(external_id)), headers)
            return
        raise AnnotationExecutionError("仅支持 Label Studio 或 CVAT 标注服务")

    def _config(self, integration: Dict[str, Any]) -> Dict[str, Any]:
        config = integration.get("config")
        return config if isinstance(config, dict) else {}

    def _headers(self, integration: Dict[str, Any], secret: Optional[str]) -> Dict[str, str]:
        config = self._config(integration)
        headers = {"Accept": "application/json"}
        if secret:
            header_name = str(config.get("auth_header", "Authorization"))
            scheme = str(config.get("auth_scheme", "Token")).strip()
            headers[header_name] = "{} {}".format(scheme, secret).strip()
        return headers

    def _url(self, integration: Dict[str, Any], path: str) -> str:
        return "{}/{}".format(str(integration.get("endpoint", "")).rstrip("/"), path.lstrip("/"))

    def _request_json(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        payload: Optional[Any] = None,
        timeout: float = 20.0,
    ) -> Any:
        request_headers = dict(headers)
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = urlrequest.Request(url, data=body, headers=request_headers, method=method)
        try:
            with urlrequest.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urlerror.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise AnnotationExecutionError("标注服务返回 HTTP {}：{}".format(exc.code, detail or exc.reason)) from exc
        except (urlerror.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise AnnotationExecutionError("标注服务请求失败：{}".format(exc)) from exc

    def _sample_url(self, integration: Dict[str, Any], sample: Dict[str, Any]) -> str:
        config = self._config(integration)
        template = str(config.get("source_url_template", "")).strip()
        if template:
            return template.format(
                sample_id=sample["id"],
                dataset_id=sample["dataset_id"],
                uri=sample["uri"],
                filename=Path(sample["uri"]).name,
            )
        public_base_url = str(config.get("public_base_url", "")).rstrip("/")
        if public_base_url:
            return "{}{}".format(public_base_url, sample["content_uri"])
        source_url = str(sample.get("source_url", "")).strip()
        return source_url or str(sample["content_uri"])

    def _label_config(self, labels: List[str]) -> str:
        choices = "".join('<Label value="{}"/>'.format(label.replace('"', "&quot;")) for label in labels)
        return (
            '<View><Image name="image" value="$image" zoom="true"/>'
            '<RectangleLabels name="label" toName="image">{}</RectangleLabels></View>'
        ).format(choices)

    def _create_label_studio(
        self,
        integration: Dict[str, Any],
        name: str,
        samples: List[Dict[str, Any]],
        labels: List[str],
        instructions: str,
        secret: Optional[str],
    ) -> Dict[str, Any]:
        headers = self._headers(integration, secret)
        project = self._request_json("POST", self._url(integration, "/api/projects"), headers, {
            "title": name,
            "description": instructions,
            "label_config": self._label_config(labels),
        })
        external_id = str(project.get("id", "")) if isinstance(project, dict) else ""
        if not external_id:
            raise AnnotationExecutionError("Label Studio 未返回项目 ID")
        tasks = []
        for sample in samples:
            data_key = "video" if sample["media_type"] == "video" else "image"
            tasks.append({
                "data": {data_key: self._sample_url(integration, sample), "cvops_sample_id": sample["id"]},
                "meta": {"sample_id": sample["id"], "dataset_id": sample["dataset_id"]},
            })
        if tasks:
            self._request_json("POST", self._url(integration, "/api/projects/{}/import".format(external_id)), headers, tasks, timeout=60)
        return {
            "external_id": external_id,
            "remote_url": self._url(integration, "/projects/{}/data".format(external_id)),
            "status": "标注中",
            "item_count": len(samples),
            "annotated_count": 0,
        }

    def _create_cvat(
        self,
        integration: Dict[str, Any],
        name: str,
        samples: List[Dict[str, Any]],
        labels: List[str],
        instructions: str,
        secret: Optional[str],
    ) -> Dict[str, Any]:
        headers = self._headers(integration, secret)
        task = self._request_json("POST", self._url(integration, "/api/tasks"), headers, {
            "name": name,
            "labels": [{"name": label} for label in labels],
            "bug_tracker": instructions[:2000],
        })
        external_id = str(task.get("id", "")) if isinstance(task, dict) else ""
        if not external_id:
            raise AnnotationExecutionError("CVAT 未返回任务 ID")
        if samples:
            self._upload_cvat_data(integration, external_id, samples, headers)
        return {
            "external_id": external_id,
            "remote_url": self._url(integration, "/tasks/{}".format(external_id)),
            "status": "标注中",
            "item_count": len(samples),
            "annotated_count": 0,
        }

    def _upload_cvat_data(self, integration: Dict[str, Any], external_id: str, samples: List[Dict[str, Any]], headers: Dict[str, str]) -> None:
        boundary = "----cvops{}".format(uuid.uuid4().hex)
        chunks: List[bytes] = []
        for index, sample in enumerate(samples):
            source_path = Path(str(sample.get("path", "")))
            if source_path.is_file():
                content = source_path.read_bytes()
                if sum(len(chunk) for chunk in chunks) + len(content) > 100 * 1024 * 1024:
                    raise AnnotationExecutionError("CVAT 单次上传超过 100MB，请降低样本上限或使用对象存储 URL")
                mime = mimetypes.guess_type(source_path.name)[0] or "application/octet-stream"
                chunks.extend([
                    "--{}\r\n".format(boundary).encode("ascii"),
                    'Content-Disposition: form-data; name="client_files[{}]"; filename="{}"\r\n'.format(index, source_path.name).encode("utf-8"),
                    "Content-Type: {}\r\n\r\n".format(mime).encode("ascii"), content, b"\r\n",
                ])
            else:
                remote = self._sample_url(integration, sample)
                chunks.extend([
                    "--{}\r\n".format(boundary).encode("ascii"),
                    'Content-Disposition: form-data; name="remote_files[{}]"\r\n\r\n'.format(index).encode("ascii"),
                    remote.encode("utf-8"), b"\r\n",
                ])
        chunks.append("--{}--\r\n".format(boundary).encode("ascii"))
        request_headers = dict(headers)
        request_headers["Content-Type"] = "multipart/form-data; boundary={}".format(boundary)
        request = urlrequest.Request(
            self._url(integration, "/api/tasks/{}/data".format(external_id)),
            data=b"".join(chunks), headers=request_headers, method="POST",
        )
        try:
            with urlrequest.urlopen(request, timeout=120) as response:
                response.read()
        except urlerror.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise AnnotationExecutionError("CVAT 上传返回 HTTP {}：{}".format(exc.code, detail or exc.reason)) from exc
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            raise AnnotationExecutionError("CVAT 上传失败：{}".format(exc)) from exc

    def _sync_label_studio(self, integration: Dict[str, Any], external_id: str, secret: Optional[str], import_annotations: bool) -> Dict[str, Any]:
        headers = self._headers(integration, secret)
        project = self._request_json("GET", self._url(integration, "/api/projects/{}".format(external_id)), headers)
        total = int(project.get("task_number", project.get("total_tasks", 0)) or 0)
        annotated = int(project.get("finished_task_number", project.get("num_tasks_with_annotations", 0)) or 0)
        annotations: List[Dict[str, Any]] = []
        if import_annotations and annotated:
            exported = self._request_json("GET", self._url(integration, "/api/projects/{}/export?exportType=JSON".format(external_id)), headers, timeout=60)
            if isinstance(exported, list):
                for task in exported:
                    if not isinstance(task, dict):
                        continue
                    meta = task.get("meta") if isinstance(task.get("meta"), dict) else {}
                    data = task.get("data") if isinstance(task.get("data"), dict) else {}
                    sample_id = str(meta.get("sample_id", data.get("cvops_sample_id", "")))
                    if sample_id and task.get("annotations"):
                        annotations.append({"sample_id": sample_id, "payload": task})
        return {
            "status": "已完成" if total > 0 and annotated >= total else "标注中",
            "item_count": total,
            "annotated_count": annotated,
            "progress": round(annotated / total * 100, 2) if total else 0,
            "annotations": annotations,
        }

    def _sync_cvat(self, integration: Dict[str, Any], external_id: str, sample_ids: List[str], secret: Optional[str], import_annotations: bool) -> Dict[str, Any]:
        headers = self._headers(integration, secret)
        task = self._request_json("GET", self._url(integration, "/api/tasks/{}".format(external_id)), headers)
        size = int(task.get("size", len(sample_ids)) or len(sample_ids))
        jobs_payload = self._request_json("GET", self._url(integration, "/api/jobs?task_id={}".format(external_id)), headers)
        jobs = jobs_payload.get("results", jobs_payload if isinstance(jobs_payload, list) else [])
        jobs = jobs if isinstance(jobs, list) else []
        completed_jobs = sum(1 for job in jobs if isinstance(job, dict) and str(job.get("state", "")).lower() in {"completed", "finished"})
        progress = round(completed_jobs / len(jobs) * 100, 2) if jobs else (100 if str(task.get("state", "")).lower() in {"completed", "finished"} else 0)
        annotations: List[Dict[str, Any]] = []
        if import_annotations and progress >= 100:
            payload = self._request_json("GET", self._url(integration, "/api/tasks/{}/annotations".format(external_id)), headers, timeout=60)
            shapes = payload.get("shapes", []) if isinstance(payload, dict) else []
            by_frame: Dict[int, List[Dict[str, Any]]] = {}
            for shape in shapes if isinstance(shapes, list) else []:
                if isinstance(shape, dict):
                    by_frame.setdefault(int(shape.get("frame", 0)), []).append(shape)
            for frame, frame_shapes in by_frame.items():
                if 0 <= frame < len(sample_ids):
                    annotations.append({"sample_id": sample_ids[frame], "payload": {"shapes": frame_shapes, "source": "cvat"}})
        return {
            "status": "已完成" if progress >= 100 else "标注中",
            "item_count": size,
            "annotated_count": round(size * progress / 100),
            "progress": progress,
            "annotations": annotations,
        }
