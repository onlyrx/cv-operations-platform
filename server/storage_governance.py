from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple


GIB = 1024 ** 3

DEFAULT_STORAGE_POLICY: Dict[str, Any] = {
    "warning_free_percent": 10.0,
    "warning_free_gb": 20.0,
    "severe_free_percent": 5.0,
    "severe_free_gb": 10.0,
    "critical_free_percent": 2.0,
    "critical_free_gb": 5.0,
    "retention_days": 30,
    "orphan_grace_hours": 24,
    "enforce_write_guard": True,
}

MANAGED_CATEGORIES: Dict[str, str] = {
    "workflow_artifacts": "workflow_artifacts",
    "event_artifacts": "event_artifacts",
    "captures": "captures",
    "inference_artifacts": "inference_artifacts",
    "evaluation_artifacts": "evaluation_artifacts",
    "training_runs": "training_runs",
    "model_artifacts": "model_artifacts",
    "dataset_artifacts": "dataset_artifacts",
    "uploads": "uploads",
}

REPORT_ONLY_CATEGORIES: Dict[str, str] = {
    "wvp_runtime": "wvp-runtime",
}

LARGE_WRITE_OPERATIONS = {
    "capture_upload",
    "dataset_import",
    "evaluation",
    "model_upload",
    "training",
}


class StorageGuardError(RuntimeError):
    def __init__(self, operation: str, snapshot: Mapping[str, Any]) -> None:
        self.operation = operation
        self.snapshot = dict(snapshot)
        super().__init__(
            "存储空间已进入{}状态，已阻止{}；当前剩余 {:.2f} GB（{:.2f}%）".format(
                snapshot.get("state", "unknown"),
                operation,
                float(snapshot.get("free_gb", 0.0)),
                float(snapshot.get("free_percent", 0.0)),
            )
        )


