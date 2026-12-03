"""AI 配置协议与升级复用回归：所有 GitHub/模型调用均为内存模拟。"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from shiye.config import (AI_CONFIG_FIELDS, MAX_AI_CONFIG_BYTES, Settings,
                          ai_config_digest, validate_ai_config)
from shiye.network import NetworkError
from shiye.store import Store
from shiye.sync import GitHub, Sync


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"
REPO = "tester/ai-notes"


def configuration(**changes):
    return {"format_version": 2, "base_url": "https://ai.example.test/v1",
            "model": "compatible-model", "api_key": "fake-full-api-key-1234567890-仅测试",
            "ai_consent": True, "auto_classify": True, "classify_confirm": True,
            "preferences": {"sync_minutes": 5, "sync_ai_config": True}, **changes}


def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


class FakeGitHub:
    """Independent notes/config files, immutable config blobs and real SHA CAS semantics."""
    def __init__(self):
        self.repos = {}
        self.blobs = {}
        self.calls = []
        self.private = True
        self.on_upload = None
        self.on_download = None
        self.fail_config = False

    def contents(self, repo):
        return self.repos.setdefault(repo, {})

    def put(self, repo, name, data):
        sha = blob_sha(data)
        self.contents(repo)[name] = sha
        self.blobs[sha] = data
        return sha

    def put_config(self, config, repo=REPO):
        return self.put(repo, "ai-config.json", json.dumps(config, ensure_ascii=False).encode())

    def read_config(self, repo=REPO):
        sha = self.contents(repo).get("ai-config.json")
        return json.loads(self.blobs[sha]) if sha else None

    def verify_repo(self, repo):
        self.calls.append(("private", repo))
        if not self.private:
            raise ValueError("公开仓库禁止传输")

    def _metadata(self, repo, name):
        sha = self.contents(repo).get(name)
        return {"sha": sha, "size": len(self.blobs[sha])} if sha else None

    def metadata(self, repo):
        self.calls.append(("notes-metadata", repo))
        return self._metadata(repo, "notes.db")

    def upload(self, repo, data, sha):
        self.calls.append(("notes-upload", repo))
        if sha != self.contents(repo).get("notes.db"):
            raise NetworkError("notes CAS", 409)
        return self.put(repo, "notes.db", data)

    def download(self, repo, metadata):
        self.calls.append(("notes-download", repo))
        return self.blobs[metadata["sha"]]

    def config_metadata(self, repo):
        self.calls.append(("config-metadata", repo))
        if self.fail_config:
            raise NetworkError("模拟网络失败")
        return self._metadata(repo, "ai-config.json")

    def download_config(self, repo, metadata):
        self.calls.append(("config-download", repo))
        if self.on_download:
            callback, self.on_download = self.on_download, None
            callback()
        return json.loads(self.blobs[metadata["sha"]])

    def upload_config(self, repo, config, sha):
        self.calls.append(("config-upload", repo, sha))
        if self.on_upload:
            callback, self.on_upload = self.on_upload, None
            callback()
        if sha != self.contents(repo).get("ai-config.json"):
            raise NetworkError("config CAS", 409)
        return self.put_config(config, repo)


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, headers=None, payload=None):
        self.calls.append((method, url, copy.deepcopy(payload)))
        if not self.responses:
            raise AssertionError("未预期的 GitHub 请求")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return copy.deepcopy(response)


class ConfigSyncCase(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("测试禁止真实联网"))
            guard.start()
            self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="config-sync-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "local")
        self.settings = Settings(self.store.root)
        self.settings.update(repo=REPO, github_login="tester")
        self.settings.set_secret("github_token", "fake-github-token-never-export")
        self.gh = FakeGitHub()
        self.sync = Sync(self.store, self.settings, lambda token: self.gh)

    def save_config(self, settings=None, **changes):
        target = settings or self.settings
        config = configuration(**changes)
        target.set_secret("api_key", config["api_key"])
        target.update(**{key: value for key, value in config.items() if key not in ("api_key", "format_version", "preferences")})
        target.update(**config.get("preferences", {}))
        target.mark_ai_config_changed()
        return config

    def baseline(self):
        config = self.save_config()
        self.assertEqual(self.sync.run()["config_status"], "uploaded")
        self.gh.calls.clear()
        return config

    def conflict(self):
        original = self.baseline()
        local = self.save_config(api_key="fake-local-new-key", model="local-model")
        remote = configuration(api_key="fake-remote-new-key", model="remote-model")
        self.gh.put_config(remote)
        result = self.sync.run()
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["config_status"], "conflict")
        self.assertEqual(self.settings.export_ai_config(), local)
        self.assertEqual(self.gh.read_config(), remote)
        self.assertFalse(any(c[0] == "config-upload" for c in self.gh.calls))
        return original, local, remote, result["config_conflict"]


class SettingsConfigTests(ConfigSyncCase):
    def test_export_exact_whitelist_preserves_full_key_and_excludes_pat(self):
        expected = self.save_config()
        exported = self.settings.export_ai_config()
        self.assertEqual(exported, expected)
        self.assertEqual(set(exported), {"format_version", "preferences", *AI_CONFIG_FIELDS})
        self.assertEqual(exported["preferences"], {"sync_minutes": 5, "sync_ai_config": True})
        self.assertNotIn(self.settings.secret("github_token"), json.dumps(exported))
        self.assertNotIn("repo", exported)
        self.assertNotIn("sync_minutes", exported)
        self.assertNotIn("sync_ai_config", exported)
        self.assertFalse((self.store.root / "ai-config.json").exists(), "本地不得额外明文保存密钥")

    def test_defaults_and_legacy_1_0_migration_happens_only_once(self):
        self.assertTrue(self.settings.get("auto_classify"))
        self.assertTrue(self.settings.get("classify_confirm"))
        self.assertTrue(self.settings.get("sync_ai_config"))
        old_root = self.root / "old-app-data"
        old_root.mkdir()
        (old_root / "settings.json").write_text(json.dumps({"auto_classify": False, "model": "old-model", "repo": REPO}))
        migrated = Settings(old_root)
        self.assertTrue(migrated.get("auto_classify"))
        self.assertEqual(migrated.get("model"), "old-model")
        migrated.update(auto_classify=False)
        self.assertFalse(Settings(old_root).get("auto_classify"))
        self.assertEqual(Settings(old_root).get("repo"), REPO)

    def test_legacy_upgrade_before_login_switch_binds_original_repository(self):
        old_root = self.root / "legacy-upgrade"
        old_root.mkdir()
        original = configuration(auto_classify=False)
        (old_root / "settings.json").write_text(json.dumps({
            "repo": REPO, "github_login": "tester", "auto_classify": False,
            "base_url": original["base_url"], "model": original["model"], "ai_consent": True,
        }))
        if sys.platform == "win32":
            from shiye.config import _dpapi
            (old_root / "secrets.bin").write_bytes(_dpapi(json.dumps({
                "api_key": original["api_key"], "github_token": "fake-old-pat"
            }).encode(), True))
        upgraded = Settings(old_root)
        if sys.platform != "win32":
            upgraded.secrets = {"api_key": original["api_key"], "github_token": "fake-old-pat"}
        self.assertEqual(upgraded.get("local_config_repo"), REPO)
        self.assertTrue(upgraded.get("auto_classify"))
        upgraded.update(repo="another/ai-notes", github_login="another")
        upgraded.set_secret("github_token", "fake-new-account-pat")
        sync = Sync(Store(old_root), upgraded, lambda token: self.gh)
        self.assertEqual(sync.sync_config()["status"], "conflict")
        self.assertIsNone(self.gh.read_config("another/ai-notes"))
        upgraded.update(repo=REPO, github_login="tester")
        self.assertEqual(sync.sync_config()["config_status"], "uploaded")
        self.assertEqual(self.gh.read_config()["api_key"], original["api_key"])

    def test_import_rejects_unknown_fields_types_lengths_versions_and_invalid_urls_without_writes(self):
        original = self.save_config()
        before_settings = (self.store.root / "settings.json").read_bytes()
        invalid = [None, [], {}, {**original, "github_token": "never-import"},
                   {**original, "format_version": True}, {**original, "format_version": 99}]
        for key in ("ai_consent", "auto_classify", "classify_confirm"):
            invalid += [{**original, key: 1}, {**original, key: "false"}]
        for key, maximum in (("base_url", 2048), ("model", 256), ("api_key", 8192)):
            invalid += [{**original, key: None}, {**original, key: ""},
                        {**original, key: "x" * (maximum + 1)}, {**original, key: "bad\nvalue"}]
        invalid += [{**original, "base_url": url} for url in (
            "http://example.test/v1", "https://user:pass@example.test/v1", "https://example.test/v1?key=secret",
            "https://example.test/v1#fragment", "https://example.test:99999/v1", "https://example.test/white space",
            "file:///etc/passwd", "https://exa%mple.test/v1", "https://-bad.test/v1", "https://example.test/v1/chat/completions")]
        for config in invalid:
            with self.subTest(config_type=type(config).__name__):
                with self.assertRaises(ValueError):
                    self.settings.import_ai_config(config, REPO)
                self.assertEqual(self.settings.export_ai_config(), original)
                self.assertEqual((self.store.root / "settings.json").read_bytes(), before_settings)
        for repo in (None, "owner/repo/extra", "../repo", "tester/..", "https://github.com/owner/repo"):
            with self.subTest(repo=repo):
                with self.assertRaises(ValueError):
                    self.settings.import_ai_config(original, repo)

    def test_preference_and_pat_updates_do_not_make_clean_config_dirty_or_rebind(self):
        self.baseline()
        revision = self.settings.get("ai_config_revision")
        bound = self.settings.get("local_config_repo")
        self.settings.update(last_sync="later", github_proxy="http://127.0.0.1:7897")
        self.settings.set_secret("github_token", "fake-new-pat")
        self.settings.update(github_login="another", repo="another/ai-notes")
        self.assertFalse(self.settings.get("ai_config_dirty"))
        self.assertEqual(self.settings.get("ai_config_revision"), revision)
        self.assertEqual(self.settings.get("local_config_repo"), bound)
        self.settings.set_secret("api_key", "fake-explicit-new-api-key")
        self.assertTrue(self.settings.get("ai_config_dirty"))
        self.assertEqual(self.settings.get("local_config_repo"), bound)
        self.settings.mark_ai_config_changed()
        self.assertEqual(self.settings.get("local_config_repo"), "another/ai-notes")
        self.assertEqual(self.settings.get("ai_config_digest"), "")

    @unittest.skipUnless(sys.platform == "win32", "真实 DPAPI 仅适用于 Windows")
    def test_import_dpapi_roundtrip_and_atomic_failures_preserve_pat_and_local_config(self):
        self.save_config()
        self.settings.import_ai_config(configuration(api_key="fake-restored-complete-key"), REPO)
        loaded = Settings(self.store.root)
        self.assertEqual(loaded.secret("api_key"), "fake-restored-complete-key")
        self.assertEqual(loaded.secret("github_token"), self.settings.secret("github_token"))
        self.assertNotIn(b"fake-restored-complete-key", (self.store.root / "secrets.bin").read_bytes())
        before_secrets = (self.store.root / "secrets.bin").read_bytes()
        before_values = (self.store.root / "settings.json").read_bytes()
        before = self.settings.export_ai_config()
        for target in ("shiye.config._dpapi", "shiye.config.atomic_json"):
            with self.subTest(failure=target):
                with patch(target, side_effect=OSError("模拟写入失败")):
                    with self.assertRaises(OSError):
                        self.settings.import_ai_config(configuration(api_key="must-not-replace"), REPO)
                self.assertEqual(self.settings.export_ai_config(), before)
                self.assertEqual((self.store.root / "secrets.bin").read_bytes(), before_secrets)
                self.assertEqual((self.store.root / "settings.json").read_bytes(), before_values)
        self.assertFalse(list(self.store.root.glob("*.tmp")))


class ConfigSynchronizationTests(ConfigSyncCase):
    def test_github_login_only_new_device_restores_complete_ai_key_without_notes_changes(self):
        remote = configuration(auto_classify=False, classify_confirm=False)
        self.gh.put_config(remote)
        notes_before = self.store.snapshot()
        transport = FakeTransport([{"login": "tester"}, {"private": True, "owner": {"login": "tester"}}])
        account = GitHub("fake-new-device-pat", transport).login()
        self.settings.update(github_login=account["login"], repo=account["repo"])
        self.settings.set_secret("github_token", "fake-new-device-pat")
        result = self.sync.sync_config()
        self.assertEqual((result["status"], result["config_status"]), ("success", "restored"))
        self.assertEqual(self.settings.export_ai_config(), remote)
        self.assertEqual(self.settings.secret("github_token"), "fake-new-device-pat")
        self.assertEqual(self.store.snapshot(), notes_before)
        self.assertFalse(any(c[0].startswith("notes-") for c in self.gh.calls))
        self.assertFalse((self.store.root / "sync-state.json").exists())
        if sys.platform == "win32":
            self.assertEqual(Settings(self.store.root).export_ai_config(), remote)

    def test_github_real_protocol_config_file_is_separate_private_and_cas_guarded(self):
        config = configuration()
        data = json.dumps(config, ensure_ascii=False).encode()
        transport = FakeTransport([
            {"private": True}, {"sha": "old-config-sha", "size": len(data)},
            {"encoding": "base64", "content": base64.b64encode(data).decode()},
            {"private": True}, {"content": {"sha": "new-config-sha"}},
        ])
        gh = GitHub("fake-pat-not-in-config", transport)
        gh.verify_repo(REPO)
        metadata = gh.config_metadata(REPO)
        self.assertEqual(gh.download_config(REPO, metadata), config)
        self.assertEqual(gh.upload_config(REPO, config, metadata["sha"]), "new-config-sha")
        method, url, payload = transport.calls[-1]
        self.assertEqual(method, "PUT")
        self.assertTrue(url.endswith("/contents/ai-config.json"))
        self.assertEqual(payload["sha"], "old-config-sha")
        self.assertEqual(json.loads(base64.b64decode(payload["content"])), config)
        self.assertNotIn("fake-pat-not-in-config", json.dumps(payload))
        self.assertFalse(any(url.endswith("notes.db") for _, url, _ in transport.calls))

    def test_public_repository_prevents_config_read_and_upload(self):
        self.save_config()
        self.gh.private = False
        result = self.sync.sync_config()
        self.assertEqual(result["config_status"], "error")
        self.assertEqual(self.gh.calls, [("private", REPO)])
        transport = FakeTransport([{"private": False}])
        with self.assertRaises(ValueError):
            GitHub("fake", transport).upload_config(REPO, configuration(), None)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0][0], "GET")

    def test_local_save_uploads_only_when_remote_unchanged_and_noop_preferences_do_not_upload(self):
        self.baseline()
        previous_sha = self.settings.get("ai_config_sha")
        updated = self.save_config(model="new-model")
        self.assertEqual(self.sync.run()["config_status"], "uploaded")
        self.assertIn(("config-upload", REPO, previous_sha), self.gh.calls)
        self.assertEqual(self.gh.read_config(), updated)
        self.gh.calls.clear()
        self.settings.update(last_sync="some-time", github_proxy="direct")
        self.assertEqual(self.sync.run()["config_status"], "current")
        self.assertFalse(any(c[0] == "config-upload" for c in self.gh.calls))
        self.assertFalse(self.settings.get("ai_config_dirty"))

    def test_remote_only_edit_restores_without_overwriting_local_pat(self):
        self.baseline()
        remote = configuration(model="cloud-model", api_key="fake-cloud-key")
        self.gh.put_config(remote)
        self.assertEqual(self.sync.run()["config_status"], "restored")
        self.assertEqual(self.settings.export_ai_config(), remote)
        self.assertEqual(self.settings.secret("github_token"), "fake-github-token-never-export")

    def test_both_diverged_are_preserved_until_explicit_choice_with_version_checks(self):
        _, local, remote, expected = self.conflict()
        self.assertEqual(self.sync.run()["config_status"], "conflict")
        self.assertEqual(self.settings.export_ai_config(), local)
        self.assertEqual(self.gh.read_config(), remote)
        result = self.sync.resolve_config("remote", expected)
        self.assertEqual(result["config_status"], "restored")
        self.assertEqual(self.settings.export_ai_config(), remote)
        self.assertEqual(self.gh.read_config(), remote)
        self.assertEqual(self.settings.get("ai_config_sha"), expected["sha"])

    def test_explicit_local_choice_uploads_exact_expected_remote_sha(self):
        _, local, _, expected = self.conflict()
        self.assertEqual(self.sync.resolve_config("local", expected)["config_status"], "uploaded")
        self.assertEqual(self.gh.read_config(), local)
        self.assertIn(("config-upload", REPO, expected["sha"]), self.gh.calls)

    def test_stale_config_choice_local_remote_repo_and_reverted_sha_are_rejected(self):
        original, _, _, expected = self.conflict()
        self.gh.put_config(original)  # Returning to baseline must not reinterpret an old choice.
        result = self.sync.resolve_config("remote", expected)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(self.settings.secret("api_key"), "fake-local-new-key")
        expected = self.sync.prepare_config()["config_conflict"]
        self.settings.mark_ai_config_changed()  # Even a same-value explicit save invalidates choice.
        self.assertEqual(self.sync.resolve_config("local", expected)["status"], "conflict")
        expected = self.sync.prepare_config()["config_conflict"]
        self.settings.update(repo="another/ai-notes")
        self.assertEqual(self.sync.resolve_config("local", expected)["status"], "conflict")

    def test_config_cas_race_preserves_remote_winner_and_notes_success(self):
        self.baseline()
        local = self.save_config(model="local-edit")
        winner = configuration(model="concurrent-remote-edit")
        self.store.save("已成功同步的笔记", "完整正文")
        self.gh.on_upload = lambda: self.gh.put_config(winner)
        result = self.sync.run()
        self.assertEqual((result["status"], result["config_status"]), ("success", "error"))
        self.assertIn("笔记同步不受影响", result["message"])
        self.assertEqual(self.gh.read_config(), winner)
        self.assertEqual(self.settings.export_ai_config(), local)
        self.assertTrue(self.settings.get("ai_config_dirty"))
        self.assertIsNotNone(self.gh.contents(REPO).get("notes.db"))
        self.assertEqual(self.sync.run()["config_status"], "conflict")

    def test_edit_during_download_and_remote_path_change_do_not_replace_local_config(self):
        self.baseline()
        self.gh.put_config(configuration(model="remote-model"))
        self.gh.on_download = lambda: self.save_config(model="local-edit-during-read")
        self.assertEqual(self.sync.sync_config()["status"], "conflict")
        self.assertEqual(self.settings.get("model"), "local-edit-during-read")
        expected = self.sync.prepare_config()["config_conflict"]
        winner = configuration(model="another-remote-write")
        self.gh.on_download = lambda: self.gh.put_config(winner)
        self.assertEqual(self.sync.resolve_config("remote", expected)["status"], "conflict")
        self.assertEqual(self.gh.read_config(), winner)
        self.assertEqual(self.settings.get("model"), "local-edit-during-read")

    def test_account_switch_cannot_upload_old_key_until_explicit_ai_save_rebinds(self):
        original = self.baseline()
        self.settings.update(github_login="another", repo="another/ai-notes")
        self.settings.set_secret("github_token", "fake-another-account-pat")
        result = self.sync.sync_config()
        self.assertEqual(result["status"], "conflict")
        self.assertIsNone(self.gh.read_config("another/ai-notes"))
        self.assertEqual(self.settings.get("local_config_repo"), REPO)
        expected = self.sync.prepare_config()["config_conflict"]
        self.assertEqual(self.sync.resolve_config("local", expected)["status"], "conflict")
        self.settings.mark_ai_config_changed()
        self.assertEqual(self.sync.sync_config()["config_status"], "uploaded")
        self.assertEqual(self.gh.read_config("another/ai-notes"), original)

    def test_account_switch_explicit_cloud_restore_replaces_key_not_new_pat(self):
        self.baseline()
        target = "another/ai-notes"
        remote = configuration(api_key="fake-other-accounts-key", model="another-model")
        self.gh.put_config(remote, target)
        self.settings.update(github_login="another", repo=target)
        self.settings.set_secret("github_token", "fake-another-pat")
        self.assertEqual(self.sync.sync_config()["status"], "conflict")
        expected = self.sync.prepare_config()["config_conflict"]
        self.assertEqual(self.sync.resolve_config("remote", expected)["config_status"], "restored")
        self.assertEqual(self.settings.export_ai_config(), remote)
        self.assertEqual(self.settings.secret("github_token"), "fake-another-pat")
        self.assertEqual(self.settings.get("local_config_repo"), target)

    def test_unbound_legacy_key_publishes_once_and_failed_first_send_still_binds_account(self):
        config = configuration()
        self.settings.update(**{key: config[key] for key in AI_CONFIG_FIELDS if key != "api_key"})
        self.settings.set_secret("api_key", config["api_key"])
        self.assertEqual(self.settings.get("local_config_repo"), "")
        winner = configuration(model="concurrent-other-device")
        self.gh.on_upload = lambda: self.gh.put_config(winner)
        self.assertEqual(self.sync.sync_config()["status"], "error")
        self.assertEqual(self.settings.get("local_config_repo"), REPO)
        self.settings.update(repo="another/ai-notes", github_login="another")
        self.assertEqual(self.sync.sync_config()["status"], "conflict")
        self.assertIsNone(self.gh.read_config("another/ai-notes"))

    def test_explicit_upload_and_restore_work_without_automatic_conflict(self):
        self.baseline()
        expected = self.sync.prepare_config()["config_conflict"]
        self.assertEqual(self.sync.resolve_config("remote", expected)["config_status"], "restored")
        expected = self.sync.prepare_config()["config_conflict"]
        self.assertEqual(self.sync.resolve_config("local", expected)["config_status"], "uploaded")
        self.assertFalse(any(c[0].startswith("notes-") for c in self.gh.calls))

    def test_no_config_disabled_and_notes_conflict_never_upload_config(self):
        self.assertEqual(self.sync.run()["config_status"], "empty")
        self.assertIsNone(self.gh.read_config())
        self.settings.update(sync_ai_config=False)
        self.save_config(preferences={"sync_minutes": 5, "sync_ai_config": False})
        self.gh.calls.clear()
        self.assertEqual(self.sync.run()["config_status"], "disabled")
        self.assertFalse(any(c[0].startswith("config-") for c in self.gh.calls))
        self.settings.update(sync_ai_config=True)
        self.assertEqual(self.sync.run()["config_status"], "uploaded")
        self.store.save("本机分叉", "正文")
        peer = Store(self.root / "peer")
        peer.save("远端分叉", "正文")
        self.gh.put(REPO, "notes.db", peer.snapshot())
        self.save_config(model="do-not-send-during-notes-conflict")
        self.gh.calls.clear()
        self.assertEqual(self.sync.run()["status"], "conflict")
        self.assertFalse(any(c[0].startswith("config-") for c in self.gh.calls))

    def test_settings_reads_do_not_block_during_config_network_requests(self):
        self.baseline()
        for method in ("upload_config", "config_metadata"):
            with self.subTest(method=method):
                if method == "upload_config":
                    self.save_config(model="updated-before-network-block")
                entered, release, read_done = threading.Event(), threading.Event(), threading.Event()
                original = getattr(self.gh, method)
                results, errors = [], []
                calls = 0

                def blocking_call(*args):
                    nonlocal calls
                    calls += 1
                    # Check the second metadata read (the old code held the lock there).
                    if method == "upload_config" or calls == 2:
                        entered.set()
                        if not release.wait(5):
                            raise AssertionError("模拟网络等待超时")
                    return original(*args)

                def run_sync():
                    try:
                        results.append(self.sync.sync_config())
                    except Exception as exc:
                        errors.append(exc)

                def read_settings():
                    self.settings.get("model")
                    read_done.set()

                with patch.object(self.gh, method, side_effect=blocking_call):
                    worker = threading.Thread(target=run_sync, daemon=True)
                    worker.start()
                    self.assertTrue(entered.wait(3))
                    reader = threading.Thread(target=read_settings, daemon=True)
                    reader.start()
                    try:
                        self.assertTrue(read_done.wait(1), "网络期间settings.get不得冻结UI")
                    finally:
                        release.set()
                        worker.join(5)
                        reader.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(results[0]["status"], "success")

    def test_config_network_failure_does_not_fail_notes_and_old_fake_is_supported(self):
        self.save_config()
        self.gh.fail_config = True
        result = self.sync.run()
        self.assertEqual((result["status"], result["config_status"]), ("success", "error"))
        self.assertIn("笔记同步不受影响", result["message"])
        self.assertTrue((self.store.root / "sync-state.json").exists())
        class NotesOnlyGitHub:
            verify_repo = self.gh.verify_repo
            metadata = self.gh.metadata
            download = self.gh.download
            upload = self.gh.upload
        old_sync = Sync(self.store, self.settings, lambda token: NotesOnlyGitHub())
        self.assertEqual(old_sync.run()["status"], "success")
        self.assertEqual(old_sync.run()["config_status"], "unsupported")
        with patch.object(self.gh, "config_metadata", side_effect=AttributeError("real implementation bug")):
            with self.assertRaises(AttributeError):
                self.sync.sync_config()
        self.assertFalse(self.sync.running.locked())


class GitHubUpgradeTests(ConfigSyncCase):
    def test_login_reuses_known_same_account_repo_without_new_name_or_create_on_404(self):
        preferred = "Tester/previous-notebook"
        transport = FakeTransport([{"login": "tester"}, {"private": True, "owner": {"login": "Tester"}}])
        result = GitHub("fake-pat", transport).login(preferred_repo=preferred)
        self.assertEqual(result["repo"], preferred)
        self.assertEqual(transport.calls[1][1], "https://api.github.com/repos/" + preferred)
        self.assertEqual([call[0] for call in transport.calls], ["GET", "GET"])
        for status in (404, 403):
            with self.subTest(status=status):
                transport = FakeTransport([{"login": "tester"}, NetworkError("inaccessible", status)])
                with self.assertRaises(NetworkError):
                    GitHub("fake-pat", transport).login(preferred_repo=preferred)
                self.assertEqual([call[0] for call in transport.calls], ["GET", "GET"])
        transport = FakeTransport([{"login": "another"}, {"private": True, "owner": {"login": "another"}}])
        result = GitHub("fake", transport).login(preferred_repo=preferred)
        self.assertEqual(result["repo"], "another/ai-notes")

    def test_upgraded_settings_reuse_original_repo_full_dpapi_key_and_baseline(self):
        self.baseline()
        preferred = self.settings.get("repo")
        transport = FakeTransport([{"login": "tester"}, {"private": True, "owner": {"login": "tester"}}])
        self.assertEqual(GitHub("fake", transport).login(preferred_repo=preferred)["repo"], REPO)
        loaded = Settings(self.store.root)
        if sys.platform != "win32":
            loaded.secrets = dict(self.settings.secrets)
        reopened = Sync(Store(self.store.root), loaded, lambda token: self.gh)
        self.assertEqual(reopened.run()["config_status"], "current")
        self.assertEqual(loaded.export_ai_config(), configuration())
        self.assertEqual(loaded.get("local_config_repo"), REPO)
        self.assertFalse(any(c[0] == "config-upload" for c in self.gh.calls))

    def test_config_file_size_schema_and_metadata_404_validation(self):
        transport = FakeTransport([NetworkError("missing", 404), NetworkError("forbidden", 403)])
        gh = GitHub("fake", transport)
        self.assertIsNone(gh.config_metadata(REPO))
        with self.assertRaises(NetworkError):
            gh.config_metadata(REPO)
        transport = FakeTransport([])
        with self.assertRaises(ValueError):
            GitHub("fake", transport).download_config(REPO, {"sha": "x", "size": MAX_AI_CONFIG_BYTES + 1})
        self.assertEqual(transport.calls, [])
        for blob in ({"encoding": "base64", "content": "%%%"},
                     {"encoding": "utf8", "content": "{}"},
                     {"encoding": "base64", "content": base64.b64encode(b"[]").decode()},
                     {"encoding": "base64", "content": base64.b64encode(json.dumps({**configuration(), "github_token": "forbidden"}).encode()).decode()}):
            with self.subTest(encoding=blob["encoding"]):
                with self.assertRaises(ValueError):
                    GitHub("fake", FakeTransport([blob])).download_config(REPO, {"sha": "x"})


if __name__ == "__main__":
    unittest.main()
