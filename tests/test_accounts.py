"""Offline, isolated account/profile and Git-visible PIN protocol regression tests."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from shiye.accounts import (AccountError, AccountLockConflict, AccountManager,
                            LOCK_FILENAME, MAX_LOCK_BYTES, STATE_FILENAME,
                            fetch_remote_lock, publish_remote_lock,
                            sync_account_lock, validate_lock, validate_local_lock,
                            LOCAL_ACCOUNT_ID, LOCAL_PROFILE_PATH)
from shiye.network import NetworkError
from tests.fs_helpers import cleanup_temporary


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"
REPO = "tester/ai-notes"


def lock_doc(**changes):
    return {"format_version": 1, "github_login": "tester", "username": "测试用户",
            "pin": "001234", **changes}


def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


class Cancelled(Exception):
    pass


class FakeGitHub:
    """Private checks, immutable Git blobs, CAS, and uncertain write receipts."""
    def __init__(self):
        self.files = {}
        self.blobs = {}
        self.calls = []
        self.private = True
        self.cancelled = False
        self.inline = True
        self.after_get = None
        self.before_put = None
        self.after_put = None
        self._repo_info_by_repo = {}

    def _check_cancel(self):
        if self.cancelled:
            raise Cancelled()

    def verify_repo(self, repo):
        self.calls.append(("private", repo))
        if not self.private:
            raise AccountError("公开仓库禁止账户锁传输")
        self._repo_info_by_repo[repo.casefold()] = {"private": True}

    def put_data(self, data, repo=REPO):
        sha = blob_sha(data)
        self.blobs[sha] = data
        self.files[repo] = sha
        return sha

    def put_doc(self, document, repo=REPO):
        return self.put_data(json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8"), repo)

    def read_doc(self, repo=REPO):
        return json.loads(self.blobs[self.files[repo]]) if repo in self.files else None

    def call(self, method, path, payload=None):
        self.calls.append((method, path, copy.deepcopy(payload)))
        repo = "/".join(path.removeprefix("/repos/").split("/", 2)[:2])
        suffix = path[len("/repos/" + repo):]
        if method == "GET" and suffix == "/contents/account-lock.json":
            if repo not in self.files:
                raise NetworkError("missing", 404)
            sha = self.files[repo]
            data = self.blobs[sha]
            result = {"type": "file", "sha": sha, "size": len(data),
                      "encoding": "base64" if self.inline else "none",
                      "content": base64.b64encode(data).decode("ascii") if self.inline else "",
                      "download_url": "https://untrusted.example.test/ignored"}
            if self.after_get:
                callback, self.after_get = self.after_get, None
                callback()
            return result
        if method == "GET" and suffix.startswith("/git/blobs/"):
            sha = suffix.rsplit("/", 1)[-1]
            return {"sha": sha, "encoding": "base64", "size": len(self.blobs[sha]),
                    "content": base64.b64encode(self.blobs[sha]).decode("ascii")}
        if method == "PUT" and suffix == "/contents/account-lock.json":
            if self.before_put:
                callback, self.before_put = self.before_put, None
                callback()
            if payload.get("sha") != self.files.get(repo):
                raise NetworkError("CAS conflict", 409)
            sha = self.put_data(base64.b64decode(payload["content"], validate=True), repo)
            if self.after_put:
                callback, self.after_put = self.after_put, None
                callback()
            return {"content": {"sha": sha}}
        raise AssertionError(f"unexpected fake request: {method} {path}")


class AccountCase(unittest.TestCase):
    def setUp(self):
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("tests must not use the network"))
            guard.start()
            self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="accounts-", dir=ARTIFACTS)
        self.addCleanup(cleanup_temporary, self.temporary)
        self.root = Path(self.temporary.name)
        self.manager = AccountManager(self.root)
        self.gh = FakeGitHub()

    def register_lock(self, login="tester", pin="001234", username="测试用户"):
        record = self.manager.register(login)
        self.manager.set_local_lock(record, username, pin)
        return record

    def settings(self, record, repo=REPO):
        root = self.manager.profile_root(record)
        return SimpleNamespace(root=root, get=lambda key: {"repo": repo, "github_login": record["login"]}[key])

    def sync(self, record):
        return sync_account_lock(self.settings(record), self.gh)

    def baseline(self):
        record = self.register_lock()
        self.assertEqual(self.sync(record)["status"], "uploaded")
        self.gh.calls.clear()
        return record

    def state(self, record):
        return json.loads((self.manager.profile_root(record) / STATE_FILENAME).read_text("utf-8"))

    def local(self, record):
        return self.manager.load_local_lock(record)

    def writes(self):
        return [call for call in self.gh.calls if call[0] == "PUT"]


class ProfileTests(AccountCase):
    def test_first_registration_is_metadata_only_and_index_is_public(self):
        self.assertEqual(self.manager.list_accounts(), [])
        self.assertIsNone(self.manager.active())
        record = self.manager.register("TeSTer", "公开别名")
        self.assertEqual(record, {"login": "tester", "username": "公开别名", "path": "accounts/tester"})
        self.assertEqual(self.manager.active(), record)
        self.assertEqual(self.manager.get_select("TESTER"), record)
        root = self.manager.profile_root(record)
        self.assertEqual(root, self.root / "accounts" / "tester")
        self.assertEqual([p.name for p in root.iterdir()], [LOCK_FILENAME])
        self.assertEqual(self.manager.load_local_lock(record), lock_doc(username="公开别名", pin=""))
        index = json.loads(self.manager.indexfile.read_text("utf-8"))
        self.assertEqual(set(index), {"format_version", "accounts", "active"})
        self.assertEqual(set(index["accounts"][0]), {"login", "username", "path"})
        self.assertNotIn("token", json.dumps(index).casefold())
        self.assertFalse((root / "notes.db").exists())
        self.assertFalse((root / "settings.json").exists())

    def test_import_and_registration_never_import_store_or_decrypt_secrets(self):
        code = """import builtins, sys
