"""Local timer gate and cooperative cancellation: isolated data, no real requests."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from shiye.config import Settings, ai_config_digest, atomic_json
from shiye.network import NetworkError
from shiye.store import Store
from shiye.sync import GitHub, Sync, SyncCancelled
from tests.test_config_sync import FakeGitHub, REPO, configuration


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"


class SyncLifecycleTests(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("Tests must not use the network"))
            guard.start()
            self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="sync-lifecycle-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "local")
        self.settings = Settings(self.store.root)
        self.settings.update(repo=REPO)
        self.settings.secrets["github_token"] = "fake-pat-never-upload"
        self.gh = FakeGitHub()
        self.sync = self.new_sync()

    def new_sync(self):
        return Sync(self.store, self.settings, lambda token: self.gh)

    def save_config(self, **changes):
        config = configuration(**changes)
        self.settings.secrets["api_key"] = config["api_key"]
        self.settings.update(**{key: value for key, value in config.items()
                                if key not in ("format_version", "api_key")})
        self.settings.mark_ai_config_changed()
        return config

    def baseline(self, config=False):
        self.store.save("Baseline", "Original body")
        if config:
            self.save_config()
        self.assertEqual(self.sync.run()["status"], "success")
        self.gh.calls.clear()
        return self.sync.state_path.read_bytes()

    def pending(self):
        return json.loads(self.sync.pending_path.read_text(encoding="utf-8"))

    def peer(self, title="Remote edit"):
        peer = Store(self.root / "peer")
        sha = self.gh.contents(REPO).get("notes.db")
        if sha:
            peer.replace(self.gh.blobs[sha])
        peer.save(title, "Remote body")
        self.gh.put(REPO, "notes.db", peer.snapshot())
        return peer

    def test_gate_is_local_fast_and_does_not_touch_last_sync_or_settings(self):
        self.baseline(config=True)
        before = (self.store.root / "settings.json").read_bytes()
        with patch.object(self.store, "digest", side_effect=AssertionError("Timer must not scan DB")), \
                patch.object(self.sync, "factory", side_effect=AssertionError("Timer must not create client")):
            for _ in range(100):
                self.assertFalse(self.sync.has_pending_changes())
        self.assertEqual(self.gh.calls, [])
        self.assertEqual((self.store.root / "settings.json").read_bytes(), before)

    def test_cold_cache_is_conservative_without_reading_database(self):
        self.baseline()
        self.sync.clean_path.unlink(missing_ok=True)
        reopened = self.new_sync()
        with patch.object(self.store, "digest", side_effect=AssertionError("Cold UI gate must not scan DB")):
            self.assertTrue(reopened.has_pending_changes())
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(reopened.run()["status"], "success")
        self.assertFalse(reopened.has_pending_changes())

    def test_missing_unknown_and_corrupt_baselines_are_pending(self):
        for value in (None, "not JSON", "[]", "null", "{}", json.dumps({"repo": REPO, "digest": "bad", "sha": "s"})):
            with self.subTest(value=value):
                self.baseline()
                if value is None:
                    self.sync.state_path.unlink()
                else:
                    self.sync.state_path.write_text(value, encoding="utf-8")
                self.assertTrue(self.sync.has_pending_changes())
                self.assertEqual(self.gh.calls, [])
                # Restore a known baseline without authorizing a divergent overwrite.
                self.sync._save_state(REPO, self.gh.contents(REPO)["notes.db"], self.store.digest())

    def test_state_and_database_stat_invalidate_cache(self):
        self.baseline()
        self.assertFalse(self.sync.has_pending_changes())
        state = json.loads(self.sync.state_path.read_text(encoding="utf-8"))
        atomic_json(self.sync.state_path, {**state, "digest": "0" * 64})
        self.assertTrue(self.sync.has_pending_changes())
        atomic_json(self.sync.state_path, state)
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertFalse(self.sync.has_pending_changes())
        # A physical SQLite rewrite is conservative in the timer; the worker compares content.
        with self.store.connect() as db:
            db.execute("VACUUM")
        self.assertTrue(self.sync.has_pending_changes())
        self.gh.calls.clear()
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertFalse(any(call[0] == "notes-upload" for call in self.gh.calls))
        self.assertFalse(self.sync.has_pending_changes())

    def test_crud_pin_trash_restore_purge_and_ai_changes_invalidate_gate(self):
        self.baseline()
        note = self.store.list()[0]
        actions = [
            lambda: self.store.save("New", "Created"),
            lambda: self.store.save("Updated", "Edited", note_id=note["id"]),
            lambda: self.store.bulk([note["id"]], "pin"),
            lambda: self.store.bulk([note["id"]], "unpin"),
            lambda: self.store.bulk([note["id"]], "trash"),
            lambda: self.store.bulk([note["id"]], "restore"),
            lambda: self.store.apply([{"action": "update", "id": note["id"],
                                      "expected": self.store.get(note["id"])["updated_at"],
                                      "category": "AI organized"}]),
            lambda: self.store.bulk([note["id"]], "trash"),
            lambda: self.store.bulk([note["id"]], "purge"),
        ]
        for index, action in enumerate(actions):
            with self.subTest(action=index):
                action()
                self.assertTrue(self.sync.has_pending_changes())
                self.assertEqual(self.sync.run()["status"], "success")
                self.assertFalse(self.sync.has_pending_changes())

    def test_only_valid_enabled_same_repo_config_edits_are_pending(self):
        self.baseline()
        self.assertFalse(self.sync.has_pending_changes())
        self.settings.update(base_url="https://ai.example.test/v1")
        self.assertFalse(self.sync.has_pending_changes(), "Partial configuration is not uploadable")
        self.save_config()
        self.assertTrue(self.sync.has_pending_changes(), "First complete configuration has no baseline")
        self.assertEqual(self.sync.run()["config_status"], "uploaded")
        self.assertFalse(self.sync.has_pending_changes())
        self.settings.update(last_sync="new time", github_proxy="direct")
        self.settings.secrets["github_token"] = "replacement-pat"
        self.assertFalse(self.sync.has_pending_changes())
        self.settings.update(model="changed")
        self.assertTrue(self.sync.has_pending_changes())
        self.settings.update(sync_ai_config=False)
        self.assertFalse(self.sync.has_pending_changes())
        self.settings.update(sync_ai_config=True, local_config_repo="someone/another-repo")
        self.assertFalse(self.sync.has_pending_changes(), "Old repo keys must wait for explicit rebind")
        self.gh.calls.clear()
        self.assertEqual(self.sync.sync_config()["status"], "conflict")
        self.assertFalse(any(call[0] == "config-upload" for call in self.gh.calls))
        self.settings.mark_ai_config_changed()
        self.assertTrue(self.sync.has_pending_changes())

    def test_invalid_config_baseline_is_pending_even_when_digest_matches(self):
        self.baseline(config=True)
        self.settings.values["ai_config_sha"] = None
        self.assertTrue(self.sync.has_pending_changes())
        self.assertEqual(self.sync.run()["config_status"], "current")
        self.assertFalse(self.sync.has_pending_changes())
        self.settings.values["local_config_repo"] = ""
        self.assertTrue(self.sync.has_pending_changes())

    def test_pending_config_receipt_remains_pending_after_notes_baseline_check(self):
        self.baseline(config=True)
        self.sync._mark_pending("config", REPO, self.settings.get("ai_config_digest"),
                                self.settings.get("ai_config_sha"))
        self.sync._cache_notes(REPO, self.store.digest())
        self.assertTrue(self.sync.has_pending_changes())
        self.assertEqual(self.gh.calls, [])

    def test_config_digest_mismatch_is_pending_even_without_dirty(self):
        self.baseline(config=True)
        self.settings.values["model"] = "changed-without-dirty"
        self.settings.values["ai_config_dirty"] = False
        self.assertTrue(self.sync.has_pending_changes())
        self.assertEqual(self.sync.run()["config_status"], "uploaded")
        self.assertFalse(self.sync.has_pending_changes())

    def test_same_content_dirty_clears_without_duplicate_upload(self):
        self.baseline(config=True)
        self.settings.mark_ai_config_changed()
        self.assertFalse(self.sync.has_pending_changes(), "Same digest dirty must not schedule network")
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(self.sync.run()["config_status"], "current")
        self.assertFalse(any(call[0] == "config-upload" for call in self.gh.calls))
        self.assertFalse(self.settings.get("ai_config_dirty"))
        self.assertFalse(self.sync.has_pending_changes())

    def test_cancel_before_delayed_job_stays_cancelled_until_explicit_reset(self):
        self.sync.cancel()
        for operation in (self.sync.run, self.sync.sync_config, self.sync.prepare_config,
                          lambda: self.sync.resolve_config("local", {})):
            self.assertEqual(operation()["status"], "cancelled")
        self.assertEqual(self.gh.calls, [])
        self.assertFalse(self.sync.state_path.exists())
        self.sync.reset_cancel()
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertFalse(self.sync.running.locked())
        self.assertNotIsInstance(SyncCancelled(), (NetworkError, RuntimeError))

    def blocked_cancel(self, operation, method, after=None, failure=None):
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        original = getattr(self.gh, method)
        results, errors = [], []

        def request(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Mock network timeout")
            result = original(*args)
            if after:
                after()
            if failure:
                raise failure
            return result

        def run():
            try:
                results.append(operation())
            except BaseException as exc:
                errors.append(exc)

        def cancel():
            self.sync.cancel()
            cancelled.set()

        with patch.object(self.gh, method, side_effect=request):
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(3))
            canceller = threading.Thread(target=cancel, daemon=True)
            canceller.start()
            try:
                self.assertTrue(cancelled.wait(1), "cancel() must never wait for network/operation lock")
                with self.assertRaises(RuntimeError):
                    self.sync.reset_cancel()
                # Neither read lock may be held while networking, including uploads.
                for lock in (self.store.lock, self.settings.lock):
                    self.assertTrue(lock.acquire(blocking=False), "Network call held data/settings lock")
                    lock.release()
            finally:
                release.set()
                worker.join(5)
                canceller.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results[0]["status"], "cancelled")
        self.assertFalse(self.sync.running.locked())
        return results[0]

    def test_blocked_metadata_cancel_returns_immediately_and_has_no_late_writes(self):
        self.baseline(config=True)
        before = {name: (self.store.root / name).read_bytes()
                  for name in ("notes.db", "settings.json", "sync-state.json", "secrets.bin")
                  if (self.store.root / name).exists()}
        self.blocked_cancel(self.sync.run, "metadata")
        self.assertEqual({name: (self.store.root / name).read_bytes() for name in before}, before)
        self.assertFalse(self.sync.pending_path.exists())
        self.assertEqual(self.gh.calls, [("private", REPO), ("notes-metadata", REPO)])

    def test_download_cancel_never_replaces_database_or_advances_baseline(self):
        old_state = self.baseline()
        self.peer()
        old_db, old_settings = self.store.path.read_bytes(), (self.store.root / "settings.json").read_bytes()
        with patch.object(self.store, "replace", side_effect=AssertionError("Cancelled download replaced database")):
            self.blocked_cancel(self.sync.run, "download")
        self.assertEqual(self.store.path.read_bytes(), old_db)
        self.assertEqual(self.sync.state_path.read_bytes(), old_state)
        self.assertEqual((self.store.root / "settings.json").read_bytes(), old_settings)

    def test_notes_upload_receipt_cancel_retains_marker_and_restart_recovers(self):
        state = self.baseline()
        self.store.save("Uploaded", "Must not conflict after uncertain response")
        uploaded_digest = self.store.digest()
        settings = (self.store.root / "settings.json").read_bytes()
        self.blocked_cancel(self.sync.run, "upload")
        self.assertEqual(self.sync.state_path.read_bytes(), state)
        self.assertEqual((self.store.root / "settings.json").read_bytes(), settings)
        pending = self.pending()["notes"]
        self.assertEqual(pending["digest"], uploaded_digest)
        self.assertEqual(pending["repo"], REPO)
        self.assertEqual(set(pending), {"repo", "digest", "sha"})
        self.assertNotIn("fake-pat", self.sync.pending_path.read_text(encoding="utf-8"))
        reopened = self.new_sync()
        self.gh.calls.clear()
        with patch.object(self.store, "replace", side_effect=AssertionError("Recovery replaced real DB")):
            self.assertEqual(reopened.run()["status"], "success")
        self.assertEqual(json.loads(reopened.state_path.read_text(encoding="utf-8"))["digest"], uploaded_digest)
        self.assertTrue(any(call[0] == "notes-download" for call in self.gh.calls))
        self.assertFalse(any(call[0] == "notes-upload" for call in self.gh.calls))
        self.assertFalse(reopened.pending_path.exists())
        self.assertFalse(reopened.has_pending_changes())

    def test_uncertain_first_upload_and_later_local_edits_recover_then_upload_only_new_edits(self):
        self.store.save("First snapshot", "Uploaded before cancel")
        self.blocked_cancel(self.sync.run, "upload")
        self.assertFalse(self.sync.state_path.exists())
        self.store.save("Later edit", "Must survive reconciliation")
        reopened = self.new_sync()
        self.gh.calls.clear()
        self.assertEqual(reopened.run()["status"], "success")
        self.assertEqual([call[0] for call in self.gh.calls if call[0] in ("notes-upload", "notes-download")],
                         ["notes-download", "notes-upload"])
        self.assertEqual(json.loads(reopened.state_path.read_text(encoding="utf-8"))["digest"], self.store.digest())
        self.assertTrue(self.store.list(query="Later edit"))
        self.assertFalse(reopened.pending_path.exists())

    def test_uncertain_upload_mismatch_never_guesses_or_overwrites(self):
        state = self.baseline()
        self.store.save("Uncertain", "Local")
        self.blocked_cancel(self.sync.run, "upload")
        self.peer("Different remote content")
        remote_sha = self.gh.contents(REPO)["notes.db"]
        before = self.store.digest()
        reopened = self.new_sync()
        result = reopened.run()
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(reopened.state_path.read_bytes(), state)
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.gh.contents(REPO)["notes.db"], remote_sha)
        self.assertTrue(reopened.pending_path.exists())

    def test_uncertain_upload_mismatch_explicit_choice_cannot_be_reinterpreted(self):
        self.baseline()
        self.store.save("Uncertain", "Local snapshot")
        self.blocked_cancel(self.sync.run, "upload")
        self.peer("Different remote")
        # Reverting local bytes to the previous baseline must not turn an explicit local
        # choice into an implicit remote download during receipt reconciliation.
        state = json.loads(self.sync.state_path.read_text(encoding="utf-8"))
        self.store.replace(self.gh.blobs[state["sha"]])
        reopened = self.new_sync()
        conflict = reopened.run()
        self.assertEqual(conflict["status"], "conflict")
        local = self.store.digest()
        self.assertEqual(reopened.run({**conflict, "choice": "local"})["status"], "success")
        self.assertEqual(self.store.digest(), local)
        self.assertFalse(reopened.pending_path.exists())
        self.assertFalse(self.store.list(query="Different remote"))

    def test_config_upload_receipt_cancel_recovers_by_digest_without_key_in_marker(self):
        self.baseline(config=True)
        self.save_config(model="Changed before uncertain upload")
        old_digest = self.settings.get("ai_config_digest")
        uploaded_digest = ai_config_digest(self.settings.export_ai_config())
        self.blocked_cancel(self.sync.sync_config, "upload_config")
        self.assertEqual(self.settings.get("ai_config_digest"), old_digest)
        marker = self.pending()["config"]
        self.assertEqual(marker["digest"], uploaded_digest)
        serialized = self.sync.pending_path.read_text(encoding="utf-8")
        self.assertNotIn(self.settings.secret("api_key"), serialized)
        self.assertNotIn(self.settings.secret("github_token"), serialized)
        reopened = self.new_sync()
        self.gh.calls.clear()
        self.assertEqual(reopened.sync_config()["config_status"], "current")
        self.assertEqual(self.settings.get("ai_config_digest"), uploaded_digest)
        self.assertFalse(self.settings.get("ai_config_dirty"))
        self.assertFalse(any(call[0] == "config-upload" for call in self.gh.calls))
        self.assertFalse(reopened.pending_path.exists())

    def test_config_reconciliation_preserves_later_local_edits_and_blocks_remote_mismatch(self):
        self.baseline(config=True)
        self.save_config(model="Uploaded snapshot")
        self.blocked_cancel(self.sync.sync_config, "upload_config")
        latest = self.save_config(model="Later local edit")
        reopened = self.new_sync()
        self.assertEqual(reopened.sync_config()["config_status"], "uploaded")
        self.assertEqual(self.gh.read_config(), latest)
        self.assertFalse(reopened.pending_path.exists())
        self.sync = reopened
        self.save_config(model="Uncertain second snapshot")
        self.blocked_cancel(self.sync.sync_config, "upload_config")
        self.gh.put_config(configuration(model="Unrelated remote edit"))
        reopened = self.new_sync()
        self.gh.calls.clear()
        self.assertEqual(reopened.sync_config()["status"], "conflict")
        self.assertFalse(any(call[0] == "config-upload" for call in self.gh.calls))
        self.assertTrue(reopened.pending_path.exists())

    def test_cancelled_config_download_cannot_import_bind_or_update_settings(self):
        self.baseline(config=True)
        self.gh.put_config(configuration(model="Remote changed"))
        before = (self.store.root / "settings.json").read_bytes()
        key = self.settings.secret("api_key")
        with patch.object(self.settings, "import_ai_config", side_effect=AssertionError("Cancelled config imported")):
            self.blocked_cancel(self.sync.sync_config, "download_config")
        self.assertEqual((self.store.root / "settings.json").read_bytes(), before)
        self.assertEqual(self.settings.secret("api_key"), key)

    def test_network_error_after_cancel_is_not_reported_as_config_error(self):
        self.baseline(config=True)
        self.save_config(model="uncertain")
        result = self.blocked_cancel(self.sync.sync_config, "upload_config", failure=NetworkError("lost receipt"))
        self.assertNotIn("config_status", result)
        self.assertTrue(self.sync.pending_path.exists())

    def test_failed_upload_keeps_marker_and_success_clears_it(self):
        self.baseline()
        self.store.save("New", "Needs upload")
        with patch.object(self.gh, "upload", side_effect=NetworkError("offline")):
            with self.assertRaises(NetworkError):
                self.sync.run()
        self.assertEqual(self.pending()["notes"]["digest"], self.store.digest())
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertFalse(self.sync.pending_path.exists())

    def test_baseline_write_failure_after_remote_commit_is_recovered_without_duplicate_upload(self):
        self.baseline()
        self.store.save("Uploaded", "Receipt received, state write failed")
        real_atomic = atomic_json

        def fail_state(path, value):
            if path == self.sync.state_path:
                raise OSError("mock disk failure")
            return real_atomic(path, value)

        with patch("shiye.sync.atomic_json", side_effect=fail_state):
            with self.assertRaises(OSError):
                self.sync.run()
        self.assertTrue(self.sync.pending_path.exists())
        reopened = self.new_sync()
        self.gh.calls.clear()
        self.assertEqual(reopened.run()["status"], "success")
        self.assertFalse(any(call[0] == "notes-upload" for call in self.gh.calls))
        self.assertFalse(reopened.pending_path.exists())

    def test_atomic_replace_finishes_if_cancel_arrives_inside_then_no_baseline_write(self):
        old_state = self.baseline()
        peer = self.peer()
        replace = self.store.replace

        def atomic_replace(data):
            self.sync.cancel()
            return replace(data)

        with patch.object(self.store, "replace", side_effect=atomic_replace):
            self.assertEqual(self.sync.run()["status"], "cancelled")
        self.assertEqual(self.store.digest(), peer.digest())
        self.assertEqual(self.sync.state_path.read_bytes(), old_state)
        Store.validate_database(self.store.path)

    def test_real_protocol_checks_cancel_between_inner_verify_and_config_put(self):
        self.save_config()
        calls = []
        sync = None

        class Transport:
            def request(inner, method, url, headers=None, payload=None):
                calls.append((method, url))
                if url.endswith("ai-config.json"):
                    raise NetworkError("not found", 404)
                # Second repository verification is internal to upload_config().
                if sum(url.endswith("/repos/" + REPO) for _, url in calls) == 2:
                    sync.cancel()
                return {"private": True}

        sync = Sync(self.store, self.settings, lambda token: GitHub(token, Transport()))
        self.assertEqual(sync.sync_config()["status"], "cancelled")
        self.assertFalse(any(method == "PUT" for method, _ in calls))
        self.assertTrue(sync.pending_path.exists())

    def test_large_image_database_thousand_cached_ticks_do_not_hash(self):
        # Store validates PNG headers; the payload is synthetic and never GUI-decoded.
        data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", 1, 1) + b"\x08\x06\x00\x00\x00" + b"\0" * (4 * 1024 * 1024)
        identity = hashlib.sha256(data).hexdigest()
        self.store.save("Large image", f"![image](shiye-image:{identity})", images={identity: data})
        self.assertEqual(self.sync.run()["status"], "success")
        with patch.object(self.store, "digest", wraps=self.store.digest) as digest:
            started = time.perf_counter()
            for _ in range(1000):
                self.assertFalse(self.sync.has_pending_changes())
            elapsed = time.perf_counter() - started
            self.assertEqual(digest.call_count, 0)
        self.assertGreater(self.store.path.stat().st_size, 4 * 1024 * 1024)
        print(f"\nCached local gate: 1000 ticks, {elapsed:.4f}s, DB {self.store.path.stat().st_size} bytes, digest calls=0")


if __name__ == "__main__":
    unittest.main()
