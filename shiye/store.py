from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import struct
from contextlib import closing, contextmanager
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 2
MAX_DATABASE_BYTES = 512 * 1024 * 1024  # Sync/import snapshot safety cap, not a local library quota.
MAX_GITHUB_FILE_BYTES = 100 * 1024 * 1024  # GitHub single-file API limit; unrelated to chunked snapshots.
MAX_LEGACY_DATABASE_BYTES = 45 * 1024 * 1024  # Base64 JSON must fit Transport's 70 MiB response cap.
MAX_NOTE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 24_000_000
MAX_IMAGE_DIMENSION = 32_768
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
NOTE_COLUMNS_V1 = "id,title,body,category,tags,created_at,updated_at,deleted"
IMAGE_REFERENCE = re.compile(r"!\[[^\]\r\n]*\]\(shiye-image:([^)]*)\)")


def validate_image(image_id: str, data: bytes) -> None:
    if (not isinstance(image_id, str) or re.fullmatch(r"[0-9a-f]{64}", image_id) is None
            or not isinstance(data, bytes) or len(data) > MAX_IMAGE_BYTES
            or not data.startswith(PNG_SIGNATURE) or hashlib.sha256(data).hexdigest() != image_id):
        raise ValueError("图片必须为不超过 8 MiB 的 PNG 原始字节，且 ID 必须匹配 SHA256。")
    if len(data) < 33 or data[8:16] != b"\x00\x00\x00\rIHDR":
        raise ValueError("PNG 图片头无效。")
    width, height = struct.unpack(">II", data[16:24])
    if not (0 < width <= MAX_IMAGE_DIMENSION and 0 < height <= MAX_IMAGE_DIMENSION
            and width * height <= MAX_IMAGE_PIXELS):
        raise ValueError("图片尺寸过大，最多 2400 万像素、单边 32768 像素。")


def image_references(body: str) -> set[str]:
    identities = set(IMAGE_REFERENCE.findall(body))
    if any(re.fullmatch(r"[0-9a-f]{64}", identity) is None for identity in identities):
        raise ValueError("笔记图片引用无效。")
    return identities


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def validate_note(title: str, body: str, category: str, tags: list[str]) -> None:
    if not isinstance(title, str) or not isinstance(body, str) or not isinstance(category, str):
        raise ValueError("标题、正文和分类必须是文字。")
    if not title.strip() and not body.strip():
        raise ValueError("请先输入笔记内容。")
    if len(title) > 200 or len(body) > 500_000 or len(category) > 80:
        raise ValueError("标题限 200 字、正文限 50 万字、分类限 80 字。")
    if not isinstance(tags, list) or len(tags) > 20 or any(not isinstance(t, str) or len(t) > 50 for t in tags):
        raise ValueError("最多 20 个标签，每个标签限 50 字。")


def _note_text_bytes(title: str, body: str, category: str, tags: list[str]) -> int:
    return sum(len(text.encode("utf-8")) for text in
               (title, body, category, json.dumps(tags, ensure_ascii=False)))


def _check_note_bytes(text_bytes: int, image_bytes: int) -> None:
    if text_bytes + image_bytes > MAX_NOTE_BYTES:
        raise ValueError("每篇笔记合计限 32 MiB（文字与去重图片）；正文限 50 万字、单张 PNG 限 8 MiB。")


class StaleNoteError(ValueError):
    pass