sys.path.insert(0, sys.argv[1])
original = builtins.__import__
def guarded(name, *args, **kwargs):
    if name == 'shiye.store' or (name == 'store' and kwargs.get('level')):
        raise AssertionError('Store import forbidden')
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
from shiye.accounts import AccountManager
manager = AccountManager(sys.argv[2])
manager.register('tester')
assert 'shiye.store' not in sys.modules
"""
        subprocess.run([sys.executable, "-I", "-B", "-c", code, str(ARTIFACTS.parent), str(self.root / "subprocess")],
                       check=True, capture_output=True, text=True)

    def test_profiles_isolated_casefolded_and_same_login_directory_reused(self):
        first = self.manager.register("TeSTER")
        first_root = self.manager.profile_root(first)
        (first_root / "notes.db").write_bytes(b"fake-account-one-notes")
        (first_root / "settings.json").write_text('{"repo":"tester/existing-repo"}', encoding="utf-8")
        second = self.manager.register("OTHER")
        second_root = self.manager.profile_root(second)
        self.assertNotEqual(first_root, second_root)
        self.assertEqual([p.name for p in second_root.iterdir()], [LOCK_FILENAME])
        self.assertEqual(self.manager.load_local_lock(second)["pin"], "")
        self.assertEqual(self.manager.register("TESTER", "not-an-unauthenticated-alias-change"), first)
        self.assertEqual(len(self.manager.list_accounts()), 2)
        self.assertEqual((first_root / "notes.db").read_bytes(), b"fake-account-one-notes")
        self.assertEqual(self.manager.active(), first)
        self.manager.set_active("OtHER")
        self.assertEqual(AccountManager(self.root).active(), second)
        with self.assertRaises(AccountError):
            self.manager.set_active("missing")

    def test_existing_unindexed_profile_document_is_preserved_or_rejected(self):
        root = self.root / "accounts" / "tester"
        root.mkdir(parents=True)
        document = lock_doc(username="保留远端用户名", pin="000008")
        path = root / LOCK_FILENAME
        path.write_text(json.dumps(document, ensure_ascii=False), "utf-8")
        before = path.read_bytes()
        record = self.manager.register("tester", "不得覆盖")
        self.assertEqual(record["username"], document["username"])
        self.assertTrue(self.manager.requires_pin(record))
        self.assertEqual(path.read_bytes(), before)
        self.manager.indexfile.unlink()
        path.write_text("null", "utf-8")
        with self.assertRaises(AccountError):
            self.manager.register("tester")
        self.assertFalse(self.manager.indexfile.exists())
        self.assertEqual(path.read_text("utf-8"), "null")

    def test_invalid_logins_rejected_without_index_or_files(self):
        invalid = [None, True, 123456, "", "a" * 40, "../tester", "a/b", "a\\b", "a:b",
                   ".", "..", "https://github.com/tester", "ａｂ", "á", "a\n", "-a", "a-", "a--b"]
        for login in invalid:
            with self.subTest(login=login), self.assertRaises(AccountError):
                self.manager.register(login)
        self.assertFalse(self.manager.indexfile.exists())
        self.assertEqual(list(self.root.iterdir()), [])
        for login in ("a", "1", "a-b", "A" * 39):
            self.manager.register(login)

    def test_legacy_profile_keeps_all_bytes_without_reading_notes_or_secrets(self):
        values = {"github_login": "TeSTer", "repo": "Tester/kept-repo", "github_token": "not-indexable"}
        settings_bytes = json.dumps(values).encode("utf-8")
        secret_bytes, notes_bytes = b"opaque-dpapi-not-decrypted", b"not-even-valid-sqlite"
        (self.root / "settings.json").write_bytes(settings_bytes)
        (self.root / "secrets.bin").write_bytes(secret_bytes)
        (self.root / "notes.db").write_bytes(notes_bytes)
        original_open = Path.open

        def guarded(path, *args, **kwargs):
            if path.name in ("notes.db", "secrets.bin"):
                raise AssertionError("must not read legacy data or decrypt tokens")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", guarded):
            manager = AccountManager(self.root)
        record = manager.active()
        self.assertEqual(record["path"], ".")
        self.assertEqual(manager.profile_root(record), self.root)
        self.assertEqual((self.root / "notes.db").read_bytes(), notes_bytes)
        self.assertEqual((self.root / "secrets.bin").read_bytes(), secret_bytes)
        self.assertEqual((self.root / "settings.json").read_bytes(), settings_bytes)
        self.assertNotIn("not-indexable", manager.indexfile.read_text("utf-8"))
        new = manager.register("another")
        self.assertEqual([p.name for p in manager.profile_root(new).iterdir()], [LOCK_FILENAME])
        self.assertIsNone(manager.load_local_lock(record), "legacy registration must not create an unlocked document")
        self.assertEqual(manager.register("TESTER", legacy=True), record)

    def test_legacy_missing_login_uses_repo_owner_and_incomplete_metadata_fails_closed(self):
        (self.root / "secrets.bin").write_bytes(b"opaque")
        (self.root / "settings.json").write_text(json.dumps({"repo": "TeSTER/ai-notes"}), "utf-8")
        self.assertEqual(AccountManager(self.root).active()["login"], "tester")
        self.manager.indexfile.unlink()
        for values in ({"github_login": "tester"}, {"repo": "../repo"},
                       {"github_login": "tester", "repo": "other/ai-notes"}):
            (self.root / "settings.json").write_text(json.dumps(values), "utf-8")
            with self.subTest(values=values), self.assertRaises(AccountError):
                AccountManager(self.root)
            self.assertFalse(self.manager.indexfile.exists())

    def test_arbitrary_legacy_registration_not_allowed(self):
        with self.assertRaises(AccountError):
            self.manager.register("tester", legacy=True)
        self.assertFalse(self.manager.indexfile.exists())

    def test_corrupt_index_fails_closed_and_keeps_original_bytes(self):
        record = self.manager.register("tester")
        good = json.loads(self.manager.indexfile.read_text("utf-8"))
        bad_values = [None, [], {}, {**good, "format_version": True}, {**good, "extra": "no"},
                      {**good, "active": "other"}, {**good, "active": True},
                      {**good, "accounts": {}}, {**good, "accounts": [record, record]}]
        bad_records = [{}, {**record, "token": "must-not-accept"}, {**record, "login": "TESTER"},
                       {**record, "login": True}, {**record, "username": None},
                       {**record, "path": "."}, {**record, "path": "../outside"},
                       {**record, "path": "accounts/other"},
                       {**record, "path": "D:/outside"}, {**record, "path": "accounts\\tester"}]
        bad_values.extend({**good, "accounts": [bad]} for bad in bad_records)
        for value in bad_values:
            data = json.dumps(value).encode("utf-8")
            self.manager.indexfile.write_bytes(data)
            with self.subTest(value=value):
                with self.assertRaises(AccountError):
                    AccountManager(self.root)
                with self.assertRaises(AccountError):
                    self.manager.register("another")
                self.assertEqual(self.manager.indexfile.read_bytes(), data)
        for data in (b"{", b"\xff", b'{"format_version":1,"format_version":1,"active":null,"accounts":[]}'):
            self.manager.indexfile.write_bytes(data)
            with self.assertRaises(AccountError):
                AccountManager(self.root)
            self.assertEqual(self.manager.indexfile.read_bytes(), data)

    def test_profile_record_cannot_select_unregistered_or_mismatched_path(self):
        record = self.manager.register("tester")
        for candidate in ({"login": "other", "username": "", "path": "accounts/other"},
                          {**record, "path": "."}, {**record, "path": "accounts/tester/.."}):
            with self.subTest(candidate=candidate), self.assertRaises(AccountError):
                self.manager.profile_root(candidate)

    def test_atomic_index_failure_retains_previous_index(self):
        self.manager.register("tester")
        before = self.manager.indexfile.read_bytes()
        with patch("shiye.accounts.os.replace", side_effect=OSError("simulated replace failure")):
            with self.assertRaises(OSError):
                self.manager.register("other")
        self.assertEqual(self.manager.indexfile.read_bytes(), before)
        self.assertFalse(list(self.root.glob(".account-index.json.*.tmp")))

    def test_symlink_profile_parent_and_local_files_are_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        link = self.root / "accounts"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")
        with self.assertRaises(AccountError):
            self.manager.register("tester")
        self.assertEqual(list(outside.iterdir()), [])
        link.unlink()
        record = self.manager.register("tester")
        target = outside / "lock.json"
        target.write_text(json.dumps(lock_doc()), "utf-8")
        local_lock = self.manager.profile_root(record) / LOCK_FILENAME
        local_lock.unlink()
        local_lock.symlink_to(target)
        with self.assertRaises(AccountError):
            self.manager.load_local_lock(record)
        with self.assertRaises(AccountError):
            self.manager.set_local_lock(record, "用户", "123456")


class LocalProfileTests(AccountCase):
    def test_local_creation_is_metadata_only_and_independent_from_github_named_local(self):
        github = self.manager.register('local')
        github_root = self.manager.profile_root(github)
        (github_root / 'notes.db').write_bytes(b'GitHub notebook stays untouched')
        before = {p.name: p.read_bytes() for p in github_root.iterdir()}
        record = self.manager.register_local()
        self.assertEqual(record, {'login': LOCAL_ACCOUNT_ID, 'kind': 'local',
                                  'username': '用户2', 'path': LOCAL_PROFILE_PATH})
        root = self.manager.profile_root(record)
        self.assertNotEqual(root, github_root)
        self.assertEqual([p.name for p in root.iterdir()], [LOCK_FILENAME])
        self.assertEqual(self.manager.account_label(record), '仅本地')
        self.assertEqual(self.manager.account_label(github), 'local')
        self.assertEqual(self.manager.register_local(), record)
        self.assertEqual(len(self.manager.list_accounts()), 2)
        self.manager.set_active(LOCAL_ACCOUNT_ID)
        self.assertEqual(AccountManager(self.root).active(), record)
        self.assertEqual({p.name: p.read_bytes() for p in github_root.iterdir()}, before)
        document = self.local(record)
        self.assertEqual(document['kind'], 'local')
        self.assertNotIn('github_login', document)
        with self.assertRaises(AccountError):
            validate_lock(document)
        settings = SimpleNamespace(root=root, get=lambda key: self.fail('local sync must not read settings'))
        self.assertEqual(sync_account_lock(settings, self.gh), {'status': 'disabled'})
        self.assertEqual(self.gh.calls, [])
        with self.assertRaises(AccountError):
            publish_remote_lock(self.gh, REPO, document, None)
        self.assertEqual(self.gh.calls, [])

    def test_local_pin_and_alias_survive_restart_and_changes_require_original_pin(self):
        record = self.manager.register_local()
        self.assertFalse(self.manager.requires_pin(record))
        self.manager.set_local_lock(record, '本机笔记', '001234')
        manager = AccountManager(self.root)
        self.assertTrue(manager.requires_pin(record))
        self.assertFalse(manager.verify(record, '111111'))
        self.assertTrue(manager.verify(record, '001234'))
        for old_pin in (None, '000000'):
            with self.assertRaises(AccountError):
                manager.set_local_lock(record, '改名', '123456', old_pin=old_pin)
        manager.set_local_lock(record, '改名', '000007', old_pin='001234')
        self.assertTrue(manager.verify(record, '000007'))
        self.assertEqual(manager.active()['username'], '改名')
        self.assertNotIn('000007', manager.indexfile.read_text('utf-8'))

    def test_local_closed_index_and_lock_schemas_reject_downgrade_or_path_aliasing(self):
        record = self.manager.register_local()
        good = json.loads(self.manager.indexfile.read_text('utf-8'))
        invalid = [{**record, 'kind': 'github'}, {**record, 'path': '.'},
                   {**record, 'path': 'accounts/local'}, {**record, 'login': 'local'},
                   {**record, 'path': '../local-account'}, {**record, 'token': 'no'},
                   {k: v for k, v in record.items() if k != 'kind'}]
        for bad in invalid:
            self.manager.indexfile.write_text(json.dumps({**good, 'accounts': [bad]}), 'utf-8')
            with self.subTest(bad=bad), self.assertRaises(AccountError):
                AccountManager(self.root)
        self.manager.indexfile.write_text(json.dumps(good), 'utf-8')
        path = self.manager.profile_root(record) / LOCK_FILENAME
        document = self.local(record)
        for bad in (None, {**document, 'format_version': True}, {**document, 'kind': 'github'},
                    {**document, 'account_id': 'tester'}, {**document, 'github_login': 'tester'},
                    {**document, 'pin': '１２３４５６'}, lock_doc(pin='')):
            path.write_text(json.dumps(bad), 'utf-8')
            for operation in (lambda: self.manager.requires_pin(record), lambda: self.manager.register_local(),
                              lambda: self.manager.set_local_lock(record, 'name', '123456')):
                with self.subTest(bad=bad), self.assertRaises(AccountError):
                    operation()
        path.unlink()
        with self.assertRaises(AccountError):
            self.manager.requires_pin(record)
        with self.assertRaises(AccountError):
            self.manager.register_local()

    def test_old_index_and_legacy_github_are_not_adopted_or_unlocked_by_local_creation(self):
        (self.root / 'settings.json').write_text(json.dumps({'github_login': 'tester', 'repo': REPO}), 'utf-8')
        (self.root / 'secrets.bin').write_bytes(b'opaque GitHub secrets')
        (self.root / 'notes.db').write_bytes(b'old protected GitHub notes')
        manager = AccountManager(self.root)
        legacy = manager.active()
        before = {name: (self.root / name).read_bytes() for name in ('settings.json', 'secrets.bin', 'notes.db')}
        local = manager.register_local()
        self.assertEqual(legacy['path'], '.')
        self.assertIsNone(manager.load_local_lock(legacy))
        self.assertEqual(manager.profile_root(local), self.root / LOCAL_PROFILE_PATH)
        self.assertIsNone(manager.unassigned_offline_root())
        self.assertEqual({name: (self.root / name).read_bytes() for name in before}, before)

    def test_old_unbound_offline_database_is_retained_and_locatable_without_body_read(self):
        (self.root / 'notes.db').write_bytes(b'old offline data')
        (self.root / 'settings.json').write_text('{}', 'utf-8')
        original_open = Path.open
        def guarded(path, *args, **kwargs):
            if path.name == 'notes.db':
                raise AssertionError('startup must not read note bodies')
            return original_open(path, *args, **kwargs)
        with patch.object(Path, 'open', guarded):
            self.assertEqual(self.manager.unassigned_offline_root(), self.root)
            record = self.manager.register_local()
        self.assertEqual((self.root / 'notes.db').read_bytes(), b'old offline data')
        self.assertFalse((self.manager.profile_root(record) / 'notes.db').exists())

    def test_local_symlink_directory_and_lock_rejected(self):
        outside = self.root / 'outside'
        outside.mkdir()
        link = self.root / LOCAL_PROFILE_PATH
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'symlink unavailable: {exc}')
        with self.assertRaises(AccountError):
            self.manager.register_local()
        self.assertEqual(list(outside.iterdir()), [])
        link.unlink()
        record = self.manager.register_local()
        path = self.manager.profile_root(record) / LOCK_FILENAME
        content = path.read_bytes()
        path.unlink()
        target = outside / 'lock.json'
        target.write_bytes(content)
        path.symlink_to(target)
        with self.assertRaises(AccountError):
            self.manager.requires_pin(record)

    def prepare_binding(self):
        from shiye.config import Settings
        from shiye.store import Store
        record = self.manager.register_local()
        self.manager.set_local_lock(record, '本机用户', '001234')
        root = self.manager.profile_root(record)
        store = Store(root)
        note = store.save('完整笔记', '本地正文', '本地分类', ['测试'])
        settings = Settings(root)
        settings.set_secret('api_key', 'fake-local-ai-key')
        settings.update(base_url='https://example.test/v1', model='fake-model')
        return record, store, settings, note

    def test_local_binding_copies_complete_notebook_and_api_settings_without_old_baselines(self):
        from shiye.config import Settings
        from shiye.store import Store
        record, store, settings, note = self.prepare_binding()
        store.save_version(note['id'], note['updated_at'])
        store.save('修改标题', '修改后的正文', '分类', [], note_id=note['id'], expected=note['updated_at'])
        root = store.root
        (root / 'sync-state.json').write_text('old bogus baseline', 'utf-8')
        (root / 'backups').mkdir()
        (root / 'backups' / 'old.db').write_bytes(b'preserve offline backup only')
        before = {p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()}
        value = {'login': 'bound-user', 'repo': 'bound-user/ai-notes', 'token': 'fake-verified-token', 'lock': None}
        new = self.manager.bind_local_verified(record, value, old_pin='001234')
        target = self.manager.profile_root(new)
        self.assertEqual(self.manager.active(), new)
        self.assertEqual(new['username'], '本机用户')
        self.assertTrue(self.manager.verify(new, '001234'))
        self.assertEqual(Store(target).get(note['id'])['body'], '修改后的正文')
        self.assertEqual(len(Store(target).history(note['id'])), 1)
        self.assertFalse((target / 'sync-state.json').exists())
        self.assertFalse((target / 'backups').exists())
        new_settings = Settings(target)
        self.assertEqual(new_settings.secret('github_token'), 'fake-verified-token')
        self.assertEqual(new_settings.secret('api_key'), 'fake-local-ai-key')
        self.assertEqual(new_settings.get('local_config_repo'), value['repo'])
        self.assertTrue(new_settings.get('ai_config_dirty'))
        self.assertEqual({p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()}, before)
        self.assertNotIn('fake-verified-token', self.manager.indexfile.read_text('utf-8'))
        self.assertEqual(self.gh.calls, [])

    def test_binding_uses_verified_remote_pin_and_remembers_exact_remote_baseline(self):
        record, store, settings, note = self.prepare_binding()
        remote = lock_doc(username='远端用户', pin='000009')
        sha = self.gh.put_doc(remote)
        value = {'login': 'tester', 'repo': REPO, 'token': 'fake', 'lock': remote, 'lock_sha': sha}
        for remote_pin, old_pin in (('001234', '001234'), ('000009', 'wrong')):
            with self.assertRaises(AccountError):
                self.manager.bind_local_verified(record, value, remote_pin, old_pin=old_pin)
            self.assertIsNone(self.manager.get_select('tester'))
        new = self.manager.bind_local_verified(record, value, '000009', old_pin='001234')
        self.assertEqual(self.local(new), remote)
        self.assertTrue(self.manager.verify(record, '001234'))
        self.assertEqual(self.sync(new)['status'], 'unchanged')
        self.assertFalse(self.writes())

    def test_binding_rejects_existing_account_or_target_and_preserves_all_source_files(self):
        record, store, settings, note = self.prepare_binding()
        other = self.manager.register('tester')
        before = (self.manager.profile_root(other) / LOCK_FILENAME).read_bytes()
        value = {'login': 'tester', 'repo': REPO, 'token': 'fake', 'lock': None}
        with self.assertRaises(AccountError):
            self.manager.bind_local_verified(record, value, old_pin='001234')
        self.assertEqual((self.manager.profile_root(other) / LOCK_FILENAME).read_bytes(), before)
        self.assertEqual(store.get(note['id'])['body'], '本地正文')
        value.update(login='unregistered', repo='unregistered/ai-notes')
        (self.root / 'accounts' / 'unregistered').mkdir()
        with self.assertRaises(AccountError):
            self.manager.bind_local_verified(record, value, old_pin='001234')

    def test_binding_failure_never_exposes_unprotected_index_or_changes_source(self):
        record, store, settings, note = self.prepare_binding()
        before_index = self.manager.indexfile.read_bytes()
        before_lock = (store.root / LOCK_FILENAME).read_bytes()
        value = {'login': 'tester', 'repo': REPO, 'token': 'fake', 'lock': None}
        with patch('shiye.accounts.shutil.copy2', side_effect=OSError('copy failed')):
            with self.assertRaises(OSError):
                self.manager.bind_local_verified(record, value, old_pin='001234')
        self.assertEqual(self.manager.indexfile.read_bytes(), before_index)
        self.assertEqual((store.root / LOCK_FILENAME).read_bytes(), before_lock)
        self.assertFalse((self.root / 'accounts' / 'tester').exists())
        self.assertFalse(list((self.root / 'accounts').glob('.binding-*')))


class LocalLockTests(AccountCase):
    def test_unprotected_account_has_cloud_alias_and_empty_pin(self):
        record = self.manager.register("tester", "无需密码")
        root = self.manager.profile_root(record)
        self.assertEqual(self.manager.load_local_lock(record), lock_doc(username="无需密码", pin=""))
        self.assertFalse(self.manager.requires_pin(record))
        self.assertFalse(self.manager.verify(record, ""))
        self.assertFalse(self.manager.verify(record, "001234"))
        self.assertTrue((root / LOCK_FILENAME).exists())
        self.manager.set_active("tester")
        self.assertEqual(AccountManager(self.root).active(), record)
        self.assertEqual(sync_account_lock(self.settings(record), self.gh)["status"], "uploaded")
        self.assertEqual(self.gh.read_doc(), lock_doc(username="无需密码", pin=""))

    def test_generated_usernames_increment_and_remote_alias_reused(self):
        first = self.manager.register("tester")
        second = self.manager.register("other")
        self.assertEqual(first["username"], "用户1")
        self.assertEqual(second["username"], "用户2")
        remote_alias = self.manager.register("third", "用户8")
        fourth = self.manager.register("fourth")
        self.assertEqual(fourth["username"], "用户9")
        for record in (first, second, remote_alias, fourth):
            self.assertEqual(self.local(record)["username"], record["username"])
            self.assertEqual(self.local(record)["pin"], "")
        self.assertEqual(self.manager.register("TESTER", "no-overwrite"), first)

    def test_empty_pin_removal_requires_old_pin_and_remote_empty_verified(self):
        record = self.register_lock()
        with self.assertRaises(AccountError):
            self.manager.set_local_lock(record, "未加锁", "")
        self.manager.set_local_lock(record, "未加锁", "", old_pin="001234")
        self.assertFalse(self.manager.requires_pin(record))
        self.assertFalse(self.manager.verify(record, ""))
        remote = lock_doc(username="云端未加锁", pin="")
        with self.assertRaises(AccountError):
            self.manager.install_verified_lock(record, remote, verified_pin="123456")
        self.manager.install_verified_lock(record, remote, verified_pin="")
        self.assertEqual(self.local(record), remote)
        self.assertEqual(self.manager.active()["username"], remote["username"])

    def test_closed_schema_preserves_leading_zeros_and_normalizes_login(self):
        self.assertEqual(validate_lock(lock_doc(github_login="TeSTer")), lock_doc())
        invalid = [None, [], {}, {**lock_doc(), "format_version": True},
                   {**lock_doc(), "format_version": 2}, {**lock_doc(), "token": "never"},
                   {k: v for k, v in lock_doc().items() if k != "pin"}]
        for pin in (None, True, 123456, "12345", "1234567", "１２３４５６", "١٢٣٤٥٦", "12345\n",
                    "https://github.com", " 001234", "001234 "):
            invalid.append(lock_doc(pin=pin))
        for login in (None, True, "https://github.com/tester", "../tester"):
            invalid.append(lock_doc(github_login=login))
        for username in (None, True, "", " " * 2, "u" * 81, "name\n"):
            invalid.append(lock_doc(username=username))
        for document in invalid:
            with self.subTest(document=document), self.assertRaises(AccountError):
                validate_lock(document)

    def test_pin_change_and_alias_require_old_pin_and_update_public_index(self):
        record = self.manager.register("tester")
        self.assertFalse(self.manager.requires_pin(record))
        self.assertFalse(self.manager.verify(record, "001234"))
        self.manager.set_local_lock(record, "旧别名", "001234")
        self.assertTrue(self.manager.requires_pin(record))
        self.assertTrue(self.manager.verify(record, "001234"))
        self.assertFalse(self.manager.verify(record, "1234"))
        self.assertFalse(self.manager.verify(record, 1234))
        self.assertFalse(self.manager.verify(record, "１２３４５６"))
        with patch("shiye.accounts.hmac.compare_digest", wraps=__import__("hmac").compare_digest) as compare:
            self.assertTrue(self.manager.verify(record, "001234"))
            compare.assert_called_once_with("001234", "001234")
        root = self.manager.profile_root(record)
        before = (root / LOCK_FILENAME).read_bytes()
        for old in (None, "000000", True, 1234):
            with self.subTest(old=old), self.assertRaises(AccountError):
                self.manager.set_local_lock(record, "新别名", "000007", old_pin=old)
            self.assertEqual((root / LOCK_FILENAME).read_bytes(), before)
        self.manager.set_local_lock(record, "新别名", "000007", old_pin="001234")
        self.assertFalse(self.manager.verify(record, "001234"))
        self.assertTrue(self.manager.verify(record, "000007"))
        self.assertEqual(self.manager.active()["username"], "新别名")
        self.assertEqual(self.manager.profile_root(record), root, "old alias record is still usable")
        self.assertEqual(set(self.manager.active()), {"login", "username", "path"})
        self.assertNotIn("000007", self.manager.indexfile.read_text("utf-8"))

    def test_install_verified_remote_lock_requires_remote_pin_and_account(self):
        record = self.register_lock()
        remote = lock_doc(pin="000009", username="远端名称")
        for pin in (None, "001234", "00009", True):
            with self.subTest(pin=pin), self.assertRaises(AccountError):
                self.manager.install_verified_lock(record, remote, verified_pin=pin)
        self.assertEqual(self.local(record)["pin"], "001234")
        with self.assertRaises(TypeError):
            self.manager.install_verified_lock(record, remote)
        with self.assertRaises(AccountError):
            self.manager.install_verified_lock(record, lock_doc(github_login="other"), verified_pin="001234")
        self.manager.install_verified_lock(record, remote, verified_pin="000009")
        self.assertEqual(self.local(record), remote)
        self.assertEqual(self.manager.active()["username"], "远端名称")

    def test_corrupt_local_lock_never_treated_as_unlocked(self):
        record = self.manager.register("tester")
        path = self.manager.profile_root(record) / LOCK_FILENAME
        for data in (b"null", b"{}", b"{", b"\xff", b"x" * (MAX_LOCK_BYTES + 1),
                     json.dumps(lock_doc(github_login="other")).encode("utf-8")):
            path.write_bytes(data)
            for operation in (lambda: self.manager.load_local_lock(record),
                              lambda: self.manager.requires_pin(record),
                              lambda: self.manager.verify(record, "001234"),
                              lambda: self.manager.set_local_lock(record, "name", "123456")):
                with self.subTest(data=data[:30]), self.assertRaises(AccountError):
                    operation()
            self.assertEqual(path.read_bytes(), data)


class RemoteLockTests(AccountCase):
    def test_fetch_inline_and_pinned_blob_are_read_only(self):
        document = lock_doc()
        original_sha = self.gh.put_doc(document)
        for inline in (True, False):
            self.gh.inline = inline
            self.gh.calls.clear()
            self.assertEqual(fetch_remote_lock(self.gh, REPO, "TeSTER"), (document, original_sha))
            self.assertEqual(self.gh.calls[0], ("private", REPO))
            if not inline:
                self.assertEqual(self.gh.calls[-1][1], f"/repos/{REPO}/git/blobs/{original_sha}")
            self.assertEqual(list(self.root.iterdir()), [])
            self.assertFalse(self.writes())

    def test_blob_fetch_is_fixed_to_contents_sha_not_later_head(self):
        self.gh.inline = False
        original_sha = self.gh.put_doc(lock_doc())
        self.gh.after_get = lambda: self.gh.put_doc(lock_doc(pin="123456"))
        self.assertEqual(fetch_remote_lock(self.gh, REPO, "tester"), (lock_doc(), original_sha))
        self.assertNotEqual(self.gh.files[REPO], original_sha)

    def test_404_is_first_setup_but_network_errors_are_not(self):
        self.assertEqual(fetch_remote_lock(self.gh, REPO, "tester"), (None, None))
        with patch.object(self.gh, "call", side_effect=NetworkError("forbidden", 403)):
            with self.assertRaises(NetworkError):
                fetch_remote_lock(self.gh, REPO, "tester")
        with patch.object(self.gh, "verify_repo", side_effect=NetworkError("repository missing", 404)):
            with self.assertRaises(NetworkError):
                fetch_remote_lock(self.gh, REPO, "tester")

    def test_private_and_owner_checks_happen_before_read_or_publish(self):
        self.gh._repo_info_by_repo[REPO] = {"private": True}
        self.gh.private = False
        for operation in (lambda: fetch_remote_lock(self.gh, REPO, "tester"),
                          lambda: publish_remote_lock(self.gh, REPO, lock_doc(), None)):
            with self.assertRaises(AccountError):
                operation()
        self.assertFalse(any(c[0] in ("PUT", "GET") for c in self.gh.calls))
        self.assertNotIn(REPO, self.gh._repo_info_by_repo)
        self.gh.calls.clear()
        for repo in ("other/ai-notes", "https://github.com/tester/repo", "tester/../x", "tester/."):
            with self.subTest(repo=repo), self.assertRaises(AccountError):
                fetch_remote_lock(self.gh, repo, "tester")
            with self.subTest(repo=repo), self.assertRaises(AccountError):
                publish_remote_lock(self.gh, repo, lock_doc(), None)
        self.assertEqual(self.gh.calls, [])

    def test_publish_plaintext_whitelist_CAS_and_no_token_or_key_export(self):
        token = "fake-PAT-must-never-be-in-lock"
        self.gh.token = token
        sha = publish_remote_lock(self.gh, REPO, lock_doc(), None)
        self.assertEqual(self.gh.read_doc(), lock_doc())
        self.assertEqual(self.gh.calls[-2], ("private", REPO))
        request = self.writes()[-1]
        self.assertEqual(set(request[2]), {"message", "content"})
        payload = json.loads(base64.b64decode(request[2]["content"]))
        self.assertEqual(payload["pin"], "001234", "PIN is intentionally Git-visible plaintext")
        self.assertEqual(set(payload), {"format_version", "github_login", "username", "pin"})
        self.assertNotIn(token, str(request))
        new = lock_doc(pin="000008")
        next_sha = publish_remote_lock(self.gh, REPO, new, sha)
        self.assertNotEqual(next_sha, sha)
        self.assertEqual(self.writes()[-1][2]["sha"], sha)
        with self.assertRaises(NetworkError) as caught:
            publish_remote_lock(self.gh, REPO, lock_doc(), sha)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.gh.read_doc(), new)
        with self.assertRaises(AccountError):
            publish_remote_lock(self.gh, REPO, {**new, "github_token": token}, next_sha)
        with self.assertRaises(AccountError):
            publish_remote_lock(self.gh, REPO, new, "https://blob.example.test")
        self.assertFalse(any(c[0] == "DELETE" for c in self.gh.calls))

    def test_malformed_remote_rejected_without_local_files_or_writes(self):
        for document in (None, {}, lock_doc(pin=True), lock_doc(github_login="other"),
                         {**lock_doc(), "github_token": "no"}):
            self.gh.put_doc(document)
            with self.subTest(document=document), self.assertRaises(AccountError):
                fetch_remote_lock(self.gh, REPO, "tester")
        sha = self.gh.put_doc(lock_doc())
        base = {"type": "file", "sha": sha, "size": len(self.gh.blobs[sha]), "encoding": "base64",
                "content": base64.b64encode(self.gh.blobs[sha]).decode("ascii")}
        invalid = [None, [], {**base, "type": "symlink"}, {**base, "sha": "../bad"},
                   {**base, "sha": True}, {**base, "size": True}, {**base, "size": -1},
                   {**base, "size": MAX_LOCK_BYTES + 1}, {**base, "content": "%%%"},
                   {**base, "content": "x" * (MAX_LOCK_BYTES * 2 + 1)},
                   {**base, "sha": "f" * 40}, {**base, "size": base["size"] + 1}]
        for response in invalid:
            with patch.object(self.gh, "call", return_value=response):
                with self.subTest(response=response), self.assertRaises(AccountError):
                    fetch_remote_lock(self.gh, REPO, "tester")
        self.assertFalse(self.writes())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_bad_blob_sha_encoding_and_upload_receipt_are_rejected(self):
        sha = self.gh.put_doc(lock_doc())
        metadata = {"sha": sha, "size": len(self.gh.blobs[sha]), "encoding": "none"}
        for blob in ({"sha": "f" * 40, "encoding": "base64", "content": ""},
                     {"sha": sha, "encoding": "url", "content": "https://example.test"}):
            with patch.object(self.gh, "call", side_effect=[metadata, blob]):
                with self.assertRaises(AccountError):
                    fetch_remote_lock(self.gh, REPO, "tester")
        for result in ({}, {"content": {}}, {"content": {"sha": True}}, {"content": {"sha": "../bad"}}):
            with patch.object(self.gh, "call", return_value=result):
                with self.assertRaises(AccountError):
                    publish_remote_lock(self.gh, REPO, lock_doc(), None)


class LockSyncTests(AccountCase):
    def test_missing_local_lock_disabled_zero_network_and_no_settings_or_token_reads(self):
        settings = SimpleNamespace(root=self.root, get=lambda key: self.fail("must not read settings"))
        self.assertEqual(sync_account_lock(settings, self.gh), {"status": "disabled"})
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_first_local_upload_then_equal_remote_establishes_digest_only_baseline(self):
        record = self.register_lock()
        self.assertEqual(self.sync(record)["status"], "uploaded")
        state = self.state(record)
        self.assertEqual(set(state), {"format_version", "repo", "sha", "digest"})
        self.assertNotIn("001234", json.dumps(state))
        self.assertNotIn("测试用户", json.dumps(state, ensure_ascii=False))
        self.gh.calls.clear()
        self.assertEqual(self.sync(record)["status"], "unchanged")
        self.assertFalse(self.writes())
        path = self.manager.profile_root(record) / STATE_FILENAME
        path.unlink()
        self.assertEqual(self.sync(record)["status"], "unchanged")
        self.assertFalse(self.writes())
        self.assertEqual(self.state(record), state)

    def test_first_different_remote_conflicts_and_never_overwrites(self):
        record = self.register_lock()
        remote = lock_doc(pin="000009")
        self.gh.put_doc(remote)
        with self.assertRaises(AccountLockConflict):
            self.sync(record)
        self.assertFalse(self.writes())
        self.assertEqual(self.local(record), lock_doc())
        self.assertEqual(self.gh.read_doc(), remote)
        self.assertFalse((self.manager.profile_root(record) / STATE_FILENAME).exists())

    def test_local_only_change_uploads_with_current_sha(self):
        record = self.baseline()
        old_sha = self.gh.files[REPO]
        self.manager.set_local_lock(record, "新别名", "000007", old_pin="001234")
        self.assertEqual(self.sync(record)["status"], "uploaded")
        self.assertEqual(self.writes()[-1][2]["sha"], old_sha)
        self.assertEqual(self.gh.read_doc(), self.local(record))
        self.assertEqual(self.state(record)["sha"], self.gh.files[REPO])

    def test_remote_only_change_adopts_lock_not_notes_or_secrets(self):
        record = self.baseline()
        root = self.manager.profile_root(record)
        (root / "notes.db").write_bytes(b"not opened or unlocked")
        (root / "secrets.bin").write_bytes(b"not decrypted or rewritten")
        remote = lock_doc(pin="000008", username="远端修改")
        self.gh.put_doc(remote)
        index_before = self.manager.indexfile.read_bytes()
        self.assertEqual(self.sync(record)["status"], "downloaded")
        self.assertEqual(self.local(record), remote)
        self.assertFalse(self.manager.verify(record, "001234"))
        self.assertTrue(self.manager.verify(record, "000008"))
        self.assertEqual((root / "notes.db").read_bytes(), b"not opened or unlocked")
        self.assertEqual((root / "secrets.bin").read_bytes(), b"not decrypted or rewritten")
        self.assertEqual(self.manager.indexfile.read_bytes(), index_before)
        self.assertFalse(self.writes())
        self.assertNotIn("pin", self.state(record))

    def test_refresh_public_alias_reads_strict_doc_without_modifying_pin(self):
        record = self.baseline()
        remote = lock_doc(username="同步后的名称", pin="000008")
        self.gh.put_doc(remote)
        self.assertEqual(self.sync(record)["status"], "downloaded")
        root = self.manager.profile_root(record)
        path = root / LOCK_FILENAME
        before = path.read_bytes()
        refreshed = self.manager.refresh_public_alias(record)
        self.assertEqual(refreshed["username"], remote["username"])
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(self.manager.verify(record, "000008"))
        index_before = self.manager.indexfile.read_bytes()
        path.write_text("null", "utf-8")
        with self.assertRaises(AccountError):
            self.manager.refresh_public_alias(record)
        self.assertEqual(self.manager.indexfile.read_bytes(), index_before)
        self.assertEqual(path.read_text("utf-8"), "null")

    def test_both_changed_conflict_keeps_both_versions_and_baseline(self):
        record = self.baseline()
        before = self.state(record)
        self.manager.set_local_lock(record, "本机", "000007", old_pin="001234")
        remote = lock_doc(pin="000008", username="远端")
        self.gh.put_doc(remote)
        with self.assertRaises(AccountLockConflict) as caught:
            self.sync(record)
        self.assertNotIn("000007", str(caught.exception))
        self.assertNotIn("000008", str(caught.exception))
        self.assertEqual(self.local(record)["pin"], "000007")
        self.assertEqual(self.gh.read_doc(), remote)
        self.assertEqual(self.state(record), before)
        self.assertFalse(self.writes())

    def test_remote_removal_does_not_remove_local_gate_or_recreate_silently(self):
        record = self.baseline()
        del self.gh.files[REPO]
        with self.assertRaises(AccountLockConflict):
            self.sync(record)
        self.assertTrue(self.manager.requires_pin(record))
        self.assertFalse(self.writes())

    def test_mutation_during_network_does_not_overwrite_new_local_pin(self):
        record = self.baseline()
        self.gh.put_doc(lock_doc(pin="000008"))
        self.gh.after_get = lambda: self.manager.set_local_lock(record, "本机新值", "000007", old_pin="001234")
        with self.assertRaises(AccountLockConflict):
            self.sync(record)
        self.assertEqual(self.local(record)["pin"], "000007")
        self.assertEqual(self.gh.read_doc()["pin"], "000008")
        self.assertFalse(self.writes())

    def test_cas_race_never_overwrites_winning_remote_and_keeps_pending(self):
        record = self.baseline()
        self.manager.set_local_lock(record, "本机", "000007", old_pin="001234")
        self.gh.before_put = lambda: self.gh.put_doc(lock_doc(pin="000008"))
        with self.assertRaises(NetworkError) as caught:
            self.sync(record)
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("pending", self.state(record))
        self.gh.calls.clear()
        with self.assertRaises(AccountLockConflict):
            self.sync(record)
        self.assertFalse(self.writes())
        self.assertEqual(self.gh.read_doc()["pin"], "000008")
        self.assertEqual(self.local(record)["pin"], "000007")

    def test_uncertain_successful_put_recovers_only_by_matching_remote_digest(self):
        record = self.baseline()
        self.manager.set_local_lock(record, "本机", "000007", old_pin="001234")

        def lost_receipt():
            raise NetworkError("response lost")

        self.gh.after_put = lost_receipt
        with self.assertRaises(NetworkError):
            self.sync(record)
        self.assertIn("pending", self.state(record))
        self.assertEqual(self.gh.read_doc()["pin"], "000007")
        self.gh.calls.clear()
        self.assertEqual(self.sync(record)["status"], "unchanged")
        self.assertNotIn("pending", self.state(record))
        self.assertFalse(self.writes())

    def test_uncertain_put_mismatching_remote_fails_closed(self):
        record = self.baseline()
        self.manager.set_local_lock(record, "本机", "000007", old_pin="001234")

        def lost_receipt_and_other_device():
            self.gh.put_doc(lock_doc(pin="000009"))
            raise NetworkError("response lost")

        self.gh.after_put = lost_receipt_and_other_device
        with self.assertRaises(NetworkError):
            self.sync(record)
        self.gh.calls.clear()
        with self.assertRaises(AccountLockConflict):
            self.sync(record)
        self.assertEqual(self.gh.read_doc()["pin"], "000009")
        self.assertEqual(self.local(record)["pin"], "000007")
        self.assertFalse(self.writes())

    def test_cancel_before_or_after_fetch_leaves_local_and_state_untouched(self):
        record = self.baseline()
        root = self.manager.profile_root(record)
        before_lock = (root / LOCK_FILENAME).read_bytes()
        before_state = (root / STATE_FILENAME).read_bytes()
        self.gh.cancelled = True
        with self.assertRaises(Cancelled):
            self.sync(record)
        self.assertEqual(self.gh.calls, [])
        self.gh.cancelled = False
        self.gh.put_doc(lock_doc(pin="000008"))
        self.gh.after_get = lambda: setattr(self.gh, "cancelled", True)
        with self.assertRaises(Cancelled):
            self.sync(record)
        self.assertEqual((root / LOCK_FILENAME).read_bytes(), before_lock)
        self.assertEqual((root / STATE_FILENAME).read_bytes(), before_state)
        self.assertFalse(self.writes())

    def test_cancel_inside_atomic_staging_prevents_local_replace(self):
        record = self.baseline()
        root = self.manager.profile_root(record)
        before_lock = (root / LOCK_FILENAME).read_bytes()
        before_state = (root / STATE_FILENAME).read_bytes()
        self.gh.put_doc(lock_doc(pin="000008"))
        original_fsync = os.fsync

        def cancelling_fsync(fd):
            original_fsync(fd)
            self.gh.cancelled = True

        with patch("shiye.accounts.os.fsync", side_effect=cancelling_fsync):
            with self.assertRaises(Cancelled):
                self.sync(record)
        self.assertEqual((root / LOCK_FILENAME).read_bytes(), before_lock)
        self.assertEqual((root / STATE_FILENAME).read_bytes(), before_state)
        self.assertFalse(list(root.glob(".account-lock*.tmp")))

    def test_cancel_after_put_keeps_pending_and_next_sync_recovers(self):
        record = self.baseline()
        self.manager.set_local_lock(record, "本机", "000007", old_pin="001234")
        self.gh.after_put = lambda: setattr(self.gh, "cancelled", True)
        with self.assertRaises(Cancelled):
            self.sync(record)
        self.assertIn("pending", self.state(record))
        self.assertEqual(self.gh.read_doc()["pin"], "000007")
        self.gh.cancelled = False
        self.gh.calls.clear()
        self.assertEqual(self.sync(record)["status"], "unchanged")
        self.assertFalse(self.writes())

    def test_corrupt_or_cross_repo_state_fails_closed_before_network(self):
        record = self.baseline()
        path = self.manager.profile_root(record) / STATE_FILENAME
        state = self.state(record)
        for value in (None, {}, {**state, "repo": "other/ai-notes"},
                      {**state, "sha": "not-sha"}, {**state, "digest": True},
                      {**state, "pin": "never-in-state"}, {**state, "pending": {"digest": True}}):
            path.write_text(json.dumps(value), "utf-8")
            self.gh.calls.clear()
            with self.subTest(value=value), self.assertRaises(AccountError):
                self.sync(record)
            self.assertEqual(self.gh.calls, [])
            self.assertEqual(json.loads(path.read_text("utf-8")), value)


if __name__ == "__main__":
    unittest.main()
