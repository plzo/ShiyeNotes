"""Background-only storage accounting; logical payloads are not file allocations.

collect_usage performs aggregate SQL in a short read transaction, then releases
Store.lock before scanning the data directory. Its best-effort filesystem totals
can change during a concurrent save/sync. No file contents or credentials escape.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from .store import Store


_AUXILIARY_FILES = frozenset({
    "sync-base.db", "sync-base.json", "sync-state.json", "pending-sync.json",
    "settings.json", "secrets.bin", "app.lock",
    "notes.db-journal", "notes.db-wal", "notes.db-shm",
})


def format_bytes(value: int) -> str:
    """Format a nonnegative byte count with one decimal and binary units."""
    amount = float(max(0, value))
    for unit in ("B", "KiB", "MiB", "GiB"):
        if amount < 1024 or unit == "GiB":
            return f"{amount:.1f} {unit}"
        amount /= 1024


def _identity(path: Path, status):
    # Hard links share one allocation. Some filesystems provide no inode number.
    return (status.st_dev, status.st_ino) if status.st_ino else os.path.normcase(str(path.absolute()))


def _file_usage(root: Path, database: Path) -> dict[str, int]:
    result = dict(database_bytes=0, backups_bytes=0, cache_bytes=0,
                  auxiliary_bytes=0, data_directory_bytes=0)
    seen_files, seen_directories = set(), set()

    def add(path, relative, status):
        identity = _identity(path, status)
        if identity in seen_files:
            return
        seen_files.add(identity)
        size = max(0, status.st_size)
        result["data_directory_bytes"] += size
        if path == database:
            result["database_bytes"] = size
        elif relative.parts[0] == "backups":
            result["backups_bytes"] += size
        elif relative.parts[0] == "cache":
            result["cache_bytes"] += size
        elif (relative.as_posix() in _AUXILIARY_FILES
              or relative.parts[0] == "sync-work"
              or len(relative.parts) == 1 and relative.name.startswith("sync-base-") and relative.suffix == ".tmp"):
            result["auxiliary_bytes"] += size

    def linked(path):
        return path.is_symlink() or getattr(path, "is_junction", lambda: False)()

    try:
        if linked(root):
            return result
        # Reserve the primary database before aliases in backups/cache can claim it.
        if not linked(database) and database.is_file():
            add(database, database.relative_to(root), database.stat())
    except OSError:
        pass
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            if linked(directory):
                continue
            identity = _identity(directory, directory.stat())
            if identity in seen_directories:
                continue
            seen_directories.add(identity)
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        path = Path(entry.path)
                        if entry.is_symlink() or linked(path):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(path)
                        elif entry.is_file(follow_symlinks=False):
                            # Windows DirEntry.stat can report st_ino=0 even on
                            # NTFS; Path.stat provides the hard-link identity.
                            add(path, path.relative_to(root), path.stat(follow_symlinks=False))
                    except OSError:
                        continue  # A cache/temporary file can disappear while scanning.
        except OSError:
            continue
    return result


def collect_usage(store: Store) -> dict[str, int]:
    """Collect full figures on a worker, never in a per-keystroke/UI refresh path.

    text_bytes counts UTF-8 current title/body/category/tags JSON, including trash;
    history_bytes counts UTF-8 history snapshots; image_bytes counts each stored
    PNG once, including history-only/unreferenced images. These logical figures
    overlap database_bytes and must NOT be added to the physical directory total.
    Filesystem buckets are disjoint; unknown files count only toward the total.
    Symlinks/junctions are skipped and hard-linked files are counted only once.
    """
    result = dict(active_notes=0, trash_notes=0, history_versions=0,
                  image_count=0, text_bytes=0, image_bytes=0, history_bytes=0)
    with store.lock:
        try:
            # mode=ro avoids recreating a transiently missing database.
            uri = store.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("BEGIN")
                active, trash, text = db.execute("""
                    SELECT coalesce(sum(deleted=0),0), coalesce(sum(deleted=1),0),
                           coalesce(sum(length(CAST(title AS BLOB)) + length(CAST(body AS BLOB))
                                      + length(CAST(category AS BLOB)) + length(CAST(tags AS BLOB))),0)
                    FROM notes
                """).fetchone()
                versions, history = db.execute(
                    "SELECT count(*),coalesce(sum(length(CAST(snapshot AS BLOB))),0) FROM history").fetchone()
                count, images = db.execute(
                    "SELECT count(*),coalesce(sum(length(data)),0) FROM images").fetchone()
                result.update(active_notes=active, trash_notes=trash, text_bytes=text,
                              history_versions=versions, history_bytes=history,
                              image_count=count, image_bytes=images)
        except (OSError, sqlite3.Error):
            pass  # Startup/replacement/cleanup may briefly make a file unavailable.
    result.update(_file_usage(store.root, store.path))
    try:
        result["free_disk_bytes"] = shutil.disk_usage(store.root).free
    except OSError:
        result["free_disk_bytes"] = 0
    return {key: max(0, int(value)) for key, value in result.items()}