def normalize_policy(policy: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    result = dict(DEFAULT_STORAGE_POLICY)
    if policy:
        for key in result:
            if key in policy:
                result[key] = policy[key]
    for key in [
        "warning_free_percent",
        "warning_free_gb",
        "severe_free_percent",
        "severe_free_gb",
        "critical_free_percent",
        "critical_free_gb",
    ]:
        result[key] = max(0.0, float(result[key]))
    result["retention_days"] = max(1, min(3650, int(result["retention_days"])))
    result["orphan_grace_hours"] = max(1, min(720, int(result["orphan_grace_hours"])))
    result["enforce_write_guard"] = bool(result["enforce_write_guard"])
    return result


def storage_snapshot(
    storage_root: Path,
    policy: Optional[Mapping[str, Any]] = None,
    disk_usage_func: Callable[[Path], Any] = shutil.disk_usage,
) -> Dict[str, Any]:
    normalized = normalize_policy(policy)
    usage = disk_usage_func(storage_root)
    total = int(usage.total)
    used = int(usage.used)
    free = int(usage.free)
    free_percent = free / total * 100 if total else 0.0
    free_gb = free / GIB

    state = "healthy"
    if free_percent <= normalized["warning_free_percent"] or free_gb <= normalized["warning_free_gb"]:
        state = "warning"
    if free_percent <= normalized["severe_free_percent"] or free_gb <= normalized["severe_free_gb"]:
        state = "severe"
    if free_percent <= normalized["critical_free_percent"] or free_gb <= normalized["critical_free_gb"]:
        state = "critical"

    return {
        "state": state,
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "total_gb": round(total / GIB, 2),
        "used_gb": round(used / GIB, 2),
        "free_gb": round(free_gb, 2),
        "free_percent": round(free_percent, 2),
        "write_guard_enabled": normalized["enforce_write_guard"],
        "large_writes_allowed": not normalized["enforce_write_guard"] or state not in {"severe", "critical"},
        "nonessential_writes_allowed": not normalized["enforce_write_guard"] or state != "critical",
        "policy": normalized,
    }


def assert_write_allowed(
    storage_root: Path,
    operation: str,
    policy: Optional[Mapping[str, Any]] = None,
    *,
    essential: bool = False,
    test_mode: bool = False,
    disk_usage_func: Callable[[Path], Any] = shutil.disk_usage,
) -> Dict[str, Any]:
    snapshot = storage_snapshot(storage_root, policy, disk_usage_func)
    if test_mode or not snapshot["write_guard_enabled"]:
        return snapshot
    if snapshot["state"] == "critical" and not essential:
        raise StorageGuardError(operation, snapshot)
    if snapshot["state"] == "severe" and operation in LARGE_WRITE_OPERATIONS:
        raise StorageGuardError(operation, snapshot)
    return snapshot


def _directory_stats(path: Path) -> Dict[str, Any]:
    total_bytes = 0
    file_count = 0
    latest_mtime = 0.0
    oldest_mtime: Optional[float] = None
    seen_hardlinks: Set[Tuple[int, int]] = set()
    if path.is_file():
        stat = path.stat()
        return {
            "bytes": int(stat.st_size),
            "file_count": 1,
            "latest_mtime": float(stat.st_mtime),
            "oldest_mtime": float(stat.st_mtime),
        }
    if not path.exists():
        return {"bytes": 0, "file_count": 0, "latest_mtime": 0.0, "oldest_mtime": 0.0}
    for root, directories, files in os.walk(path, followlinks=False):
        directories[:] = [name for name in directories if not (Path(root) / name).is_symlink()]
        for name in files:
            candidate = Path(root) / name
            try:
                if candidate.is_symlink():
                    continue
                stat = candidate.stat()
            except OSError:
                continue
            file_count += 1
            hardlink_key = (int(stat.st_dev), int(stat.st_ino))
            if not (stat.st_nlink > 1 and stat.st_ino and hardlink_key in seen_hardlinks):
                total_bytes += int(stat.st_size)
                if stat.st_nlink > 1 and stat.st_ino:
                    seen_hardlinks.add(hardlink_key)
            latest_mtime = max(latest_mtime, float(stat.st_mtime))
            oldest_mtime = float(stat.st_mtime) if oldest_mtime is None else min(oldest_mtime, float(stat.st_mtime))
    return {
        "bytes": total_bytes,
        "file_count": file_count,
        "latest_mtime": latest_mtime,
        "oldest_mtime": oldest_mtime or 0.0,
    }


def collect_storage_overview(storage_root: Path, policy: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    snapshot = storage_snapshot(storage_root, policy)
    categories: List[Dict[str, Any]] = []
    for key, relative in {**MANAGED_CATEGORIES, **REPORT_ONLY_CATEGORIES}.items():
        root = storage_root / relative
        stats = _directory_stats(root)
        categories.append({
            "category": key,
            "path": str(root),
            "bytes": stats["bytes"],
            "size_gb": round(stats["bytes"] / GIB, 3),
            "file_count": stats["file_count"],
            "managed_cleanup": key in MANAGED_CATEGORIES,
        })
    snapshot["categories"] = sorted(categories, key=lambda item: item["bytes"], reverse=True)
    snapshot["managed_bytes"] = sum(item["bytes"] for item in categories)
    snapshot["scanned_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return snapshot


class StorageMonitor:
    def __init__(self, storage_root: Path, interval_seconds: int = 60) -> None:
        self.storage_root = storage_root
        self.interval_seconds = max(10, int(interval_seconds))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._policy: Dict[str, Any] = normalize_policy()
        self._categories: List[Dict[str, Any]] = []
        self._managed_bytes = 0
        self._scanned_at = ""
        self._scan_status = "pending"
        self._scan_error = ""

    def start(self, policy: Optional[Mapping[str, Any]] = None) -> None:
        with self._lock:
            self._policy = normalize_policy(policy)
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="storage-monitor", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread:
            thread.join(timeout=2)

    def update_policy(self, policy: Optional[Mapping[str, Any]]) -> None:
        with self._lock:
            self._policy = normalize_policy(policy)

    def snapshot(self, policy: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        if policy is not None:
            self.update_policy(policy)
        with self._lock:
            current_policy = dict(self._policy)
            cached = {
                "categories": [dict(item) for item in self._categories],
                "managed_bytes": self._managed_bytes,
                "scanned_at": self._scanned_at,
                "scan_status": self._scan_status,
                "scan_error": self._scan_error,
            }
        return {**storage_snapshot(self.storage_root, current_policy), **cached}

    def refresh(self, policy: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        if policy is not None:
            self.update_policy(policy)
        self._scan_once()
        return self.snapshot()

    def _scan_once(self) -> None:
        with self._lock:
            policy = dict(self._policy)
            self._scan_status = "scanning"
            self._scan_error = ""
        try:
            overview = collect_storage_overview(self.storage_root, policy)
            with self._lock:
                self._categories = overview["categories"]
                self._managed_bytes = int(overview["managed_bytes"])
                self._scanned_at = str(overview["scanned_at"])
                self._scan_status = "ready"
        except Exception as exc:
            with self._lock:
                self._scan_status = "failed"
                self._scan_error = str(exc)[:500]

    def _run(self) -> None:
        while not self._stop.is_set():
            self._scan_once()
            if self._stop.wait(self.interval_seconds):
                break


def _query_ids(conn: sqlite3.Connection, sql: str) -> Set[str]:
    try:
        return {str(row[0]) for row in conn.execute(sql).fetchall() if row[0] is not None}
    except sqlite3.OperationalError:
        return set()


def _referenced_ids(conn: sqlite3.Connection) -> Dict[str, Set[str]]:
    references = {
        "workflow_artifacts": _query_ids(conn, "SELECT id FROM workflow_runs"),
        "event_artifacts": _query_ids(conn, "SELECT id FROM events"),
        "captures": _query_ids(conn, "SELECT id FROM capture_runs"),
        "inference_artifacts": _query_ids(conn, "SELECT id FROM model_inference_runs"),
        "evaluation_artifacts": _query_ids(conn, "SELECT id FROM evaluations"),
        "training_runs": _query_ids(conn, "SELECT id FROM training_jobs"),
        "model_artifacts": _query_ids(conn, "SELECT id FROM models WHERE deleted_at IS NULL"),
        "dataset_artifacts": _query_ids(conn, "SELECT id FROM datasets"),
        "uploads": set(),
    }
    references["uploads"].update(_query_ids(conn, "SELECT id FROM capture_runs"))
    return references


def _entry_reference_key(category: str, entry: Path) -> str:
    if category == "uploads":
        return entry.name.split(".", 1)[0]
    return entry.name


def _canonical_hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _workflow_artifact_files(artifact_root: Path, minimum_size_bytes: int) -> List[Dict[str, Any]]:
    files: List[Dict[str, Any]] = []
    if not artifact_root.exists():
        return files
    for root, directories, names in os.walk(artifact_root, followlinks=False):
        directories[:] = sorted(name for name in directories if not name.startswith(".") and not (Path(root) / name).is_symlink())
        for name in sorted(names):
            if name.startswith(".") or Path(name).suffix.lower() not in {".jpg", ".jpeg"}:
                continue
            candidate = Path(root) / name
            try:
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                stat = candidate.stat()
            except OSError:
                continue
            if int(stat.st_size) < minimum_size_bytes:
                continue
            files.append({
                "path": candidate,
                "bytes": int(stat.st_size),
                "inode": (int(stat.st_dev), int(stat.st_ino)),
                "link_count": int(stat.st_nlink),
                "modified": float(stat.st_mtime),
            })
    return files


def build_workflow_dedup_plan(
    storage_root: Path,
    *,
    minimum_size_bytes: int = 1024,
    max_links_per_inode: int = 900,
) -> Dict[str, Any]:
    root = storage_root.resolve()
    artifact_root = (root / "workflow_artifacts").resolve()
    try:
        artifact_root.relative_to(root)
    except ValueError as exc:
        raise ValueError("工作流证据路径越界") from exc
    normalized_minimum = max(1, min(100 * 1024 * 1024, int(minimum_size_bytes)))
    normalized_max_links = max(2, min(1000, int(max_links_per_inode)))
    files = _workflow_artifact_files(artifact_root, normalized_minimum)
    size_groups: Dict[int, List[Dict[str, Any]]] = {}
    for item in files:
        size_groups.setdefault(int(item["bytes"]), []).append(item)

    content_groups: Dict[Tuple[int, str], List[Dict[str, Any]]] = {}
    hashed_file_count = 0
    hashed_bytes = 0
    for size, members in size_groups.items():
        if len(members) < 2:
            continue
        for item in members:
            digest = _file_sha256(item["path"])
            hashed_file_count += 1
            hashed_bytes += size
            content_groups.setdefault((size, digest), []).append(item)

    plan_items: List[Dict[str, Any]] = []
    duplicate_group_count = 0
    already_linked_files = 0
    for (size, digest), members in sorted(content_groups.items(), key=lambda entry: (entry[0][0], entry[0][1])):
        inode_groups: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
        for item in members:
            inode_groups.setdefault(item["inode"], []).append(item)
        if len(inode_groups) < 2:
            already_linked_files += max(0, len(members) - 1)
            continue
        ordered_inodes = sorted(
            inode_groups.items(),
            key=lambda entry: (-len(entry[1]), min(str(item["path"]) for item in entry[1])),
        )
        eligible_inodes = []
        for inode, inode_members in ordered_inodes:
            paths = sorted(item["path"] for item in inode_members)
            source_link_count = max(int(item["link_count"]) for item in inode_members)
            if not inode[1] or source_link_count != len(paths) or source_link_count > normalized_max_links:
                continue
            eligible_inodes.append((inode, inode_members, paths, source_link_count))

        duplicate_items = []
        shard_index = 0
        while shard_index < len(eligible_inodes):
            _, canonical_members, _, canonical_link_count = eligible_inodes[shard_index]
            canonical_path = min(item["path"] for item in canonical_members)
            already_linked_files += max(0, len(canonical_members) - 1)
            remaining_links = normalized_max_links - canonical_link_count
            shard_index += 1
            while shard_index < len(eligible_inodes):
                inode, duplicate_members, paths, source_link_count = eligible_inodes[shard_index]
                if source_link_count > remaining_links:
                    break
                duplicate_items.append({
                    "canonical_path": canonical_path.relative_to(root).as_posix(),
                    "duplicate_paths": [path.relative_to(root).as_posix() for path in paths],
                    "bytes": size,
                    "logical_file_count": len(paths),
                    "sha256": digest,
                    "source_device": inode[0],
                    "source_inode": inode[1],
                    "source_link_count": source_link_count,
                    "last_modified": datetime.fromtimestamp(max(item["modified"] for item in duplicate_members), tz=timezone.utc).astimezone().isoformat(timespec="seconds"),
                })
                already_linked_files += max(0, len(duplicate_members) - 1)
                remaining_links -= source_link_count
                shard_index += 1
        if duplicate_items:
            duplicate_group_count += 1
            plan_items.extend(duplicate_items)

    plan_items.sort(key=lambda item: (-int(item["bytes"]), item["duplicate_paths"][0]))
    policy = {
        "category": "workflow_artifacts",
        "minimum_size_bytes": normalized_minimum,
        "algorithm": "sha256+hardlink",
        "max_links_per_inode": normalized_max_links,
    }
    hash_payload = {
        "policy": policy,
        "items": [
            {key: item[key] for key in ["canonical_path", "duplicate_paths", "bytes", "sha256", "source_device", "source_inode", "source_link_count"]}
            for item in plan_items
        ],
    }
    return {
        "policy": policy,
        "items": plan_items,
        "candidate_count": len(plan_items),
        "candidate_file_count": sum(int(item["logical_file_count"]) for item in plan_items),
        "candidate_bytes": sum(int(item["bytes"]) for item in plan_items),
        "duplicate_group_count": duplicate_group_count,
        "already_linked_files": already_linked_files,
        "scanned_file_count": len(files),
        "scanned_bytes": sum(int(item["bytes"]) for item in files),
        "hashed_file_count": hashed_file_count,
        "hashed_bytes": hashed_bytes,
        "plan_hash": _canonical_hash(hash_payload),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def _dedup_target(storage_root: Path, relative_path: str) -> Path:
    root = storage_root.resolve()
    artifact_root = (root / "workflow_artifacts").resolve()
    target = (root / Path(relative_path)).resolve()
    try:
        target.relative_to(artifact_root)
    except ValueError as exc:
        raise ValueError("去重路径不属于工作流证据目录") from exc
    return target


def execute_workflow_dedup_plan(storage_root: Path, plan: Mapping[str, Any], expected_hash: str) -> Dict[str, Any]:
    if not expected_hash or expected_hash != plan.get("plan_hash"):
        raise ValueError("去重计划哈希不匹配，请重新生成预演")
    policy = plan.get("policy", {})
    configured_max_links = int(policy.get("max_links_per_inode", 900)) if isinstance(policy, Mapping) else 900
    max_links_per_inode = max(2, min(1000, configured_max_links))
    canonical_digest_cache: Dict[Tuple[int, int, int, int], str] = {}
    deduplicated_objects = 0
    deduplicated_files = 0
    released_bytes = 0
    skipped: List[Dict[str, str]] = []
    for raw_item in plan.get("items", []):
        if not isinstance(raw_item, Mapping):
            continue
        canonical_relative = str(raw_item.get("canonical_path", ""))
        duplicate_relatives = [str(value) for value in raw_item.get("duplicate_paths", []) if str(value)]
        expected_size = int(raw_item.get("bytes", -1))
        expected_digest = str(raw_item.get("sha256", ""))
        label = duplicate_relatives[0] if duplicate_relatives else canonical_relative
        backup: Optional[Path] = None
        replaced: List[Path] = []
        temporary_paths: List[Path] = []
        try:
            canonical = _dedup_target(storage_root, canonical_relative)
            duplicates = [_dedup_target(storage_root, relative) for relative in duplicate_relatives]
            if not canonical.is_file() or canonical.is_symlink() or not duplicates:
                raise ValueError("基准文件或重复文件不存在")
            canonical_stat = canonical.stat()
            canonical_identity = (
                int(canonical_stat.st_dev), int(canonical_stat.st_ino), int(canonical_stat.st_size),
                int(canonical_stat.st_mtime_ns),
            )
            canonical_digest = canonical_digest_cache.get(canonical_identity)
            if canonical_digest is None:
                canonical_digest = _file_sha256(canonical)
                canonical_digest_cache[canonical_identity] = canonical_digest
            if int(canonical_stat.st_size) != expected_size or canonical_digest != expected_digest:
                raise ValueError("基准文件在预演后发生变化")
            if int(canonical_stat.st_nlink) + len(duplicates) > max_links_per_inode:
                raise ValueError("基准文件硬链接数已达安全上限")
            duplicate_stats = []
            for duplicate in duplicates:
                if not duplicate.is_file() or duplicate.is_symlink():
                    raise ValueError("重复文件不存在或为链接")
                stat = duplicate.stat()
                if int(stat.st_size) != expected_size or _file_sha256(duplicate) != expected_digest:
                    raise ValueError("重复文件在预演后发生变化")
                duplicate_stats.append(stat)
            source_inodes = {(int(stat.st_dev), int(stat.st_ino)) for stat in duplicate_stats}
            if len(source_inodes) != 1:
                raise ValueError("重复文件链接关系在预演后发生变化")
            if source_inodes == {(int(canonical_stat.st_dev), int(canonical_stat.st_ino))}:
                continue
            source_stat = duplicate_stats[0]
            if int(source_stat.st_nlink) != len(duplicates):
                raise ValueError("重复文件存在计划外硬链接，已保护")

            token = uuid.uuid4().hex
            backup = duplicates[0].with_name(".{}.dedup-backup-{}".format(duplicates[0].name, token))
            os.link(str(duplicates[0]), str(backup))
            for index, duplicate in enumerate(duplicates):
                temporary = duplicate.with_name(".{}.dedup-new-{}-{}".format(duplicate.name, token, index))
                temporary_paths.append(temporary)
                os.link(str(canonical), str(temporary))
                os.replace(str(temporary), str(duplicate))
                replaced.append(duplicate)
            backup.unlink()
            backup = None
            deduplicated_objects += 1
            deduplicated_files += len(duplicates)
            released_bytes += expected_size
        except (OSError, ValueError) as exc:
            if backup is not None and backup.exists():
                for index, duplicate in enumerate(replaced):
                    try:
                        restore = duplicate.with_name(".{}.dedup-restore-{}-{}".format(duplicate.name, uuid.uuid4().hex, index))
                        os.link(str(backup), str(restore))
                        os.replace(str(restore), str(duplicate))
                    except OSError:
                        pass
                try:
                    backup.unlink()
                except OSError:
                    pass
            skipped.append({"path": label, "reason": str(exc)[:240]})
        finally:
            for temporary in temporary_paths:
                try:
                    if temporary.exists():
                        temporary.unlink()
                except OSError:
                    pass
    return {
        "deduplicated_objects": deduplicated_objects,
        "deduplicated_files": deduplicated_files,
        "released_bytes": released_bytes,
        "skipped": skipped,
        "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def build_cleanup_plan(
    storage_root: Path,
    db_path: Path,
    *,
    retention_days: int = 30,
    orphan_grace_hours: int = 24,
    categories: Optional[Iterable[str]] = None,
    now: Optional[datetime] = None,
    protected_preview_limit: int = 50,
) -> Dict[str, Any]:
    root = storage_root.resolve()
    normalized_retention_days = max(1, min(3650, int(retention_days)))
    normalized_orphan_grace_hours = max(1, min(720, int(orphan_grace_hours)))
    minimum_age_hours = max(normalized_retention_days * 24, normalized_orphan_grace_hours)
    requested = set(categories or MANAGED_CATEGORIES)
    unknown = requested - set(MANAGED_CATEGORIES)
    if unknown:
        raise ValueError("不支持的清理分类：{}".format("、".join(sorted(unknown))))
    current = now or datetime.now(timezone.utc).astimezone()
    conn = sqlite3.connect(str(db_path))
    try:
        references = _referenced_ids(conn)
    finally:
        conn.close()

    items: List[Dict[str, Any]] = []
    protected_count = 0
    protected_preview_limit = max(0, min(2000, int(protected_preview_limit)))
    for category in sorted(requested):
        category_root = (root / MANAGED_CATEGORIES[category]).resolve()
        try:
            category_root.relative_to(root)
        except ValueError as exc:
            raise ValueError("存储分类路径越界") from exc
        if not category_root.exists():
            continue
        for entry in category_root.iterdir():
            reference_key = _entry_reference_key(category, entry)
            referenced = reference_key in references.get(category, set())
            if referenced:
                try:
                    if entry.is_symlink():
                        continue
                except OSError:
                    continue
                protected_count += 1
                if protected_count <= protected_preview_limit:
                    items.append({
                        "category": category,
                        "relative_path": entry.relative_to(root).as_posix(),
                        "reference_key": reference_key,
                        "referenced": True,
                        "deletable": False,
                        "reason": "仍有业务记录引用",
                        "bytes": 0,
                        "file_count": 0,
                        "last_modified": "",
                        "age_hours": 0.0,
                    })
                continue
            try:
                if entry.is_symlink():
                    continue
                stats = _directory_stats(entry)
                modified = datetime.fromtimestamp(stats["latest_mtime"] or entry.stat().st_mtime, tz=current.tzinfo)
            except OSError:
                continue
            age_hours = max(0.0, (current - modified).total_seconds() / 3600)
            old_enough = age_hours >= minimum_age_hours
            deletable = old_enough
            reason = "无业务引用且已超过保留期" if deletable else "仍在保留期"
            item = {
                "category": category,
                "relative_path": entry.relative_to(root).as_posix(),
                "reference_key": reference_key,
                "referenced": False,
                "deletable": deletable,
                "reason": reason,
                "bytes": stats["bytes"],
                "file_count": stats["file_count"],
                "last_modified": modified.isoformat(timespec="seconds"),
                "age_hours": round(age_hours, 1),
            }
            if deletable:
                items.append(item)
            else:
                protected_count += 1
                if protected_count <= protected_preview_limit:
                    items.append(item)

    candidates = [item for item in items if item["deletable"]]
    policy = {
        "retention_days": normalized_retention_days,
        "orphan_grace_hours": normalized_orphan_grace_hours,
        "minimum_age_hours": minimum_age_hours,
        "categories": sorted(requested),
    }
    hash_payload = {
        "policy": policy,
        "candidates": [
            {key: item[key] for key in ["category", "relative_path", "bytes", "last_modified"]}
            for item in candidates
        ],
    }
    return {
        "policy": policy,
        "items": sorted(items, key=lambda item: (not item["deletable"], -item["bytes"], item["relative_path"])),
        "candidate_count": len(candidates),
        "candidate_bytes": sum(int(item["bytes"]) for item in candidates),
        "protected_count": protected_count,
        "protected_preview_count": min(protected_count, protected_preview_limit),
        "plan_hash": _canonical_hash(hash_payload),
        "generated_at": current.isoformat(timespec="seconds"),
    }


def execute_cleanup_plan(storage_root: Path, plan: Mapping[str, Any], expected_hash: str) -> Dict[str, Any]:
    if not expected_hash or expected_hash != plan.get("plan_hash"):
        raise ValueError("清理计划哈希不匹配，请重新生成预演")
    root = storage_root.resolve()
    deleted: List[str] = []
    skipped: List[Dict[str, str]] = []
    released_bytes = 0
    for item in plan.get("items", []):
        if not isinstance(item, Mapping) or not item.get("deletable"):
            continue
        relative = Path(str(item.get("relative_path", "")))
        target = (root / relative).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            skipped.append({"path": str(relative), "reason": "路径越界"})
            continue
        category = str(item.get("category", ""))
        expected_root = (root / MANAGED_CATEGORIES.get(category, "__invalid__")).resolve()
        try:
            target.relative_to(expected_root)
        except ValueError:
            skipped.append({"path": str(relative), "reason": "分类路径不匹配"})
            continue
        if not target.exists() or target.is_symlink():
            skipped.append({"path": str(relative), "reason": "对象不存在或为符号链接"})
            continue
        stats = _directory_stats(target)
        if int(stats["bytes"]) != int(item.get("bytes", -1)):
            skipped.append({"path": str(relative), "reason": "对象在预演后发生变化"})
            continue
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        deleted.append(relative.as_posix())
        released_bytes += int(stats["bytes"])
    return {
        "deleted_count": len(deleted),
        "released_bytes": released_bytes,
        "deleted": deleted,
        "skipped": skipped,
        "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
