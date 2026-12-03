"""Portable settings v2 validation/migration; isolated fake credentials and no network."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from shiye.config import (AI_CONFIG_FIELDS, AI_CONFIG_VERSION, Settings,
                          ai_config_digest, configs_equivalent, validate_ai_config)


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"
REPO = "tester/ai-notes"
PAT = "fake-local-github-pat-never-sync"


def legacy_config(**changes):
    return {"format_version": 1, "base_url": "https://ai.example.test/v1",
            "model": "compatible-model", "api_key": "fake-ai-key-readable-by-consent",
            "ai_consent": True, "auto_classify": False, "classify_confirm": True,
            **changes}


def portable_config(**changes):
    return {**legacy_config(), "format_version": 2,
            "preferences": {"sync_minutes": 17, "sync_ai_config": True}, **changes}


class PortablePreferencesTests(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("Tests forbid real network access"))
            guard.start()
            self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="preferences-sync-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.settings = Settings(self.root)

    def file_state(self):
        return {name: (self.root / name).read_bytes() if (self.root / name).exists() else None
                for name in ("settings.json", "secrets.bin")}

    def test_v1_normalization_preserves_version_schema_and_original_digest(self):
        original = legacy_config()
        padded = {**original, "base_url": " https://ai.example.test/v1/ ",
                  "model": " compatible-model ", "api_key": " fake-ai-key-readable-by-consent "}
        normalized = validate_ai_config(padded)
        self.assertEqual(normalized, original)
        self.assertNotIn("preferences", normalized)
        # The pre-v2 digest used exactly this v1 canonical JSON, with no default injection.
        digest = hashlib.sha256(json.dumps(original, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(ai_config_digest(padded), digest)
        for key in AI_CONFIG_FIELDS:
            incomplete = dict(original)
            del incomplete[key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                validate_ai_config(incomplete)
        for invalid in (legacy_config(preferences={"sync_minutes": 5, "sync_ai_config": True}),
                        legacy_config(base_url="", model="", api_key="")):
            with self.assertRaises(ValueError):
                validate_ai_config(invalid)

    def test_v2_exports_preferences_without_any_ai_setup_and_keeps_consent(self):
        self.settings.update(sync_minutes=37, ai_consent=True,
                             auto_classify=False, classify_confirm=False)
        exported = self.settings.export_ai_config()
        self.assertEqual(AI_CONFIG_VERSION, 2)
        self.assertEqual(exported["format_version"], 2)
        self.assertEqual(exported["preferences"], {"sync_minutes": 37, "sync_ai_config": True})
        for key in ("base_url", "model", "api_key"):
            self.assertEqual(exported[key], "")
        self.assertTrue(exported["ai_consent"])
        self.assertFalse(exported["auto_classify"])
        self.assertFalse(exported["classify_confirm"])
        self.assertEqual(validate_ai_config(exported), exported)
        exported["preferences"]["sync_minutes"] = 100
        self.assertEqual(self.settings.get("sync_minutes"), 37)

    def test_v2_empty_ai_roundtrip_and_bool_opt_out_preserved(self):
        config = portable_config(base_url="", model="", api_key="", ai_consent=False,
                                 preferences={"sync_minutes": 0, "sync_ai_config": False})
        self.settings.import_ai_config(config, REPO)
        self.assertEqual(self.settings.export_ai_config(), config)
        self.assertFalse(self.settings.get("ai_consent"))
        self.assertFalse(self.settings.get("sync_ai_config"))
        self.assertEqual(self.settings.get("ai_config_digest"), ai_config_digest(config))
        self.assertFalse(self.settings.get("ai_config_dirty"))

    def test_partial_ai_config_is_rejected_in_both_versions(self):
        for make in (legacy_config, portable_config):
            for key in ("base_url", "model", "api_key"):
                for value in ("", "  "):
                    with self.subTest(version=make()["format_version"], field=key, blank=value):
                        with self.assertRaises(ValueError):
                            validate_ai_config(make(**{key: value}))
        self.settings.update(sync_minutes=9, base_url="https://ai.example.test/v1")
        with self.assertRaises(ValueError):
            self.settings.export_ai_config()

    def test_v2_preferences_have_exact_schema_strict_types_and_range(self):
        for minutes in (0, 1, 1440):
            config = portable_config(preferences={"sync_minutes": minutes, "sync_ai_config": True})
            self.assertEqual(validate_ai_config(config), config)
        invalid = [None, [], {}, {"sync_minutes": 5}, {"sync_ai_config": True},
                   {"sync_minutes": 5, "sync_ai_config": True, "github_token": PAT}]
        invalid += [{"sync_minutes": minutes, "sync_ai_config": True}
                    for minutes in (-1, 1441, True, False, 5.0, "5", None)]
        invalid += [{"sync_minutes": 5, "sync_ai_config": enabled}
                    for enabled in (0, 1, "false", None)]
        for preferences in invalid:
            with self.subTest(preferences=preferences), self.assertRaises(ValueError):
                validate_ai_config(portable_config(preferences=preferences))
        for version in (True, False, 0, 3, "2", 2.0, None):
            with self.subTest(version=version), self.assertRaises(ValueError):
                validate_ai_config(portable_config(format_version=version))
        missing = portable_config()
        del missing["preferences"]
        with self.assertRaises(ValueError):
            validate_ai_config(missing)
        for key in ("ai_consent", "auto_classify", "classify_confirm"):
            with self.subTest(field=key), self.assertRaises(ValueError):
                validate_ai_config(portable_config(**{key: 1}))

    def test_v2_keeps_ai_string_and_url_security_checks(self):
        invalid = []
        for key, maximum in (("base_url", 2048), ("model", 256), ("api_key", 8192)):
            invalid += [portable_config(**{key: value})
                        for value in (None, 1, "x" * (maximum + 1), "bad\nvalue", "bad\x7fvalue")]
        invalid += [portable_config(base_url=url) for url in (
            "http://remote.example.test/v1", "https://user:pass@example.test/v1",
            "https://example.test/v1?key=secret", "https://example.test/v1#fragment",
            "https://example.test:99999/v1", "https://example.test/white space",
            "file:///local/path", "https://-bad.test/v1", "https://example.test/v1/chat/completions")]
        for config in invalid:
            with self.subTest(field_types={key: type(config[key]).__name__ for key in AI_CONFIG_FIELDS}):
                with self.assertRaises(ValueError):
                    validate_ai_config(config)
        local_http = portable_config(base_url="http://localhost:8080/v1")
        self.assertEqual(validate_ai_config(local_http), local_http)

    def test_export_is_closed_whitelist_not_full_settings_or_secrets(self):
        config = portable_config(ai_consent=False)
        self.settings.import_ai_config(config, REPO)
        private_values = {"repo": REPO, "github_login": "tester", "last_sync": "local-only-time",
                          "github_proxy": "http://localhost:18080", "device_path": "D:/private/data",
                          "ai_config_sha": "local-only-sha", "ai_config_revision": 91,
                          "unrecognized_setting": "must-not-leak", "github_token": "bad-old-json-pat"}
        self.settings.update(**private_values)
        self.settings.set_secret("github_token", PAT)
        self.settings.set_secret("other_secret", "other-private-secret")
        exported = self.settings.export_ai_config()
        self.assertEqual(exported, config)
        self.assertEqual(set(exported), {"format_version", *AI_CONFIG_FIELDS, "preferences"})
        self.assertEqual(set(exported["preferences"]), {"sync_minutes", "sync_ai_config"})
        serialized = json.dumps(exported)
        for private in (*private_values.values(), PAT, "other-private-secret"):
            self.assertNotIn(str(private), serialized)
        self.assertEqual(exported["api_key"], config["api_key"])
        self.assertFalse((self.root / "ai-config.json").exists())

    def test_sync_minutes_and_sync_flag_changes_are_dirty_without_rebinding(self):
        self.settings.import_ai_config(portable_config(), REPO)
        revision = self.settings.get("ai_config_revision")
        for changes in ({"sync_minutes": 1440}, {"sync_ai_config": False}, {"sync_ai_config": True}):
            self.settings.update(**changes)
            revision += 1
            self.assertTrue(self.settings.get("ai_config_dirty"))
            self.assertEqual(self.settings.get("ai_config_revision"), revision)
            self.assertEqual(self.settings.get("local_config_repo"), REPO)
            self.settings.update(ai_config_dirty=False)
            self.settings.update(**changes)
            self.assertFalse(self.settings.get("ai_config_dirty"))
            self.assertEqual(self.settings.get("ai_config_revision"), revision)

    def test_local_proxy_pat_and_sync_metadata_do_not_dirty_or_rebind(self):
        self.settings.import_ai_config(portable_config(), REPO)
        revision = self.settings.get("ai_config_revision")
        self.settings.update(github_proxy="http://localhost:18081", repo="other/ai-notes",
                             github_login="other", last_sync="local-only-time", ai_config_sha="local-sha")
        self.settings.set_secret("github_token", PAT)
        self.assertFalse(self.settings.get("ai_config_dirty"))
        self.assertEqual(self.settings.get("ai_config_revision"), revision)
        self.assertEqual(self.settings.get("local_config_repo"), REPO)
        self.settings.set_secret("api_key", "fake-new-ai-key")
        self.assertTrue(self.settings.get("ai_config_dirty"))
        self.assertEqual(self.settings.get("ai_config_revision"), revision + 1)

    def test_import_v2_restores_preferences_not_repo_pat_login_proxy_or_paths(self):
        local = {"repo": "local/kept-repo", "github_login": "local", "last_sync": "local-time",
                 "github_proxy": "direct", "device_path": "D:/kept/local/path"}
        self.settings.update(**local)
        self.settings.set_secret("github_token", PAT)
        remote = portable_config(ai_consent=False,
                                 preferences={"sync_minutes": 123, "sync_ai_config": True})
        revision = self.settings.get("ai_config_revision")
        self.settings.import_ai_config(remote, REPO)
        self.assertEqual(self.settings.export_ai_config(), remote)
        self.assertEqual(self.settings.secret("github_token"), PAT)
        self.assertEqual(self.settings.secret("api_key"), remote["api_key"])
        self.assertEqual({key: self.settings.get(key) for key in local}, local)
        self.assertEqual(self.settings.get("local_config_repo"), REPO)
        self.assertEqual(self.settings.get("ai_config_digest"), ai_config_digest(remote))
        self.assertEqual(self.settings.get("ai_config_revision"), revision + 1)
        self.assertFalse(self.settings.get("ai_config_dirty"))

    def test_import_legacy_keeps_existing_preferences_and_v1_baseline_hash(self):
        self.settings.update(sync_minutes=43, sync_ai_config=False, github_proxy="direct", repo=REPO)
        self.settings.set_secret("github_token", PAT)
        config = legacy_config(ai_consent=False)
        self.settings.import_ai_config(config, REPO)
        self.assertEqual(self.settings.get("sync_minutes"), 43)
        self.assertFalse(self.settings.get("sync_ai_config"))
        self.assertEqual(self.settings.get("ai_config_digest"), ai_config_digest(config))
        self.assertEqual(self.settings.secret("github_token"), PAT)
        exported = self.settings.export_ai_config()
        self.assertEqual(exported["format_version"], 2)
        self.assertEqual(exported["preferences"], {"sync_minutes": 43, "sync_ai_config": False})
        self.assertTrue(configs_equivalent(config, exported))

    def test_unknown_or_secret_fields_rejected_without_touching_files_or_memory(self):
        self.settings.set_secret("github_token", PAT)
        self.settings.import_ai_config(portable_config(), REPO)
        before_files, before_values, before_secrets = (self.file_state(),
                                                       copy.deepcopy(self.settings.values),
                                                       dict(self.settings.secrets))
        for name in ("github_token", "token", "repo", "github_login", "last_sync",
                     "github_proxy", "device_path", "ai_config_dirty", "ai_config_sha",
                     "ai_config_revision", "secrets"):
            invalid = [portable_config(**{name: PAT}),
                       portable_config(preferences={"sync_minutes": 5, "sync_ai_config": True, name: PAT}),
                       legacy_config(**{name: PAT})]
            for config in invalid:
                with self.subTest(field=name, version=config["format_version"]):
                    with self.assertRaises(ValueError):
                        self.settings.import_ai_config(config, REPO)
                    self.assertEqual(self.file_state(), before_files)
                    self.assertEqual(self.settings.values, before_values)
                    self.assertEqual(self.settings.secrets, before_secrets)
        with self.assertRaises(ValueError):
            self.settings.import_ai_config(portable_config(), "../bad-repo")
        self.assertEqual(self.file_state(), before_files)

    def test_equivalence_only_ignores_preferences_missing_from_v1(self):
        old, current = legacy_config(), portable_config()
        different_preferences = portable_config(preferences={"sync_minutes": 99, "sync_ai_config": False})
        self.assertTrue(configs_equivalent(old, current))
        self.assertTrue(configs_equivalent(current, old))
        self.assertTrue(configs_equivalent(old, different_preferences))
        self.assertFalse(configs_equivalent(current, different_preferences))
        self.assertNotEqual(ai_config_digest(current), ai_config_digest(different_preferences))
        self.assertNotEqual(ai_config_digest(old), ai_config_digest(current))
        for key, value in (("model", "different-model"), ("api_key", "different-key"),
                           ("ai_consent", False), ("auto_classify", True)):
            with self.subTest(field=key):
                self.assertFalse(configs_equivalent(old, portable_config(**{key: value})))
        with self.assertRaises(ValueError):
            configs_equivalent(old, portable_config(github_token=PAT))

    @unittest.skipUnless(sys.platform == "win32", "Real DPAPI is Windows-only")
    def test_real_dpapi_reload_and_failed_import_preserve_pat_preferences_and_secrets(self):
        self.settings.update(repo=REPO, github_login="tester", github_proxy="direct")
        self.settings.set_secret("github_token", PAT)
        original = portable_config()
        self.settings.import_ai_config(original, REPO)
        loaded = Settings(self.root)
        self.assertEqual(loaded.export_ai_config(), original)
        self.assertEqual(loaded.secret("github_token"), PAT)
        self.assertEqual(loaded.get("github_proxy"), "direct")
        encrypted = (self.root / "secrets.bin").read_bytes()
        for secret in (PAT, original["api_key"]):
            self.assertNotIn(secret.encode(), encrypted)
            self.assertNotIn(secret, (self.root / "settings.json").read_text(encoding="utf-8"))
        before_files, before_values, before_secrets = (self.file_state(),
                                                       copy.deepcopy(self.settings.values),
                                                       dict(self.settings.secrets))
        replacement = portable_config(api_key="fake-should-not-replace",
                                      preferences={"sync_minutes": 100, "sync_ai_config": False})
        for target in ("shiye.config._dpapi", "shiye.config.atomic_json"):
            with self.subTest(failure=target):
                with patch(target, side_effect=OSError("Simulated write failure")):
                    with self.assertRaises(OSError):
                        self.settings.import_ai_config(replacement, REPO)
                self.assertEqual(self.file_state(), before_files)
                self.assertEqual(self.settings.values, before_values)
                self.assertEqual(self.settings.secrets, before_secrets)
        loaded = Settings(self.root)
        self.assertEqual(loaded.export_ai_config(), original)
        self.assertEqual(loaded.secret("github_token"), PAT)
        self.assertFalse(list(self.root.glob("*.tmp")))


if __name__ == "__main__":
    unittest.main()
