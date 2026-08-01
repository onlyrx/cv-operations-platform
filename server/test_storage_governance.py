import sqlite3
import tempfile
import unittest
import os
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

from server.storage_governance import (
    GIB,
    StorageGuardError,
    assert_write_allowed,
    build_cleanup_plan,
    build_workflow_dedup_plan,
    collect_storage_overview,
    execute_cleanup_plan,
    execute_workflow_dedup_plan,
    storage_snapshot,
)


DiskUsage = namedtuple("DiskUsage", "total used free")


class StorageGovernanceTests(unittest.TestCase):
    def test_workflow_dedup_plan_preserves_paths_and_releases_duplicate_inode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "workflow_artifacts" / "WFRUN-1" / "source.jpg"
            duplicate = root / "workflow_artifacts" / "WFRUN-2" / "sample.jpg"
            linked = root / "workflow_artifacts" / "WFRUN-3" / "linked.jpg"
            linked_alias = root / "workflow_artifacts" / "WFRUN-3" / "linked-alias.jpg"
            first.parent.mkdir(parents=True)
            duplicate.parent.mkdir(parents=True)
            linked.parent.mkdir(parents=True)
            payload = b"same-workflow-evidence" * 256
            first.write_bytes(payload)
            duplicate.write_bytes(payload)
            linked.write_bytes(b"already-linked" * 256)
            os.link(str(linked), str(linked_alias))
            original_duplicate_inode = duplicate.stat().st_ino

            plan = build_workflow_dedup_plan(root, minimum_size_bytes=1)

            self.assertEqual(plan["candidate_count"], 1)
            self.assertEqual(plan["candidate_file_count"], 1)
            self.assertEqual(plan["candidate_bytes"], len(payload))
            self.assertEqual(plan["already_linked_files"], 1)
            with self.assertRaises(ValueError):
                execute_workflow_dedup_plan(root, plan, "0" * 64)

            result = execute_workflow_dedup_plan(root, plan, plan["plan_hash"])

            self.assertEqual(result["deduplicated_objects"], 1)
            self.assertEqual(result["deduplicated_files"], 1)
            self.assertEqual(result["released_bytes"], len(payload))
            self.assertEqual(first.read_bytes(), payload)
            self.assertEqual(duplicate.read_bytes(), payload)
            self.assertNotEqual(duplicate.stat().st_ino, original_duplicate_inode)
            self.assertEqual(first.stat().st_ino, duplicate.stat().st_ino)
            refreshed = build_workflow_dedup_plan(root, minimum_size_bytes=1)
            self.assertEqual(refreshed["candidate_count"], 0)
            self.assertEqual(refreshed["already_linked_files"], 2)

    def test_workflow_dedup_skips_file_changed_after_preview(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "workflow_artifacts" / "WFRUN-1" / "source.jpg"
            duplicate = root / "workflow_artifacts" / "WFRUN-2" / "sample.jpg"
            first.parent.mkdir(parents=True)
            duplicate.parent.mkdir(parents=True)
            first.write_bytes(b"same" * 1024)
            duplicate.write_bytes(first.read_bytes())
            plan = build_workflow_dedup_plan(root, minimum_size_bytes=1)
            original_inode = duplicate.stat().st_ino
            duplicate.write_bytes(b"changed-after-preview")

            result = execute_workflow_dedup_plan(root, plan, plan["plan_hash"])

            self.assertEqual(result["deduplicated_objects"], 0)
            self.assertEqual(result["released_bytes"], 0)
            self.assertEqual(len(result["skipped"]), 1)
            self.assertEqual(duplicate.read_bytes(), b"changed-after-preview")
            self.assertEqual(duplicate.stat().st_ino, original_inode)

    def test_workflow_dedup_shards_large_groups_below_link_cap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = b"shared-fire-evidence" * 256
            files = []
            for index in range(7):
                target = root / "workflow_artifacts" / "WFRUN-{}".format(index) / "evidence.jpg"
                target.parent.mkdir(parents=True)
                target.write_bytes(payload)
                files.append(target)

            plan = build_workflow_dedup_plan(root, minimum_size_bytes=1, max_links_per_inode=3)

            self.assertEqual(plan["candidate_count"], 4)
            self.assertEqual(plan["candidate_file_count"], 4)
            self.assertEqual(plan["candidate_bytes"], len(payload) * 4)
            self.assertEqual(plan["policy"]["max_links_per_inode"], 3)
            result = execute_workflow_dedup_plan(root, plan, plan["plan_hash"])

            self.assertEqual(result["deduplicated_objects"], 4)
            self.assertEqual(result["released_bytes"], len(payload) * 4)
            self.assertEqual(len({item.stat().st_ino for item in files}), 3)
            self.assertTrue(all(item.stat().st_nlink <= 3 for item in files))
            self.assertTrue(all(item.read_bytes() == payload for item in files))

    def test_storage_overview_counts_hardlinked_evidence_once_but_keeps_logical_file_count(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_root = root / "workflow_artifacts" / "WFRUN-DEDUP"
            run_root.mkdir(parents=True)
            first = run_root / "source.jpg"
            second = run_root / "sample.jpg"
            first.write_bytes(b"same-evidence" * 128)
            os.link(str(first), str(second))

            overview = collect_storage_overview(root)
            workflow = next(item for item in overview["categories"] if item["category"] == "workflow_artifacts")

            self.assertEqual(workflow["file_count"], 2)
            self.assertEqual(workflow["bytes"], first.stat().st_size)

    def test_snapshot_and_guard_follow_watermarks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            critical = lambda _: DiskUsage(500 * GIB, 497 * GIB, 3 * GIB)
            snapshot = storage_snapshot(root, disk_usage_func=critical)
            self.assertEqual(snapshot["state"], "critical")
            self.assertFalse(snapshot["large_writes_allowed"])
            with self.assertRaises(StorageGuardError):
                assert_write_allowed(root, "training", disk_usage_func=critical)
            essential = assert_write_allowed(root, "alarm_evidence", essential=True, disk_usage_func=critical)
            self.assertEqual(essential["state"], "critical")

    def test_bounded_capture_preview_remains_available_during_severe_pressure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            severe = lambda _: DiskUsage(500 * GIB, 485 * GIB, 15 * GIB)

            preview = assert_write_allowed(root, "capture_preview", disk_usage_func=severe)

            self.assertEqual(preview["state"], "severe")
            with self.assertRaises(StorageGuardError):
                assert_write_allowed(root, "capture_upload", disk_usage_func=severe)
            with self.assertRaises(StorageGuardError):
                assert_write_allowed(root, "training", disk_usage_func=severe)

    def test_cleanup_only_deletes_old_unreferenced_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "test.db"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("CREATE TABLE workflow_runs (id TEXT PRIMARY KEY)")
                conn.execute("INSERT INTO workflow_runs(id) VALUES ('RUN-KEPT')")
                conn.commit()
            finally:
                conn.close()
            artifact_root = root / "workflow_artifacts"
            kept = artifact_root / "RUN-KEPT"
            orphan = artifact_root / "RUN-ORPHAN"
            kept.mkdir(parents=True)
            orphan.mkdir(parents=True)
            (kept / "frame.jpg").write_bytes(b"kept")
            (orphan / "frame.jpg").write_bytes(b"orphan")
            old = (datetime.now(timezone.utc) - timedelta(hours=48)).timestamp()
            for path in [kept / "frame.jpg", orphan / "frame.jpg", kept, orphan]:
                path.touch()
                path.chmod(0o700)
                os.utime(path, (old, old))

            plan = build_cleanup_plan(
                root,
                db_path,
                retention_days=1,
                orphan_grace_hours=24,
                categories=["workflow_artifacts"],
                now=datetime.now(timezone.utc),
            )
            self.assertEqual(plan["candidate_count"], 1)
            self.assertIn("RUN-ORPHAN", plan["items"][0]["relative_path"])
            result = execute_cleanup_plan(root, plan, plan["plan_hash"])
            self.assertEqual(result["deleted_count"], 1)
            self.assertTrue(kept.exists())
            self.assertFalse(orphan.exists())

    def test_cleanup_rejects_stale_or_tampered_plan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "test.db"
            sqlite3.connect(str(db_path)).close()
            orphan = root / "uploads" / "OLD.tmp"
            orphan.parent.mkdir(parents=True)
            orphan.write_bytes(b"first")
            old = (datetime.now(timezone.utc) - timedelta(hours=48)).timestamp()
            os.utime(orphan, (old, old))
            plan = build_cleanup_plan(root, db_path, retention_days=1, orphan_grace_hours=24, categories=["uploads"])
            with self.assertRaises(ValueError):
                execute_cleanup_plan(root, plan, "0" * 64)
            orphan.write_bytes(b"changed after preview")
            result = execute_cleanup_plan(root, plan, plan["plan_hash"])
            self.assertEqual(result["deleted_count"], 0)
            self.assertTrue(orphan.exists())


if __name__ == "__main__":
    unittest.main()
