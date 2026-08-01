import hashlib
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict


def cleanup_sqlite_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def _quoted_identifier(value: str) -> str:
    return '"{}"'.format(value.replace('"', '""'))


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_database(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError("数据库文件不存在")
    uri = "file:{}?mode=ro".format(path.resolve().as_posix())
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        integrity_rows = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
        integrity_check = "ok" if integrity_rows == ["ok"] else "; ".join(integrity_rows[:10])
        tables = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        table_counts = {
            table: int(conn.execute("SELECT COUNT(*) FROM {}".format(_quoted_identifier(table))).fetchone()[0])
            for table in tables
        }
        schema_text = "\n".join(
            str(row[0] or "")
            for row in conn.execute(
                "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name"
            ).fetchall()
        )
        return {
            "integrity_check": integrity_check,
            "table_count": len(tables),
            "row_count": sum(table_counts.values()),
            "table_counts": table_counts,
            "schema_sha256": hashlib.sha256(schema_text.encode("utf-8")).hexdigest(),
        }
    finally:
        conn.close()


def create_database_backup(source_path: Path, backup_root: Path, filename: str) -> Dict[str, Any]:
    started = time.perf_counter()
    backup_root.mkdir(parents=True, exist_ok=True)
    target = (backup_root / filename).resolve()
    if target.parent != backup_root.resolve():
        raise ValueError("备份文件必须位于受控目录")
    partial = target.with_suffix(target.suffix + ".partial")
    partial.unlink(missing_ok=True)
    cleanup_sqlite_sidecars(partial)
    source = sqlite3.connect(str(source_path), timeout=10)
    destination = sqlite3.connect(str(partial), timeout=10)
    try:
        source.backup(destination, pages=256)
        destination.commit()
    finally:
        destination.close()
        source.close()
    try:
        inspection = inspect_database(partial)
        if inspection["integrity_check"] != "ok":
            raise RuntimeError("备份完整性检查失败：{}".format(inspection["integrity_check"]))
        os.replace(partial, target)
        return {
            **inspection,
            "filename": target.name,
            "size_bytes": target.stat().st_size,
            "sha256": file_sha256(target),
            "duration_ms": max(1, round((time.perf_counter() - started) * 1000)),
        }
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    finally:
        cleanup_sqlite_sidecars(partial)


def verify_database_backup(backup_path: Path, expected_sha256: str = "") -> Dict[str, Any]:
    started = time.perf_counter()
    try:
        inspection = inspect_database(backup_path)
        actual_sha256 = file_sha256(backup_path)
        if expected_sha256 and actual_sha256 != expected_sha256:
            raise RuntimeError("备份哈希与创建时记录不一致")
        if inspection["integrity_check"] != "ok":
            raise RuntimeError("备份完整性检查失败：{}".format(inspection["integrity_check"]))
        return {
            **inspection,
            "filename": backup_path.name,
            "size_bytes": backup_path.stat().st_size,
            "sha256": actual_sha256,
            "duration_ms": max(1, round((time.perf_counter() - started) * 1000)),
        }
    finally:
        cleanup_sqlite_sidecars(backup_path)


def restore_database_drill(backup_path: Path, drill_path: Path) -> Dict[str, Any]:
    started = time.perf_counter()
    source_inspection = verify_database_backup(backup_path)
    drill_path.parent.mkdir(parents=True, exist_ok=True)
    drill_path.unlink(missing_ok=True)
    source = sqlite3.connect("file:{}?mode=ro".format(backup_path.resolve().as_posix()), uri=True, timeout=10)
    destination = sqlite3.connect(str(drill_path), timeout=10)
    try:
        source.backup(destination, pages=256)
        destination.commit()
    finally:
        destination.close()
        source.close()
    try:
        restored = inspect_database(drill_path)
        if restored["integrity_check"] != "ok":
            raise RuntimeError("恢复库完整性检查失败：{}".format(restored["integrity_check"]))
        if restored["schema_sha256"] != source_inspection["schema_sha256"]:
            raise RuntimeError("恢复库Schema与备份不一致")
        if restored["table_counts"] != source_inspection["table_counts"]:
            raise RuntimeError("恢复库表记录数与备份不一致")
        return {
            **restored,
            "source_sha256": source_inspection["sha256"],
            "source_size_bytes": source_inspection["size_bytes"],
            "duration_ms": max(1, round((time.perf_counter() - started) * 1000)),
            "isolated": True,
            "production_database_untouched": True,
        }
    finally:
        drill_path.unlink(missing_ok=True)
        cleanup_sqlite_sidecars(drill_path)
        cleanup_sqlite_sidecars(backup_path)
