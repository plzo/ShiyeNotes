"""Isolated snapshot reconciliation tests; no user database or real network."""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from shiye.reconcile import reconcile_snapshots
from shiye.store import MANUAL_HISTORY_APPLICATION_ID, SCHEMA_VERSION, Store


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts" / "test-runs"
STAMP = "2026-01-01T00:00:00.000000+00:00"
LATER = "2026-02-01T00:00:00.000000+00:00"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=")
IMAGE_ID = hashlib.sha256(PNG).hexdigest()
IMAGE_BODY = f"![历史图片](shiye-image:{IMAGE_ID})"
SUFFIX = "（同步冲突副本）"


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("Tests must not use the network"))
            guard.start()
            self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="reconcile-tests-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.base = Store(self.root / "base-source")
        self.note = self.base.save("原始标题", "原始正文", "工作", ["标签"])
        self.base.save_version(self.note["id"], self.note["updated_at"])
        self.base.save("原始标题", "共同基线正文", "工作", ["标签"], note_id=self.note["id"])
        self.note = self.base.get(self.note["id"])
        self.base_data = self.base.snapshot()
        self.local = self.clone(self.base_data, "local-source")
        self.remote = self.clone(self.base_data, "remote-source")
        self.work = self.root / "work"
        self.counter = 0

    def clone(self, data, name):
        root = self.root / name
        root.mkdir()
        (root / "notes.db").write_bytes(data)
        return Store(root, migrate_history=False)

    def merge(self, base=None, local=None, remote=None, protected_ids=None):
        base = self.base_data if base is None else base
        local = self.local.snapshot() if local is None else local
        remote = self.remote.snapshot() if remote is None else remote
        before = [(store.path, store.path.read_bytes()) for store in (self.base, self.local, self.remote)]
        result = reconcile_snapshots(base, local, remote, self.work, protected_ids=protected_ids)
        self.assertEqual(set(result), {"data", "conflicts", "local_changes"})
        self.assertIsInstance(result["data"], bytes)
        self.assertIs(type(result["conflicts"]), int)
        self.assertIs(type(result["local_changes"]), bool)
        self.assertEqual(list(self.work.iterdir()), [])
        for path, content in before:
            self.assertEqual(path.read_bytes(), content, "must not touch the caller's live database")
        self.counter += 1
        store = self.clone(result["data"], f"result-{self.counter}")
        Store.validate_database(store.path)
        with store.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='notes_updated'").fetchone()[0],
                             "CREATE INDEX notes_updated ON notes(updated_at DESC)")
        return result, store

    @staticmethod
    def history(store, identity):
        with store.connect() as db:
            return [(row["saved_at"], json.loads(row["snapshot"])) for row in db.execute(
                "SELECT saved_at,snapshot FROM history WHERE note_id=? ORDER BY seq", (identity,))]

    def edit(self, store, body, title=None):
        note = store.get(self.note["id"])
        store.save_version(note["id"], note["updated_at"])
        return store.save(title or note["title"], body, note["category"], note["tags"],
                          note_id=note["id"], expected=note["updated_at"])

    def copies(self, store):
        return [note for note in store.list(all_locations=True) if note["id"] != self.note["id"]]

    def test_unchanged_and_single_sided_snapshots_keep_exact_bytes_and_versions(self):
        result, _ = self.merge()
        self.assertEqual(result, {"data": self.remote.snapshot(), "conflicts": 0, "local_changes": False})
        for side in ("local", "remote"):
            with self.subTest(side=side):
                store = getattr(self, side)
                self.edit(store, side)
                other = self.base_data
                data = store.snapshot()
                result, merged = self.merge(local=data if side == "local" else other,
                                            remote=data if side == "remote" else other)
                self.assertEqual(result["data"], data)
                self.assertEqual(result["conflicts"], 0)
                self.assertEqual(result["local_changes"], side == "local")
                self.assertEqual(self.history(merged, self.note["id"]), self.history(store, self.note["id"]))

    def test_equal_branches_return_remote_even_with_different_sqlite_layout(self):
        self.edit(self.local, "相同的更改")
        data = self.local.snapshot()
        with self.remote.connect() as db:
            # A physical rewrite with identical logical content must not make dirty.
            db.execute("VACUUM")
        self.remote = self.clone(data, "equal-peer")
        with self.remote.connect() as db:
            db.execute("VACUUM")
        remote_data = self.remote.snapshot()
        result, merged = self.merge(remote=remote_data)
        self.assertEqual(result, {"data": remote_data, "conflicts": 0, "local_changes": False})
        self.assertEqual(merged.get(self.note["id"]), self.local.get(self.note["id"]))

    def test_different_notes_merge_and_repeat_stably_without_timestamps(self):
        local_note = self.local.save("本地新增", "完整本地正文")
        remote_note = self.remote.save("远端新增", "完整远端正文")
        self.edit(self.local, "仅本地更新共同笔记")
        with patch("shiye.reconcile.now", side_effect=AssertionError("nonconflicting merge must not create timestamps")):
            result, merged = self.merge()
            again, _ = self.merge()
        self.assertEqual(result["data"], again["data"])
        self.assertEqual(result["conflicts"], 0)
        self.assertTrue(result["local_changes"])
        self.assertEqual(merged.get(local_note["id"]), local_note)
        self.assertEqual(merged.get(remote_note["id"]), remote_note)
        self.assertEqual(merged.get(self.note["id"]), self.local.get(self.note["id"]))
        # Applying a committed merge again does not create another conflict/history.
        stable, _ = self.merge(local=result["data"])
        self.assertEqual(stable["data"], result["data"])

    def test_existing_different_notes_can_both_be_updated(self):
        second = self.base.save("第二笔记", "原文")
        data = self.base.snapshot()
        self.local = self.clone(data, "two-local")
        self.remote = self.clone(data, "two-remote")
        self.edit(self.local, "第一笔记本地更新")
        self.remote.save("第二笔记远端标题", "第二笔记远端正文", note_id=second["id"])
        result, merged = self.merge(base=data)
        self.assertEqual(result["conflicts"], 0)
        self.assertEqual(merged.get(self.note["id"]), self.local.get(self.note["id"]))
        self.assertEqual(merged.get(second["id"]), self.remote.get(second["id"]))
        for source, identity in ((self.local, self.note["id"]), (self.remote, second["id"])):
            self.assertEqual(self.history(merged, identity), self.history(source, identity))
            self.assertEqual(merged.version(identity), source.version(identity))

    def test_same_note_conflict_preserves_local_and_complete_remote_copy(self):
        self.edit(self.local, "本地正文，不可覆盖", "本地标题")
        self.edit(self.remote, "远端正文，不可丢失", "远" * 200)
        self.remote.set_pinned(self.note["id"], True)
        with patch("shiye.reconcile.now", return_value=LATER):
            result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        self.assertTrue(result["local_changes"])
        self.assertEqual(merged.get(self.note["id"]), self.local.get(self.note["id"]))
        self.assertEqual(self.history(merged, self.note["id"]), self.history(self.local, self.note["id"]))
        copy, = self.copies(merged)
        self.assertEqual(str(uuid.UUID(copy["id"])), copy["id"])
        expected = {**self.remote.get(self.note["id"]), "id": copy["id"], "title": "远" * (200 - len(SUFFIX)) + SUFFIX,
                    "created_at": LATER, "updated_at": LATER, "deleted": 0}
        self.assertEqual(copy, expected)
        expected_history = [(saved, {**snapshot, "id": copy["id"]})
                            for saved, snapshot in self.history(self.remote, self.note["id"])]
        self.assertEqual(self.history(merged, copy["id"]), expected_history)
        self.assertEqual(merged.version(copy["id"]), self.remote.version(self.note["id"]))

    def test_each_note_field_counts_even_when_updated_at_is_unchanged(self):
        local_data = self.local.snapshot()
        mutations = (("title", "远端标题"), ("body", "远端正文"), ("category", "远端分类"),
                     ("tags", '["远端标签"]'), ("pinned", 1), ("deleted", 1),
                     ("created_at", STAMP), ("updated_at", STAMP))
        for field, value in mutations:
            with self.subTest(field=field):
                local = self.clone(local_data, f"field-local-{field}")
                remote = self.clone(local_data, f"field-remote-{field}")
                with local.connect() as db:
                    db.execute("UPDATE notes SET body='本地变动' WHERE id=?", (self.note["id"],))
                with remote.connect() as db:
                    db.execute(f"UPDATE notes SET {field}=? WHERE id=?", (value, self.note["id"]))
                result, merged = self.merge(local=local.snapshot(), remote=remote.snapshot())
                self.assertEqual(result["conflicts"], 1)
                self.assertEqual(merged.get(self.note["id"]), local.get(self.note["id"]))
                copy, = self.copies(merged)
                self.assertEqual(copy["body"], remote.get(self.note["id"])["body"])
                self.assertEqual(copy["deleted"], 0)

    def test_concurrent_same_id_creation_conflicts_different_ids_do_not(self):
        empty = Store(self.root / "empty")
        empty_data = empty.snapshot()
        local = self.clone(empty_data, "new-local")
        remote = self.clone(empty_data, "new-remote")
        left = local.save("新建本地", "内容L")
        right = remote.save("新建远端", "内容R")
        result, merged = self.merge(base=empty_data, local=local.snapshot(), remote=remote.snapshot())
        self.assertEqual(result["conflicts"], 0)
        self.assertEqual(len(merged.list()), 2)
        with remote.connect() as db:
            db.execute("UPDATE notes SET id=? WHERE id=?", (left["id"], right["id"]))
        result, merged = self.merge(base=empty_data, local=local.snapshot(), remote=remote.snapshot())
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(merged.get(left["id"]), left)
        self.assertEqual(sorted(note["body"] for note in merged.list()), ["内容L", "内容R"])

    def test_identical_note_updates_union_divergent_histories_not_conflict(self):
        for source, middle in ((self.local, "本地中间版本"), (self.remote, "远端中间版本")):
            with patch("shiye.store.now", return_value=STAMP):
                self.edit(source, middle)
            with patch("shiye.store.now", return_value=LATER):
                self.edit(source, "共同最终正文")
        self.assertEqual(self.local.get(self.note["id"]), self.remote.get(self.note["id"]))
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 0)
        history = self.history(merged, self.note["id"])
        self.assertEqual(len(history), 4)  # one shared base + one shared branch + two distinct intermediate versions
        self.assertEqual({entry[1]["body"] for entry in history},
                         {"原始正文", "共同基线正文", "本地中间版本", "远端中间版本"})
        self.assertEqual(merged.version(self.note["id"]), 5)

    def test_remote_hard_delete_against_local_edit_keeps_local_and_all_history(self):
        self.edit(self.local, "本地最新正文")
        self.remote.bulk([self.note["id"]], "trash")
        self.remote.bulk([self.note["id"]], "purge")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(merged.get(self.note["id"]), self.local.get(self.note["id"]))
        self.assertEqual(self.history(merged, self.note["id"]), self.history(self.local, self.note["id"]))
        self.assertEqual(len(merged.list()), 1)

    def test_local_hard_delete_against_remote_edit_does_not_resurrect_original(self):
        self.local.bulk([self.note["id"]], "trash")
        self.local.bulk([self.note["id"]], "purge")
        self.edit(self.remote, "远端编辑，保留为副本")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        self.assertIsNone(merged.get(self.note["id"]))
        copy, = merged.list()
        self.assertNotEqual(copy["id"], self.note["id"])
        self.assertEqual(copy["body"], "远端编辑，保留为副本")
        self.assertEqual(copy["deleted"], 0)
        self.assertEqual(merged.version(copy["id"]), self.remote.version(self.note["id"]))
        with merged.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history WHERE note_id=?", (self.note["id"],)).fetchone()[0], 0)

    def test_local_trash_against_remote_edit_keeps_exact_trash_and_active_copy(self):
        self.local.delete(self.note["id"])
        self.edit(self.remote, "回收站冲突的远端正文")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(merged.get(self.note["id"]), self.local.get(self.note["id"]))
        copy, = merged.list()
        self.assertEqual(copy["body"], "回收站冲突的远端正文")
        self.assertEqual(copy["deleted"], 0)
        self.assertEqual([note["id"] for note in merged.list(trash=True)], [self.note["id"]])

    def test_remote_trash_copy_is_active_and_one_sided_soft_or_hard_deletes_apply(self):
        self.edit(self.local, "本地修改")
        self.remote.delete(self.note["id"])
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        copy, = self.copies(merged)
        self.assertEqual(copy["deleted"], 0)
        self.assertEqual(copy["body"], self.note["body"])
        for action in ("soft", "hard"):
            if action == "hard":
                self.remote.bulk([self.note["id"]], "purge")
            data = self.remote.snapshot()
            for side in ("local", "remote"):
                with self.subTest(action=action, side=side):
                    result, merged = self.merge(local=data if side == "local" else self.base_data,
                                                remote=data if side == "remote" else self.base_data)
                    self.assertEqual(result["data"], data)
                    self.assertEqual(result["conflicts"], 0)
                    if action == "soft":
                        self.assertEqual(merged.get(self.note["id"])["deleted"], 1)
                    else:
                        self.assertIsNone(merged.get(self.note["id"]))

    def test_all_history_over_100_and_history_only_images_are_retained(self):
        with patch("shiye.store.now", return_value=STAMP):
            for index in range(105):
                body = IMAGE_BODY if index == 1 else f"本地完整历史 {index}"
                self.local.save_version(self.note["id"])
                self.local.save("含图的历史", body, note_id=self.note["id"], images={IMAGE_ID: PNG})
        remote_note = self.remote.save("远端无关新笔记", "远端正文")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 0)
        self.assertEqual(merged.get(remote_note["id"]), remote_note)
        self.assertEqual(self.history(merged, self.note["id"]), self.history(self.local, self.note["id"]))
        self.assertEqual(len(self.history(merged, self.note["id"])), 106)
        self.assertEqual(len(merged.history(self.note["id"])), 100)
        self.assertEqual(merged.version(self.note["id"]), 107)
        self.assertEqual(merged.get_image(IMAGE_ID), PNG)
        self.assertNotIn(IMAGE_ID, merged.get(self.note["id"])["body"])
        with merged.connect() as db:
            last = db.execute("SELECT max(seq) FROM history").fetchone()[0]
            self.assertEqual(db.execute("SELECT seq FROM sqlite_sequence WHERE name='history'").fetchone()[0], last)
        self.edit(merged, "合并后继续保存")
        self.assertEqual(merged.version(self.note["id"]), 108)
        Store.validate_database(merged.path)

    def test_conflict_copy_preserves_remote_history_only_image_and_local_image(self):
        self.local.save("本地图", IMAGE_BODY, note_id=self.note["id"], images={IMAGE_ID: PNG})
        # A second valid SHA for distinct image bytes; backend validates IHDR/hash.
        remote_png = PNG + b"remote"
        remote_id = hashlib.sha256(remote_png).hexdigest()
        self.remote.save("远端图", f"![图](shiye-image:{remote_id})", note_id=self.note["id"], images={remote_id: remote_png})
        self.edit(self.remote, "现在正文不再含图片")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        copy, = self.copies(merged)
        self.assertEqual(merged.get_image(IMAGE_ID), PNG)
        self.assertEqual(merged.get_image(remote_id), remote_png)
        self.assertTrue(any(remote_id in snapshot["body"] for _, snapshot in self.history(merged, copy["id"])))
        self.assertEqual(merged.version(copy["id"]), self.remote.version(self.note["id"]))

    def test_append_only_history_union_deduplicates_json_and_preserves_legitimate_repeats(self):
        extra = self.remote.save("另一个笔记", "不影响per-note version")
        record = self.note.copy()
        with self.local.connect() as db:
            for saved_at in (STAMP, LATER):
                db.execute("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)",
                           (record["id"], saved_at, json.dumps(record, ensure_ascii=False)))
        with self.remote.connect() as db:
            db.execute("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)",
                       (record["id"], LATER, json.dumps(record, sort_keys=True)))
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 0)
        history = self.history(merged, record["id"])
        self.assertEqual(len(history), 3)  # base once + max(two local, one remote) repeats
        self.assertEqual([entry[0] for entry in history[1:]], [STAMP, LATER])
        self.assertEqual(merged.version(record["id"]), 4)
        self.assertEqual(merged.version(extra["id"]), 1)
        self.assertEqual(merged.history(record["id"])[0]["version"], 3)

    def test_v1_migration_and_optional_historical_pinned_preserve_legacy_records(self):
        legacy = self.root / "legacy.db"
        legacy.write_bytes(self.base_data)
        with closing(sqlite3.connect(legacy)) as db:
            db.execute("DROP TABLE note_locations")
            db.execute("DROP TABLE folders")
            db.execute("DROP TABLE images")
            db.execute("ALTER TABLE notes DROP COLUMN pinned")
            for seq, text in db.execute("SELECT seq,snapshot FROM history").fetchall():
                record = json.loads(text)
                record.pop("pinned", None)
                db.execute("UPDATE history SET snapshot=? WHERE seq=?", (json.dumps(record, ensure_ascii=False), seq))
            db.execute("PRAGMA user_version=1")
            db.commit()
        legacy_data = legacy.read_bytes()
        Store.validate_database(legacy)
        legacy_local = self.clone(legacy_data, "legacy-local")
        legacy_remote = self.clone(legacy_data, "legacy-remote")
        self.edit(legacy_local, "本地新版正文")
        self.edit(legacy_remote, "远端新版正文")
        result, merged = self.merge(base=legacy_data, local=legacy_local.snapshot(), remote=legacy_remote.snapshot())
        self.assertEqual(result["conflicts"], 1)
        copy, = self.copies(merged)
        for identity in (self.note["id"], copy["id"]):
            self.assertNotIn("pinned", self.history(merged, identity)[0][1])
            self.assertEqual(merged.get(identity)["pinned"], 0)
        result, migrated = self.merge(base=legacy_data, local=legacy_data, remote=legacy_data)
        self.assertFalse(result["local_changes"])
        self.assertEqual(result["conflicts"], 0)
        self.assertEqual(migrated.get(self.note["id"])["pinned"], 0)
        self.assertEqual(legacy.read_bytes(), legacy_data)

    def test_folder_archive_trash_and_inbox_positions_survive_merge(self):
        folder = self.local.create_folder("项目资料")
        inbox = self.local.save("收件箱", "inbox")
        filed = self.local.save("文件夹中", "folder")
        archived = self.local.save("已归档", "archive")
        trashed = self.local.save("文件夹内回收", "trash")
        self.local.move_notes([filed["id"], trashed["id"]], folder_id=folder["id"])
        self.local.move_notes([archived["id"]], archived=True)
        self.local.delete(trashed["id"])
        remote = self.remote.save("另一端新增", "remote")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 0)
        self.assertEqual({note["id"] for note in merged.list()}, {self.note["id"], inbox["id"], remote["id"]})
        self.assertEqual([note["id"] for note in merged.list(folder_id=folder["id"])], [filed["id"]])
        self.assertEqual([note["id"] for note in merged.list(archived=True)], [archived["id"]])
        self.assertEqual([note["id"] for note in merged.list(trash=True)], [trashed["id"]])
        self.assertEqual(merged.location(trashed["id"])["folder_id"], folder["id"])
        merged.delete(trashed["id"], restore=True)
        self.assertEqual({note["id"] for note in merged.list(folder_id=folder["id"])}, {filed["id"], trashed["id"]})
        self.assertEqual(len(merged.list(all_locations=True)), 6)

    def test_same_note_folder_and_archive_conflict_copies_keep_each_source_position(self):
        local_folder = self.local.create_folder("本地文件夹")
        self.local.move_notes([self.note["id"]], folder_id=local_folder["id"])
        self.remote.move_notes([self.note["id"]], archived=True)
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(merged.get(self.note["id"]), self.local.get(self.note["id"]))
        self.assertEqual(merged.location(self.note["id"]), self.local.location(self.note["id"]))
        remote_copy, = self.copies(merged)
        self.assertEqual(merged.location(remote_copy["id"]), {"note_id": remote_copy["id"], "folder_id": "", "archived": 1})
        self.assertEqual([note["id"] for note in merged.list(archived=True)], [remote_copy["id"]])

    def test_location_only_change_with_same_timestamp_is_not_lost_or_treated_equal(self):
        folder = self.remote.create_folder("远端文件夹")
        with self.remote.connect() as db:
            db.execute("INSERT INTO note_locations VALUES(?,?,0)", (self.note["id"], folder["id"]))
        self.local.save("本机无关新增", "merge needed")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 0)
        self.assertEqual(merged.location(self.note["id"])["folder_id"], folder["id"])
        self.edit(self.local, "本地正文变更")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(merged.location(self.note["id"])["folder_id"], "")
        remote_copy, = [note for note in self.copies(merged) if note["title"].endswith(SUFFIX)]
        self.assertEqual(merged.location(remote_copy["id"])["folder_id"], folder["id"])

    def test_protected_note_remote_move_keeps_draft_position_and_creates_located_copy(self):
        self.remote.move_notes([self.note["id"]], archived=True)
        with self.remote.connect() as db:
            db.execute("UPDATE notes SET updated_at=? WHERE id=?", (self.note["updated_at"], self.note["id"]))
        result, merged = self.merge(protected_ids={self.note["id"]})
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(merged.get(self.note["id"]), self.note)
        self.assertEqual(merged.location(self.note["id"])["archived"], 0)
        remote_copy, = self.copies(merged)
        self.assertEqual(merged.location(remote_copy["id"])["archived"], 1)

    def test_empty_folder_changes_merge_without_note_changes_and_repeat_stably(self):
        left = self.local.create_folder("本地空文件夹")
        right = self.remote.create_folder("远端空文件夹")
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 0)
        self.assertTrue(result["local_changes"])
        self.assertEqual({folder["id"] for folder in merged.folders()}, {left["id"], right["id"]})
        again, _ = self.merge(local=result["data"])
        self.assertEqual(again["data"], result["data"])
        one_sided, _ = self.merge(local=self.base_data)
        self.assertEqual(one_sided["data"], self.remote.snapshot())
        self.assertFalse(one_sided["local_changes"])

    def test_equal_folder_names_canonicalize_local_id_and_remap_all_remote_locations(self):
        left = self.local.create_folder("Shared Folder")
        right = self.remote.create_folder("shared folder")
        local_note = self.local.save("本地分组笔记", "local")
        remote_note = self.remote.save("远端分组笔记", "remote")
        self.local.move_notes([local_note["id"]], folder_id=left["id"])
        self.remote.move_notes([remote_note["id"]], folder_id=right["id"])
        self.edit(self.local, "冲突本地")
        self.remote.move_notes([self.note["id"]], folder_id=right["id"])
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(merged.folders(), [left])
        self.assertEqual(merged.location(local_note["id"])["folder_id"], left["id"])
        self.assertEqual(merged.location(remote_note["id"])["folder_id"], left["id"])
        remote_copy, = [note for note in self.copies(merged) if note["title"].endswith(SUFFIX)]
        self.assertEqual(merged.location(remote_copy["id"])["folder_id"], left["id"])
        again, _ = self.merge(base=self.remote.snapshot(), local=result["data"])
        self.assertEqual(again["data"], result["data"])

    def test_same_folder_id_divergent_names_choose_local_without_losing_notes(self):
        folder = self.base.create_folder("共享原名")
        self.base.move_notes([self.note["id"]], folder_id=folder["id"])
        data = self.base.snapshot()
        self.local = self.clone(data, "rename-local")
        self.remote = self.clone(data, "rename-remote")
        for source, name in ((self.local, "本地改名"), (self.remote, "远端改名")):
            with source.connect() as db:
                db.execute("UPDATE folders SET name=? WHERE id=?", (name, folder["id"]))
        remote_note = self.remote.save("远端另一条", "remote")
        self.remote.move_notes([remote_note["id"]], folder_id=folder["id"])
        result, merged = self.merge(base=data)
        self.assertEqual(result["conflicts"], 0)
        self.assertEqual(merged.folders(), [{"id": folder["id"], "name": "本地改名"}])
        self.assertEqual({note["id"] for note in merged.list(folder_id=folder["id"])}, {self.note["id"], remote_note["id"]})

    def test_schema2_snapshot_is_migrated_without_pruning_raw_remote_history(self):
        self.base.save_version(self.note["id"])
        path = self.root / "raw-v2.db"
        path.write_bytes(self.base.snapshot())
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TABLE note_locations")
            db.execute("DROP TABLE folders")
            db.execute("PRAGMA application_id=0")
            db.execute("PRAGMA user_version=2")
            db.commit()
        raw = path.read_bytes()
        expected = self.base.digest()
        result, migrated = self.merge(base=raw, local=raw, remote=raw)
        self.assertEqual(result["conflicts"], 0)
        self.assertFalse(result["local_changes"])
        self.assertEqual(migrated.digest(), expected)
        self.assertEqual(len(self.history(migrated, self.note["id"])), 2)
        self.assertEqual(path.read_bytes(), raw)
        # A rewritten merge is marked manual-history and will not silently prune
        # the selected explicit versions when reopened as a live Store.
        self.local.save("local extra", "L")
        self.remote.save("remote extra", "R")
        _, merged = self.merge()
        with merged.connect() as db:
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], MANUAL_HISTORY_APPLICATION_ID)

    def test_all_inputs_strictly_validated_before_any_fastpath_and_cleanup_on_failure(self):
        malformed = self.root / "malformed.db"
        mutations = (
            "PRAGMA user_version=99",
            "CREATE TABLE extra(value TEXT)",
            "CREATE TRIGGER hidden AFTER UPDATE ON notes BEGIN DELETE FROM history; END",
            "UPDATE notes SET pinned=2",
            "UPDATE notes SET tags='not json'",
            "UPDATE history SET snapshot='not json'",
            "UPDATE history SET note_id='missing'",
            "DELETE FROM sqlite_sequence",
            "UPDATE sqlite_sequence SET seq=-1",
            "CREATE INDEX surprise ON history(note_id)",
            "INSERT INTO folders VALUES('empty-name','   ')",
            "INSERT INTO note_locations VALUES('missing-note','',1)",
            "INSERT INTO note_locations SELECT id,'missing-folder',0 FROM notes",
            "INSERT INTO note_locations SELECT id,'',0 FROM notes",
            "INSERT INTO note_locations SELECT id,'not-exclusive',1 FROM notes",
        )
        invalid = [b"", b"not sqlite"]
        for sql in mutations:
            malformed.write_bytes(self.base_data)
            with closing(sqlite3.connect(malformed)) as db:
                db.execute(sql)
                db.commit()
            invalid.append(malformed.read_bytes())
        for data in invalid:
            for position in range(3):
                with self.subTest(size=len(data), position=position):
                    inputs = [self.base_data] * 3
                    inputs[position] = data
                    with self.assertRaises(ValueError):
                        reconcile_snapshots(*inputs, self.work)
                    self.assertEqual(list(self.work.iterdir()), [])
        for data in (None, bytearray(self.base_data), "not bytes"):
            with self.subTest(type=type(data).__name__):
                with self.assertRaises(ValueError):
                    reconcile_snapshots(self.base_data, self.base_data, data, self.work)
                self.assertEqual(list(self.work.iterdir()), [])

    def test_final_validation_rejects_invalid_output_without_leaving_temp_files(self):
        self.local.save("本地新增", "L")
        self.remote.save("远端新增", "R")
        validate = Store.validate_database
        calls = []

        def reject_merged(path):
            calls.append(path)
            if path.parent.name == "merged":
                raise ValueError("模拟最终验证失败")
            return validate(path)

        with patch.object(Store, "validate_database", side_effect=reject_merged):
            with self.assertRaisesRegex(ValueError, "模拟最终验证失败"):
                reconcile_snapshots(self.base_data, self.local.snapshot(), self.remote.snapshot(), self.work)
        self.assertEqual(len(calls), 4)
        self.assertEqual(list(self.work.iterdir()), [])

    def test_union_does_not_double_shared_base_history_and_sorts_new_versions(self):
        base_history = self.history(self.base, self.note["id"])
        for source, label, saved_at in ((self.local, "稍后本地版本", LATER), (self.remote, "较早远端版本", STAMP)):
            record = {**self.note, "body": label}
            with source.connect() as db:
                db.execute("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)",
                           (self.note["id"], saved_at, json.dumps(record, ensure_ascii=False)))
        result, merged = self.merge()
        self.assertEqual(result["conflicts"], 0)
        history = self.history(merged, self.note["id"])
        self.assertEqual(history[:len(base_history)], base_history)
        self.assertEqual([record["body"] for _, record in history[len(base_history):]],
                         ["较早远端版本", "稍后本地版本"])
        self.assertEqual(merged.version(self.note["id"]), 4)

    def test_remote_subsumes_local_without_manufacturing_dirty_or_reencoding(self):
        self.edit(self.local, "双方相同更改")
        local_data = self.local.snapshot()
        self.remote = self.clone(local_data, "subsuming-remote")
        self.remote.save("额外远端笔记", "只在远端")
        remote_data = self.remote.snapshot()
        with patch("shiye.reconcile.now", side_effect=AssertionError("no timestamp for an unchanged result")):
            result, _ = self.merge(remote=remote_data)
        self.assertEqual(result, {"data": remote_data, "conflicts": 0, "local_changes": False})

    def test_protected_merge_keeps_union_of_images_for_existing_unsaved_drafts(self):
        with self.base.connect() as db:
            db.execute("INSERT INTO images VALUES(?,?)", (IMAGE_ID, PNG))
        base = self.base.snapshot()
        self.local = self.clone(base, "draft-local")
        self.edit(self.remote, "远端修改且没有本地未引用图片")
        result, merged = self.merge(base=base, protected_ids={self.note["id"]})
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(merged.get_image(IMAGE_ID), PNG)
        merged.save("草稿仍可引用原图", IMAGE_BODY, note_id=self.note["id"], expected=self.note["updated_at"])
        Store.validate_database(merged.path)

    def test_protected_draft_image_survives_remote_purge_of_another_note(self):
        image_note = self.base.save("含图的另一笔记", IMAGE_BODY, images={IMAGE_ID: PNG})
        base = self.base.snapshot()
        self.local = self.clone(base, "image-purge-local")
        self.remote = self.clone(base, "image-purge-remote")
        self.remote.bulk([image_note["id"]], "trash")
        self.remote.bulk([image_note["id"]], "purge")
        self.assertIsNone(self.remote.get_image(IMAGE_ID))
        result, merged = self.merge(base=base, protected_ids={self.note["id"]})
        self.assertEqual(result["conflicts"], 0)
        self.assertTrue(result["local_changes"])
        self.assertIsNone(merged.get(image_note["id"]))
        self.assertEqual(merged.get_image(IMAGE_ID), PNG)
        merged.save("草稿引用图片", IMAGE_BODY, note_id=self.note["id"], expected=self.note["updated_at"])

    def test_protected_editor_keeps_original_timestamps_even_when_local_equals_base(self):
        self.edit(self.remote, "远端更新不能覆盖未保存的编辑器")
        result, merged = self.merge(protected_ids=frozenset({self.note["id"]}))
        self.assertEqual(result["conflicts"], 1)
        self.assertTrue(result["local_changes"])
        self.assertEqual(merged.get(self.note["id"]), self.note)
        copy, = self.copies(merged)
        self.assertEqual(copy["body"], "远端更新不能覆盖未保存的编辑器")
        saved = merged.save("编辑器稍后保存", "草稿", note_id=self.note["id"], expected=self.note["updated_at"])
        self.assertEqual(saved["body"], "草稿")

    def test_protected_remote_delete_keeps_original_and_no_remote_change_has_no_conflict(self):
        self.remote.bulk([self.note["id"]], "trash")
        for hard in (False, True):
            if hard:
                self.remote.bulk([self.note["id"]], "purge")
            result, merged = self.merge(protected_ids={self.note["id"]})
            self.assertEqual(result["conflicts"], 1)
            self.assertEqual(merged.get(self.note["id"]), self.note)
            if hard:
                self.assertEqual(len(merged.list()), 1)
            else:
                copy, = self.copies(merged)
                self.assertEqual(copy["deleted"], 0)
        result, _ = self.merge(remote=self.base_data, protected_ids={self.note["id"]})
        self.assertEqual(result["conflicts"], 0)
        self.assertFalse(result["local_changes"])

    def test_missing_protected_id_is_ignored_and_same_remote_note_does_not_conflict(self):
        self.local.bulk([self.note["id"]], "trash")
        self.local.bulk([self.note["id"]], "purge")
        result, merged = self.merge(protected_ids={self.note["id"], "missing"})
        self.assertEqual(result["conflicts"], 0)
        self.assertIsNone(merged.get(self.note["id"]))
        result, _ = self.merge(local=self.base_data, remote=self.base_data, protected_ids={self.note["id"]})
        self.assertEqual(result["conflicts"], 0)
        self.assertFalse(result["local_changes"])


if __name__ == "__main__":
    unittest.main()
