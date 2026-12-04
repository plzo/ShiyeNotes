from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import struct
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from shiye.store import MAX_IMAGE_BYTES, PNG_SIGNATURE, StaleNoteError, Store


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=")
IMAGE_ID = hashlib.sha256(PNG).hexdigest()
BODY = f"插图\n![图片](shiye-image:{IMAGE_ID})"
STAMP = "2026-01-01T00:00:00.000000+00:00"


def legacy_digest(path: Path) -> str:
    """The released v1 hash, not an implementation of the v2 algorithm."""
    with closing(sqlite3.connect(path)) as db:
        notes = [list(row) for row in db.execute("SELECT id,title,body,category,tags,created_at,updated_at,deleted FROM notes ORDER BY id")]
        history = [list(row) for row in db.execute("SELECT * FROM history ORDER BY seq")]
    return hashlib.sha256(json.dumps([notes, history], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def create_v1(root: Path) -> Path:
    root.mkdir(parents=True)
    path = root / "notes.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS notes (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
                category TEXT NOT NULL, tags TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS notes_updated ON notes(updated_at DESC);
            CREATE TABLE IF NOT EXISTS history (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, note_id TEXT NOT NULL,
                saved_at TEXT NOT NULL, snapshot TEXT NOT NULL
            );
            PRAGMA user_version=1;
        """)
        original = dict(id="legacy", title="旧标题", body="旧正文", category="工作", tags=["旧标签"],
                        created_at=STAMP, updated_at=STAMP, deleted=0)
        db.execute("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?)",
                   ("legacy", "现标题", "现正文", "工作", '["旧标签"]', STAMP, STAMP, 0))
        db.execute("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?)",
                   ("trash", "回收站", "不丢失", "未分类", "[]", STAMP, STAMP, 1))
        db.execute("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)",
                   ("legacy", STAMP, json.dumps(original, ensure_ascii=False)))
        db.commit()
    return path


class StoreV2Tests(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("测试禁止真实联网"))
            guard.start()
            self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="store-v2-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "local")

    def snapshot_file(self, data=None, name="snapshot.db"):
        path = self.root / name
        path.write_bytes(self.store.snapshot() if data is None else data)
        return path

    def test_startup_migrates_same_database_with_v1_backup_and_old_sync_baseline(self):
        path = create_v1(self.root / "legacy")
        original = path.read_bytes()
        baseline = legacy_digest(path)
        Store.validate_database(path)
        migrated = Store(path.parent)
        self.assertEqual(migrated.path, path)
        self.assertEqual(migrated.digest(), baseline)
        self.assertEqual(migrated.get("legacy")["pinned"], 0)
        self.assertEqual([n["id"] for n in migrated.list(trash=True)], ["trash"])
        self.assertNotIn("pinned", json.loads(migrated.history("legacy")[0]["snapshot"]))
        with migrated.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM images").fetchone()[0], 0)
        backups = list((path.parent / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        Store.validate_database(backups[0])
        self.assertEqual(legacy_digest(backups[0]), baseline)
        with closing(sqlite3.connect(backups[0])) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(Store(path.parent).digest(), baseline)
        self.assertEqual(len(list((path.parent / "backups").glob("*.db"))), 1)
        self.assertNotEqual(path.read_bytes(), original)
        Store.validate_database(path)

    def test_startup_backup_failure_and_migration_failure_leave_v1_unchanged(self):
        path = create_v1(self.root / "legacy")
        before = path.read_bytes()
        with patch.object(Store, "backup", side_effect=OSError("备份失败")):
            with self.assertRaises(OSError):
                Store(path.parent)
        self.assertEqual(path.read_bytes(), before)

        # Fail after ALTER TABLE to verify real transactional DDL rollback.
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE images(id TEXT PRIMARY KEY, data BLOB NOT NULL)")
            db.commit()
            with self.assertRaises(sqlite3.OperationalError):
                Store._migrate_v1(db)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertNotIn("pinned", [row[1] for row in db.execute("PRAGMA table_info(notes)")])

    def test_new_unpinned_database_keeps_legacy_digest_shape(self):
        self.assertEqual(self.store.digest(), legacy_digest(self.store.path))
        note = self.store.save("标题", "正文")
        self.store.save("更新", "正文", note_id=note["id"], expected=note["updated_at"])
        self.assertEqual(self.store.digest(), legacy_digest(self.store.path))
        Store.validate_database(self.snapshot_file())

    def test_pinning_persists_orders_records_history_and_checks_expected(self):
        first = self.store.save("先写", "正文")
        second = self.store.save("后写", "正文")
        self.store.save_version(first["id"], first["updated_at"])
        with patch("shiye.store.now", return_value="2000-01-01T00:00:00+00:00"):
            pinned = self.store.set_pinned(first["id"], True, first["updated_at"])
        self.assertEqual(pinned["pinned"], 1)
        self.assertNotEqual(pinned["updated_at"], first["updated_at"])
        self.assertEqual(pinned["created_at"], first["created_at"])
        self.assertEqual([n["id"] for n in self.store.list()], [first["id"], second["id"]])
        self.assertEqual(json.loads(self.store.history(first["id"])[0]["snapshot"]), first)
        self.assertEqual(Store(self.store.root).get(first["id"]), pinned)
        self.assertNotEqual(self.store.digest(), legacy_digest(self.store.path))
        before = self.store.digest()
        for note_id, expected in ((first["id"], first["updated_at"]), ("missing", None)):
            with self.assertRaises(StaleNoteError):
                self.store.set_pinned(note_id, False, expected)
            self.assertEqual(self.store.digest(), before)
        self.store.save_version(first["id"], pinned["updated_at"])
        unpinned = self.store.set_pinned(first["id"], False, pinned["updated_at"])
        self.assertEqual(unpinned["pinned"], 0)
        self.assertEqual(json.loads(self.store.history(first["id"])[0]["snapshot"]), pinned)
        before = self.store.digest()
        for invalid in (2, "yes", None, 1.0):
            with self.assertRaises(ValueError):
                self.store.set_pinned(first["id"], invalid)
            self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.store.digest(), legacy_digest(self.store.path))
        Store.validate_database(self.snapshot_file())

    def test_manual_and_ai_updates_do_not_change_pin_or_discard_images(self):
        note = self.store.save("含图", BODY, images={IMAGE_ID: PNG})
        pinned = self.store.set_pinned(note["id"], True, note["updated_at"])
        edited = self.store.save("编辑", BODY, note_id=note["id"], expected=pinned["updated_at"])
        self.assertEqual(edited["pinned"], 1)
        self.store.apply([{"action": "update", "id": note["id"], "expected": edited["updated_at"],
                           "category": "AI分类", "pinned": 0}])
        changed = self.store.get(note["id"])
        self.assertEqual((changed["pinned"], changed["body"]), (1, BODY))
        self.assertEqual(self.store.get_image(IMAGE_ID), PNG)
        self.store.delete(note["id"])
        self.store.delete(note["id"], restore=True)
        self.assertEqual(self.store.get(note["id"])["pinned"], 1)
        self.assertEqual(self.store.get_image(IMAGE_ID), PNG)
        Store.validate_database(self.snapshot_file())

    def test_images_are_draft_only_until_saved_and_atomic_on_failed_note_writes(self):
        self.assertIsNone(self.store.get_image(IMAGE_ID))
        before = self.store.digest()
        for values, error in (({"title": "", "body": ""}, ValueError),
                              ({"title": "标题", "body": BODY, "note_id": "missing"}, StaleNoteError)):
            with self.assertRaises(error):
                self.store.save(**values, images={IMAGE_ID: PNG})
            self.assertEqual(self.store.digest(), before)
            self.assertIsNone(self.store.get_image(IMAGE_ID))
        original = self.store.save("现有", "正文")
        before = self.store.digest()
        with self.assertRaises(StaleNoteError):
            self.store.save("过期", BODY, note_id=original["id"], expected="stale", images={IMAGE_ID: PNG})
        self.assertEqual(self.store.digest(), before)
        self.assertIsNone(self.store.get_image(IMAGE_ID))
        self.assertEqual(self.store.history(original["id"]), [])
        with self.assertRaises(ValueError):
            self.store.save("缺图", BODY)
        self.store.save_version(original["id"])
        saved = self.store.save("含图", BODY, note_id=original["id"], expected=original["updated_at"], images={IMAGE_ID: PNG})
        self.assertEqual(self.store.get_image(IMAGE_ID), PNG)
        self.store.save("复用", BODY)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM images").fetchone()[0], 1)
        self.assertEqual(json.loads(self.store.history(saved["id"])[0]["snapshot"]), original)
        self.assertNotEqual(self.store.digest(), legacy_digest(self.store.path))

    def test_image_snapshot_roundtrip_between_two_peers_preserves_history_restore(self):
        original = self.store.save("图片笔记", BODY, images={IMAGE_ID: PNG})
        pinned = self.store.set_pinned(original["id"], True, original["updated_at"])
        self.store.save_version(original["id"], pinned["updated_at"])
        self.store.apply([{"action": "update", "id": original["id"], "expected": pinned["updated_at"],
                           "body": "当前正文不再含图"}])
        first_snapshot = self.store.snapshot()
        peer = Store(self.root / "peer")
        previous = peer.save("另一端旧内容", "替换前备份")
        backup = peer.replace(first_snapshot)
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT id FROM notes").fetchone()[0], previous["id"])
        self.assertEqual(peer.digest(), self.store.digest())
        self.assertEqual(peer.get_image(IMAGE_ID), PNG)
        self.assertEqual(peer.history(original["id"]), self.store.history(original["id"]))
        historical = json.loads(peer.history(original["id"])[0]["snapshot"])
        current = peer.get(original["id"])
        restored = peer.save(historical["title"], historical["body"], historical["category"], historical["tags"],
                             original["id"], current["updated_at"])
        self.assertEqual((restored["body"], restored["pinned"]), (BODY, 1))
        self.store.replace(peer.snapshot())
        self.assertEqual(self.store.digest(), peer.digest())
        self.assertEqual(self.store.get_image(IMAGE_ID), PNG)
        self.assertEqual(self.store.get(original["id"]), restored)
        Store.validate_database(self.snapshot_file())

    def test_backend_rejects_invalid_images_without_any_writes(self):
        oversized = PNG_SIGNATURE + b"x" * (MAX_IMAGE_BYTES - len(PNG_SIGNATURE) + 1)
        dimension_bombs = [PNG[:16] + struct.pack(">II", width, height) + PNG[24:]
                           for width, height in ((0, 1), (32769, 1), (5000, 5000))]
        invalid = [({"0" * 64: PNG}), ({IMAGE_ID.upper(): PNG}), ({IMAGE_ID: b"not png"}),
                   ({hashlib.sha256(b"file attachment").hexdigest(): b"file attachment"}),
                   ({hashlib.sha256(oversized).hexdigest(): oversized}), ({IMAGE_ID: bytearray(PNG)}),
                   ({IMAGE_ID: None}), ({None: PNG}), [(IMAGE_ID, PNG)]]
        invalid += [{hashlib.sha256(data).hexdigest(): data} for data in [PNG_SIGNATURE, *dimension_bombs]]
        before = self.store.digest()
        for images in invalid:
            with self.subTest(image_type=type(images).__name__):
                with self.assertRaises(ValueError):
                    self.store.save("非法图片", BODY, images=images)
                self.assertEqual(self.store.digest(), before)
                self.assertIsNone(self.store.get_image(IMAGE_ID))
        for body in ("![图片](shiye-image:../file)", "![图片](shiye-image:abc)"):
            with self.assertRaises(ValueError):
                self.store.save("非法引用", body)
        self.assertIsNone(self.store.get_image("missing"))

    def test_v2_validation_rejects_image_tampering_missing_history_images_and_attachments(self):
        note = self.store.save("有图", BODY, images={IMAGE_ID: PNG})
        self.store.save_version(note["id"])
        self.store.save("历史含图", "当前没有图片", note_id=note["id"])
        snapshot = self.store.snapshot()
        bomb = PNG[:16] + struct.pack(">II", 5000, 5000) + PNG[24:]
        mutations = [
            ("UPDATE images SET data=?", (b"not png",)),
            ("INSERT INTO images VALUES(?,?)", (hashlib.sha256(bomb).hexdigest(), bomb)),
            ("UPDATE images SET data=?", (PNG_SIGNATURE + b"different bytes",)),
            ("UPDATE images SET id=?", ("invalid-id",)),
            ("UPDATE images SET data=?", (PNG_SIGNATURE + b"x" * MAX_IMAGE_BYTES,)),
            ("DELETE FROM images", ()),
            ("CREATE TABLE attachments(id TEXT PRIMARY KEY,data BLOB)", ()),
            ("ALTER TABLE notes ADD COLUMN surprise TEXT", ()),
            ("UPDATE notes SET pinned=2", ()),
            ("UPDATE history SET snapshot=json_set(snapshot,'$.pinned',2)", ()),
            ("UPDATE history SET snapshot='not json'", ()),
            ("CREATE TRIGGER hidden AFTER UPDATE ON notes BEGIN DELETE FROM images; END", ()),
            ("CREATE VIEW hidden AS SELECT * FROM images", ()),
            ("UPDATE sqlite_sequence SET seq=0", ()),
        ]
        before = self.store.digest()
        for index, (sql, params) in enumerate(mutations):
            with self.subTest(sql=sql):
                path = self.snapshot_file(snapshot, f"invalid-{index}.db")
                with closing(sqlite3.connect(path)) as db:
                    db.execute(sql, params)
                    db.commit()
                with self.assertRaises(ValueError):
                    self.store.replace(path.read_bytes())
                self.assertEqual(self.store.digest(), before)
        self.assertFalse((self.store.root / "backups").exists())

    def test_validation_checks_image_table_constraints_and_preserves_size_limit(self):
        snapshot = self.store.snapshot()
        for declaration in ("id TEXT PRIMARY KEY, data TEXT NOT NULL", "id TEXT, data BLOB NOT NULL",
                            "data BLOB NOT NULL, id TEXT PRIMARY KEY", "id TEXT PRIMARY KEY, data BLOB",
                            "id TEXT PRIMARY KEY, data BLOB NOT NULL, extra TEXT"):
            with self.subTest(declaration=declaration):
                path = self.snapshot_file(snapshot)
                with closing(sqlite3.connect(path)) as db:
                    db.executescript(f"DROP TABLE images; CREATE TABLE images({declaration});")
                with self.assertRaises(ValueError):
                    Store.validate_database(path)
        path = self.snapshot_file(snapshot)
        with patch("shiye.store.MAX_DATABASE_BYTES", path.stat().st_size - 1):
            with self.assertRaises(ValueError):
                Store.validate_database(path)

    def test_v1_replace_migrates_temporary_database_backs_up_local_and_keeps_digest(self):
        legacy = create_v1(self.root / "download-v1")
        data = legacy.read_bytes()
        baseline = legacy_digest(legacy)
        local = self.store.save("本地旧内容", BODY, images={IMAGE_ID: PNG})
        before = self.store.digest()
        backup = self.store.replace(data)
        self.assertEqual(self.store.digest(), baseline)
        self.assertEqual(self.store.get("legacy")["pinned"], 0)
        self.assertIsNone(self.store.get_image(IMAGE_ID))
        self.assertIsNone(self.store.get(local["id"]))
        Store.validate_database(self.store.path)
        with self.store.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
        recovery = Store(self.root / "recover")
        recovery.replace(backup.read_bytes())
        self.assertEqual(recovery.digest(), before)
        self.assertEqual(recovery.get_image(IMAGE_ID), PNG)
        self.assertEqual(legacy.read_bytes(), data)
        self.assertFalse(list(self.store.root.glob("tmp*.db")))

    def test_replace_backup_and_atomic_rename_failures_preserve_local(self):
        local = self.store.save("本地", BODY, images={IMAGE_ID: PNG})
        peer = Store(self.root / "peer")
        peer.save("远端", "替换内容")
        incoming = peer.snapshot()
        before = self.store.digest()
        with patch.object(self.store, "backup", side_effect=OSError("备份失败")):
            with self.assertRaises(OSError):
                self.store.replace(incoming)
        self.assertEqual(self.store.digest(), before)
        original_replace = __import__("os").replace
        def fail_main_replacement(source, target):
            if Path(target) == self.store.path:
                raise OSError("原子替换失败")
            return original_replace(source, target)
        with patch("shiye.store.os.replace", side_effect=fail_main_replacement):
            with self.assertRaises(OSError):
                self.store.replace(incoming)
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.store.get(local["id"]), local)
        self.assertEqual(self.store.get_image(IMAGE_ID), PNG)
        self.assertEqual(len(list((self.store.root / "backups").glob("*.db"))), 1)
        self.assertFalse(list(self.store.root.glob("tmp*.db")))

    def test_failed_v1_replace_migration_never_replaces_or_backs_up_local(self):
        legacy = create_v1(self.root / "download-v1")
        self.store.save("本地", "不应改变")
        before = self.store.snapshot()
        with patch.object(Store, "_migrate_v1", side_effect=sqlite3.OperationalError("模拟迁移失败")):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.replace(legacy.read_bytes())
        self.assertEqual(self.store.snapshot(), before)
        protection = list((self.store.root / "backups").glob("*before-history-policy-incoming.db"))
        self.assertEqual(len(protection), 1)
        Store.validate_database(protection[0])
        self.assertFalse(list(self.store.root.glob("tmp*.db")))


if __name__ == "__main__":
    unittest.main()
