"""Only newly registered automatic backups may be deduplicated and rotated."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from shiye.backup_policy import BackupPolicy, MANIFEST_NAME, file_sha256
from shiye.store import Store

ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"


class BackupPolicyTests(unittest.TestCase):
    def setUp(self):
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="backup-policy-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "local")
        self.note = self.store.save("标题", "最初正文")
        self.directory = self.store.root / "backups"

    def entries(self):
        return json.loads((self.directory / MANIFEST_NAME).read_text(encoding="utf-8"))["entries"]

    def change(self, index):
        return self.store.save("标题", f"内容-{index}", note_id=self.note["id"])

    def test_new_managed_backups_limit_five_but_never_adopt_or_remove_old_files(self):
        self.directory.mkdir()
        # Even a valid-looking new-policy name remains forever unmanaged unless
        # this feature actually registered it. No directory glob adoption.
        old_names = ["notes-20260101-000000-old-before-ai.db",
                     "notes-managed-20260101-000000-" + "a" * 32 + "-before-purge.db"]
        old = []
        for name in old_names:
            path = self.directory / name
            self.store.export_database(path)
            old.append((path, file_sha256(path)))
        managed = []
        for index in range(8):
            self.change(index)
            managed.append(self.store.backup("before-ai"))
        self.assertEqual(len(self.entries()), 5)
        self.assertEqual({entry["name"] for entry in self.entries()}, {path.name for path in managed[-5:]})
        self.assertTrue(all(path.exists() for path in managed[-5:]))
        self.assertTrue(all(not path.exists() for path in managed[:-5]))
        for path, digest in old:
            self.assertTrue(path.exists())
            self.assertEqual(file_sha256(path), digest)
            self.assertNotIn(path.name, {entry["name"] for entry in self.entries()})

    def test_manual_exports_migration_and_cloud_restore_protection_are_never_managed(self):
        paths = [self.store.backup(reason) for reason in
                 ("manual", "before-history-policy", "before-history-policy-incoming", "before-migration-v2", "before-cloud-restore")]
        export = self.directory / "user-export.db"
        self.store.export_database(export)
        paths.append(export)
        hashes = {path: file_sha256(path) for path in paths}
        with patch("shiye.backup_policy.MAX_MANAGED_BACKUPS", 1), patch("shiye.backup_policy.MAX_MANAGED_BYTES", 1):
            for index in range(4):
                self.change(index)
                latest = self.store.backup("before-ai")
        self.assertEqual([entry["name"] for entry in self.entries()], [latest.name])
        for path, digest in hashes.items():
            self.assertEqual(file_sha256(path), digest)
            self.assertNotIn(path.name, {entry["name"] for entry in self.entries()})

    def test_size_target_preserves_latest_even_when_one_backup_exceeds_budget(self):
        first = self.store.backup("before-ai")
        self.change(1)
        with patch("shiye.backup_policy.MAX_MANAGED_BYTES", 1):
            latest = self.store.backup("before-ai")
        self.assertFalse(first.exists())
        self.assertTrue(latest.exists())
        self.assertGreater(latest.stat().st_size, 1)
        self.assertEqual([entry["name"] for entry in self.entries()], [latest.name])
        Store.validate_database(latest)

    def test_unchanged_source_reuses_verified_backup_without_another_export(self):
        first = self.store.backup("before-ai")
        with patch.object(self.store, "export_database", side_effect=AssertionError("不得重复复制")):
            self.assertEqual(self.store.backup("before-ai"), first)
        self.assertEqual(len(self.entries()), 1)
        Store.validate_database(first)

    def test_logical_dedup_after_physical_database_rewrite_preserves_registered_copy(self):
        first = self.store.backup("before-ai")
        before = self.store.digest()
        with self.store.connect() as db:
            db.execute("VACUUM")
        export = self.store.export_database
        with patch.object(self.store, "export_database", wraps=export) as exporter:
            self.assertEqual(self.store.backup("before-ai"), first)
        self.assertEqual(exporter.call_count, 1)
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(list(self.directory.glob("*.db")), [first])
        self.assertEqual(len(self.entries()), 1)

    def test_folder_only_changes_are_not_deduplicated_as_same_backup(self):
        first = self.store.backup("before-ai")
        folder = self.store.create_folder("新文件夹")
        second = self.store.backup("before-ai")
        self.store.move_notes([self.note["id"]], folder["id"])
        third = self.store.backup("before-ai")
        self.assertEqual(len({first, second, third}), 3)
        with closing(sqlite3.connect(first)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM folders").fetchone()[0], 0)
        with closing(sqlite3.connect(second)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM folders").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM note_locations").fetchone()[0], 0)
        with closing(sqlite3.connect(third)) as db:
            self.assertEqual(db.execute("SELECT folder_id FROM note_locations").fetchone()[0], folder["id"])

    def test_purge_backup_contains_complete_latest_predelete_state_and_manual_snapshots(self):
        self.store.save_version(self.note["id"])
        self.change(99)
        self.store.bulk([self.note["id"]], "trash")
        before = self.store.digest()
        result = self.store.bulk([self.note["id"]], "purge")
        backup = result["backup"]
        self.assertTrue(backup.name.endswith("-before-purge.db"))
        recovery = Store(self.root / "recovery")
        recovery.replace(backup.read_bytes())
        self.assertEqual(recovery.digest(), before)
        self.assertEqual(recovery.get(self.note["id"])["body"], "内容-99")
        self.assertEqual(len(recovery.history(self.note["id"])), 1)
        self.assertIsNone(self.store.get(self.note["id"]))

    def test_backup_is_streaming_never_calls_snapshot_or_database_read_bytes(self):
        with patch.object(self.store, "snapshot", side_effect=AssertionError("不读取全库bytes")), \
             patch.object(Path, "read_bytes", side_effect=AssertionError("不读取全库bytes")):
            path = self.store.backup("before-ai")
        Store.validate_database(path)
        self.assertEqual(len(self.entries()), 1)

    def test_failed_export_or_registration_prevents_purge_and_replace_without_pruning(self):
        previous = self.store.backup("before-ai")
        self.store.bulk([self.note["id"]], "trash")
        before = self.store.digest()
        for target in ("export", "registration"):
            failure = (patch.object(self.store, "export_database", side_effect=OSError("export failed"))
                       if target == "export" else patch.object(BackupPolicy, "_write", side_effect=OSError("manifest failed")))
            with failure, self.assertRaises(OSError):
                self.store.bulk([self.note["id"]], "purge")
            self.assertEqual(self.store.digest(), before)
            self.assertTrue(previous.exists())
        peer = Store(self.root / "peer")
        peer.save("远端", "不得覆盖")
        with patch.object(BackupPolicy, "_write", side_effect=OSError("manifest failed")), self.assertRaises(OSError):
            self.store.replace(peer.snapshot())
        self.assertEqual(self.store.digest(), before)
        self.assertTrue(previous.exists())
        self.assertEqual(len(self.entries()), 1)

    def test_prune_failure_does_not_invalidate_successful_new_backup(self):
        first = self.store.backup("before-ai")
        self.change(2)
        with patch.object(BackupPolicy, "_prune", side_effect=OSError("cannot remove")):
            latest = self.store.backup("before-ai")
        Store.validate_database(latest)
        self.assertTrue(first.exists())
        self.assertEqual(len(self.entries()), 2)

    def test_modified_registered_file_is_preserved_not_reused_and_not_pruned(self):
        first = self.store.backup("before-ai")
        with first.open("ab") as stream:
            stream.write(b"unrecognized appended bytes")
        digest = file_sha256(first)
        with patch("shiye.backup_policy.MAX_MANAGED_BACKUPS", 1):
            second = self.store.backup("before-ai")
            self.change(8)
            third = self.store.backup("before-ai")
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists())
        self.assertEqual(file_sha256(first), digest)
        self.assertTrue(third.exists())
        self.assertFalse(second.exists())

    def test_corrupt_and_traversal_manifest_fail_closed_without_touching_any_old_backup(self):
        first = self.store.backup("before-ai")
        original = (self.directory / MANIFEST_NAME).read_text(encoding="utf-8")
        outside = self.root / "outside.db"
        self.store.export_database(outside)
        outside_hash = file_sha256(outside)
        malicious = json.loads(original)
        malicious["entries"][0]["name"] = "../../outside.db"
        for value in ("broken json", json.dumps(malicious), '{"format":2,"entries":[]}'):
            (self.directory / MANIFEST_NAME).write_text(value, encoding="utf-8")
            self.change(value[:5])
            with self.assertRaises(ValueError): self.store.backup("before-ai")
            self.assertTrue(first.exists())
            self.assertEqual(file_sha256(outside), outside_hash)
        (self.directory / MANIFEST_NAME).write_text(original, encoding="utf-8")

    def test_path_reparse_and_link_rejected_without_following_or_deleting(self):
        first = self.store.backup("before-ai")
        original_lstat = Path.lstat
        class Reparse:
            st_mode = 0o100600
            st_file_attributes = 0x400
        def marked(path, *args, **kwargs):
            return Reparse() if path == first else original_lstat(path, *args, **kwargs)
        self.change(7)
        with patch.object(Path, "lstat", marked), self.assertRaises(ValueError):
            self.store.backup("before-ai")
        self.assertTrue(first.exists())
        self.assertEqual(len(self.entries()), 1)
        outside = self.root / "outside"
        outside.mkdir()
        from shiye.backup_policy import checked_path
        def parent_marked(path, *args, **kwargs):
            return Reparse() if path == outside else original_lstat(path, *args, **kwargs)
        with patch.object(Path, "lstat", parent_marked), self.assertRaises(ValueError):
            checked_path(outside / "child.db")

    def test_reason_traversal_rejected_and_manifest_contains_no_note_or_secret_content(self):
        for reason in ("../outside", "manual/../../x", "", "Token:fake", None):
            with self.assertRaises((ValueError, TypeError)): self.store.backup(reason)
        self.store.save("私密标题", "私密正文与fake-api-key", note_id=self.note["id"])
        self.store.backup("before-ai")
        text = (self.directory / MANIFEST_NAME).read_text(encoding="utf-8")
        self.assertNotIn("私密", text)
        self.assertNotIn("fake-api-key", text)
        self.assertNotIn(str(self.store.root), text)
