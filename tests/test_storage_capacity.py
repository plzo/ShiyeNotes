"""Offline capacity/accounting regression tests, isolated below .agent-artifacts."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from shiye.chunked import CHUNK_SIZE, MAX_MANIFEST_BYTES, ChunkedRepository, _manifest
from shiye.config import Settings
from shiye.reconcile import _read_snapshot
from shiye.storage_usage import collect_usage, format_bytes
from shiye.store import (MAX_DATABASE_BYTES, MAX_GITHUB_FILE_BYTES, MAX_IMAGE_BYTES,
                         MAX_LEGACY_DATABASE_BYTES, MAX_NOTE_BYTES, Store)
from shiye.sync import GitHub, Sync
from tests.test_chunked import MemoryGitHub, REPO, blob_sha


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=")
USAGE_FIELDS = {"database_bytes", "active_notes", "trash_notes", "history_versions",
                "image_count", "text_bytes", "image_bytes", "history_bytes",
                "backups_bytes", "cache_bytes", "auxiliary_bytes",
                "data_directory_bytes", "free_disk_bytes"}


def image(size=len(PNG), marker=0):
    # Backend PNG checks require a valid IHDR, dimensions and hash. Padding permits
    # realistic byte accounting without expensive image generation/Qt decoding.
    data = PNG + bytes([marker]) * (size - len(PNG))
    return hashlib.sha256(data).hexdigest(), data


def body_for(images):
    return "\n".join(f"![图](shiye-image:{identity})" for identity in images)


def text_size(title, body, category="未分类", tags=None):
    return sum(len(value.encode("utf-8")) for value in
               (title, body, category, json.dumps(tags or [], ensure_ascii=False)))


class CapacityCase(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("Tests must not access the network"))
            guard.start()
            self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="capacity-", dir=ARTIFACTS)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "local")

    def snapshot_file(self, name="snapshot.db"):
        path = self.root / name
        path.write_bytes(self.store.snapshot())
        return path


class SnapshotCapacityTests(CapacityCase):
    def test_limits_are_independent_and_chunk_format_is_unchanged(self):
        self.assertEqual(MAX_DATABASE_BYTES, 512 * 1024 * 1024)
        self.assertEqual(MAX_GITHUB_FILE_BYTES, 100 * 1024 * 1024)
        self.assertEqual(MAX_LEGACY_DATABASE_BYTES, 45 * 1024 * 1024)
        self.assertEqual(MAX_NOTE_BYTES, 32 * 1024 * 1024)
        self.assertEqual(MAX_IMAGE_BYTES, 8 * 1024 * 1024)
        self.assertEqual(CHUNK_SIZE, 256 * 1024)
        self.assertEqual(MAX_MANIFEST_BYTES, 1024 * 1024)

    def test_real_sqlite_snapshot_over_45_mib_imports_and_reconciles(self):
        # Seven small-image payloads total 49 MiB. No 512 MiB allocation is needed.
        for index in range(7):
            identity, data = image(7 * 1024 * 1024, index)
            self.store.save(f"笔记 {index}", body_for([identity]), images={identity: data})
        snapshot = self.store.snapshot()
        self.assertGreater(len(snapshot), 45 * 1024 * 1024)
        path = self.root / "large.db"
        path.write_bytes(snapshot)
        Store.validate_database(path)
        peer = Store(self.root / "peer")
        peer.replace(snapshot)
        self.assertEqual(len(peer.list(summary=True)), 7)
        parsed = _read_snapshot(snapshot, self.root / "reconcile-input")
        self.assertEqual(len(parsed.images), 7)
        self.assertEqual(len(parsed.notes), 7)
        # Seeding uses 256 KiB references, not a second full copy or network.
        repository = ChunkedRepository(Mock(), self.root / "cache")
        repository.seed(snapshot)
        self.assertEqual(len(repository._seed_data), len(snapshot))

    def test_oversize_snapshot_stat_is_rejected_before_sqlite_or_full_read(self):
        path = self.root / "oversize.db"
        path.write_bytes(b"small test fixture")
        status = list(path.stat())
        status[6] = MAX_DATABASE_BYTES + 1  # st_size; no real 512 MiB disk/RAM allocation.
        with patch.object(Path, "stat", return_value=os.stat_result(status)), \
                patch("shiye.store.sqlite3.connect", side_effect=AssertionError("must reject before SQLite")), \
                patch.object(Path, "read_bytes", side_effect=AssertionError("must not read 512 MiB")):
            with self.assertRaisesRegex(ValueError, "512 MiB"):
                Store.validate_database(path)

    def test_local_save_ai_history_and_backup_are_not_limited_by_sync_cap(self):
        original = self.store.save("原笔记", "正文")
        settings = Settings(self.store.root)
        settings.update(repo=REPO, sync_ai_config=False)
        settings.set_secret("github_token", "fake-token")
        before = self.store.path.stat().st_size
        with patch("shiye.store.MAX_DATABASE_BYTES", before - 1):
            changed = self.store.save("新笔记", "本地仍可保存")
            self.store.save_version(original["id"])
            self.store.apply([{"action": "update", "id": original["id"],
                               "expected": original["updated_at"], "body": "AI仍可保存"}])
            self.assertEqual(self.store.get(original["id"])["body"], "AI仍可保存")
            self.assertEqual(len(self.store.history(original["id"])), 1)
            backup = self.store.backup()
            self.assertTrue(backup.is_file())
            with self.assertRaisesRegex(ValueError, "512 MiB.*本地笔记已保留"):
                self.store.snapshot()
            sync = Sync(self.store, settings, lambda token: Mock())
            with self.assertRaisesRegex(ValueError, "512 MiB"):
                sync.run(background=True)
            self.assertEqual(self.store.get(changed["id"]), changed)
        Store.validate_database(backup)
        self.assertFalse(list(self.store.root.glob("tmp*.db")))

    def test_patched_caps_reject_incoming_bytes_before_writes(self):
        before = self.store.path.read_bytes()
        with patch("shiye.store.MAX_DATABASE_BYTES", 3):
            with self.assertRaisesRegex(ValueError, "512 MiB"):
                self.store.replace(b"four")
        with patch("shiye.reconcile.MAX_DATABASE_BYTES", 3):
            with self.assertRaisesRegex(ValueError, "512 MiB"):
                _read_snapshot(b"four", self.root / "should-not-exist")
        self.assertFalse((self.root / "should-not-exist").exists())
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_patched_chunk_caps_reject_upload_and_seed_without_network(self):
        github = Mock()
        repository = ChunkedRepository(github, self.root / "cache")
        with patch("shiye.chunked.MAX_DATABASE_BYTES", 3):
            for operation in (lambda: repository.upload(REPO, b"four", None),
                              lambda: repository.seed(b"four")):
                with self.assertRaisesRegex(ValueError, "512 MiB"):
                    operation()
        github.call.assert_not_called()

    def test_legacy_read_limits_reject_metadata_before_blob_fetch(self):
        transport = Mock()
        github = GitHub("fake-token", transport)
        for size in (MAX_LEGACY_DATABASE_BYTES + 1, MAX_DATABASE_BYTES, -1, True):
            with self.subTest(size=size):
                with self.assertRaises(ValueError):
                    github.download(REPO, {"size": size, "sha": "a" * 40})
        transport.request.assert_not_called()
        repository = ChunkedRepository(github, self.root / "cache")
        with self.assertRaisesRegex(ValueError, "旧设备.*迁移"):
            repository.download(REPO, {"_format": "legacy", "sha": "a" * 40,
                                       "size": MAX_LEGACY_DATABASE_BYTES + 1})
        transport.request.assert_not_called()
        with patch("shiye.sync.MAX_DATABASE_BYTES", 3):
            with self.assertRaises(ValueError):
                github.upload(REPO, b"four", None)
        transport.request.assert_not_called()

    def test_legacy_decode_enforces_actual_bytes_and_encoded_length(self):
        github = GitHub("fake-token", Mock())
        with patch("shiye.sync.MAX_LEGACY_DATABASE_BYTES", 3):
            with patch.object(github, "call", return_value={"encoding": "base64", "content": "Zm91cg=="}):
                with self.assertRaisesRegex(ValueError, "旧格式"):
                    github.download(REPO, {"sha": "a" * 40, "size": 3})
            with patch.object(github, "call", return_value={"encoding": "base64", "content": " " * 23}):
                with self.assertRaises(ValueError):
                    github.download(REPO, {"sha": "a" * 40, "size": 3})


class ManifestCapacityTests(CapacityCase):
    def manifest(self):
        return {"format_version": 1, "chunk_size": CHUNK_SIZE, "size": MAX_DATABASE_BYTES,
                "sha256": "a" * 64, "chunks": [
                    {"sha256": f"{index:064x}", "size": CHUNK_SIZE} for index in range(2048)]}

    def test_512_mib_2048_chunk_manifest_and_large_checkpoint_are_valid(self):
        value = self.manifest()
        raw = json.dumps(value, separators=(",", ":")).encode()
        self.assertGreater(len(raw), 64 * 1024)
        self.assertLess(len(raw), MAX_MANIFEST_BYTES)
        self.assertEqual(_manifest(value)["size"], MAX_DATABASE_BYTES)
        github = MemoryGitHub()
        sha = github.publish_manifest(raw)
        repository = ChunkedRepository(github, self.root / "cache")
        metadata = repository.metadata(REPO)
        self.assertEqual(metadata["sha"], sha)
        checkpoint = repository.export_checkpoint()
        peer = ChunkedRepository(github, self.root / "peer-cache")
        self.assertTrue(peer.load_checkpoint(checkpoint))
        github.calls.clear()
        self.assertEqual(peer.metadata(REPO)["size"], MAX_DATABASE_BYTES)
        self.assertEqual(len(github.calls), 2)

    def test_negative_oversize_and_wrong_count_manifests_are_rejected(self):
        good = self.manifest()
        bad = [{**good, "size": -1}, {**good, "size": MAX_DATABASE_BYTES + 1},
               {**good, "chunks": good["chunks"][:-1]}, {**good, "size": True},
               {**good, "format_version": 2}]
        negative_chunk = copy.deepcopy(good)
        negative_chunk["chunks"][-1]["size"] = -1
        bad.append(negative_chunk)
        for value in bad:
            with self.subTest(size=value["size"]):
                with self.assertRaises(ValueError):
                    _manifest(value)

    def test_duplicate_json_fields_and_oversize_raw_are_rejected(self):
        github = MemoryGitHub()
        repository = ChunkedRepository(github, self.root / "cache")
        raw = json.dumps(self.manifest(), separators=(",", ":")).encode()
        invalid = [raw.replace(b'"format_version":1', b'"format_version":1,"format_version":1', 1),
                   raw.replace(b'"size":262144', b'"size":262144,"size":262144', 1),
                   raw + b" " * (MAX_MANIFEST_BYTES - len(raw) + 1)]
        for candidate in invalid:
            with self.subTest(prefix=candidate[:60]):
                github.publish_manifest(candidate)
                with self.assertRaises(ValueError):
                    repository.metadata(REPO)
                checkpoint = {"repo": REPO, "branch": "main", "head": "a" * 40,
                              "tree": "b" * 40, "sha": blob_sha(candidate),
                              "raw": candidate.decode()}
                self.assertFalse(repository.load_checkpoint(checkpoint))
        # Identical chunk hashes at different positions remain a supported format.
        repeated = self.manifest()
        repeated["chunks"] = [repeated["chunks"][0]] * 2048
        self.assertEqual(_manifest(repeated)["size"], MAX_DATABASE_BYTES)


class NoteCapacityTests(CapacityCase):
    def test_exact_32_mib_with_unicode_and_distinct_images(self):
        # Four nearly-8 MiB PNGs make exactly 32 MiB including UTF-8 fields/tags.
        title, category, tags = "中文标题", "分类", ["标签", "é"]
        images = dict(image(MAX_IMAGE_BYTES - 4096, index) for index in range(4))
        body = body_for(images)
        overhead = text_size(title, body, category, tags)
        body += "x" * (MAX_NOTE_BYTES - sum(map(len, images.values())) - overhead)
        self.assertEqual(text_size(title, body, category, tags) + sum(map(len, images.values())), MAX_NOTE_BYTES)
        saved = self.store.save(title, body, category, tags, images=images)
        with self.assertRaisesRegex(ValueError, "32 MiB.*50 万字.*8 MiB"):
            self.store.save(title, body + "x", category, tags, saved["id"], saved["updated_at"])
        self.assertEqual(self.store.get(saved["id"]), saved)
        self.assertEqual(self.store.history(saved["id"]), [])
        Store.validate_database(self.snapshot_file())

    def test_shared_images_count_once_per_note_and_only_referenced_images_count(self):
        identity, data = image()
        body = body_for([identity, identity])
        limit = text_size("标题", body) + len(data)
        unrelated_id, unrelated = image(len(PNG) + 5)
        with patch("shiye.store.MAX_NOTE_BYTES", limit):
            first = self.store.save("标题", body, images={identity: data, unrelated_id: unrelated})
            second = self.store.save("标题", body)
            Store.validate_database(self.snapshot_file())
        self.assertNotEqual(first["id"], second["id"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM images").fetchone()[0], 2)

    def test_failure_rolls_back_new_images_note_and_history_even_with_existing_images(self):
        old_id, old_data = image()
        old_body = body_for([old_id])
        saved = self.store.save("原文", old_body, images={old_id: old_data})
        new_id, new_data = image(len(PNG) + 13)
        body = body_for([old_id, new_id])
        # Existing PNG bytes matter too; counting only newly provided images fails.
        limit = text_size("修改", body) + len(new_data)
        before = self.store.digest()
        with patch("shiye.store.MAX_NOTE_BYTES", limit):
            with self.assertRaisesRegex(ValueError, "32 MiB"):
                self.store.save("修改", body, note_id=saved["id"], expected=saved["updated_at"],
                                images={new_id: new_data})
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.store.get(saved["id"]), saved)
        self.assertEqual(self.store.history(saved["id"]), [])
        self.assertIsNone(self.store.get_image(new_id))

    def test_ai_cannot_bypass_the_note_limit_and_all_changes_rollback(self):
        first_id, first_data = image()
        second_id, second_data = image(len(PNG) + 9)
        original = self.store.save("原文", body_for([first_id]),
                                   images={first_id: first_data, second_id: second_data})
        body = body_for([first_id, second_id])
        before = self.store.digest()
        with patch("shiye.store.MAX_NOTE_BYTES", text_size("改动", body) + len(first_data)):
            with self.assertRaisesRegex(ValueError, "32 MiB"):
                self.store.apply([{"action": "create", "title": "临时", "body": "应回滚"},
                                  {"action": "update", "id": original["id"],
                                   "expected": original["updated_at"], "title": "改动", "body": body}])
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.store.history(original["id"]), [])

    def test_validator_checks_current_and_original_history_references_independently(self):
        identity, data = image()
        body = body_for([identity])
        note = self.store.save("有图", body, images={identity: data})
        self.store.save_version(note["id"])
        self.store.save("现文", "无图", note_id=note["id"])
        path = self.snapshot_file()
        limit = text_size("有图", body) + len(data) - 1
        with patch("shiye.store.MAX_NOTE_BYTES", limit):
            with self.assertRaisesRegex(ValueError, "32 MiB"):
                Store.validate_database(path)  # Only the historical original is oversized.
        with closing(sqlite3.connect(path)) as db:
            db.execute("DELETE FROM history")
            db.commit()
        with patch("shiye.store.MAX_NOTE_BYTES", limit):
            Store.validate_database(path)
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE notes SET title=?,body=?", ("有图", body))
            db.commit()
        with patch("shiye.store.MAX_NOTE_BYTES", limit):
            with self.assertRaisesRegex(ValueError, "32 MiB"):
                Store.validate_database(path)

    def test_streaming_export_ignores_sync_cap_and_never_materializes_snapshot(self):
        self.store.save("备份正文", "完整保留")
        destination = self.root / "exported.db"
        with patch("shiye.store.MAX_DATABASE_BYTES", 1), \
                patch.object(self.store, "snapshot", side_effect=AssertionError("No bytes snapshot for export")):
            self.store.export_database(destination)
        with closing(sqlite3.connect(destination)) as db:
            self.assertEqual(db.execute("SELECT body FROM notes").fetchone()[0], "完整保留")

    def test_history_total_is_not_subject_to_the_per_note_limit(self):
        identity, data = image()
        body = body_for([identity])
        note = self.store.save("标题", body, images={identity: data})
        limit = text_size("标题", body) + len(data)
        with patch("shiye.store.MAX_NOTE_BYTES", limit):
            for index in range(12):
                self.store.save_version(note["id"])
                note = self.store.save("标题", body, category="类别" if index % 2 else "分类", note_id=note["id"])
            self.assertEqual(len(self.store.history(note["id"])), 12)
            Store.validate_database(self.snapshot_file())
        self.assertGreater(collect_usage(self.store)["history_bytes"], limit)

    def test_body_character_and_single_image_limits_remain(self):
        self.store.save("标题", "中" * 500_000)
        with self.assertRaisesRegex(ValueError, "50 万字"):
            self.store.save("标题", "中" * 500_001)
        identity, data = image(MAX_IMAGE_BYTES + 1)
        with self.assertRaisesRegex(ValueError, "8 MiB"):
            self.store.save("标题", body_for([identity]), images={identity: data})


class StorageUsageTests(CapacityCase):
    def test_logical_payloads_and_disjoint_physical_buckets(self):
        identity, data = image()
        body = body_for([identity])
        first = self.store.save("中文", body, "分类", ["标签"], images={identity: data})
        self.store.save_version(first["id"])
        self.store.save("更新", "正文 é", note_id=first["id"])
        second = self.store.save("回收", "保留", images={identity: data})
        self.store.save_version(second["id"])
        self.store.delete(second["id"])
        with self.store.connect() as db:
            notes = db.execute("SELECT title,body,category,tags FROM notes").fetchall()
            histories = db.execute("SELECT snapshot FROM history").fetchall()
        expected_text = sum(len(value.encode("utf-8")) for row in notes for value in row)
        expected_history = sum(len(row[0].encode("utf-8")) for row in histories)
        backup = self.store.backup()
        cache = self.store.root / "cache" / "sync-chunks" / "repo" / "chunk.bin"
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"cached" * 10)
        base = self.store.root / "sync-base.db"
        base.write_bytes(b"baseline" * 3)
        state = self.store.root / "sync-state.json"
        state.write_bytes(b"{}")
        unknown = self.store.root / "user-extra.bin"
        unknown.write_bytes(b"other")
        original_scan = os.scandir

        def unlocked_scan(path):
            self.assertFalse(self.store.lock._is_owned(), "Directory scan must be outside Store.lock")
            return original_scan(path)

        with patch.object(self.store, "get_image", side_effect=AssertionError("No blobs in Python")), \
                patch.object(self.store, "snapshot", side_effect=AssertionError("No full database reads")), \
                patch("shiye.storage_usage.os.scandir", side_effect=unlocked_scan):
            usage = collect_usage(self.store)
        self.assertEqual(set(usage), USAGE_FIELDS)
        self.assertTrue(all(type(value) is int and value >= 0 for value in usage.values()))
        self.assertEqual((usage["active_notes"], usage["trash_notes"], usage["history_versions"]), (1, 1, 2))
        self.assertEqual((usage["image_count"], usage["image_bytes"]), (1, len(data)))
        self.assertEqual(usage["text_bytes"], expected_text)
        self.assertEqual(usage["history_bytes"], expected_history)
        self.assertEqual(usage["database_bytes"], self.store.path.stat().st_size)
        self.assertEqual(usage["backups_bytes"], backup.stat().st_size)
        self.assertEqual(usage["cache_bytes"], cache.stat().st_size)
        self.assertEqual(usage["auxiliary_bytes"], base.stat().st_size + state.stat().st_size)
        self.assertEqual(usage["data_directory_bytes"], sum(
            usage[key] for key in ("database_bytes", "backups_bytes", "cache_bytes", "auxiliary_bytes")) + unknown.stat().st_size)
        self.assertGreater(usage["database_bytes"], usage["text_bytes"] + usage["image_bytes"] + usage["history_bytes"])

    def test_symlink_files_and_directories_are_skipped(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "large.bin").write_bytes(b"x" * 100_000)
        directory_link = self.store.root / "outside-link"
        file_link = self.store.root / "db-link"
        try:
            directory_link.symlink_to(outside, target_is_directory=True)
            file_link.symlink_to(self.store.path)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable on this Windows account: {exc}")
        self.assertEqual(collect_usage(self.store)["data_directory_bytes"], self.store.path.stat().st_size)

    def test_hardlink_alias_is_not_double_counted_or_misclassified_as_backup(self):
        backup_dir = self.store.root / "backups"
        backup_dir.mkdir()
        os.link(self.store.path, backup_dir / "alias.db")
        usage = collect_usage(self.store)
        self.assertEqual(usage["data_directory_bytes"], self.store.path.stat().st_size)
        self.assertEqual(usage["database_bytes"], self.store.path.stat().st_size)
        self.assertEqual(usage["backups_bytes"], 0)

    def test_missing_database_and_transient_files_return_nonnegative_totals(self):
        self.store.path.unlink()
        with patch("shiye.storage_usage.shutil.disk_usage", side_effect=OSError("missing disk")):
            usage = collect_usage(self.store)
        self.assertEqual(set(usage), USAGE_FIELDS)
        self.assertEqual(set(usage.values()), {0})
        self.assertFalse(self.store.path.exists(), "Read-only stats must not recreate notes.db")
        with patch("shiye.storage_usage.os.scandir", side_effect=FileNotFoundError("removed")), \
                patch("shiye.storage_usage.shutil.disk_usage", return_value=shutil._ntuple_diskusage(0, 0, -1)):
            self.assertEqual(set(collect_usage(self.store).values()), {0})

    def test_format_bytes_binary_units_and_one_decimal(self):
        for value, expected in ((0, "0.0 B"), (12, "12.0 B"), (1024, "1.0 KiB"),
                                (1536, "1.5 KiB"), (1024 ** 2, "1.0 MiB"),
                                (512 * 1024 ** 2, "512.0 MiB"), (1024 ** 3, "1.0 GiB"),
                                (-1, "0.0 B")):
            with self.subTest(value=value):
                self.assertEqual(format_bytes(value), expected)


if __name__ == "__main__":
    unittest.main()
