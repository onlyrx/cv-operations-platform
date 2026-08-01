import json
import shutil
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from .dataset_import import (
    cleanup_archive_preview,
    create_archive_preview,
    load_archive_preview,
    prepare_archive_confirmation,
)
from .db import audit, connection, now_iso, parse_json_fields
from .schemas import DatasetArchiveImportConfirm
from .storage_governance import StorageGuardError, assert_write_allowed


def _project_id(request: Request) -> str:
    return str(request.state.project["id"])


def _dataset_row(conn: Any, dataset_id: str, selected_project_id: str) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM datasets WHERE id = ? AND project_id = ?",
        (dataset_id, selected_project_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="数据集不存在或不属于当前空间")
    return dict(row)


def _parse_dataset(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["labels_json", "lineage_json"])
    row["labels"] = row.pop("labels_json", {}) or {}
    row["lineage"] = row.pop("lineage_json", {}) or {}
    return row


def _parse_version(row: Dict[str, Any]) -> Dict[str, Any]:
    parse_json_fields(row, ["manifest_json", "lineage_json", "quality_report_json"])
    row["manifest"] = row.pop("manifest_json", {}) or {}
    row["lineage"] = row.pop("lineage_json", {}) or {}
    row["quality_report"] = row.pop("quality_report_json", {}) or {}
    row["locked"] = bool(row.get("locked"))
    return row


def _guard_storage(request: Request) -> None:
    try:
        assert_write_allowed(
            Path(request.app.state.storage_root),
            "dataset_import",
            test_mode=bool(request.app.state.allow_test_identity),
        )
    except StorageGuardError as reason:
        raise HTTPException(status_code=507, detail=str(reason))


