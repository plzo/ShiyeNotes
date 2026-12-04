"""Three-way SQLite snapshot reconciliation, without accessing a live Store or network."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import uuid
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from .store import MAX_DATABASE_BYTES, SCHEMA_VERSION, Store, now


_CONFLICT_SUFFIX = "（同步冲突副本）"
_NOTE_FIELDS = ("id", "title", "body", "category", "tags", "created_at", "updated_at", "deleted", "pinned")


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class _History:
    # seq is only a source-local ordering hint, never a per-note version number.
    seq: int = field(compare=False)
    saved_at: str
    snapshot: str


@dataclass
class _Snapshot:
    data: bytes
    notes: dict[str, dict]
    histories: dict[str, list[_History]]
    images: dict[str, bytes]
    folders: dict[str, str]
    locations: dict[str, tuple[str, int]]


def _read_snapshot(data: bytes, directory: Path) -> _Snapshot:
    if not isinstance(data, bytes) or len(data) > MAX_DATABASE_BYTES:
        raise ValueError("同步快照必须是不超过 512 MiB 的 SQLite 字节。")
    directory.mkdir()
    path = directory / "notes.db"
    path.write_bytes(data)
    # Validate before opening through Store: never let its initializer repair an
    # invalid/empty schema. Both the migration and its backup stay in our sandbox.
    Store.validate_database(path)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
    if version < SCHEMA_VERSION:
        Store(directory, migrate_history=False)
        Store.validate_database(path)
        data = path.read_bytes()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        notes = {}
        for row in db.execute("SELECT * FROM notes ORDER BY id"):
            note = dict(row)
            note["tags"] = json.loads(note["tags"])
            notes[note["id"]] = note
        histories: dict[str, list[_History]] = {identity: [] for identity in notes}
        for row in db.execute("SELECT * FROM history ORDER BY seq"):
            histories[row["note_id"]].append(
                _History(row["seq"], row["saved_at"], _json(json.loads(row["snapshot"]))))
        images = {row["id"]: row["data"] for row in db.execute("SELECT * FROM images ORDER BY id")}
        folders = {row["id"]: row["name"] for row in db.execute("SELECT * FROM folders ORDER BY id")}
        locations = {row["note_id"]: (row["folder_id"], row["archived"])
                     for row in db.execute("SELECT * FROM note_locations ORDER BY note_id")}
    return _Snapshot(data, notes, histories, images, folders, locations)


def _same_content(left: _Snapshot, right: _Snapshot) -> bool:
    # Ignore physical SQLite layout, global history seq, and JSON whitespace/key
    # order. Preserve history multiplicity, per-note order, saved_at, and all fields.
    return (left.notes == right.notes and left.histories == right.histories
            and left.images == right.images and left.folders == right.folders
            and left.locations == right.locations)


def _note_state(snapshot: _Snapshot, identity: str):
    # Location is not part of historical note JSON. Include it in three-way note
    # comparison even if an older/direct writer forgot to bump updated_at.
    note = snapshot.notes.get(identity)
    return (note, snapshot.locations.get(identity)) if note is not None else None


def _merge_folders(base: _Snapshot, ours: _Snapshot, theirs: _Snapshot):
    """Three-way folder metadata; deletion beats an unchanged counterpart.

    Concurrent renames prefer local, while changed notes can later retain a
    referenced folder for their preserved conflict copy rather than become orphaned.
    """
    chosen = {}
    for identity in base.folders.keys() | ours.folders.keys() | theirs.folders.keys():
        old, left, right = base.folders.get(identity), ours.folders.get(identity), theirs.folders.get(identity)
        name = right if left == old else left if right == old or left != right else right
        if name is not None:
            chosen[identity] = name
    folders, remap, names = {}, {}, {}
    for identity in sorted(chosen, key=lambda value: (value not in ours.folders, value)):
        name = chosen[identity]
        canonical = names.setdefault(name.casefold(), identity)
        remap[identity] = canonical
        if identity == canonical:
            folders[identity] = name
    return folders, remap


def _extends(history: list[_History], base: list[_History]) -> bool:
    return len(history) >= len(base) and history[:len(base)] == base


def _union_history(base: list[_History], local: list[_History], remote: list[_History]) -> list[_History]:
    """Union append-only branches, without duplicating their shared ancestry.

    Equal JSON snapshots on both branches represent overlapping versions. Use a
    multiset union: repeats within either individual branch are real versions,
    not duplicates to discard. Existing base versions retain their original order.
    """
    if _extends(remote, local):
        return remote
    if _extends(local, remote):
        return local
    local_tail, remote_tail = local[len(base):], remote[len(base):]
    counts = Counter(entry.snapshot for entry in local_tail)
    remote_counts: Counter[str] = Counter()
    additions = list(local_tail)
    for entry in remote_tail:
        remote_counts[entry.snapshot] += 1
        if remote_counts[entry.snapshot] > counts[entry.snapshot]:
            additions.append(entry)
    additions.sort(key=lambda entry: (entry.saved_at, entry.seq, entry.snapshot))
    return [*base, *additions]


def _remap_history(history: list[_History], identity: str) -> list[_History]:
    result = []
    for entry in history:
        snapshot = json.loads(entry.snapshot)
        snapshot["id"] = identity
        # Historical titles and optional v1 pinned fields remain untouched.
        result.append(_History(entry.seq, entry.saved_at, _json(snapshot)))
    return result


def _write_snapshot(snapshot: _Snapshot, directory: Path) -> bytes:
    store = Store(directory)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.executemany("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?,?)", [
            tuple(_json(note[key]) if key == "tags" else note[key] for key in _NOTE_FIELDS)
            for _, note in sorted(snapshot.notes.items())])
        # Per-note seq order is the version order. Global seq has no UI meaning;
        # reallocate it deterministically without truncating any selected history.
        db.executemany("INSERT INTO history(note_id,saved_at,snapshot) VALUES(?,?,?)", [
            (identity, entry.saved_at, entry.snapshot)
            for identity, history in sorted(snapshot.histories.items()) for entry in history])
        db.executemany("INSERT INTO images(id,data) VALUES(?,?)", sorted(snapshot.images.items()))
        db.executemany("INSERT INTO folders(id,name) VALUES(?,?)", sorted(snapshot.folders.items()))
        db.executemany("INSERT INTO note_locations(note_id,folder_id,archived) VALUES(?,?,?)", [
            (identity, folder, archived) for identity, (folder, archived) in sorted(snapshot.locations.items())])
    # A fresh Store supplies current schema and the manual-history marker, so
    # opening the merged library never implicitly truncates its selected versions.
    Store.validate_database(store.path)
    return store.path.read_bytes()


def reconcile_snapshots(
    base: bytes, local: bytes, remote: bytes, working_dir: Path,
    protected_ids: set[str] | None = None,
) -> dict:
    """Merge three validated snapshots in a fresh child of ``working_dir``.

    ``base`` is the last common remote snapshot, ``local`` is a freshly captured
    local snapshot, and ``remote`` is the downloaded remote snapshot. Inputs may
    be schema v1/v2 (migrated only inside the temporary directory); output uses
    the current schema, without normalizing/truncating remote history.

    Return ``data: bytes``, ``conflicts: int`` (divergent note IDs, including
    delete/edit conflicts), and ``local_changes: bool`` (output differs logically
    from remote, so a later upload is needed). No live database or baseline is
    read/written. The caller must CAS/backup the local replacement and keep the
    downloaded remote as its baseline until a confirmed upload of the merge.
    ``protected_ids`` (also accepts a frozenset) reserves existing local IDs for
    unsaved editors: remote edits/deletions cannot alter their saved note/times.

    Local wins a divergent original ID, including local trash/permanent deletion.
    An existing remote note is preserved as a new, active conflict copy. Each
    conflicting branch keeps its own full history; nonconflicting append-only
    histories are unioned, comparing JSON content rather than raw formatting.
    """
    working_dir = working_dir.resolve()
    working_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="reconcile-", dir=working_dir) as temporary:
        root = Path(temporary)
        baseline = _read_snapshot(base, root / "base")
        ours = _read_snapshot(local, root / "local")
        theirs = _read_snapshot(remote, root / "remote")
        active_protected = set(protected_ids or ()) & ours.notes.keys()
        protected = {
            identity for identity in active_protected
            if _note_state(theirs, identity) != _note_state(baseline, identity)
            and _note_state(theirs, identity) != _note_state(ours, identity)
        }
        keep_draft_images = bool(active_protected) and any(
            theirs.images.get(identity) != data for identity, data in ours.images.items())

        # All inputs have been validated, even on these byte-preserving paths.
        if not protected and not keep_draft_images and _same_content(ours, baseline):
            return {"data": theirs.data, "conflicts": 0, "local_changes": False}
        if _same_content(theirs, baseline):
            return {"data": ours.data, "conflicts": 0, "local_changes": True}
        if _same_content(ours, theirs):
            return {"data": theirs.data, "conflicts": 0, "local_changes": False}

        images: dict[str, bytes] = {}
        for source in (ours, theirs):
            for identity, data in source.images.items():
                if identity in images and images[identity] != data:
                    raise ValueError("同一 SHA256 的同步图片字节不一致。")
                images[identity] = data

        folders, remap = _merge_folders(baseline, ours, theirs)
        merged = _Snapshot(b"", {}, {}, images, folders, {})

        def keep_location(source, identity, target=None):
            location = source.locations.get(identity)
            if location is not None:
                folder, archived = location
                if folder and folder not in remap:
                    # A concurrent edit still references a removed folder. Keep
                    # that branch's location/name with its conflict copy.
                    name = source.folders[folder]
                    canonical = next((key for key, value in merged.folders.items()
                                      if value.casefold() == name.casefold()), folder)
                    merged.folders.setdefault(canonical, name)
                    remap[folder] = canonical
                merged.locations[target or identity] = (remap[folder] if folder else "", archived)

        conflicts = 0
        reserved_ids = set(baseline.notes) | set(ours.notes) | set(theirs.notes)
        for identity in sorted(reserved_ids):
            original = _note_state(baseline, identity)
            left, right = ours.notes.get(identity), theirs.notes.get(identity)
            left_state, right_state = _note_state(ours, identity), _note_state(theirs, identity)
            if identity not in protected and left_state == original:
                chosen, source = right, theirs
            elif right_state == original:
                chosen, source = left, ours
            elif left_state == right_state:
                chosen, source = right, theirs
            else:
                conflicts += 1
                if left is not None:
                    merged.notes[identity] = left
                    merged.histories[identity] = ours.histories[identity]
                    keep_location(ours, identity)
                if right is not None:
                    copy_id = str(uuid.uuid4())
                    while copy_id in reserved_ids:
                        copy_id = str(uuid.uuid4())
                    reserved_ids.add(copy_id)
                    timestamp = now()
                    copy = {**right, "id": copy_id,
                            "title": right["title"][:200 - len(_CONFLICT_SUFFIX)] + _CONFLICT_SUFFIX,
                            "created_at": timestamp, "updated_at": timestamp, "deleted": 0}
                    merged.notes[copy_id] = copy
                    merged.histories[copy_id] = _remap_history(theirs.histories[identity], copy_id)
                    keep_location(theirs, identity, copy_id)
                continue
            if chosen is None:
                continue
            history = source.histories[identity]
            base_history = baseline.histories.get(identity, [])
            if (left is not None and right is not None
                    and _extends(ours.histories[identity], base_history)
                    and _extends(theirs.histories[identity], base_history)):
                history = _union_history(base_history, ours.histories[identity], theirs.histories[identity])
            merged.notes[identity] = chosen
            merged.histories[identity] = history
            keep_location(source, identity)

        if _same_content(merged, theirs):
            data, local_changes = theirs.data, False
        elif _same_content(merged, ours):
            data, local_changes = ours.data, True
        else:
            data, local_changes = _write_snapshot(merged, root / "merged"), True
        return {"data": data, "conflicts": conflicts, "local_changes": local_changes}
