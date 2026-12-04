"""Opt-in rotation for backups created and registered by the current policy only."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import threading

MAX_MANAGED_BACKUPS = 5
MAX_MANAGED_BYTES = 256 * 1024 * 1024
MANIFEST_NAME = "managed-backups.json"
AUTOMATIC_REASONS = frozenset({"before-ai", "before-purge", "before-download",
                               "before-background-merge", "before-restore"})
_NAME = re.compile(r"notes-managed-\d{8}-\d{6}-[0-9a-f]{32}-(?:" +
                   "|".join(sorted(AUTOMATIC_REASONS)) + r")\.db")
_LOCK = threading.RLock()


def checked_path(path: Path, *, regular=False) -> Path:
    """Never follow a link/junction, including an ancestor, in the backup area."""
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or getattr(part, "is_junction", lambda: False)()
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("备份路径不能包含符号链接或目录联接。")
    if regular:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("自动备份必须为独立的常规文件。")
    return path


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def logical_sha256(path: Path) -> str:
    """Hash rows incrementally and stream image BLOBs, without whole-DB bytes."""
    digest = hashlib.sha256()
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        application = db.execute("PRAGMA application_id").fetchone()[0]
        digest.update(f"{version}:{application}\n".encode("ascii"))
        for table, order in (("notes", "id"), ("history", "seq"), ("sqlite_sequence", "name")):
            digest.update(table.encode("ascii"))
            for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                digest.update(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                digest.update(b"\n")
        if version >= 3:
            for table, order in (("folders", "id"), ("note_locations", "note_id")):
                digest.update(table.encode("ascii"))
                for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                    digest.update(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    digest.update(b"\n")
        if version >= 2:
            for identity, rowid, size in db.execute("SELECT id,rowid,length(data) FROM images ORDER BY id"):
                digest.update(json.dumps([identity, size], separators=(",", ":")).encode("ascii"))
                with db.blobopen("images", "data", rowid, readonly=True) as blob:
                    for block in iter(lambda: blob.read(1024 * 1024), b""):
                        digest.update(block)
    return digest.hexdigest()


def source_fingerprint(path: Path) -> list:
    result = []
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-journal")):
        try:
            info = candidate.stat()
        except FileNotFoundError:
            result.append(None)
        else:
            result.append([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])
    return result


class BackupPolicy:
    def __init__(self, directory: Path):
        self.directory = checked_path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.manifest = self.directory / MANIFEST_NAME

    def _read(self) -> list[dict]:
        checked_path(self.manifest)
        if not self.manifest.exists():
            return []  # Never discover/adopt old files by scanning the directory.
        checked_path(self.manifest, regular=True)
        if self.manifest.stat().st_size > 1024 * 1024:
            raise ValueError("自动备份登记文件过大，未清理任何备份。")
        try:
            value = json.loads(self.manifest.read_text(encoding="utf-8"))
            if set(value) != {"format", "entries"} or value["format"] != 1 or not isinstance(value["entries"], list):
                raise ValueError
            entries = value["entries"]
            names = set()
            for entry in entries:
                if (not isinstance(entry, dict) or set(entry) != {"name", "size", "sha256", "content_sha256", "source"}
                        or not isinstance(entry["name"], str) or not _NAME.fullmatch(entry["name"])
                        or entry["name"] in names or type(entry["size"]) is not int or entry["size"] < 0
                        or any(not isinstance(entry[key], str) or not re.fullmatch(r"[0-9a-f]{64}", entry[key])
                               for key in ("sha256", "content_sha256"))
                        or not isinstance(entry["source"], list) or len(entry["source"]) != 3
                        or any(item is not None and (not isinstance(item, list) or len(item) != 5
                               or any(type(number) is not int for number in item)) for item in entry["source"])):
                    raise ValueError
                names.add(entry["name"])
                checked_path(self.directory / entry["name"])
            return entries
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError("自动备份登记文件无效，未清理任何备份。") from exc

    def _write(self, entries: list[dict]) -> None:
        checked_path(self.directory)
        checked_path(self.manifest)
        handle, name = tempfile.mkstemp(prefix=".managed-backups-", suffix=".tmp", dir=self.directory)
        temporary = Path(name)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump({"format": 1, "entries": entries}, stream, ensure_ascii=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.manifest)
        finally:
            temporary.unlink(missing_ok=True)

    def _verified(self, entry: dict) -> Path | None:
        path = checked_path(self.directory / entry["name"])
        if not path.exists():
            return None
        checked_path(path, regular=True)
        if path.stat().st_size != entry["size"] or file_sha256(path) != entry["sha256"]:
            return None
        return path

    def create(self, source: Path, reason: str, destination: Path, export) -> Path:
        """Return an intact existing copy or publish/register a new streamed backup."""
        with _LOCK:
            entries = self._read()
            before = source_fingerprint(source)
            for entry in reversed(entries):
                if entry["source"] == before:
                    existing = self._verified(entry)
                    if existing is not None and source_fingerprint(source) == before:
                        return existing
            destination = checked_path(destination)
            export(destination)
            checked_path(destination, regular=True)
            size = destination.stat().st_size
            physical = file_sha256(destination)
            content = logical_sha256(destination)
            # The new path is ours, not an old unregistered file. Only it may be
            # discarded when a verified logical duplicate already exists.
            for entry in reversed(entries):
                if entry["content_sha256"] == content:
                    existing = self._verified(entry)
                    if existing is not None:
                        destination.unlink()
                        return existing
            after = source_fingerprint(source)
            entry = {"name": destination.name, "size": size, "sha256": physical,
                     "content_sha256": content, "source": after if before == after else [None, None, None]}
            self._write([*entries, entry])  # Registration failure is a backup failure to callers.
            try:
                self._prune([*entries, entry])
            except (OSError, ValueError):
                pass  # A usable new registered backup exists; cleanup is best effort.
            return destination

    def _prune(self, entries: list[dict]) -> None:
        remaining = list(entries)
        total = sum(entry["size"] for entry in remaining)
        for entry in entries[:-1]:  # Always preserve the latest, even over 256 MiB.
            if len(remaining) <= MAX_MANAGED_BACKUPS and total <= MAX_MANAGED_BYTES:
                break
            path = self._verified(entry)
            if path is not None:
                checked_path(path, regular=True)
                path.unlink()
            elif (self.directory / entry["name"]).exists():
                continue  # Modified/unverifiable files are never removed.
            remaining.remove(entry)
            total -= entry["size"]
        if remaining != entries:
            self._write(remaining)
