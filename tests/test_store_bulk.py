from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
import tempfile
import unittest
import zlib
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from shiye.ai import AI
from shiye.store import PNG_SIGNATURE, StaleNoteError, Store
from tests.test_store_v2 import create_v1, legacy_digest


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"


def png_image(value: int) -> tuple[str, bytes]:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    data = (PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes((0, value, 0, 0, 255)))) + chunk(b"IEND", b""))
    return hashlib.sha256(data).hexdigest(), data


def image_body(*identities: str) -> str:
    return "\n".join(f"![图片](shiye-image:{identity})" for identity in identities)


class StoreBulkTests(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("测试禁止真实联网"))
            guard.start()
            self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="store-bulk-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "local")
        self.clock = 0

    def save(self, title="标题", body="正文", **kwargs):
        self.clock += 1
        with patch("shiye.store.now", return_value=f"2026-01-01T00:00:00.{self.clock:06d}+00:00"):
            return self.store.save(title, body, **kwargs)

    def expected(self, *notes):
        return {note["id"]: self.store.get(note["id"])["updated_at"] for note in notes}

    def assert_valid(self):
        Store.validate_database(self.store.path)

    def schema(self):
        with self.store.connect() as db:
            return (db.execute("PRAGMA user_version").fetchone()[0],
                    [tuple(row) for row in db.execute("SELECT * FROM sqlite_master ORDER BY name")])

    def test_history_versions_are_per_note_and_leave_seq_digest_and_schema_unchanged(self):
        first = self.save("第一条")
        second = self.save("第二条")
        self.assertEqual(self.store.version(first["id"]), 1)
        self.assertEqual(self.store.version(second["id"]), 1)
        self.assertEqual(self.store.history(first["id"]), [])
        self.store.save_version(first["id"])
        self.save("第一条第二版", note_id=first["id"])
        self.store.save_version(second["id"])
        self.save("第二条第二版", note_id=second["id"])
        self.store.save_version(first["id"])
        self.save("第一条第三版", note_id=first["id"])
        before = self.store.digest()
        schema = self.schema()
        with self.store.connect() as db:
            raw = [dict(row) for row in db.execute("SELECT * FROM history ORDER BY seq DESC")]
        for note, versions, sequences in ((first, [2, 1], [3, 1]), (second, [1], [2])):
            history = self.store.history(note["id"])
            self.assertEqual([row["version"] for row in history], versions)
            self.assertEqual([row["seq"] for row in history], sequences)
            self.assertEqual([{key: value for key, value in row.items() if key != "version"} for row in history],
                             [row for row in raw if row["note_id"] == note["id"]])
            self.assertEqual(self.store.version(note["id"]), len(versions) + 1)
            self.assertNotIn("version", self.store.get(note["id"]))
        self.assertEqual(self.store.history("missing"), [])
        with self.assertRaises(ValueError):
            self.store.version("missing")
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.schema(), schema)
        self.assertEqual(self.store.digest(), legacy_digest(self.store.path))
        self.assert_valid()

    def test_history_limit_uses_total_count_and_purge_does_not_renumber_other_notes(self):
        first = self.save("保留")
        second = self.save("删除")
        for index in range(105):
            self.store.save_version(first["id"])
            self.save(f"保留-{index}", note_id=first["id"])
            if index % 20 == 0:
                self.store.save_version(second["id"])
                self.save(f"删除-{index}", note_id=second["id"])
        history = self.store.history(first["id"])
        self.assertEqual(len(history), 100)
        self.assertEqual([row["version"] for row in history], list(range(105, 5, -1)))
        self.assertEqual(json.loads(history[-1]["snapshot"])["title"], "保留-4")
        self.assertGreater(history[0]["seq"], history[0]["version"])
        self.assertEqual(self.store.version(first["id"]), 106)
        self.store.bulk([second["id"]], "trash")
        result = self.store.bulk([second["id"]], "purge")
        self.assertEqual(result["count"], 1)
        self.assertEqual(self.store.history(first["id"]), history)
        self.assertEqual(self.store.version(first["id"]), 106)
        self.assertEqual(self.store.history(second["id"]), [])
        with self.assertRaises(ValueError):
            self.store.version(second["id"])
        self.assert_valid()

    def test_legacy_history_without_pinned_supports_numbering_and_bulk(self):
        path = create_v1(self.root / "legacy")
        baseline = legacy_digest(path)
        migrated = Store(path.parent)
        self.assertEqual(migrated.version("legacy"), 2)
        self.assertEqual(migrated.version("trash"), 1)
        old = migrated.history("legacy")[0]
        self.assertEqual((old["seq"], old["version"]), (1, 1))
        self.assertNotIn("pinned", json.loads(old["snapshot"]))
        self.assertEqual(migrated.digest(), baseline)
        self.assertEqual(migrated.bulk(["legacy", "trash"], "pin"), {"count": 2})
        self.assertEqual(migrated.version("legacy"), 2)
        self.assertEqual(migrated.version("trash"), 1)
        self.assertEqual(migrated.get("trash")["deleted"], 1)
        Store.validate_database(path)

    def test_blank_title_fallback_is_plain_normalized_24_characters_and_keeps_explicit_title(self):
        plain = "第一段 示例 第二段 " + "长正文" * 10
        note = self.save(" ", "# 第一段   **示例**\n\t第二段 " + "长正文" * 10)
        self.assertEqual(note["title"], plain[:24])
        image_id, data = png_image(1)
        image_note = self.save("", image_body(image_id) + "\n  **内容**", images={image_id: data})
        self.assertEqual(image_note["title"], "图片 内容")
        multiline = self.save("", "第一行\n第二行")
        self.assertEqual(multiline["title"], "第一行 第二行")
        explicit = self.save("  **显式标题** 内部  空白  ", "任意正文")
        self.assertEqual(explicit["title"], "**显式标题** 内部  空白")
        self.assertNotIn("version", image_note)
        self.assert_valid()

    def test_bulk_trash_restore_deduplicates_and_records_old_snapshots(self):
        first = self.save("第一条", category="工作", tags=["标签"])
        second = self.save("第二条")
        second = self.store.set_pinned(second["id"], True, second["updated_at"])
        ids = [first["id"], second["id"], first["id"]]
        snapshots = {note["id"]: self.store.save_version(note["id"], note["updated_at"])
                     for note in (first, second)}
        result = self.store.bulk(ids, "trash", self.expected(first, second))
        self.assertEqual(result, {"count": 2})
        self.assertEqual(self.store.list(), [])
        trashed = [self.store.get(note["id"]) for note in (first, second)]
        for old, current in zip((first, second), trashed):
            self.assertEqual(current["deleted"], 1)
            self.assertNotEqual(current["updated_at"], old["updated_at"])
            self.assertEqual({key: value for key, value in current.items() if key not in {"deleted", "updated_at"}},
                             {key: value for key, value in old.items() if key not in {"deleted", "updated_at"}})
            history = self.store.history(old["id"])[0]
            self.assertEqual(json.loads(history["snapshot"]), old)
            self.assertEqual(history, snapshots[old["id"]])
        for note in trashed:
            self.store.save_version(note["id"], note["updated_at"])
        self.assertEqual(self.store.bulk(ids, "restore", self.expected(first, second)), {"count": 2})
        self.assertEqual(self.store.list(trash=True), [])
        self.assertEqual({note["id"] for note in self.store.list()}, {first["id"], second["id"]})
        for old in trashed:
            current = self.store.get(old["id"])
            self.assertEqual((current["deleted"], current["pinned"]), (0, old["pinned"]))
            self.assertEqual(json.loads(self.store.history(old["id"])[0]["snapshot"]), old)
        self.assertFalse((self.store.root / "backups").exists())
        self.assert_valid()

    def test_bulk_pin_unpin_allow_both_views_and_noops_do_not_write(self):
        active = self.save("活动")
        trash = self.save("回收站")
        self.store.bulk([trash["id"]], "trash")
        ids = [active["id"], trash["id"]]
        self.store.bulk([active["id"]], "pin")
        active_before = self.store.get(active["id"])
        active_history = self.store.history(active["id"])
        trash_before = self.store.get(trash["id"])
        self.store.save_version(trash["id"], trash_before["updated_at"])
        self.assertEqual(self.store.bulk(ids, "pin", self.expected(active, trash)), {"count": 1})
        self.assertEqual(self.store.get(active["id"]), active_before)
        self.assertEqual(self.store.history(active["id"]), active_history)
        self.assertEqual(json.loads(self.store.history(trash["id"])[0]["snapshot"]), trash_before)
        for note, deleted in ((active, 0), (trash, 1)):
            self.assertEqual((self.store.get(note["id"])["pinned"], self.store.get(note["id"])["deleted"]), (1, deleted))
        before = self.store.digest()
        self.assertEqual(self.store.bulk(ids, "pin", self.expected(active, trash)), {"count": 0})
        self.assertEqual(self.store.digest(), before)
        for note in (active, trash):
            self.store.save_version(note["id"])
        self.assertEqual(self.store.bulk(ids, "unpin", self.expected(active, trash)), {"count": 2})
        for note, deleted in ((active, 0), (trash, 1)):
            current = self.store.get(note["id"])
            self.assertEqual((current["pinned"], current["deleted"]), (0, deleted))
            self.assertEqual(json.loads(self.store.history(note["id"])[0]["snapshot"])["pinned"], 1)
        before = self.store.digest()
        self.assertEqual(self.store.bulk(ids, "unpin"), {"count": 0})
        self.assertEqual(self.store.digest(), before)
        self.assert_valid()

    def test_bulk_rejects_invalid_ids_actions_and_expected_shapes_without_changes(self):
        note = self.save()
        before = self.store.digest()
        invalid_ids = ([], None, "id", (), [None], [1], [True], [""], ["  "], ["x" * 101], [note["id"], []])
        for ids in invalid_ids:
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.store.bulk(ids, "trash")
            self.assertEqual(self.store.digest(), before)
        for action in ("delete", "PURGE", "", None, [], {}):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.store.bulk([note["id"]], action)
            self.assertEqual(self.store.digest(), before)
        for expected in ([], "timestamp", {note["id"]: None}, {1: "timestamp"}):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                self.store.bulk([note["id"]], "trash", expected)
            self.assertEqual(self.store.digest(), before)
        for identity in ("missing", "' OR 1=1 --"):
            with self.assertRaises(StaleNoteError):
                self.store.bulk([note["id"], identity], "trash")
            self.assertEqual(self.store.digest(), before)
        self.assertFalse((self.store.root / "backups").exists())

    def test_expected_is_required_for_every_selected_note_and_checked_even_for_noops(self):
        first, second = self.save("一"), self.save("二")
        ids = [first["id"], second["id"]]
        before = self.store.digest()
        for expected in ({}, {first["id"]: first["updated_at"]},
                         {first["id"]: first["updated_at"], second["id"]: "stale"}):
            for action in ("trash", "pin", "unpin"):
                with self.subTest(expected=expected, action=action), self.assertRaises(StaleNoteError):
                    self.store.bulk(ids, action, expected)
                self.assertEqual(self.store.digest(), before)
        peer = Store(self.store.root)
        updated = peer.save("其他连接修改", "正文", note_id=second["id"], expected=second["updated_at"])
        after_edit = self.store.digest()
        with self.assertRaises(StaleNoteError):
            self.store.bulk(ids, "trash", {note["id"]: note["updated_at"] for note in (first, second)})
        self.assertEqual(self.store.digest(), after_edit)
        self.assertEqual(self.store.get(second["id"]), updated)
        self.assertEqual(self.store.bulk(ids, "trash", self.expected(first, second)), {"count": 2})
        before = self.store.digest()
        for action in ("restore", "purge"):
            with self.assertRaises(StaleNoteError):
                self.store.bulk(ids, action, {note["id"]: note["updated_at"] for note in (first, second)})
            self.assertEqual(self.store.digest(), before)
        self.assertFalse((self.store.root / "backups").exists())

    def test_trash_restore_and_purge_reject_mixed_views_atomically(self):
        active, trash = self.save("活动"), self.save("回收站")
        self.store.bulk([trash["id"]], "trash")
        before = self.store.digest()
        for action, ids in (("trash", [active["id"], trash["id"]]),
                            ("restore", [trash["id"], active["id"]]),
                            ("purge", [trash["id"], active["id"]])):
            with self.subTest(action=action), patch.object(self.store, "backup") as backup:
                with self.assertRaises(ValueError):
                    self.store.bulk(ids, action, self.expected(active, trash))
                backup.assert_not_called()
            self.assertEqual(self.store.digest(), before)
        self.assert_valid()

    def test_every_bulk_action_holds_immediate_lock_before_reading_selected_notes(self):
        note = self.save()
        connect = self.store.connect
        observed = []
        testcase = self

        class CheckLock:
            def __init__(self, db):
                self.db = db

            def __getattr__(self, name):
                return getattr(self.db, name)

            def execute(self, sql, params=()):
                if sql.startswith("SELECT * FROM notes WHERE id="):
                    with closing(sqlite3.connect(testcase.store.path, timeout=0)) as competitor:
                        with testcase.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            competitor.execute("BEGIN IMMEDIATE")
                    observed.append(True)
                return self.db.execute(sql, params)

        @contextmanager
        def checked_connect():
            with connect() as db:
                yield CheckLock(db)

        for action in ("pin", "unpin", "trash", "restore", "trash", "purge"):
            expected = self.expected(note)
            with patch.object(self.store, "connect", checked_connect):
                self.assertEqual(self.store.bulk([note["id"]], action, expected)["count"], 1)
        self.assertEqual(len(observed), 6)
        self.assert_valid()

    def test_sql_failure_in_later_note_rolls_back_every_note_and_history(self):
        first, second = self.save("一"), self.save("二")
        ids = [first["id"], second["id"]]
        connect = self.store.connect

        class FailLaterUpdate:
            def __init__(self, db):
                self.db, self.updates = db, 0

            def execute(self, sql, params=()):
                if sql.startswith("UPDATE notes"):
                    self.updates += 1
                    if self.updates == 2:
                        raise sqlite3.OperationalError("模拟第二条写入失败")
                return self.db.execute(sql, params)

        @contextmanager
        def failing_connect():
            with connect() as db:
                yield FailLaterUpdate(db)

        for action in ("trash", "pin", "unpin", "restore"):
            if action in {"unpin", "restore"}:
                self.store.bulk(ids, "pin" if action == "unpin" else "trash")
            before = self.store.digest()
            with patch.object(self.store, "connect", failing_connect):
                with self.assertRaises(sqlite3.OperationalError):
                    self.store.bulk(ids, action)
            self.assertEqual(self.store.digest(), before)
        self.assert_valid()

    def test_purge_backup_failure_never_deletes_anything(self):
        image_id, data = png_image(2)
        first = self.save("含图", image_body(image_id), images={image_id: data})
        second = self.save("另一个")
        self.store.bulk([first["id"], second["id"]], "trash")
        before = self.store.digest()
        with patch.object(self.store, "backup", side_effect=OSError("备份失败")) as backup:
            with self.assertRaises(OSError):
                self.store.bulk([first["id"], second["id"]], "purge", self.expected(first, second))
            backup.assert_called_once_with("before-purge")
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.store.get_image(image_id), data)
        self.assert_valid()

    def test_purge_backs_up_once_before_deletion_and_holds_immediate_write_lock(self):
        first, second = self.save("一"), self.save("二")
        self.store.bulk([first["id"], second["id"]], "trash")
        before = self.store.digest()
        backup = self.store.backup
        observed = []

        def checked_backup(reason):
            self.assertIsNotNone(self.store.get(first["id"]))
            self.assertIsNotNone(self.store.get(second["id"]))
            self.assertEqual(self.store.digest(), before)
            with closing(sqlite3.connect(self.store.path, timeout=0)) as competitor:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    competitor.execute("UPDATE notes SET title='并发改写' WHERE id=?", (first["id"],))
            observed.append(True)
            return backup(reason)

        with patch.object(self.store, "backup", side_effect=checked_backup) as guarded:
            result = self.store.bulk([first["id"], second["id"], first["id"]], "purge")
            guarded.assert_called_once_with("before-purge")
        self.assertEqual(observed, [True])
        self.assertEqual(result["count"], 2)
        self.assertIsInstance(result["backup"], Path)
        self.assertEqual(list((self.store.root / "backups").glob("*.db")), [result["backup"]])
        Store.validate_database(result["backup"])
        recovery = Store(self.root / "recovered")
        recovery.replace(result["backup"].read_bytes())
        self.assertEqual(recovery.digest(), before)
        self.assert_valid()

    def test_purge_removes_only_unshared_selected_current_and_history_images(self):
        images = dict(png_image(value) for value in range(10, 15))
        current_only, history_only, shared_current, shared_history, other_history = images
        selected = self.save("待删", image_body(history_only, shared_history), images=images)
        self.store.save_version(selected["id"])
        selected = self.save("待删新版本", image_body(current_only, shared_current, shared_history), note_id=selected["id"])
        kept_current = self.save("保留当前引用", image_body(shared_current))
        kept_history = self.save("保留历史引用", image_body(shared_history, other_history))
        self.store.save_version(kept_history["id"])
        self.save("当前无图", "正文", note_id=kept_history["id"])
        extra = self.save("同批第二条")
        self.store.bulk([selected["id"], extra["id"], kept_history["id"]], "trash")
        kept_rows = {note["id"]: self.store.get(note["id"]) for note in (kept_current, kept_history)}
        kept_versions = {identity: self.store.history(identity) for identity in kept_rows}
        old_backup = self.store.backup("manual")
        old_backup_bytes = old_backup.read_bytes()
        before = self.store.digest()
        result = self.store.bulk([selected["id"], extra["id"]], "purge", self.expected(selected, extra))
        self.assertEqual(result["count"], 2)
        for note in (selected, extra):
            self.assertIsNone(self.store.get(note["id"]))
            self.assertEqual(self.store.history(note["id"]), [])
        for identity in (current_only, history_only):
            self.assertIsNone(self.store.get_image(identity))
        for identity in (shared_current, shared_history, other_history):
            self.assertEqual(self.store.get_image(identity), images[identity])
        for identity, note in kept_rows.items():
            self.assertEqual(self.store.get(identity), note)
            self.assertEqual(self.store.history(identity), kept_versions[identity])
        self.assertEqual(old_backup.read_bytes(), old_backup_bytes)
        self.assertEqual(len(list((self.store.root / "backups").glob("*.db"))), 2)
        recovery = Store(self.root / "recovered")
        recovery.replace(result["backup"].read_bytes())
        self.assertEqual(recovery.digest(), before)
        for identity, data in images.items():
            self.assertEqual(recovery.get_image(identity), data)
        self.assertNotEqual(self.store.digest(), before)
        self.assert_valid()

    def test_purge_image_cleanup_failure_rolls_back_notes_history_and_images(self):
        image_id, data = png_image(20)
        note = self.save("图片", image_body(image_id), images={image_id: data})
        self.store.bulk([note["id"]], "trash")
        before = self.store.digest()
        connect = self.store.connect

        class FailImageDelete:
            def __init__(self, db):
                self.db = db

            def __getattr__(self, name):
                return getattr(self.db, name)

            def executemany(self, sql, params):
                if sql.startswith("DELETE FROM images"):
                    raise sqlite3.OperationalError("模拟图片清理失败")
                return self.db.executemany(sql, params)

        @contextmanager
        def failing_connect():
            with connect() as db:
                yield FailImageDelete(db)

        with patch.object(self.store, "connect", failing_connect):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.bulk([note["id"]], "purge")
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.store.get_image(image_id), data)
        backups = list((self.store.root / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        Store.validate_database(backups[0])
        self.assert_valid()

    def test_purge_all_leaves_valid_empty_digest_without_schema_changes(self):
        image_id, data = png_image(30)
        first = self.save("图片", image_body(image_id), images={image_id: data})
        self.store.save_version(first["id"])
        self.save("仅历史含图", "当前无图", note_id=first["id"])
        second = self.save("第二条")
        self.store.bulk([first["id"], second["id"]], "trash")
        schema = self.schema()
        result = self.store.bulk([first["id"], second["id"]], "purge")
        self.assertTrue(result["backup"].is_file())
        self.assertEqual(self.schema(), schema)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.store.list(trash=True), [])
        with self.store.connect() as db:
            for table in ("notes", "history", "images"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        empty_digest = hashlib.sha256(b"[[],[]]").hexdigest()
        self.assertEqual(self.store.digest(), empty_digest)
        self.assertEqual(Store(self.store.root).digest(), empty_digest)
        self.assert_valid()
        newly_created = self.save("全删后新建")
        self.assertEqual(self.store.version(newly_created["id"]), 1)

    def test_ai_cannot_trigger_purge_through_apply_or_organize(self):
        note = self.save()
        self.store.bulk([note["id"]], "trash")
        before = self.store.digest()
        with patch.object(self.store, "bulk") as bulk:
            with self.assertRaises(ValueError):
                self.store.apply([{"action": "purge", "id": note["id"]}])
            bulk.assert_not_called()
        self.assertEqual(self.store.digest(), before)
        ai = AI("https://ai.example.test/v1", "fake-key", "fake-model")
        with patch.object(ai, "complete", return_value={"reply": "不应执行", "changes": [{"action": "purge", "id": note["id"]}]}):
            with self.assertRaises(ValueError):
                ai.organize("删除", [note])
        self.assertEqual(self.store.digest(), before)


if __name__ == "__main__":
    unittest.main()
