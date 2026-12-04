"""Single-level folders/archive persist with SQLite snapshots and optimistic locking."""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from shiye.store import MANUAL_HISTORY_APPLICATION_ID, StaleNoteError, Store

ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"


class FolderTests(unittest.TestCase):
    def setUp(self):
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="folders-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "local")
        self.first = self.store.save("第一篇", "全部正文", category="工作")
        self.second = self.store.save("第二篇", "归档正文", category="工作")

    def expected(self, *notes):
        return {note["id"]: self.store.get(note["id"])["updated_at"] for note in notes}

    def test_create_normalizes_names_rejects_duplicates_and_preserves_empty_folders(self):
        folder = self.store.create_folder("  项目   计划 \n ")
        self.assertEqual(folder["name"], "项目 计划")
        self.assertEqual(self.store.folders(), [folder])
        other = self.store.create_folder("Work")
        for value in ("项目 计划", " WORK ", "", " \n ", "x" * 81, None, 1):
            with self.assertRaises(ValueError): self.store.create_folder(value)
        self.assertEqual(len(self.store.folders()), 2)
        self.assertEqual(Store(self.store.root).folders(), self.store.folders())
        self.assertEqual(self.store.list(folder_id=folder["id"]), [])
        Store.validate_database(self.store.path)

    def test_default_folder_archive_filters_and_full_scope_search(self):
        folder = self.store.create_folder("项目")
        self.store.move_notes([self.first["id"]], folder["id"], expected=self.expected(self.first))
        self.store.move_notes([self.second["id"]], archived=True, expected=self.expected(self.second))
        self.assertEqual(self.store.list(), [])
        self.assertEqual([row["id"] for row in self.store.list(folder_id=folder["id"])], [self.first["id"]])
        self.assertEqual([row["id"] for row in self.store.list(archived=True)], [self.second["id"]])
        self.assertEqual(len(self.store.list(all_locations=True)), 2)
        self.assertEqual(self.store.list(query="归档", folder_id=folder["id"]), [])
        self.assertEqual([row["id"] for row in self.store.list(query="归档", archived=True)], [self.second["id"]])
        self.assertEqual(self.store.list(query="全部", category="工作", folder_id=folder["id"], summary=True)[0]["id"], self.first["id"])
        self.assertEqual(self.store.history(self.first["id"]), [])
        self.assertEqual(self.store.history(self.second["id"]), [])

    def test_batch_move_out_archive_and_folder_are_exclusive_and_noop_is_clean(self):
        folder = self.store.create_folder("项目")
        ids = [self.first["id"], self.second["id"], self.first["id"]]
        result = self.store.move_notes(ids, folder["id"], expected=self.expected(self.first, self.second))
        self.assertEqual(result, {"count": 2})
        before = self.store.digest(), self.store.path.stat().st_mtime_ns
        self.assertEqual(self.store.move_notes(ids, folder["id"], expected=self.expected(self.first, self.second)), {"count": 0})
        self.assertEqual((self.store.digest(), self.store.path.stat().st_mtime_ns), before)
        self.assertEqual(self.store.move_notes(ids, archived=True), {"count": 2})
        for note in (self.first, self.second):
            self.assertEqual(self.store.location(note["id"]), {"note_id": note["id"], "folder_id": "", "archived": 1})
        self.assertEqual(self.store.move_notes(ids), {"count": 2})
        self.assertEqual(len(self.store.list()), 2)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM note_locations").fetchone()[0], 0)
        Store.validate_database(self.store.path)

    def test_move_checks_all_expected_versions_before_writes_even_for_noop(self):
        folder = self.store.create_folder("项目")
        initial = self.store.digest()
        ids = [self.first["id"], self.second["id"]]
        for expected in ({}, {self.first["id"]: self.first["updated_at"]},
                         {self.first["id"]: self.first["updated_at"], self.second["id"]: "stale"}):
            with self.assertRaises(StaleNoteError): self.store.move_notes(ids, folder["id"], expected=expected)
            self.assertEqual(self.store.digest(), initial)
        self.store.move_notes(ids, folder["id"])
        changed = self.store.digest()
        with self.assertRaises(StaleNoteError):
            self.store.move_notes(ids, folder["id"], expected={note["id"]: note["updated_at"] for note in (self.first, self.second)})
        self.assertEqual(self.store.digest(), changed)

    def test_invalid_batch_folder_and_trash_fail_without_partial_moves(self):
        folder = self.store.create_folder("项目")
        self.store.delete(self.second["id"])
        before = self.store.digest()
        for values in (([], {}), ([self.first["id"], "missing"], {}),
                       ([self.first["id"], self.second["id"]], {}),
                       ([self.first["id"]], {"folder_id": "missing"}),
                       ([self.first["id"]], {"folder_id": folder["id"], "archived": True}),
                       ([self.first["id"]], {"archived": 1}),
                       ([self.first["id"]], {"expected": []})):
            with self.assertRaises(ValueError): self.store.move_notes(values[0], **values[1])
            self.assertEqual(self.store.digest(), before)

    def test_trash_restore_history_restore_and_regular_edits_preserve_location(self):
        folder = self.store.create_folder("项目")
        self.store.move_notes([self.first["id"]], folder["id"])
        location = self.store.location(self.first["id"])
        current = self.store.get(self.first["id"])
        self.store.save_version(self.first["id"])
        edited = self.store.save("编辑", "正文", note_id=self.first["id"], expected=current["updated_at"])
        self.assertEqual(self.store.location(self.first["id"]), location)
        self.store.bulk([self.first["id"]], "trash", {edited["id"]: edited["updated_at"]})
        self.assertEqual([row["id"] for row in self.store.list(trash=True)], [self.first["id"]])
        self.assertEqual(self.store.location(self.first["id"]), location)
        self.store.bulk([self.first["id"]], "restore")
        self.assertEqual(self.store.list(folder_id=folder["id"])[0]["id"], self.first["id"])
        self.assertEqual(len(self.store.history(self.first["id"])), 1)
        self.store.bulk([self.first["id"]], "trash")
        result = self.store.bulk([self.first["id"]], "purge")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM note_locations WHERE note_id=?", (self.first["id"],)).fetchone()[0], 0)
        self.assertEqual(self.store.folders(), [folder])
        recovery = Store(self.root / "recover")
        recovery.replace(result["backup"].read_bytes())
        self.assertEqual(recovery.location(self.first["id"]), location)
        Store.validate_database(self.store.path)

    def test_move_updates_mtime_not_history_and_rejects_concurrent_content_save(self):
        folder = self.store.create_folder("项目")
        before = self.first["updated_at"]
        self.store.move_notes([self.first["id"]], folder["id"], expected={self.first["id"]: before})
        moved = self.store.get(self.first["id"])
        self.assertNotEqual(moved["updated_at"], before)
        with self.assertRaises(StaleNoteError):
            self.store.save("过期内容", "不覆盖", note_id=self.first["id"], expected=before)
        self.assertEqual(self.store.get(self.first["id"]), moved)
        self.assertEqual(self.store.history(self.first["id"]), [])

    def test_snapshot_backup_replace_and_reopen_include_empty_folders_and_locations(self):
        folder = self.store.create_folder("项目")
        empty = self.store.create_folder("空文件夹")
        self.store.move_notes([self.first["id"]], folder["id"])
        self.store.move_notes([self.second["id"]], archived=True)
        digest = self.store.digest()
        peer = Store(self.root / "peer")
        peer.replace(self.store.snapshot())
        self.assertEqual(peer.digest(), digest)
        self.assertEqual(peer.folders(), self.store.folders())
        self.assertIn(empty, Store(peer.root).folders())
        for note in (self.first, self.second):
            self.assertEqual(peer.location(note["id"]), self.store.location(note["id"]))
        backup = self.store.backup("manual")
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM folders").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM note_locations").fetchone()[0], 2)

    def test_schema2_upgrade_is_backed_up_atomic_and_keeps_digest_and_manual_history(self):
        self.store.save_version(self.first["id"])
        self.store.save_version(self.first["id"])
        with self.store.connect() as db:
            db.execute("DROP TABLE folders")
            db.execute("DROP TABLE note_locations")
            db.execute("PRAGMA user_version=2")
        data = self.store.path.read_bytes()
        from tests.test_store_v2 import legacy_digest
        legacy = legacy_digest(self.store.path)
        migrate = Store._migrate_v2
        def failed(db):
            migrate(db)
            raise sqlite3.OperationalError("DDL failed")
        with patch.object(Store, "_migrate_v2", side_effect=failed):
            with self.assertRaises(sqlite3.OperationalError): Store(self.store.root)
        self.assertEqual(self.store.path.read_bytes(), data)
        reopened = Store(self.store.root)
        self.assertEqual(reopened.digest(), legacy)
        self.assertEqual(len(reopened.history(self.first["id"])), 2)
        with reopened.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], MANUAL_HISTORY_APPLICATION_ID)
        backups = list((reopened.root / "backups").glob("*before-migration-v3.db"))
        self.assertTrue(backups)
        for path in backups:
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 2)
        Store.validate_database(reopened.path)

    def test_validator_rejects_orphans_duplicate_names_empty_location_and_bad_shapes(self):
        folder = self.store.create_folder("项目")
        self.store.move_notes([self.first["id"]], folder["id"])
        original = self.store.snapshot()
        for index, sql in enumerate((
            "UPDATE note_locations SET note_id='unknown'",
            "UPDATE note_locations SET folder_id='unknown'",
            "UPDATE note_locations SET archived=1",
            "UPDATE note_locations SET archived=2",
            "UPDATE note_locations SET folder_id=''",
            "UPDATE folders SET name='  项目 '",
            "INSERT INTO folders VALUES('other','项目')",
            "ALTER TABLE note_locations ADD COLUMN extra TEXT",
            "DELETE FROM folders",
        )):
            path = self.root / f"invalid-{index}.db"
            path.write_bytes(original)
            with closing(sqlite3.connect(path)) as db:
                db.execute(sql)
                db.commit()
            with self.subTest(sql=sql), self.assertRaises(ValueError): Store.validate_database(path)
        self.assertEqual(self.store.snapshot(), original)

    def test_move_sql_failure_rolls_back_every_note_and_location(self):
        folder = self.store.create_folder("项目")
        before = self.store.digest()
        connect = self.store.connect
        class FailSecond:
            def __init__(self, db): self.db, self.count = db, 0
            def __getattr__(self, name): return getattr(self.db, name)
            def execute(self, sql, params=()):
                if sql.startswith("UPDATE notes SET updated_at="):
                    self.count += 1
                    if self.count == 2: raise sqlite3.OperationalError("second write failed")
                return self.db.execute(sql, params)
        @contextmanager
        def failure():
            with connect() as db: yield FailSecond(db)
        with patch.object(self.store, "connect", failure), self.assertRaises(sqlite3.OperationalError):
            self.store.move_notes([self.first["id"], self.second["id"]], folder["id"])
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(len(self.store.list()), 2)
