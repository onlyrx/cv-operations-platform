from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple


MANAGED_ASSET_CATEGORIES: Tuple[str, ...] = (
    "model_artifacts",
    "dataset_artifacts",
    "training_runs",
    "workflow_artifacts",
    "event_artifacts",
    "evaluation_artifacts",
    "inference_artifacts",
    "captures",
)
MANIFEST_SCHEMA = "cvops.asset-backup.v1"
RESTORE_LINK_SHARD = 800
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *("COM{}".format(index) for index in range(1, 10)),
    *("LPT{}".format(index) for index in range(1, 10)),
}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_repository_target(
    target_root: Path,
    source_root: Path,
    *,
    require_separate_volume: bool,
    create: bool = False,
) -> Dict[str, Any]:
    target = target_root.expanduser().resolve()
    source = source_root.expanduser().resolve()
    if not target.name:
        raise ValueError("资产备份目标不能直接使用磁盘根目录")
    if _is_within(target, source) or _is_within(source, target):
        raise ValueError("资产备份目标不能位于平台数据目录内部或包含平台数据目录")
    source_drive = os.path.splitdrive(str(source))[0].lower()
    target_drive = os.path.splitdrive(str(target))[0].lower()
    separate_volume = bool(source_drive and target_drive and source_drive != target_drive)
    if require_separate_volume and not separate_volume:
        raise ValueError("生产资产备份必须配置到与平台数据不同的磁盘或网络卷")
    if create:
        target.mkdir(parents=True, exist_ok=True)
    if target.exists() and not target.is_dir():
        raise ValueError("资产备份目标不是目录")
    usage_path = target
    while not usage_path.exists() and usage_path != usage_path.parent:
        usage_path = usage_path.parent
    usage = shutil.disk_usage(usage_path)
    return {
        "path": str(target),
        "source_volume": source_drive or str(source.anchor),
        "target_volume": target_drive or str(target.anchor),
        "separate_volume": separate_volume,
        "exists": target.is_dir(),
        "free_bytes": int(usage.free),
        "total_bytes": int(usage.total),
    }


def _safe_logical_path(value: str) -> str:
    logical = PurePosixPath(value.replace("\\", "/"))
    if logical.is_absolute() or not logical.parts or any(part in {"", ".", ".."} for part in logical.parts):
        raise ValueError("资产逻辑路径不安全：{}".format(value))
    for part in logical.parts:
        if any(character in part for character in '<>:"|?*\x00') or part.endswith((" ", ".")):
            raise ValueError("资产逻辑路径包含Windows不支持的字符：{}".format(value))
        if part.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
            raise ValueError("资产逻辑路径包含Windows保留名称：{}".format(value))
    return logical.as_posix()


def _safe_identifier(value: str, label: str) -> str:
    identifier = str(value or "").strip()
    if not IDENTIFIER_PATTERN.fullmatch(identifier):
        raise ValueError("{}不安全".format(label))
    return identifier


def _walk_asset_files(root: Path) -> Iterable[Path]:
    if root.is_file():
        yield root
        return
    for directory, directories, files in os.walk(root, followlinks=False):
        directories[:] = [name for name in directories if not (Path(directory) / name).is_symlink()]
        for filename in files:
            yield Path(directory) / filename