class Store:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "notes.db"
        self.lock = threading.RLock()
        with self.lock:
            with self.connect() as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, 1, SCHEMA_VERSION):
                    raise ValueError("数据库版本较新，请升级拾页后再打开。")
                if version == 0:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("""CREATE TABLE notes (
                        id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
                        category TEXT NOT NULL, tags TEXT NOT NULL,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                        deleted INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0
                    )""")
                    db.execute("CREATE INDEX notes_updated ON notes(updated_at DESC)")
                    db.execute("""CREATE TABLE history (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT, note_id TEXT NOT NULL,
                        saved_at TEXT NOT NULL, snapshot TEXT NOT NULL
                    )""")
                    db.execute("CREATE TABLE images (id TEXT PRIMARY KEY, data BLOB NOT NULL)")
                    db.execute("PRAGMA user_version=2")
            if version == 1:
                self.validate_database(self.path)
                self.backup("before-migration-v2")
                with self.connect() as db:
                    self._migrate_v1(db)

    @staticmethod
    def _migrate_v1(db) -> None:
        # Explicit BEGIN keeps SQLite DDL and user_version in one rollbackable transaction.
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("待升级的数据库版本已变化。")
            db.execute("ALTER TABLE notes ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE TABLE images (id TEXT PRIMARY KEY, data BLOB NOT NULL)")
            db.execute("PRAGMA user_version=2")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _note(row) -> dict:
        result = dict(row)
        result["tags"] = json.loads(result["tags"])
        return result

    def list(self, query="", category="", days=0, trash=False, *, summary=False) -> list[dict]:
        # instr rather than LIKE: literal fragments including '%' and '_' are safe.
        clauses = ["deleted=?"]
        params: list = [int(trash)]
        if query:
            clauses.append("(instr(lower(title),lower(?))>0 OR instr(lower(body),lower(?))>0 OR instr(lower(tags),lower(?))>0)")
            params += [query] * 3
        if category:
            clauses.append("category=?")
            params.append(category)
        if days:
            clauses.append("julianday(updated_at)>=julianday('now')-?")
            params.append(int(days))
        columns = ("id,title,substr(body,1,400) AS body,category,tags,created_at,updated_at,deleted,pinned" if summary else "*")
        with self.lock, self.connect() as db:
            return [self._note(row) for row in db.execute("SELECT " + columns + " FROM notes WHERE " + " AND ".join(clauses) + " ORDER BY pinned DESC,updated_at DESC", params)]

    def categories(self, trash=False) -> list[str]:
        with self.lock, self.connect() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT category FROM notes WHERE deleted=? ORDER BY category", (int(trash),))]

    def get(self, note_id: str) -> dict | None:
        with self.lock, self.connect() as db:
            row = db.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()
            return self._note(row) if row else None

    def get_image(self, image_id: str) -> bytes | None:
        with self.lock, self.connect() as db:
            row = db.execute("SELECT data FROM images WHERE id=?", (image_id,)).fetchone()
            return row["data"] if row else None

    @staticmethod
    def _check_images(db, body: str) -> int:
        total = 0
        for image_id in image_references(body):
            row = db.execute("SELECT length(data) FROM images WHERE id=?", (image_id,)).fetchone()
            if row is None:
                raise ValueError("笔记引用的图片不存在，请重新粘贴后保存。")
            total += row[0]
        return total

    def _save(self, db, title, body, category, tags, note_id=None, expected=None) -> dict:
        validate_note(title, body, category, tags)
        image_bytes = self._check_images(db, body)
        timestamp = now()
        old = db.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone() if note_id else None
        if note_id and not old:
            raise StaleNoteError("笔记已不存在，请刷新。")
        if old and expected is not None and old["updated_at"] != expected:
            raise StaleNoteError("笔记在操作期间发生变化，请刷新后重试，避免覆盖新内容。")
        if not title.strip():
            plain_body = re.sub(r"[#*_`~>]", "", IMAGE_REFERENCE.sub("图片", body))
            title = " ".join(plain_body.split())[:24] or "未命名笔记"
        normalized_title = title.strip()
        normalized_category = category.strip() or "未分类"
        normalized_tags = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
        # The same transaction has already staged draft images. SQL lengths avoid
        # loading existing PNGs and keep manual/AI writes under the identical cap.
        _check_note_bytes(_note_text_bytes(normalized_title, body, normalized_category, normalized_tags), image_bytes)
        if old and not old["deleted"] and (old["title"], old["body"], old["category"], json.loads(old["tags"])) == (normalized_title, body, normalized_category, normalized_tags):
            return self._note(old)  # No new history, timestamp or dirty database for unchanged saves.
        if old:
            db.execute("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)", (note_id, timestamp, json.dumps(self._note(old), ensure_ascii=False)))
        result = {"id": note_id or str(uuid.uuid4()), "title": normalized_title,
                  "body": body, "category": normalized_category, "tags": normalized_tags,
                  "created_at": old["created_at"] if old else timestamp, "updated_at": timestamp,
                  "deleted": 0, "pinned": old["pinned"] if old else 0}
        db.execute("INSERT OR REPLACE INTO notes VALUES(?,?,?,?,?,?,?,?,?)", (*[result[k] for k in ("id", "title", "body", "category")], json.dumps(result["tags"], ensure_ascii=False), result["created_at"], timestamp, 0, result["pinned"]))
        return result

    def save(self, title, body, category="未分类", tags=None, note_id=None, expected=None, *, images: dict[str, bytes] | None = None):
        if images is not None and not isinstance(images, dict):
            raise ValueError("图片必须使用 SHA256 到 PNG 字节的字典。")
        images = dict(images or {})
        for image_id, data in images.items():
            validate_image(image_id, data)
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for image_id, data in images.items():
                db.execute("INSERT OR IGNORE INTO images(id,data) VALUES(?,?)", (image_id, data))
            return self._save(db, title, body, category, tags or [], note_id, expected)

    def set_pinned(self, note_id: str, pinned: bool, expected=None) -> dict:
        if type(pinned) not in (bool, int) or pinned not in (0, 1):
            raise ValueError("置顶状态必须为布尔值。")
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()
            if old is None:
                raise StaleNoteError("笔记已不存在，请刷新。")
            if expected is not None and old["updated_at"] != expected:
                raise StaleNoteError("笔记在操作期间发生变化，请刷新后重试，避免覆盖新内容。")
            timestamp = now()
            db.execute("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)",
                       (note_id, timestamp, json.dumps(self._note(old), ensure_ascii=False)))
            db.execute("UPDATE notes SET pinned=?,updated_at=? WHERE id=?", (int(pinned), timestamp, note_id))
            return {**self._note(old), "pinned": int(pinned), "updated_at": timestamp}

    def delete(self, note_id: str, restore=False):
        with self.lock, self.connect() as db:
            old = db.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()
            if not old:
                raise ValueError("笔记不存在。")
            db.execute("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)", (note_id, now(), json.dumps(self._note(old), ensure_ascii=False)))
            db.execute("UPDATE notes SET deleted=?,updated_at=? WHERE id=?", (0 if restore else 1, now(), note_id))

    def bulk(self, note_ids: list[str], action: str, expected: dict[str, str] | None = None) -> dict:
        """Apply an explicit user batch; count actual changes, with a Path backup for purge.

        This is not an AI action: apply() retains its create/update-only whitelist.
        Purge removes local notes/history/images, never backups or remote Git history.
        """
        if not isinstance(action, str) or action not in {"trash", "restore", "pin", "unpin", "purge"}:
            raise ValueError("不支持的批量操作。")
        if (not isinstance(note_ids, list) or not note_ids
                or any(not isinstance(identity, str) or not identity.strip() or len(identity) > 100 for identity in note_ids)):
            raise ValueError("请选择笔记，笔记 ID 必须为 1 至 100 字的非空文字。")
        identities = list(dict.fromkeys(note_ids))
        if expected is not None:
            if (not isinstance(expected, dict)
                    or any(not isinstance(key, str) or not isinstance(value, str) for key, value in expected.items())):
                raise ValueError("笔记版本必须为 ID 到更新时间的字典。")
            expected = dict(expected)
            if any(identity not in expected for identity in identities):
                raise StaleNoteError("缺少选中笔记的版本，请刷新后重试。")
        with self.lock, self.connect() as db:
            if action == "purge":
                db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            selected = []
            for identity in identities:
                old = db.execute("SELECT * FROM notes WHERE id=?", (identity,)).fetchone()
                if old is None:
                    raise StaleNoteError("笔记已不存在，请刷新。")
                if expected is not None and old["updated_at"] != expected[identity]:
                    raise StaleNoteError("笔记在操作期间发生变化，请刷新后重试，避免覆盖新内容。")
                if ((action == "trash" and old["deleted"] != 0)
                        or (action in {"restore", "purge"} and old["deleted"] != 1)):
                    raise ValueError("移入回收站只允许活动笔记，恢复和永久删除只允许回收站笔记。")
                selected.append(old)
            if action == "purge":
                # The reserved write lock is already held, but no rows have changed.
                # backup() reads via a separate connection, avoiding backup-on-writer hangs.
                backup = self.backup("before-purge")
                candidates = set()
                for old in selected:
                    candidates.update(image_references(old["body"]))
                    for row in db.execute("SELECT snapshot FROM history WHERE note_id=?", (old["id"],)):
                        candidates.update(image_references(json.loads(row["snapshot"])["body"]))
                params = [(identity,) for identity in identities]
                db.executemany("DELETE FROM history WHERE note_id=?", params)
                db.executemany("DELETE FROM notes WHERE id=?", params)
                if candidates:
                    retained = set()
                    for row in db.execute("SELECT body FROM notes"):
                        retained.update(image_references(row["body"]))
                    for row in db.execute("SELECT snapshot FROM history"):
                        retained.update(image_references(json.loads(row["snapshot"])["body"]))
                    db.executemany("DELETE FROM images WHERE id=?", [(identity,) for identity in candidates - retained])
                return {"count": len(selected), "backup": backup}
            field = "deleted" if action in {"trash", "restore"} else "pinned"
            value = int(action in {"trash", "pin"})
            count = 0
            for old in selected:
                if old[field] == value:
                    continue
                timestamp = now()
                db.execute("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)",
                           (old["id"], timestamp, json.dumps(self._note(old), ensure_ascii=False)))
                db.execute(f"UPDATE notes SET {field}=?,updated_at=? WHERE id=?", (value, timestamp, old["id"]))
                count += 1
            return {"count": count}

    def history(self, note_id):
        with self.lock, self.connect() as db:
            # One read transaction keeps numbering consistent with concurrent writers.
            db.execute("BEGIN")
            total = db.execute("SELECT count(*) FROM history WHERE note_id=?", (note_id,)).fetchone()[0]
            return [{**dict(row), "version": total - offset} for offset, row in enumerate(
                db.execute("SELECT * FROM history WHERE note_id=? ORDER BY seq DESC LIMIT 100", (note_id,)))]

    def version(self, note_id: str) -> int:
        with self.lock, self.connect() as db:
            row = db.execute("SELECT (SELECT count(*) FROM history WHERE note_id=notes.id)+1 FROM notes WHERE id=?",
                             (note_id,)).fetchone()
            if row is None:
                raise ValueError("笔记不存在。")
            return row[0]

    def digest(self) -> str:
        with self.lock, self.connect() as db:
            # Keep the v1 baseline byte-for-byte compatible after a metadata-only migration.
            extended = db.execute("SELECT 1 FROM notes WHERE pinned<>0 LIMIT 1").fetchone() is not None
            images = [[row["id"], hashlib.sha256(row["data"]).hexdigest()]
                      for row in db.execute("SELECT id,data FROM images ORDER BY id")]
            extended = extended or bool(images)
            columns = "*" if extended else NOTE_COLUMNS_V1
            value = [list(row) for row in db.execute(f"SELECT {columns} FROM notes ORDER BY id")]
            history = [list(row) for row in db.execute("SELECT * FROM history ORDER BY seq")]
        content = [value, history, images] if extended else [value, history]
        return hashlib.sha256(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()

    def snapshot(self, *, for_backup=False) -> bytes:
        """Bound sync/export snapshots; local recovery backups may exceed the sync cap."""
        with self.lock:
            if not for_backup and self.path.stat().st_size > MAX_DATABASE_BYTES:
                raise ValueError("数据库超过 512 MiB 同步/导入快照安全上限；本地笔记已保留，仍可保存和备份。")
            handle, path = tempfile.mkstemp(suffix=".db", dir=self.root)
            os.close(handle)
            try:
                with self.connect() as source, closing(sqlite3.connect(path)) as target:
                    source.backup(target)
                if not for_backup and Path(path).stat().st_size > MAX_DATABASE_BYTES:
                    raise ValueError("数据库超过 512 MiB 同步/导入快照安全上限；本地笔记已保留，仍可保存和备份。")
                return Path(path).read_bytes()
            finally:
                Path(path).unlink(missing_ok=True)

    def export_database(self, path: Path) -> Path:
        """Stream SQLite backup to a chosen file without materializing the whole library."""
        path = Path(path)
        if path.resolve() == self.path.resolve():
            raise ValueError("备份路径不能覆盖正在使用的数据库。")
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, filename = tempfile.mkstemp(prefix=".shiye-backup-", suffix=".db", dir=path.parent)
        os.close(handle)
        staging = Path(filename)
        try:
            with self.lock, self.connect() as source, closing(sqlite3.connect(staging)) as target:
                source.backup(target)
            os.replace(staging, path)
            return path
        finally:
            staging.unlink(missing_ok=True)

    def backup(self, reason="manual") -> Path:
        directory = self.root / "backups"
        directory.mkdir(exist_ok=True)
        path = directory / f"notes-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}-{reason}.db"
        return self.export_database(path)

    @staticmethod
    def validate_database(path: Path) -> None:
        if not path.is_file() or path.stat().st_size > MAX_DATABASE_BYTES:
            raise ValueError("数据库不存在或超过 512 MiB 同步/导入快照安全上限。")
        try:
            with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if db.execute("PRAGMA quick_check").fetchall() != [("ok",)] or version not in (1, SCHEMA_VERSION):
                    raise ValueError("数据库损坏或版本不兼容。")
                schemas = {
                    "notes": [("id", "TEXT", 0, None, 1), ("title", "TEXT", 1, None, 0),
                              ("body", "TEXT", 1, None, 0), ("category", "TEXT", 1, None, 0),
                              ("tags", "TEXT", 1, None, 0), ("created_at", "TEXT", 1, None, 0),
                              ("updated_at", "TEXT", 1, None, 0), ("deleted", "INTEGER", 1, "0", 0)],
                    "history": [("seq", "INTEGER", 0, None, 1), ("note_id", "TEXT", 1, None, 0),
                                ("saved_at", "TEXT", 1, None, 0), ("snapshot", "TEXT", 1, None, 0)],
                }
                if version == 2:
                    schemas["notes"].append(("pinned", "INTEGER", 1, "0", 0))
                    schemas["images"] = [("id", "TEXT", 0, None, 1), ("data", "BLOB", 1, None, 0)]
                # Check SQL constraints as well as columns: PRAGMA alone misses CHECK,
                # foreign keys, conflict clauses, and missing AUTOINCREMENT semantics.
                definitions = {
                    "notes": "CREATE TABLE notes (id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL, "
                             "category TEXT NOT NULL, tags TEXT NOT NULL, created_at TEXT NOT NULL, "
                             "updated_at TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0"
                             + (", pinned INTEGER NOT NULL DEFAULT 0" if version == 2 else "") + ")",
                    "history": "CREATE TABLE history (seq INTEGER PRIMARY KEY AUTOINCREMENT, note_id TEXT NOT NULL, "
                               "saved_at TEXT NOT NULL, snapshot TEXT NOT NULL)",
                    "images": "CREATE TABLE images (id TEXT PRIMARY KEY, data BLOB NOT NULL)",
                    "sqlite_sequence": "CREATE TABLE sqlite_sequence(name,seq)",
                }

                def normalized(sql):
                    # Ignore formatting and identifier quoting, but never discard SQL
                    # inside expressions: e.g. NOT NULL cannot be weakened by a CHECK.
                    return re.sub(r'[\s"`\[\]]', "", sql or "").upper().replace("IFNOTEXISTS", "", 1)

                objects = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master").fetchall()
                allowed = set(schemas) | {"sqlite_sequence"}
                automatic_indexes = {f"sqlite_autoindex_{table}_1": table for table in ("notes", "images") if table in schemas}
                for kind, name, table, sql in objects:
                    if kind == "table" and name in allowed:
                        if normalized(sql) != normalized(definitions[name]):
                            raise ValueError("这不是约束兼容的拾页笔记数据库。")
                    elif kind == "index":
                        if sql is None:
                            if automatic_indexes.get(name) != table:
                                raise ValueError("数据库包含不兼容的自动索引。")
                        elif (name != "notes_updated" or table != "notes" or
                              normalized(sql) != normalized("CREATE INDEX notes_updated ON notes(updated_at DESC)")):
                            raise ValueError("数据库包含不兼容的索引。")
                    else:
                        raise ValueError("不接受带有额外表、触发器或视图的数据库。")
                for table, schema in schemas.items():
                    kind = db.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone()
                    actual = [(r[1], r[2].upper(), r[3], r[4], r[5]) for r in db.execute(f"PRAGMA table_xinfo({table})")]
                    if not kind or kind[0] != "table" or actual != schema:
                        raise ValueError("这不是结构兼容的拾页笔记数据库。")
                fields = set(NOTE_COLUMNS_V1.split(","))

                def validate_record(record, *, historical=False):
                    if not isinstance(record, dict) or not (set(record) == fields or
                            version == 2 and set(record) == fields | {"pinned"}):
                        raise ValueError("数据库包含无效笔记记录。")
                    if version == 2 and not historical and "pinned" not in record:
                        raise ValueError("笔记缺少置顶状态。")
                    if (not isinstance(record["id"], str) or not record["id"] or len(record["id"]) > 100
                            or type(record["deleted"]) is not int or record["deleted"] not in (0, 1)
                            or type(record.get("pinned", 0)) is not int or record.get("pinned", 0) not in (0, 1)):
                        raise ValueError("笔记 ID、回收站或置顶状态无效。")
                    for key in ("created_at", "updated_at"):
                        if not isinstance(record[key], str):
                            raise ValueError("笔记时间无效。")
                        datetime.fromisoformat(record[key])
                    validate_note(record["title"], record["body"], record["category"], record["tags"])
                    references = image_references(record["body"]) if version == 2 else set()
                    if not references <= images.keys():
                        raise ValueError("笔记或历史引用的图片不存在。")
                    _check_note_bytes(_note_text_bytes(record["title"], record["body"], record["category"], record["tags"]),
                                      sum(images[identity] for identity in references))

                db.row_factory = sqlite3.Row
                images = {}
                if version == 2:
                    for row in db.execute("SELECT * FROM images"):
                        validate_image(row["id"], row["data"])
                        if row["id"] in images:
                            raise ValueError("数据库包含重复图片 ID。")
                        images[row["id"]] = len(row["data"])
                identities = set()
                for row in db.execute("SELECT * FROM notes"):
                    record = dict(row)
                    if not isinstance(record["tags"], str):
                        raise ValueError("笔记标签必须是 JSON 文字。")
                    record["tags"] = json.loads(record["tags"])
                    validate_record(record)
                    if record["id"] in identities:
                        raise ValueError("数据库包含重复笔记 ID。")
                    identities.add(record["id"])
                last_seq = 0
                for row in db.execute("SELECT * FROM history ORDER BY seq"):
                    if (type(row["seq"]) is not int or row["seq"] <= last_seq
                            or not isinstance(row["snapshot"], str)):
                        raise ValueError("历史版本序号或快照无效。")
                    last_seq = row["seq"]
                    record = json.loads(row["snapshot"])
                    validate_record(record, historical=True)
                    if row["note_id"] not in identities or record["id"] != row["note_id"] or not isinstance(row["saved_at"], str):
                        raise ValueError("历史版本对应的笔记或时间无效。")
                    datetime.fromisoformat(row["saved_at"])
                sequences = db.execute("SELECT name,seq FROM sqlite_sequence").fetchall()
                if (len(sequences) > 1 or any(row["name"] != "history" or type(row["seq"]) is not int
                                            or row["seq"] < last_seq or row["seq"] < 0 for row in sequences)
                        or last_seq and not sequences):
                    raise ValueError("历史版本自增序号无效。")
        except (sqlite3.Error, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("无法验证笔记数据库，未覆盖本地数据。") from exc

    def replace(self, data: bytes, reason="before-download") -> Path:
        if not isinstance(data, bytes) or len(data) > MAX_DATABASE_BYTES:
            raise ValueError("导入快照必须是不超过 512 MiB 的 SQLite 字节；未覆盖本地笔记。")
        with self.lock:
            handle, name = tempfile.mkstemp(suffix=".db", dir=self.root)
            os.close(handle)
            temp = Path(name)
            try:
                temp.write_bytes(data)
                self.validate_database(temp)
                with closing(sqlite3.connect(temp)) as db:
                    if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                        self._migrate_v1(db)
                self.validate_database(temp)
                backup = self.backup(reason)
                os.replace(temp, self.path)
                return backup
            finally:
                temp.unlink(missing_ok=True)

    def apply(self, changes: list[dict]) -> None:
        if not changes or len(changes) > 100:
            raise ValueError("一次整理必须包含 1 至 100 个操作。")
        with self.lock:
            self.backup("before-ai")
            with self.connect() as db:
                # Size/reference reads and every AI write share one transaction,
                # just like save(), so later failures roll back the whole batch.
                db.execute("BEGIN IMMEDIATE")
                for change in changes:
                    action = change.get("action")
                    if action == "create":
                        self._save(db, change["title"], change["body"], change.get("category", "未分类"), change.get("tags", []))
                    elif action == "update":
                        old = db.execute("SELECT * FROM notes WHERE id=? AND deleted=0", (change["id"],)).fetchone()
                        if old is None or old["updated_at"] != change.get("expected"):
                            raise StaleNoteError("整理方案已过期，未应用任何修改。请重新生成。")
                        self._save(db, change.get("title", old["title"]), change.get("body", old["body"]), change.get("category", old["category"]), change.get("tags", json.loads(old["tags"])), old["id"], old["updated_at"])
                    else:
                        raise ValueError("整理只允许新建或更新笔记，不允许直接删除。")
