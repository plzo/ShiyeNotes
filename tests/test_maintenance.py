"""Account-scoped cache/restore regression tests; synthetic files and fake GitHub only."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from shiye.config import Settings
from shiye.maintenance import clear_rebuildable_cache, restore_account_from_cloud
from shiye.store import Store
from shiye.sync import Sync


ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / ".agent-artifacts" / "test-runs"
REPO = "fixture/ai-notes"


class DownloadOnlyGitHub:
    def __init__(self, data):
        self.data = data
        self.sha = "remote-fixture-sha"
        self.calls = []
        self.metadata_error = None
        self.private_error = None
        self.on_download = None

    def configure_storage(self, root):
        self.calls.append("configure")
        self.cache_root = Path(root)
        (self.cache_root / "cache").mkdir(parents=True)
        (self.cache_root / "cache" / "remote-checkpoint.json").write_text("temporary")

    def verify_repo(self, repo):
        self.calls.append("verify")
        if self.private_error:
            raise self.private_error

    def metadata(self, repo):
        self.calls.append("metadata")
        if self.metadata_error:
            raise self.metadata_error
        return {"sha": self.sha, "size": len(self.data)} if self.sha else None

    def download(self, repo, metadata):
        self.calls.append("download")
        if self.on_download:
            self.on_download()
        return self.data

    def upload(self, *args, **kwargs):
        raise AssertionError("maintenance must NEVER upload notes")

    def login(self, *args, **kwargs):
        raise AssertionError("maintenance must NEVER create a repository")


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="maintenance-", dir=ARTIFACTS)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("No real network in maintenance tests"))
            guard.start()
            self.addCleanup(guard.stop)
        self.store = Store(self.root / "local")
        self.settings = Settings(self.store.root)
        self.settings.update(repo=REPO, github_login="fixture", sync_ai_config=False,
                             theme="dark", base_url="https://fixture.invalid/v1", model="fake")
        self.settings.set_secret("github_token", "fake-maintenance-token")
        self.settings.set_secret("api_key", "fake-maintenance-ai-key")
        self.local_note = self.store.save("未上传的本地笔记", "本地原稿")
        self.store.save_version(self.local_note["id"], self.local_note["updated_at"])
        self.store.save("本地历史", "本地修改", note_id=self.local_note["id"], expected=self.local_note["updated_at"])
        self.remote_store = Store(self.root / "remote")
        self.remote_note = self.remote_store.save("云端笔记", "云端正文")
        self.remote_store.save_version(self.remote_note["id"], self.remote_note["updated_at"])
        self.remote_note = self.remote_store.save("云端新版本", "云端修订正文", note_id=self.remote_note["id"], expected=self.remote_note["updated_at"])
        self.remote = DownloadOnlyGitHub(self.remote_store.snapshot())
        self.factory = lambda token: self.remote

    def restore(self):
        return restore_account_from_cloud(self.store, self.settings, github_factory=self.factory)

    def cache(self, root=None):
        root = root or self.store.root
        directory = root / "cache"
        chunks = directory / "sync-chunks" / ("a" * 64)
        chunks.mkdir(parents=True)
        known = chunks / (("b" * 64) + ".bin")
        known.write_bytes(b"synthetic reusable chunk")
        (directory / "clean-local.json").write_text("{}")
        (directory / "remote-checkpoint.json").write_text("{}")
        return known

    def snapshot_files(self, root=None):
        root = root or self.store.root
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*") if p.is_file() and "backups" not in p.relative_to(root).parts}

    def test_cache_cleanup_preserves_notes_secrets_settings_backups_baselines_and_unknown(self):
        self.cache()
        root = self.store.root
        for name in ("sync-state.json", "sync-base.db", "sync-base.json", "pending-sync.json",
                     "account-lock.json", "account-lock-state.json", "account-index.json", "app.lock"):
            (root / name).write_text("preserve " + name)
        (root / "backups").mkdir()
        (root / "backups" / "manual.db").write_bytes(b"manual backup")
        (root / "cache" / "unknown.db").write_bytes(b"unknown")
        (root / "cache" / "sync-chunks" / "not-a-scope").mkdir()
        before = self.snapshot_files()
        result = clear_rebuildable_cache(root)
        self.assertEqual(result["files"], 3)
        for name, data in before.items():
            if name not in ("cache/clean-local.json", "cache/remote-checkpoint.json") and not name.endswith("b" * 64 + ".bin"):
                self.assertEqual((root / name).read_bytes(), data, name)
        self.assertEqual((root / "backups" / "manual.db").read_bytes(), b"manual backup")
        self.assertEqual(clear_rebuildable_cache(root)["files"], 0)

    def test_only_identified_old_temporaries_are_removed(self):
        self.cache()
        root = self.store.root
        old = root / "sync-base-abcdefgh.tmp"
        recent = root / "sync-base-12345678.tmp"
        unknown = root / "unknown.tmp"
        for path in (old, recent, unknown):
            path.write_bytes(b"temporary")
        old_chunk = next((root / "cache" / "sync-chunks").iterdir()) / ".chunk-abcdefgh"
        old_chunk.write_bytes(b"temporary")
        for path in (old, unknown, old_chunk):
            os.utime(path, (time.time() - 90000, time.time() - 90000))
        self.assertEqual(clear_rebuildable_cache(root)["files"], 5)
        self.assertFalse(old.exists())
        self.assertFalse(old_chunk.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unknown.exists())

    def test_cache_link_refused_before_any_deletion(self):
        self.cache()
        cache = self.store.root / "cache"
        with patch("shiye.maintenance._status", wraps=__import__("shiye.maintenance", fromlist=["_status"])._status) as status:
            original = status._mock_wraps
            status.side_effect = lambda path: (_ for _ in ()).throw(ValueError("link")) if Path(path).name == "remote-checkpoint.json" else original(path)
            with self.assertRaises(ValueError):
                clear_rebuildable_cache(self.store.root)
        self.assertTrue((cache / "clean-local.json").exists())

    def test_legacy_root_cleanup_does_not_touch_profiles_index_lock_or_exports(self):
        root = self.store.root
        self.cache(root)
        profile = Store(root / "accounts" / "other")
        profile.save("另一个账号", "不能动")
        self.cache(profile.root)
        for name in ("account-index.json", "app.lock", "export.db"):
            (root / name).write_bytes(b"preserve")
        other = {p.relative_to(profile.root): p.read_bytes() for p in profile.root.rglob("*") if p.is_file()}
        clear_rebuildable_cache(root)
        for name in ("account-index.json", "app.lock", "export.db"):
            self.assertEqual((root / name).read_bytes(), b"preserve")
        for path, data in other.items():
            self.assertEqual((profile.root / path).read_bytes(), data)

    def test_restore_backs_up_full_original_and_preserves_login_pin_settings_other_accounts(self):
        self.cache()
        root = self.store.root
        for name in ("account-lock.json", "account-lock-state.json", "account-index.json", "app.lock", "manual-export.db"):
            (root / name).write_text("{}")
        (root / "accounts" / "other").mkdir(parents=True)
        (root / "accounts" / "other" / "notes.db").write_bytes(b"other account")
        existing = self.store.backup("manual")
        (root / "pending-sync.json").write_text('{"notes":{"uncertain":true},"config":{}}')
        (root / "sync-state.json").write_text("old state")
        (root / "sync-base.db").write_bytes(b"old base")
        before_digest = self.store.digest()
        before_settings = copy.deepcopy(self.settings.values)
        retained = {name: (root / name).read_bytes() for name in
                    ("settings.json", "secrets.bin", "account-lock.json", "account-lock-state.json",
                     "account-index.json", "app.lock", "manual-export.db") if (root / name).exists()}
        result = self.restore()
        self.assertEqual(self.store.digest(), self.remote_store.digest())
        backup_store = Store(result["backup"].parent / "verify-copy")
        backup_store.path.write_bytes(result["backup"].read_bytes())
        self.assertEqual(backup_store.digest(), before_digest)
        self.assertTrue(existing.exists())
        self.assertEqual(self.settings.values, before_settings)
        self.assertEqual(self.settings.secret("github_token"), "fake-maintenance-token")
        self.assertEqual(self.settings.secret("api_key"), "fake-maintenance-ai-key")
        for name, data in retained.items():
            self.assertEqual((root / name).read_bytes(), data)
        self.assertEqual((root / "accounts" / "other" / "notes.db").read_bytes(), b"other account")
        self.assertEqual(json.loads((root / "pending-sync.json").read_text()), {"config": {}})
        self.assertFalse((root / "cache" / "remote-checkpoint.json").exists())
        state = json.loads((root / "sync-state.json").read_text())
        self.assertEqual(state, {"repo": REPO, "sha": self.remote.sha, "digest": self.store.digest()})
        base = json.loads((root / "sync-base.json").read_text())
        self.assertEqual(base["sha256"], hashlib.sha256((root / "sync-base.db").read_bytes()).hexdigest())
        self.assertFalse(list(root.glob(".maintenance-*")))

    def test_fresh_sync_after_restore_has_common_baseline_and_does_not_upload(self):
        self.restore()
        restarted = Sync(self.store, self.settings, self.factory)
        restarted._sync_config = lambda *a, **k: {"config_status": "disabled", "message": ""}
        result = restarted.run()
        self.assertEqual(result["status"], "success")
        self.assertFalse(result["notes_changed"])
        self.assertEqual(self.store.digest(), self.remote_store.digest())
        self.assertFalse(restarted.has_pending_changes())

    def test_real_chunked_download_restores_without_any_write_request(self):
        from shiye.sync import GitHub
        from tests.test_chunked import MemoryGitHub, REPO as CHUNKED_REPO
        from tests.test_chunked_sync import Transport as MemoryTransport
        self.settings.update(repo=CHUNKED_REPO)
        memory = MemoryGitHub()
        memory.put("notes.db", self.remote_store.snapshot())
        transport = MemoryTransport(memory)
        # First seed format-1 chunks using an isolated fake publisher. Maintenance
        # itself must use only GET, including its private-repo preflight.
        publisher = GitHub("fake-only", transport)
        publisher.configure_storage(self.root / "publisher")
        metadata = publisher.metadata(CHUNKED_REPO)
        publisher.upload(CHUNKED_REPO, self.remote_store.snapshot(), metadata["sha"])
        memory.calls.clear()
        factory = lambda token: GitHub(token, transport)
        result = restore_account_from_cloud(self.store, self.settings, github_factory=factory)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.store.digest(), self.remote_store.digest())
        self.assertTrue(memory.calls)
        self.assertTrue(all(call[0] == "GET" for call in memory.calls), memory.calls)
        resumed = Sync(self.store, self.settings, factory)
        self.assertEqual(resumed.run()["status"], "success")
        self.assertTrue(all(call[0] == "GET" for call in memory.calls), memory.calls)

    def test_clean_cache_then_sync_does_not_invent_divergence(self):
        self.restore()
        self.remote.calls.clear()
        clear_rebuildable_cache(self.store.root)
        restarted = Sync(self.store, self.settings, self.factory)
        restarted._sync_config = lambda *a, **k: {"config_status": "disabled", "message": ""}
        self.assertEqual(restarted.run()["status"], "success")
        self.assertNotIn("download", self.remote.calls)
        self.assertFalse(restarted.has_pending_changes())

    def test_restore_keeps_raw_v1_common_snapshot_and_digest(self):
        from tests.test_store_v2 import create_v1, legacy_digest
        path = create_v1(self.root / "v1")
        self.remote.data = path.read_bytes()
        raw = self.remote.data
        expected = legacy_digest(path)
        result = self.restore()
        self.assertEqual((self.store.root / "sync-base.db").read_bytes(), raw)
        self.assertEqual(result["digest"], expected)
        self.assertEqual(self.store.digest(), expected)
        self.assertIsNotNone(self.store.get("legacy"))
        self.assertEqual(len(self.store.history("legacy")), 1)

    def test_old_remote_full_history_is_not_pruned_during_restore_or_baseline_build(self):
        note = self.remote_store.get(self.remote_note["id"])
        self.remote_store.save_version(note["id"], note["updated_at"])
        with self.remote_store.connect() as db:
            db.execute("PRAGMA application_id=0")
        self.remote.data = self.remote_store.snapshot()
        expected = self.remote_store.digest()
        result = self.restore()
        self.assertEqual(len(self.store.history(note["id"])), 2)
        self.assertEqual(result["digest"], expected)
        self.assertEqual(self.store.digest(), expected)
        self.assertEqual((self.store.root / "sync-base.db").read_bytes(), self.remote.data)

    def test_restore_preserves_remote_image_and_history(self):
        from tests.test_store_v2 import PNG, IMAGE_ID, BODY
        note = self.remote_store.save("云端图片", BODY, images={IMAGE_ID: PNG})
        self.remote_store.save_version(note["id"], note["updated_at"])
        self.remote_store.save("云端图片修订", BODY + "\n保留图片", note_id=note["id"], expected=note["updated_at"])
        self.remote.data = self.remote_store.snapshot()
        self.restore()
        self.assertEqual(self.store.digest(), self.remote_store.digest())
        self.assertEqual(self.store.get_image(IMAGE_ID), PNG)
        self.assertEqual(len(self.store.history(note["id"])), 1)

    def test_no_repo_or_token_refuses_before_network_or_deletion(self):
        for field in ("repo", "token"):
            with self.subTest(field=field):
                self.settings.update(repo="" if field == "repo" else REPO)
                self.settings.set_secret("github_token", "" if field == "token" else "fake")
                before = self.snapshot_files()
                with self.assertRaises(ValueError):
                    self.restore()
                self.assertEqual(self.snapshot_files(), before)
                self.assertEqual(self.remote.calls, [])

    def test_local_account_refuses_even_if_repo_was_manually_added(self):
        (self.store.root / "account-lock.json").write_text(json.dumps({"format_version": 2, "kind": "local",
            "account_id": "local:default", "username": "本地", "pin": ""}))
        before = self.snapshot_files()
        with self.assertRaisesRegex(ValueError, "仅本地"):
            self.restore()
        self.assertEqual(self.snapshot_files(), before)
        self.assertEqual(self.remote.calls, [])

    def test_missing_remote_refuses_before_backup_or_deletion(self):
        self.remote.sha = None
        before = self.snapshot_files()
        with patch.object(self.store, "backup", side_effect=AssertionError("must not back up yet")):
            with self.assertRaisesRegex(ValueError, "没有可恢复"):
                self.restore()
        self.assertEqual(self.snapshot_files(), before)

    def test_metadata_or_private_check_failure_preserves_all_local_files(self):
        for target in ("metadata_error", "private_error"):
            with self.subTest(target=target):
                setattr(self.remote, target, OSError("fake remote failure"))
                before = self.snapshot_files()
                with self.assertRaises(OSError):
                    self.restore()
                self.assertEqual(self.snapshot_files(), before)
                setattr(self.remote, target, None)

    def test_download_failure_preserves_database_baselines_and_cache(self):
        self.cache()
        (self.store.root / "sync-state.json").write_bytes(b"original state")
        before = self.snapshot_files()
        self.remote.on_download = lambda: (_ for _ in ()).throw(OSError("download failed"))
        with self.assertRaises(OSError):
            self.restore()
        self.assertEqual(self.snapshot_files(), before)

    def test_download_validation_failure_never_backs_up_or_resets(self):
        self.remote.data = b"not sqlite"
        before = self.snapshot_files()
        with patch.object(self.store, "backup", side_effect=AssertionError("validation first")):
            with self.assertRaises(ValueError):
                self.restore()
        self.assertEqual(self.snapshot_files(), before)

    def test_backup_failure_never_changes_database_or_sync_state(self):
        self.cache()
        (self.store.root / "sync-state.json").write_text("original state")
        before = self.snapshot_files()
        with patch.object(self.store, "backup", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.restore()
        self.assertEqual(self.snapshot_files(), before)

    def test_backup_is_streamed_not_a_capped_local_snapshot(self):
        with patch.object(self.store, "snapshot", side_effect=AssertionError("no capped local snapshot")), \
                patch("shiye.store.MAX_DATABASE_BYTES", self.remote_store.path.stat().st_size):
            # The local library is made larger than the permitted remote snapshot.
            self.store.save("large local", "x" * 100000)
            self.assertGreater(self.store.path.stat().st_size, self.remote_store.path.stat().st_size)
            result = self.restore()
        self.assertGreater(result["backup"].stat().st_size, self.remote_store.path.stat().st_size)

    def test_changed_remote_refuses_before_backup(self):
        self.remote.on_download = lambda: setattr(self.remote, "sha", "new-sha")
        before = self.snapshot_files()
        with self.assertRaisesRegex(ValueError, "云端笔记发生变化"):
            self.restore()
        self.assertEqual(self.snapshot_files(), before)

    def test_concurrent_local_edit_is_not_overwritten(self):
        self.remote.on_download = lambda: self.store.save("下载期间保存", "保留新笔记")
        with self.assertRaisesRegex(ValueError, "本机账号或笔记发生变化"):
            self.restore()
        self.assertIn("下载期间保存", [note["title"] for note in self.store.list()])
        self.assertIsNotNone(self.store.get(self.local_note["id"]))

    def test_publication_failure_rolls_back_database_baselines_and_cache(self):
        self.cache()
        for name in ("sync-state.json", "sync-base.db", "sync-base.json"):
            (self.store.root / name).write_bytes(("original " + name).encode())
        (self.store.root / "pending-sync.json").write_text('{"notes":{"old":"receipt"},"config":{"safe":"receipt"}}')
        before = self.snapshot_files()
        replace = os.replace
        def fail_new_state(source, destination):
            if Path(source).parent.name == "fresh" and Path(source).name == "sync-state.json" and Path(destination).name == "sync-state.json":
                raise OSError("injected publish failure")
            return replace(source, destination)
        with patch("shiye.maintenance.os.replace", side_effect=fail_new_state):
            with self.assertRaisesRegex(OSError, "injected publish"):
                self.restore()
        self.assertEqual(self.snapshot_files(), before)
        self.assertTrue(list((self.store.root / "backups").glob("*before-cloud-restore.db")))

    def test_rollback_failure_retains_originals_and_backup_for_recovery(self):
        from shiye.maintenance import MaintenanceRecoveryRequired
        (self.store.root / "sync-state.json").write_text("old state")
        replace = os.replace
        def fail_publish_and_rollback(source, destination):
            if Path(source).parent.name == "fresh" and Path(source).name == "sync-state.json":
                raise OSError("injected publish failure")
            if Path(source).parent.name == "old" and Path(source).name == "notes.db":
                raise OSError("injected rollback failure")
            return replace(source, destination)
        with patch("shiye.maintenance.os.replace", side_effect=fail_publish_and_rollback):
            with self.assertRaises(MaintenanceRecoveryRequired):
                self.restore()
        retained = list(self.store.root.glob(".maintenance-*"))
        self.assertEqual(len(retained), 1)
        self.assertTrue((retained[0] / "ROLLBACK-FAILED").exists())
        self.assertTrue((retained[0] / "old" / "notes.db").exists())
        self.assertTrue(list((self.store.root / "backups").glob("*before-cloud-restore.db")))

    def test_live_sqlite_journal_refuses_instead_of_discarding_recovery_data(self):
        (self.store.root / "notes.db-journal").write_bytes(b"uncertain journal")
        with self.assertRaisesRegex(ValueError, "日志文件"):
            self.restore()
        self.assertEqual(self.remote.calls, [])

    def test_directory_junction_is_refused_without_traversing_target(self):
        target = self.root / "junction-target"
        target.mkdir()
        sentinel = target / "sentinel.txt"
        sentinel.write_bytes(b"outside account")
        junction = self.store.root / "cache"
        if os.name == "nt":
            process = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)],
                                     capture_output=True, check=True)
            self.addCleanup(lambda: os.rmdir(junction) if junction.exists() else None)
        else:
            junction.symlink_to(target, target_is_directory=True)
            self.addCleanup(lambda: junction.unlink(missing_ok=True))
        for action in (lambda: clear_rebuildable_cache(self.store.root), self.restore):
            with self.assertRaisesRegex(ValueError, "链接|联接"):
                action()
            self.assertEqual(sentinel.read_bytes(), b"outside account")
        self.assertEqual(self.remote.calls, [])


if __name__ == "__main__":
    unittest.main()