def enumerate_asset_files(sources: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    entries: List[Dict[str, Any]] = []
    skipped_symlinks: List[str] = []
    seen_logical: set[str] = set()
    seen_identity: set[Tuple[int, int, int, int]] = set()
    unique_source_bytes = 0
    for source in sources:
        category = str(source.get("category", "")).strip()
        root = Path(str(source.get("path", ""))).resolve()
        prefix = _safe_logical_path(str(source.get("logical_prefix", category)))
        if not root.exists():
            continue
        for candidate in _walk_asset_files(root):
            if candidate.is_symlink():
                skipped_symlinks.append(str(candidate))
                continue
            try:
                stat = candidate.stat()
            except OSError:
                continue
            relative = candidate.name if root.is_file() else candidate.relative_to(root).as_posix()
            logical_path = _safe_logical_path("{}/{}".format(prefix, relative))
            if logical_path in seen_logical:
                raise ValueError("资产逻辑路径重复：{}".format(logical_path))
            seen_logical.add(logical_path)
            identity = (int(stat.st_dev), int(stat.st_ino), int(stat.st_size), int(stat.st_mtime_ns))
            if identity not in seen_identity:
                seen_identity.add(identity)
                unique_source_bytes += int(stat.st_size)
            entries.append({
                "category": category,
                "logical_path": logical_path,
                "source_path": str(candidate),
                "size_bytes": int(stat.st_size),
                "mtime_ns": int(stat.st_mtime_ns),
                "identity": identity,
                "reference": dict(source.get("reference") or {}),
            })
    entries.sort(key=lambda item: item["logical_path"])
    return {
        "entries": entries,
        "skipped_symlinks": skipped_symlinks,
        "unique_source_bytes": unique_source_bytes,
    }


def _object_path(repository_root: Path, digest: str) -> Path:
    if not SHA256_PATTERN.fullmatch(digest):
        raise ValueError("内容对象SHA-256无效")
    objects_root = (repository_root / "objects" / "sha256").resolve()
    target = (objects_root / digest[:2] / digest).resolve()
    if not _is_within(target, objects_root):
        raise ValueError("内容对象路径不安全")
    return target


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name("{}.{}.partial".format(path.name, uuid.uuid4().hex))
    try:
        with partial.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def create_asset_backup(
    sources: Sequence[Mapping[str, Any]],
    repository_root: Path,
    backup_id: str,
    *,
    missing_sources: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    started = time.perf_counter()
    repository = repository_root.resolve()
    backup_id = _safe_identifier(backup_id, "资产备份ID")
    repository.mkdir(parents=True, exist_ok=True)
    if missing_sources:
        labels = [str(item.get("label") or item.get("path") or "未知资产") for item in missing_sources[:5]]
        raise RuntimeError("存在{}个已引用但缺失的本地资产：{}".format(len(missing_sources), "、".join(labels)))
    inventory = enumerate_asset_files(sources)
    entries = inventory["entries"]
    if not entries:
        raise RuntimeError("没有发现可备份的业务资产")
    free_bytes = int(shutil.disk_usage(repository).free)
    required_free = max(512 * 1024 * 1024, int(inventory["unique_source_bytes"] * 1.2))
    if free_bytes < required_free:
        raise RuntimeError("备份目标空间不足，至少需要预留{}字节".format(required_free))

    identity_cache: Dict[Tuple[int, int, int, int], str] = {}
    verified_objects: set[str] = set()
    new_objects = 0
    new_bytes = 0
    reused_objects: set[str] = set()
    manifest_entries: List[Dict[str, Any]] = []
    category_summary: Dict[str, Dict[str, int]] = defaultdict(lambda: {"file_count": 0, "logical_bytes": 0})

    for item in entries:
        identity = item["identity"]
        digest = identity_cache.get(identity)
        source_path = Path(item["source_path"])
        if digest is None:
            digest = file_sha256(source_path)
            current_stat = source_path.stat()
            if int(current_stat.st_size) != int(item["size_bytes"]) or int(current_stat.st_mtime_ns) != int(item["mtime_ns"]):
                raise RuntimeError("资产读取期间发生变化，请重试：{}".format(item["logical_path"]))
            identity_cache[identity] = digest
            object_path = _object_path(repository, digest)
            object_path.parent.mkdir(parents=True, exist_ok=True)
            if object_path.is_file():
                if object_path.stat().st_size != item["size_bytes"]:
                    raise RuntimeError("对象库文件大小与哈希命名不一致：{}".format(digest))
                if digest not in verified_objects and file_sha256(object_path) != digest:
                    raise RuntimeError("对象库已有内容校验失败：{}".format(digest))
                verified_objects.add(digest)
                reused_objects.add(digest)
            else:
                partial = object_path.with_name("{}.{}.partial".format(digest, uuid.uuid4().hex))
                try:
                    shutil.copy2(source_path, partial)
                    if file_sha256(partial) != digest:
                        raise RuntimeError("资产复制后哈希不一致：{}".format(item["logical_path"]))
                    os.replace(partial, object_path)
                finally:
                    partial.unlink(missing_ok=True)
                new_objects += 1
                new_bytes += int(item["size_bytes"])
                verified_objects.add(digest)
        category = str(item["category"])
        category_summary[category]["file_count"] += 1
        category_summary[category]["logical_bytes"] += int(item["size_bytes"])
        manifest_entries.append({
            "category": category,
            "logical_path": item["logical_path"],
            "source_path": item["source_path"],
            "size_bytes": int(item["size_bytes"]),
            "mtime_ns": int(item["mtime_ns"]),
            "sha256": digest,
            "reference": item["reference"],
        })

    snapshot_dir = repository / "snapshots" / backup_id
    if snapshot_dir.exists():
        raise RuntimeError("资产备份快照已存在")
    manifest_path = snapshot_dir / "manifest.json"
    created_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    logical_bytes = sum(int(item["size_bytes"]) for item in manifest_entries)
    unique_digests = {str(item["sha256"]) for item in manifest_entries}
    stored_bytes = sum(_object_path(repository, digest).stat().st_size for digest in unique_digests)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "backup_id": backup_id,
        "created_at": created_at,
        "file_count": len(manifest_entries),
        "logical_bytes": logical_bytes,
        "unique_objects": len(unique_digests),
        "stored_bytes": stored_bytes,
        "categories": dict(sorted(category_summary.items())),
        "skipped_symlinks": inventory["skipped_symlinks"],
        "entries": manifest_entries,
    }
    _atomic_json(manifest_path, manifest)
    return {
        "manifest_path": manifest_path.relative_to(repository).as_posix(),
        "manifest_sha256": file_sha256(manifest_path),
        "file_count": len(manifest_entries),
        "logical_bytes": logical_bytes,
        "unique_objects": len(unique_digests),
        "stored_bytes": stored_bytes,
        "new_objects": new_objects,
        "new_bytes": new_bytes,
        "reused_objects": len(reused_objects),
        "categories": dict(sorted(category_summary.items())),
        "skipped_symlinks": inventory["skipped_symlinks"],
        "repository_root": str(repository),
        "duration_ms": max(1, round((time.perf_counter() - started) * 1000)),
    }


def load_asset_manifest(repository_root: Path, backup_id: str) -> Tuple[Path, Dict[str, Any]]:
    repository = repository_root.resolve()
    backup_id = _safe_identifier(backup_id, "资产备份ID")
    manifest_path = (repository / "snapshots" / backup_id / "manifest.json").resolve()
    snapshots_root = (repository / "snapshots").resolve()
    if not _is_within(manifest_path, snapshots_root) or not manifest_path.is_file():
        raise FileNotFoundError("资产备份清单不存在")
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if payload.get("schema") != MANIFEST_SCHEMA or payload.get("backup_id") != backup_id:
        raise RuntimeError("资产备份清单格式或快照ID不匹配")
    return manifest_path, payload


def verify_asset_backup(repository_root: Path, backup_id: str, expected_manifest_sha256: str = "") -> Dict[str, Any]:
    started = time.perf_counter()
    repository = repository_root.resolve()
    manifest_path, manifest = load_asset_manifest(repository, backup_id)
    actual_manifest_sha256 = file_sha256(manifest_path)
    if expected_manifest_sha256 and actual_manifest_sha256 != expected_manifest_sha256:
        raise RuntimeError("资产备份清单哈希与创建记录不一致")
    entries = list(manifest.get("entries") or [])
    errors: List[Dict[str, str]] = []
    verified_bytes = 0
    digests: Dict[str, int] = {}
    logical_paths: set[str] = set()
    calculated_logical_bytes = 0
    category_summary: Dict[str, Dict[str, int]] = defaultdict(lambda: {"file_count": 0, "logical_bytes": 0})
    for item in entries:
        if not isinstance(item, dict):
            errors.append({"path": "manifest", "reason": "清单条目不是对象"})
            continue
        logical_path = _safe_logical_path(str(item.get("logical_path", "")))
        digest = str(item.get("sha256", ""))
        size_bytes = int(item.get("size_bytes", 0) or 0)
        category = str(item.get("category", "")).strip()
        if logical_path in logical_paths:
            errors.append({"path": logical_path, "reason": "清单逻辑路径重复"})
            continue
        logical_paths.add(logical_path)
        if size_bytes < 0:
            errors.append({"path": logical_path, "reason": "清单文件大小无效"})
            continue
        if not SHA256_PATTERN.fullmatch(digest):
            errors.append({"path": logical_path, "reason": "清单SHA-256无效"})
            continue
        if digest in digests and digests[digest] != size_bytes:
            errors.append({"path": logical_path, "reason": "同一内容对象存在不同文件大小"})
            continue
        digests[digest] = size_bytes
        calculated_logical_bytes += size_bytes
        category_summary[category]["file_count"] += 1
        category_summary[category]["logical_bytes"] += size_bytes
    calculated_categories = dict(sorted(category_summary.items()))
    summary_checks = (
        (int(manifest.get("file_count", -1) or 0) == len(entries), "清单文件总数不一致"),
        (int(manifest.get("logical_bytes", -1) or 0) == calculated_logical_bytes, "清单逻辑容量不一致"),
        (int(manifest.get("unique_objects", -1) or 0) == len(digests), "清单唯一对象数不一致"),
        ((manifest.get("categories") or {}) == calculated_categories, "清单分类汇总不一致"),
    )
    errors.extend({"path": "manifest", "reason": reason} for passed, reason in summary_checks if not passed)
    for digest, expected_size in digests.items():
        object_path = _object_path(repository, digest)
        if not object_path.is_file():
            errors.append({"path": digest, "reason": "内容对象缺失"})
            continue
        if object_path.stat().st_size != expected_size:
            errors.append({"path": digest, "reason": "内容对象大小不一致"})
            continue
        if file_sha256(object_path) != digest:
            errors.append({"path": digest, "reason": "内容对象哈希不一致"})
            continue
        verified_bytes += expected_size
    if int(manifest.get("stored_bytes", -1) or 0) != verified_bytes:
        errors.append({"path": "manifest", "reason": "清单实际存储容量不一致"})
    if errors:
        raise RuntimeError("资产备份校验失败：{}".format(json.dumps(errors[:10], ensure_ascii=False)))
    return {
        "manifest_path": manifest_path.relative_to(repository).as_posix(),
        "manifest_sha256": actual_manifest_sha256,
        "file_count": len(entries),
        "logical_bytes": int(manifest.get("logical_bytes", 0) or 0),
        "unique_objects": len(digests),
        "stored_bytes": verified_bytes,
        "categories": manifest.get("categories") or {},
        "integrity_check": "ok",
        "duration_ms": max(1, round((time.perf_counter() - started) * 1000)),
    }


def restore_asset_backup_drill(
    repository_root: Path,
    backup_id: str,
    drill_id: str,
    expected_manifest_sha256: str = "",
) -> Dict[str, Any]:
    started = time.perf_counter()
    repository = repository_root.resolve()
    drill_id = _safe_identifier(drill_id, "恢复演练ID")
    verified = verify_asset_backup(repository, backup_id, expected_manifest_sha256)
    _, manifest = load_asset_manifest(repository, backup_id)
    entries = list(manifest.get("entries") or [])
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in entries:
        item["logical_path"] = _safe_logical_path(str(item.get("logical_path", "")))
        groups[str(item.get("sha256", ""))].append(item)
    drill_root = (repository / ".drills" / drill_id).resolve()
    if not _is_within(drill_root, (repository / ".drills").resolve()):
        raise RuntimeError("隔离恢复目录不安全")
    if drill_root.exists():
        shutil.rmtree(drill_root, ignore_errors=False)
    copied_shards = 0
    result: Dict[str, Any]
    try:
        for digest, digest_entries in groups.items():
            object_path = _object_path(repository, digest)
            for offset in range(0, len(digest_entries), RESTORE_LINK_SHARD):
                chunk = digest_entries[offset:offset + RESTORE_LINK_SHARD]
                link_source: Path | None = None
                for index, item in enumerate(chunk):
                    destination = drill_root.joinpath(*PurePosixPath(item["logical_path"]).parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if index == 0:
                        shutil.copy2(object_path, destination)
                        link_source = destination
                        copied_shards += 1
                    else:
                        if link_source is None:
                            raise RuntimeError("隔离恢复分片未建立独立副本")
                        os.link(link_source, destination)
        restored_identities: Dict[Tuple[int, int], str] = {}
        restored_files = 0
        restored_logical_bytes = 0
        for item in entries:
            destination = drill_root.joinpath(*PurePosixPath(item["logical_path"]).parts)
            if not destination.is_file() or destination.stat().st_size != int(item["size_bytes"]):
                raise RuntimeError("隔离恢复文件缺失或大小不一致：{}".format(item["logical_path"]))
            stat = destination.stat()
            identity = (int(stat.st_dev), int(stat.st_ino))
            digest = str(item["sha256"])
            if identity not in restored_identities:
                if file_sha256(destination) != digest:
                    raise RuntimeError("隔离恢复文件哈希不一致：{}".format(item["logical_path"]))
                restored_identities[identity] = digest
            elif restored_identities[identity] != digest:
                raise RuntimeError("隔离恢复硬链接映射不一致")
            restored_files += 1
            restored_logical_bytes += int(item["size_bytes"])
        if restored_files != int(verified["file_count"]) or restored_logical_bytes != int(verified["logical_bytes"]):
            raise RuntimeError("隔离恢复文件总数或逻辑字节数与清单不一致")
        result = {
            **verified,
            "restored_files": restored_files,
            "restored_logical_bytes": restored_logical_bytes,
            "restored_physical_groups": len(restored_identities),
            "copied_link_shards": copied_shards,
            "isolated": True,
            "source_assets_untouched": True,
            "drill_cleaned": False,
        }
    except Exception:
        shutil.rmtree(drill_root, ignore_errors=True)
        raise
    if drill_root.exists():
        shutil.rmtree(drill_root, ignore_errors=False)
    if drill_root.exists():
        raise RuntimeError("隔离恢复临时目录清理失败")
    result["drill_cleaned"] = True
    result["duration_ms"] = max(1, round((time.perf_counter() - started) * 1000))
    return result


def delete_asset_snapshot(repository_root: Path, backup_id: str) -> Dict[str, Any]:
    repository = repository_root.resolve()
    backup_id = _safe_identifier(backup_id, "资产备份ID")
    snapshot_dir = (repository / "snapshots" / backup_id).resolve()
    if not _is_within(snapshot_dir, (repository / "snapshots").resolve()):
        raise ValueError("资产快照目录不安全")
    existed = snapshot_dir.is_dir()
    if existed:
        shutil.rmtree(snapshot_dir, ignore_errors=False)
    return {"deleted": existed, "objects_retained": True, "evidence_retained": True}