def register_dataset_import_routes(api: FastAPI) -> None:
    @api.post("/api/datasets/{dataset_id}/import-archive/preview")
    async def preview_dataset_archive(
        dataset_id: str,
        request: Request,
        file: UploadFile = File(...),
    ) -> Dict[str, Any]:
        _guard_storage(request)
        selected_project_id = _project_id(request)
        with connection(Path(request.app.state.db_path)) as conn:
            current = _dataset_row(conn, dataset_id, selected_project_id)
        labels = json.loads(current.get("labels_json") or "{}")
        existing_class_names = list(labels.keys()) if isinstance(labels, dict) else []
        return await create_archive_preview(
            file,
            Path(request.app.state.storage_root),
            dataset_id,
            selected_project_id,
            str(request.state.user["id"]),
            int(current["version"]),
            existing_class_names,
        )

    @api.get("/api/datasets/{dataset_id}/import-archive/previews/{token}/{filename}")
    def get_dataset_archive_preview(
        dataset_id: str,
        token: str,
        filename: str,
        request: Request,
    ) -> FileResponse:
        preview_root, metadata = load_archive_preview(Path(request.app.state.storage_root), token)
        if (
            metadata.get("dataset_id") != dataset_id
            or metadata.get("project_id") != _project_id(request)
            or metadata.get("user_id") != str(request.state.user["id"])
        ):
            raise HTTPException(status_code=403, detail="无权查看该导入预览")
        safe_name = Path(filename).name
        if safe_name != filename or not safe_name.lower().endswith(".jpg"):
            raise HTTPException(status_code=404, detail="预览图片不存在")
        target = preview_root / "previews" / safe_name
        if not target.is_file():
            raise HTTPException(status_code=404, detail="预览图片不存在")
        return FileResponse(str(target), media_type="image/jpeg", filename=safe_name)

    @api.post("/api/datasets/{dataset_id}/import-archive/confirm")
    def confirm_dataset_archive(
        dataset_id: str,
        payload: DatasetArchiveImportConfirm,
        request: Request,
    ) -> Dict[str, Any]:
        if not payload.confirmed:
            raise HTTPException(status_code=422, detail="请先确认类别ID与名称映射")
        _guard_storage(request)
        selected_project_id = _project_id(request)
        db_path = Path(request.app.state.db_path)
        storage_root = Path(request.app.state.storage_root)
        with connection(db_path) as conn:
            current = _dataset_row(conn, dataset_id, selected_project_id)
        labels_payload = json.loads(current.get("labels_json") or "{}")
        existing_labels = labels_payload if isinstance(labels_payload, dict) else {}
        prepared = prepare_archive_confirmation(
            storage_root,
            payload.preview_token,
            dataset_id,
            selected_project_id,
            str(request.state.user["id"]),
            int(current["version"]),
            {str(key): int(value) for key, value in existing_labels.items()},
            payload.class_names,
        )
        metadata = prepared["metadata"]
        sample_records = prepared["sample_records"]
        next_version = int(prepared["next_version"])
        sample_count = len(sample_records)
        total_samples = int(current["sample_count"]) + sample_count
        class_map = {str(index): value for index, value in enumerate(prepared["class_names"])}
        lineage = {
            "parent_version": int(current["version"]),
            "source": metadata["source_filename"],
            "source_sha256": metadata["archive_sha256"],
            "archive_bytes": int(metadata["archive_bytes"]),
            "images": int(metadata["images"]),
            "videos": int(metadata["videos"]),
            "labels": int(metadata["labels"]),
            "class_map": class_map,
            "class_map_source": metadata.get("class_map_source", "user_confirmation"),
            "confirmed_by": request.state.user["name"],
            "confirmed_at": now_iso(),
            "preview_token": payload.preview_token,
        }
        manifest = {
            "format": "ZIP",
            "images": int(metadata["images"]),
            "videos": int(metadata["videos"]),
            "labels": int(metadata["labels"]),
            "added_samples": sample_count,
            "total_samples": total_samples,
            "sha256_tracked": True,
            "source_sha256": metadata["archive_sha256"],
            "class_map": class_map,
            "class_counts": metadata.get("yolo_class_counts", {}),
            "class_map_confirmed": True,
        }
        try:
            with connection(db_path) as conn:
                latest = _dataset_row(conn, dataset_id, selected_project_id)
                if int(latest["version"]) != int(current["version"]):
                    raise HTTPException(status_code=409, detail="数据集版本已变化，请重新预检后导入")
                timestamp = now_iso()
                conn.execute(
                    "UPDATE datasets SET version = ?, sample_count = ?, status = '待质检', labels_json = ?, lineage_json = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                    (
                        next_version,
                        total_samples,
                        json.dumps(prepared["updated_labels"], ensure_ascii=False),
                        json.dumps(lineage, ensure_ascii=False),
                        timestamp,
                        dataset_id,
                        selected_project_id,
                    ),
                )
                conn.execute(
                    """INSERT INTO dataset_versions
                       (dataset_id,project_id,version,status,sample_count,quality_score,artifact_uri,manifest_json,lineage_json,quality_report_json,locked,created_by,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        dataset_id,
                        selected_project_id,
                        next_version,
                        "待质检",
                        total_samples,
                        current["quality_score"],
                        "dataset://{}/v{}".format(dataset_id, next_version),
                        json.dumps(manifest, ensure_ascii=False),
                        json.dumps(lineage, ensure_ascii=False),
                        "{}",
                        1,
                        request.state.user["name"],
                        timestamp,
                    ),
                )
                conn.executemany(
                    """INSERT INTO dataset_samples
                       (id,project_id,dataset_id,version,media_type,uri,sha256,label_uri,split,source,metadata_json,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    [
                        (
                            entry["id"],
                            selected_project_id,
                            dataset_id,
                            next_version,
                            entry["media_type"],
                            entry["uri"],
                            entry["sha256"],
                            entry["label_uri"],
                            entry["split"],
                            metadata["source_filename"],
                            json.dumps(entry["metadata"], ensure_ascii=False),
                            timestamp,
                        )
                        for entry in sample_records
                    ],
                )
                audit(conn, "import_archive_confirmed", "dataset", dataset_id, lineage)
                dataset = _parse_dataset(_dataset_row(conn, dataset_id, selected_project_id))
                version_row = conn.execute(
                    "SELECT * FROM dataset_versions WHERE dataset_id = ? AND project_id = ? AND version = ?",
                    (dataset_id, selected_project_id, next_version),
                ).fetchone()
                version = _parse_version(dict(version_row))
        except Exception:
            shutil.rmtree(prepared["target_root"], ignore_errors=True)
            raise
        cleanup_archive_preview(prepared["preview_root"])
        return {"dataset": dataset, "version": version, "imported": lineage}
