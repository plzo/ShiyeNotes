"""Manual-only version snapshots and safe one-time legacy history migration."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from shiye.store import MANUAL_HISTORY_APPLICATION_ID, StaleNoteError, Store
from tests.test_store_v2 import BODY, IMAGE_ID, PNG, create_v1

ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"


class ManualVersionTests(unittest.TestCase):
    def setUp(self):
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="manual-versions-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "local")

    def legacy(self):
        first = self.store.save("初稿", BODY, images={IMAGE_ID: PNG})
        self.store.save_version(first["id"])
        second = self.store.save("中间稿", "中间正文", note_id=first["id"])
        retained = self.store.save_version(first["id"])
        current = self.store.save("最新稿", "工作正文", note_id=first["id"])
        other = self.store.save("另一篇", "保留")
        self.store.save_version(other["id"])
        with self.store.connect() as db:
            db.execute("PRAGMA application_id=0")
        return first, second, retained, current, other

    def test_new_schema3_database_has_manual_marker_and_folder_tables(self):
        with self.store.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], MANUAL_HISTORY_APPLICATION_ID)
            self.assertEqual({row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")},
                             {"notes", "history", "images", "sqlite_sequence", "folders", "note_locations"})
        self.assertFalse((self.store.root / "backups").exists())

    def test_regular_save_ai_pin_trash_restore_never_insert_history(self):
        note = self.store.save("初稿", "正文")
        self.store.save("编辑", "新正文", note_id=note["id"])
        self.store.set_pinned(note["id"], True)
        self.store.set_pinned(note["id"], False)
        self.store.delete(note["id"])
        self.store.delete(note["id"], restore=True)
        for action in ("pin", "unpin", "trash", "restore"):
            self.store.bulk([note["id"]], action)
        self.store.apply([{"action": "update", "id": note["id"],
                           "expected": self.store.get(note["id"])["updated_at"], "category": "整理"}])
        self.assertEqual(self.store.history(note["id"]), [])
        self.assertEqual(self.store.version(note["id"]), 1)
        self.assertEqual(len(list((self.store.root / "backups").glob("*before-ai.db"))), 1)

    def test_save_version_returns_snapshot_without_modifying_current_or_images(self):
        note = self.store.save("完整标题", BODY, "工作", ["标签"], images={IMAGE_ID: PNG})
        current = self.store.set_pinned(note["id"], True)
        snapshot = self.store.save_version(note["id"], current["updated_at"])
        self.assertEqual(snapshot, self.store.history(note["id"])[0])
        self.assertEqual(json.loads(snapshot["snapshot"]), current)
        self.assertEqual(self.store.get(note["id"]), current)
        self.assertEqual(self.store.get_image(IMAGE_ID), PNG)
        self.assertEqual(self.store.version(note["id"]), 2)
        self.store.save("继续编辑", "无图新正文", note_id=note["id"])
        self.assertEqual(self.store.history(note["id"]), [snapshot])
        self.assertEqual(self.store.get_image(IMAGE_ID), PNG)
        Store.validate_database(self.store.path)

    def test_identical_explicit_snapshots_are_real_manual_versions_and_survive_reopen(self):
        note = self.store.save("标题", "正文")
        for _ in range(3):
            self.store.save_version(note["id"], note["updated_at"])
        reopened = Store(self.store.root)
        self.assertEqual([row["version"] for row in reopened.history(note["id"])], [3, 2, 1])
        self.assertEqual(reopened.version(note["id"]), 4)
        self.assertEqual(reopened.get(note["id"]), note)
        self.assertFalse((reopened.root / "backups").exists())

    def test_expected_checked_before_image_checks_and_failed_snapshot_rolls_back(self):
        note = self.store.save("图片", BODY, images={IMAGE_ID: PNG})
        before = self.store.digest()
        with patch.object(self.store, "_check_images", side_effect=AssertionError("先校验版本")):
            with self.assertRaises(StaleNoteError):
                self.store.save_version(note["id"], "stale")
        with self.assertRaises(StaleNoteError):
            self.store.save_version("missing")
        self.assertEqual(self.store.digest(), before)
        with self.store.connect() as db:
            db.execute("DELETE FROM images")
        with self.assertRaises(ValueError):
            self.store.save_version(note["id"], note["updated_at"])
        self.assertEqual(self.store.history(note["id"]), [])

    def test_save_version_holds_immediate_sqlite_lock_before_snapshot_and_images(self):
        note = self.store.save("图片", BODY, images={IMAGE_ID: PNG})
        connect = self.store.connect
        testcase = self
        observed = []

        class CheckedConnection:
            def __init__(self, db): self.db = db
            def __getattr__(self, name): return getattr(self.db, name)
            def execute(self, sql, params=()):
                if sql.startswith("SELECT * FROM notes WHERE id=") or sql.startswith("SELECT length(data)"):
                    with closing(sqlite3.connect(testcase.store.path, timeout=0)) as other:
                        with testcase.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            other.execute("BEGIN IMMEDIATE")
                    observed.append(sql)
                return self.db.execute(sql, params)

        @contextmanager
        def checked():
            with connect() as db:
                yield CheckedConnection(db)
        with patch.object(self.store, "connect", checked):
            self.store.save_version(note["id"])
        self.assertEqual(len(observed), 2)

    def test_pin_noop_checks_expected_but_does_not_dirty_database(self):
        note = self.store.save("标题", "正文")
        before = self.store.path.stat().st_mtime_ns, self.store.digest()
        self.assertEqual(self.store.set_pinned(note["id"], False, note["updated_at"]), note)
        self.assertEqual((self.store.path.stat().st_mtime_ns, self.store.digest()), before)
        with self.assertRaises(StaleNoteError):
            self.store.set_pinned(note["id"], False, "stale")
        self.assertEqual((self.store.path.stat().st_mtime_ns, self.store.digest()), before)

    def test_legacy_migration_preserves_current_latest_raw_history_and_full_protection_copy(self):
        first, second, retained, current, other = self.legacy()
        original = self.store.snapshot()
        reopened = Store(self.store.root)
        self.assertEqual(reopened.get(first["id"]), current)
        history = reopened.history(first["id"])
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["seq"], retained["seq"])
        self.assertEqual(history[0]["snapshot"], retained["snapshot"])
        self.assertEqual(json.loads(history[0]["snapshot"]), second)
        self.assertEqual(len(reopened.history(other["id"])), 1)
        self.assertEqual(reopened.get_image(IMAGE_ID), PNG)
        backups = list((reopened.root / "backups").glob("*before-history-policy.db"))
        self.assertEqual(len(backups), 1)
        raw = self.root / "raw"
        raw.mkdir()
        (raw / "notes.db").write_bytes(original)
        reader = Store(raw, migrate_history=False)
        with closing(sqlite3.connect(backups[0])) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 3)
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], 0)
        self.assertEqual(len(reader.history(first["id"])), 2)
        after = reopened.digest()
        reopened.save_version(first["id"])
        final = reopened.digest()
        self.assertNotEqual(after, final)
        self.assertEqual(Store(reopened.root).digest(), final)
        self.assertEqual(len(Store(reopened.root).history(first["id"])), 2)
        self.assertEqual(len(list((reopened.root / "backups").glob("*.db"))), 1)

    def test_raw_reader_and_validation_never_truncate_legacy_history_or_set_marker(self):
        first, *_ = self.legacy()
        before = self.store.path.read_bytes()
        Store.validate_database(self.store.path)
        reader = Store(self.store.root, migrate_history=False)
        self.assertEqual(len(reader.history(first["id"])), 2)
        self.assertEqual(reader.path.read_bytes(), before)
        self.assertFalse((reader.root / "backups").exists())

    def test_backup_or_mid_migration_failure_preserves_all_original_history_and_marker(self):
        self.legacy()
        original = self.store.path.read_bytes()
        with patch.object(Store, "backup", side_effect=OSError("backup failed")):
            with self.assertRaises(OSError): Store(self.store.root)
        self.assertEqual(self.store.path.read_bytes(), original)
        normalize = Store._normalize_history
        def fail_after_delete(db):
            normalize(db)
            raise sqlite3.OperationalError("transaction failed")
        with patch.object(Store, "_normalize_history", side_effect=fail_after_delete):
            with self.assertRaises(sqlite3.OperationalError): Store(self.store.root)
        self.assertEqual(self.store.path.read_bytes(), original)

    def test_migration_backup_holds_write_lock_and_allows_local_library_over_sync_cap(self):
        self.legacy()
        original_backup = Store.backup
        observed = []
        testcase = self
        def guarded_backup(store, reason):
            with closing(sqlite3.connect(store.path, timeout=0)) as other:
                with testcase.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
            observed.append(reason)
            return original_backup(store, reason)
        with patch.object(Store, "backup", guarded_backup), patch("shiye.store.MAX_DATABASE_BYTES", 1):
            reopened = Store(self.store.root)
        self.assertEqual(observed, ["before-history-policy"])
        Store.validate_database(reopened.path)

    def test_v1_schema_and_policy_migration_are_one_transaction(self):
        path = create_v1(self.root / "v1")
        before = path.read_bytes()
        with patch.object(Store, "_normalize_history", side_effect=sqlite3.OperationalError("policy failed")):
            with self.assertRaises(sqlite3.OperationalError): Store(path.parent)
        self.assertEqual(path.read_bytes(), before)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        Store(path.parent)
        Store.validate_database(path)

    def test_unknown_application_id_rejected_before_backup_or_any_mutation(self):
        note = self.store.save("标题", "正文")
        with self.store.connect() as db: db.execute("PRAGMA application_id=123456")
        before = self.store.path.read_bytes()
        with self.assertRaises(ValueError): Store.validate_database(self.store.path)
        with self.assertRaises(ValueError): Store(self.store.root)
        target = Store(self.root / "target")
        with self.assertRaises(ValueError): target.replace(before)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store.get(note["id"]), note)
        self.assertFalse((target.root / "backups").exists())

    def test_replace_normalizes_only_temporary_copy_and_preserves_raw_incoming_backup(self):
        first, _, retained, current, _ = self.legacy()
        source_before = self.store.path.read_bytes()
        raw_digest = self.store.digest()
        target = Store(self.root / "target")
        prior = target.save("本地", "保留备份")
        local_backup = target.replace(source_before)
        self.assertEqual(self.store.path.read_bytes(), source_before)
        self.assertEqual(target.get(first["id"]), current)
        self.assertEqual(target.history(first["id"])[0]["snapshot"], retained["snapshot"])
        self.assertEqual(len(target.history(first["id"])), 1)
        self.assertNotEqual(target.digest(), raw_digest)
        protected = list((target.root / "backups").glob("*before-history-policy-incoming.db"))
        self.assertEqual(len(protected), 1)
        with closing(sqlite3.connect(protected[0])) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history WHERE note_id=?", (first["id"],)).fetchone()[0], 2)
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], 0)
        with closing(sqlite3.connect(local_backup)) as db:
            self.assertEqual(db.execute("SELECT id FROM notes").fetchone()[0], prior["id"])
        Store.validate_database(target.path)

    def test_replace_protection_failure_never_mutates_local_or_incoming(self):
        self.legacy()
        incoming = self.store.path.read_bytes()
        target = Store(self.root / "target")
        target.save("本地", "不得覆盖")
        original = target.path.read_bytes()
        with patch.object(target, "_protect_incoming", side_effect=OSError("protection failed")):
            with self.assertRaises(OSError): target.replace(incoming)
        self.assertEqual(target.path.read_bytes(), original)
        self.assertEqual(self.store.path.read_bytes(), incoming)
