"""Account metadata and PINs; no note/Store access or secret decryption.

The six-digit PIN is a UI gate, not encryption. GitHub locks deliberately contain
plaintext PINs in private Git history. Explicitly local locks never leave this PC.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote

from .config import validate_repo
from .network import NetworkError


MAX_LOCK_BYTES = 16 * 1024
MAX_INDEX_BYTES = 1024 * 1024
LOCK_FILENAME = "account-lock.json"
STATE_FILENAME = "account-lock-state.json"
LOCAL_ACCOUNT_ID = "local:default"  # Metadata identifier, never a GitHub login.
LOCAL_PROFILE_PATH = "local-account"
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", re.ASCII)
_PIN = re.compile(r"[0-9]{6}", re.ASCII)
_SHA = re.compile(r"[0-9a-fA-F]{40}", re.ASCII)
_DIGEST = re.compile(r"[0-9a-f]{64}", re.ASCII)


class AccountError(ValueError):
    """Invalid account metadata or lock; never downgrade to an unlocked account."""


class AccountLockConflict(AccountError):
    """A remote/local divergence that must not be resolved by overwriting a PIN."""


def validate_login(login: str) -> str:
    if not isinstance(login, str) or not _LOGIN.fullmatch(login) or "--" in login:
        raise AccountError("GitHub 账号须为 1–39 位 ASCII 字母、数字或中间连字符。")
    return login.casefold()


def _username(value, *, empty=False):
    if (not isinstance(value, str) or not (0 if empty else 1) <= len(value) <= 80
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or (not empty and not value.strip())):
        raise AccountError("显示名称须为 1–80 个可见字符。")
    return value


def _pin(value, *, empty=False):
    if not isinstance(value, str) or not (empty and value == "" or _PIN.fullmatch(value)):
        raise AccountError("二次密码须为空或 6 位 ASCII 数字；开头的 0 会保留。")
    return value


def validate_lock(document: dict) -> dict:
    if (not isinstance(document, dict)
            or set(document) != {"format_version", "github_login", "username", "pin"}
            or type(document.get("format_version")) is not int
            or document["format_version"] != 1):
        raise AccountError("账户锁格式无效；字段缺失、额外字段或版本不受支持。")
    return {"format_version": 1, "github_login": validate_login(document["github_login"]),
            "username": _username(document["username"]), "pin": _pin(document["pin"], empty=True)}


def validate_local_lock(document: dict) -> dict:
    """A closed, explicitly local schema, deliberately rejected by Git helpers."""
    if (not isinstance(document, dict)
            or set(document) != {"format_version", "kind", "account_id", "username", "pin"}
            or type(document.get("format_version")) is not int
            or document["format_version"] != 2 or document.get("kind") != "local"
            or document.get("account_id") != LOCAL_ACCOUNT_ID):
        raise AccountError("本地账户锁格式无效；不能作为 GitHub 账户锁使用。")
    return {"format_version": 2, "kind": "local", "account_id": LOCAL_ACCOUNT_ID,
            "username": _username(document["username"]), "pin": _pin(document["pin"], empty=True)}


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise AccountError("JSON 包含重复字段。")
        value[key] = item
    return value


def _decode(data, maximum):
    if len(data) > maximum:
        raise AccountError("账户文件超过安全大小限制。")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_pairs)
    except (ValueError, UnicodeError):
        raise AccountError("账户文件不是有效的 UTF-8 JSON。") from None


def _safe_path(root: Path, relative: str) -> Path:
    """Only literal, relative components; reject junctions/symlinks even within root."""
    if relative == ".":
        return root
    parts = relative.split("/")
    if any(not part or part in (".", "..") or "\\" in part or ":" in part for part in parts):
        raise AccountError("账户目录不安全。")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise AccountError("账户目录不能使用符号链接或目录联接。")
    try:
        path.resolve().relative_to(root)
    except (ValueError, OSError, RuntimeError):
        raise AccountError("账户目录超出本机数据根目录。") from None
    return path


def _read_optional(root: Path, name: str, maximum: int):
    path = _safe_path(root, name)
    try:
        with path.open("rb") as stream:
            return _decode(stream.read(maximum + 1), maximum)
    except FileNotFoundError:
        return None
    except OSError:
        raise AccountError("账户文件无法读取；未跳过验证或重置。") from None


def _atomic_json(path: Path, value: dict, check=lambda: None):
    check()
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        check()
        _safe_path(path.parent.resolve(), path.name)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _local_document(root: Path):
    document = _read_optional(root, LOCK_FILENAME, MAX_LOCK_BYTES)
    if document is None:
        # JSON null is corruption, not an absent lock.
        if _safe_path(root, LOCK_FILENAME).exists():
            raise AccountError("账户锁损坏，不能跳过密码验证。")
        return None
    if isinstance(document, dict) and document.get("kind") == "local":
        return validate_local_lock(document)
    return validate_lock(document)


class AccountManager:
    """Metadata-only selection; no method opens a Store.

    GitHub records keep the existing {'login', 'username', 'path'} wire shape.
    The one local record adds kind='local'; its login is only a metadata ID and
    its fixed profile path cannot alias any GitHub or legacy directory.
    """

    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.indexfile = self.root / "account-index.json"
        self.lock = threading.RLock()
        with self.lock:
            index = self._read_index()
            if not self.indexfile.exists():
                legacy = self._legacy_login()
                if legacy:
                    record = {"login": legacy, "username": "用户1", "path": "."}
                    index.update(accounts=[record], active=legacy)
                    self._save_index(index)

    def _legacy_login(self):
        secret = _safe_path(self.root, "secrets.bin")
        if not secret.exists():
            return None
        settings = _read_optional(self.root, "settings.json", MAX_INDEX_BYTES)
        if not isinstance(settings, dict):
            raise AccountError("旧版授权缺少有效设置；未迁移或重置原账户。")
        login, repo = settings.get("github_login"), settings.get("repo")
        if not repo:
            if not login:
                # A pre-account offline notebook can contain only an AI key in
                # secrets.bin. Keep it unassigned until a verified GitHub login
                # explicitly adopts that local database; do not discard it.
                return None
            raise AccountError("旧版授权缺少所属仓库；请先恢复原设置。")
        if not login:
            try:
                validate_repo(repo)
            except ValueError:
                raise AccountError("旧版授权所属仓库无效；请先恢复原设置。") from None
            login = repo.split("/", 1)[0]
        login = validate_login(login)
        _account_repo(repo, login)
        return login

    @staticmethod
    def _account_id(value):
        return value if value == LOCAL_ACCOUNT_ID else validate_login(value)

    @staticmethod
    def account_label(record):
        """Human-facing type label; record['login'] remains the metadata key."""
        return "仅本地" if record.get("kind") == "local" else record["login"]

    def _record(self, record):
        if isinstance(record, dict) and record.get("kind") == "local":
            if (set(record) != {"login", "username", "path", "kind"}
                    or record["login"] != LOCAL_ACCOUNT_ID or record["path"] != LOCAL_PROFILE_PATH):
                raise AccountError("本地账户索引字段或目录无效。")
            _username(record["username"])
            _safe_path(self.root, record["path"])
            return dict(record)
        if not isinstance(record, dict) or set(record) != {"login", "username", "path"}:
            raise AccountError("账户索引记录字段无效。")
        login = validate_login(record["login"])
        if record["login"] != login:
            raise AccountError("账户索引中的 GitHub 账号必须规范化。")
        _username(record["username"], empty=True)
        if record["path"] not in (".", f"accounts/{login}"):
            raise AccountError("账户索引目录与 GitHub 账号不匹配。")
        if record["path"] == "." and self._legacy_login() != login:
            raise AccountError("旧版根目录账户与原授权所属账号不匹配。")
        _safe_path(self.root, record["path"])
        return dict(record)

    def _read_index(self):
        value = _read_optional(self.root, self.indexfile.name, MAX_INDEX_BYTES)
        if value is None and not self.indexfile.exists():
            return {"format_version": 1, "active": None, "accounts": []}
        if (not isinstance(value, dict) or set(value) != {"format_version", "active", "accounts"}
                or type(value["format_version"]) is not int or value["format_version"] != 1
                or not isinstance(value["accounts"], list)):
            raise AccountError("账户索引损坏；已停止操作，未重置任何账户。")
        records = [self._record(record) for record in value["accounts"]]
        logins = [record["login"] for record in records]
        if len(logins) != len(set(logins)) or sum(record["path"] == "." for record in records) > 1:
            raise AccountError("账户索引包含重复账户或重复旧目录。")
        active = value["active"]
        if active is not None and (not isinstance(active, str) or active not in logins):
            raise AccountError("账户索引的当前账户无效。")
        return {"format_version": 1, "active": active, "accounts": records}

    def _save_index(self, value):
        _safe_path(self.root, self.indexfile.name)
        _atomic_json(self.indexfile, value)

    def list_accounts(self) -> list[dict]:
        with self.lock:
            return self._read_index()["accounts"]

    def get_select(self, login=None):
        with self.lock:
            index = self._read_index()
            wanted = index["active"] if login is None else self._account_id(login)
            return next((record for record in index["accounts"] if record["login"] == wanted), None)

    def active(self):
        return self.get_select()

    def profile_root(self, record) -> Path:
        with self.lock:
            record = self._record(record)
            if not any(saved["login"] == record["login"] and saved["path"] == record["path"]
                       for saved in self._read_index()["accounts"]):
                raise AccountError("账户未注册或索引目录已更新，请重新选择账户。")
            return _safe_path(self.root, record["path"])

    @staticmethod
    def _default_username(index):
        numbers = [int(match.group(1)) for saved in index["accounts"]
                   if (match := re.fullmatch(r"用户([0-9]{1,76})", saved["username"]))]
        return f"用户{max(numbers, default=0) + 1}"

    def unassigned_offline_root(self):
        """Locate, but never read/adopt, a pre-account offline database."""
        with self.lock:
            if any(r["path"] == "." for r in self._read_index()["accounts"]):
                return None
            if not _safe_path(self.root, "notes.db").is_file():
                return None
            values = _read_optional(self.root, "settings.json", MAX_INDEX_BYTES)
            if values is not None and not isinstance(values, dict):
                raise AccountError("旧版设置无效；未接管原数据。")
            if (values or {}).get("repo") or (values or {}).get("github_login"):
                return None
            if _safe_path(self.root, LOCK_FILENAME).exists():
                return None
            return self.root

    def register_local(self) -> dict:
        """Create/reuse one isolated offline profile, without settings or networking.

        Root legacy data is never adopted here: particularly a GitHub legacy PIN
        must not become bypassable by choosing the local action.
        """
        with self.lock:
            index = self._read_index()
            existing = next((r for r in index["accounts"] if r.get("kind") == "local"), None)
            if existing is not None:
                self.load_local_lock(existing)  # Missing/corrupt locks fail closed.
                return dict(existing)
            path = _safe_path(self.root, LOCAL_PROFILE_PATH)
            path.mkdir(parents=True, exist_ok=True)
            _safe_path(self.root, LOCAL_PROFILE_PATH)
            document = _local_document(path)
            if document is None:
                if any(path.iterdir()):
                    raise AccountError("本地账户目录已有数据但缺少账户锁；未重置或接管原数据。")
                document = validate_local_lock({"format_version": 2, "kind": "local",
                                               "account_id": LOCAL_ACCOUNT_ID,
                                               "username": self._default_username(index), "pin": ""})
                _atomic_json(_safe_path(path, LOCK_FILENAME), document)
            else:
                document = validate_local_lock(document)
            record = {"login": LOCAL_ACCOUNT_ID, "username": document["username"],
                      "path": LOCAL_PROFILE_PATH, "kind": "local"}
            index["accounts"].append(record)
            if index["active"] is None:
                index["active"] = LOCAL_ACCOUNT_ID
            self._save_index(index)
            return dict(record)

    def bind_local_verified(self, record, value, verified_pin="", old_pin=None) -> dict:
        """Copy an unlocked local profile to a separately verified GitHub identity.

        Caller must guard drafts and stop profile writes/jobs first, verify Token
        and the remote lock, and explicitly confirm copying data/API credentials.
        Source files remain the offline backup. Publish only after the complete
        protected copy is ready; never overwrite an existing GitHub profile.
        """
        from .config import Settings
        with self.lock:
            record = self._record(record)
            if record.get("kind") != "local":
                raise AccountError("只有本地账户可以启用 GitHub 同步。")
            source = self.profile_root(record)
            local = self.load_local_lock(record)
            if local["pin"] and not self.verify(record, old_pin):
                raise AccountError("启用同步前须验证原本地 PIN。")
            login = validate_login(value.get("login"))
            repo = _account_repo(value.get("repo"), login)
            token = value.get("token")
            if not isinstance(token, str) or not token.strip():
                raise AccountError("需要已验证的 GitHub Token。")
            if self.get_select(login) is not None:
                raise AccountError("本机已有此 GitHub 账号；不能自动合并或覆盖。请切换该账号，或先导出本地备份再手动恢复。")
            target = _safe_path(self.root, f"accounts/{login}")
            if target.exists():
                raise AccountError("GitHub 账户目录已存在；未覆盖原数据。请先通过账号选择打开原账号。")
            remote = value.get("lock")
            if remote is None:
                document = validate_lock({"format_version": 1, "github_login": login,
                                          "username": local["username"], "pin": local["pin"]})
            else:
                document = validate_lock(remote)
                if (document["github_login"] != login or not isinstance(verified_pin, str)
                        or not hmac.compare_digest(document["pin"], verified_pin)):
                    raise AccountError("远端账户或二次密码未验证。")
            metadata = _read_optional(source, "settings.json", MAX_INDEX_BYTES)
            if metadata is not None and (not isinstance(metadata, dict)
                                         or metadata.get("repo") or metadata.get("github_login")):
                raise AccountError("本地账户含有 GitHub 身份设置，未自动转交或覆盖。")
            parent = _safe_path(self.root, "accounts")
            parent.mkdir(exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=f".binding-{login}-", dir=parent))
            try:
                # The untouched source keeps all backups/cache/auxiliary files.
                # Only the current notebook and local preferences/secrets migrate;
                # never inherit sync baselines or copy accumulated backup trees.
                for name in ("notes.db", "settings.json", "secrets.bin"):
                    src = _safe_path(source, name)
                    if src.exists():
                        if not src.is_file():
                            raise AccountError("本地账户文件类型无效，未复制数据。")
                        if name == 'notes.db':
                            import sqlite3
                            connection = sqlite3.connect(src.as_uri() + '?mode=ro', uri=True)
                            destination = sqlite3.connect(staging / name)
                            try:
                                connection.backup(destination)
                            finally:
                                destination.close()
                                connection.close()
                        else:
                            shutil.copy2(src, staging / name)
                _atomic_json(_safe_path(staging, LOCK_FILENAME), document)
                settings = Settings(staging)
                if settings.warning:
                    raise AccountError("原本地密钥无法读取；未启用同步，请先在设置中重新保存密钥。")
                settings.set_secret("github_token", token.strip())
                settings.update(github_login=login, repo=repo, github_proxy=value.get("proxy", ""),
                                last_sync="", ai_config_sha=None, ai_config_digest="", local_config_repo="",
                                sync_minutes=5, sync_ai_config=True)
                settings.mark_ai_config_changed()
                if remote is not None and value.get("lock_sha"):
                    remember_verified_remote(staging, repo, document, value["lock_sha"])
                index = self._read_index()
                if self.load_local_lock(record) != local:
                    raise AccountError("复制期间本地账户锁已修改，请重试。")
                _safe_path(self.root, f"accounts/{login}")
                os.rename(staging, target)
                new_record = {"login": login, "username": document["username"], "path": f"accounts/{login}"}
                index["accounts"].append(new_record)
                index["active"] = login
                self._save_index(index)
                return dict(new_record)
            finally:
                if staging.exists():
                    shutil.rmtree(staging)

    def register(self, login, username="", legacy=False) -> dict:
        login = validate_login(login)
        _username(username, empty=True)
        if type(legacy) is not bool:
            raise AccountError("旧账户标记无效。")
        with self.lock:
            index = self._read_index()
            existing = next((r for r in index["accounts"] if r["login"] == login), None)
            if existing is not None:
                # Aliases on locked profiles can only change via authenticated lock methods.
                return dict(existing)
            if legacy and (self._legacy_login() != login or any(r["path"] == "." for r in index["accounts"])):
                raise AccountError("仅可将原设置所属账户登记为旧版根目录账户。")
            if not username:
                username = self._default_username(index)
            record = {"login": login, "username": username,
                      "path": "." if legacy else f"accounts/{login}"}
            path = _safe_path(self.root, record["path"])
            path.mkdir(parents=True, exist_ok=True)
            _safe_path(self.root, record["path"])
            document = _local_document(path)
            if document is not None:
                document = validate_lock(document)
                if document["github_login"] != login:
                    raise AccountError("已有账户目录包含其他账号的账户锁。")
                record["username"] = document["username"]
            elif not legacy:
                document = validate_lock({"format_version": 1, "github_login": login,
                                          "username": username, "pin": ""})
                _atomic_json(_safe_path(path, LOCK_FILENAME), document)
            index["accounts"].append(record)
            if index["active"] is None:
                index["active"] = login
            self._save_index(index)
            return dict(record)

    def set_active(self, login):
        login = self._account_id(login)
        with self.lock:
            index = self._read_index()
            if not any(record["login"] == login for record in index["accounts"]):
                raise AccountError("请先登记此账户。")
            index["active"] = login
            self._save_index(index)

    @staticmethod
    def _matching_lock(record, document):
        if record.get("kind") == "local":
            return validate_local_lock(document)
        document = validate_lock(document)
        if document["github_login"] != record["login"]:
            raise AccountError("账户锁不属于当前 GitHub 账户。")
        return document

    def load_local_lock(self, record):
        with self.lock:
            document = _local_document(self.profile_root(record))
            if document is None:
                if record.get("kind") == "local" or record["path"] != ".":
                    raise AccountError("账户锁缺失，不能跳过验证或自动重置。")
                return None  # Only an original legacy GitHub profile may need setup.
            return self._matching_lock(record, document)

    def requires_pin(self, record) -> bool:
        document = self.load_local_lock(record)
        return bool(document and document["pin"])

    def verify(self, record, pin) -> bool:
        document = self.load_local_lock(record)
        if document is None or not isinstance(pin, str) or not _PIN.fullmatch(pin):
            return False
        return hmac.compare_digest(document["pin"], pin)

    def _install(self, record, document):
        root = self.profile_root(record)
        document = self._matching_lock(record, document)
        _atomic_json(_safe_path(root, LOCK_FILENAME), document)
        index = self._read_index()
        for saved in index["accounts"]:
            if saved["login"] == record["login"]:
                saved["username"] = document["username"]
        self._save_index(index)
        return dict(document)

    def register_verified_remote(self, document, verified_pin):
        """Publish a cloud-verified lock before exposing its profile in the index."""
        document = validate_lock(document)
        if not isinstance(verified_pin, str) or not hmac.compare_digest(document['pin'], verified_pin):
            raise AccountError("远端账户二次密码不匹配。")
        with self.lock:
            existing = self.get_select(document['github_login'])
            if existing is not None:
                self.install_verified_lock(existing, document, verified_pin)
                return self.get_select(document['github_login'])
            path = _safe_path(self.root, 'accounts/' + document['github_login'])
            path.mkdir(parents=True, exist_ok=True)
            _atomic_json(_safe_path(path, LOCK_FILENAME), document)
            return self.register(document['github_login'], username=document['username'])

    def refresh_public_alias(self, record):
        """Refresh only the index alias from a strictly validated local document.

        For a trusted sync completion: never install/modify a lock or verify PINs,
        and do not turn missing/corrupt documents into unprotected profiles.
        """
        with self.lock:
            document = self.load_local_lock(record)
            if document is None:
                return self.get_select(record["login"])
            index = self._read_index()
            for saved in index["accounts"]:
                if saved["login"] == record["login"]:
                    if saved["username"] != document["username"]:
                        saved["username"] = document["username"]
                        self._save_index(index)
                    return dict(saved)
            raise AccountError("账户未登记。")

    def set_local_lock(self, record, username, pin, old_pin=None):
        with self.lock:
            if record.get("kind") == "local":
                document = validate_local_lock({"format_version": 2, "kind": "local",
                                               "account_id": LOCAL_ACCOUNT_ID,
                                               "username": username, "pin": pin})
            else:
                document = validate_lock({"format_version": 1, "github_login": record["login"],
                                          "username": username, "pin": pin})
            existing = self.load_local_lock(record)
            if existing is not None and existing["pin"] and (not isinstance(old_pin, str) or not _PIN.fullmatch(old_pin)
                                         or not hmac.compare_digest(existing["pin"], old_pin)):
                raise AccountError("修改账户显示名称或二次密码前，请输入正确的原二次密码。")
            return self._install(record, document)

    def install_verified_lock(self, record, document, verified_pin):
        """Startup-only: caller fetched remote lock and user supplied its matching PIN.

        Does not contact GitHub or authorize opening notes. Ordinary settings must
        use set_local_lock instead; there is intentionally no force/reset option.
        """
        with self.lock:
            document = validate_lock(document)
            if (not isinstance(verified_pin, str)
                    or not (verified_pin == "" or _PIN.fullmatch(verified_pin))
                    or not hmac.compare_digest(document["pin"], verified_pin)):
                raise AccountError("远端账户二次密码不匹配。")
            return self._install(record, document)


def _account_repo(repo, login):
    login = validate_login(login)
    try:
        validate_repo(repo)
    except ValueError:
        raise AccountError("GitHub 仓库名称无效。") from None
    if validate_login(repo.split("/", 1)[0]) != login:
        raise AccountError("账户锁仅可用于当前 GitHub 账号拥有的私有仓库。")
    return repo


def _sha(value, *, optional=False):
    if optional and value is None:
        return None
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise AccountError("远端账户锁的 Git SHA 无效。")
    return value.lower()


def _check(github):
    getattr(github, "_check_cancel", lambda: None)()


def _call(github, method, path, payload=None):
    _check(github)
    try:
        return github.call(method, path) if payload is None else github.call(method, path, payload)
    finally:
        _check(github)


def _private(github, repo):
    _check(github)
    cache = getattr(github, "_repo_info_by_repo", None)
    if isinstance(cache, dict):
        cache.pop(repo.casefold(), None)
    try:
        github.verify_repo(repo)
    finally:
        _check(github)


def _remote_bytes(value):
    if not isinstance(value, dict) or value.get("encoding") != "base64":
        raise AccountError("远端账户锁编码无效。")
    content = value.get("content")
    if not isinstance(content, str) or len(content) > MAX_LOCK_BYTES * 2:
        raise AccountError("远端账户锁编码或大小无效。")
    try:
        data = base64.b64decode("".join(content.split()), validate=True)
    except (ValueError, binascii.Error):
        raise AccountError("远端账户锁 Base64 编码无效。") from None
    if len(data) > MAX_LOCK_BYTES:
        raise AccountError("远端账户锁超过 16 KiB 安全限制。")
    return data


def fetch_remote_lock(github, repo, login):
    """Read a private repository's lock without writing local data; 404 means setup.

    Inline contents are decoded, otherwise the immutable Git blob is fetched by
    the validated SHA. Never follow a download_url or substitute another repo.
    """
    login = validate_login(login)
    _account_repo(repo, login)
    _private(github, repo)
    prefix = "/repos/" + quote(repo, safe="/")
    try:
        metadata = _call(github, "GET", prefix + "/contents/" + LOCK_FILENAME)
    except NetworkError as exc:
        if exc.status == 404:
            return None, None
        raise
    if not isinstance(metadata, dict) or metadata.get("type", "file") != "file":
        raise AccountError("远端账户锁不是普通文件。")
    sha = _sha(metadata.get("sha"))
    size = metadata.get("size")
    if type(size) is not int or not 0 <= size <= MAX_LOCK_BYTES:
        raise AccountError("远端账户锁超过 16 KiB 或大小无效。")
    if metadata.get("encoding") == "base64":
        data = _remote_bytes(metadata)
    else:
        blob = _call(github, "GET", prefix + "/git/blobs/" + sha)
        if not isinstance(blob, dict) or _sha(blob.get("sha")) != sha:
            raise AccountError("远端账户锁 Git blob 与固定版本不符。")
        data = _remote_bytes(blob)
    if len(data) != size:
        raise AccountError("远端账户锁大小与元数据不符。")
    actual_sha = hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()
    if actual_sha != sha:
        raise AccountError("远端账户锁内容与固定 Git SHA 不符。")
    document = validate_lock(_decode(data, MAX_LOCK_BYTES))
    if document["github_login"] != login:
        raise AccountError("远端账户锁属于其他 GitHub 账号。")
    return document, sha


def publish_remote_lock(github, repo, document, expected_sha):
    """CAS-only PUT. Recheck private status immediately before plaintext upload."""
    document = validate_lock(document)
    _account_repo(repo, document["github_login"])
    expected_sha = _sha(expected_sha, optional=True)
    data = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
    if len(data) > MAX_LOCK_BYTES:
        raise AccountError("账户锁超过 16 KiB 安全限制。")
    payload = {"message": "Sync Shiye account lock", "content": base64.b64encode(data).decode("ascii")}
    if expected_sha is not None:
        payload["sha"] = expected_sha
    _private(github, repo)
    result = _call(github, "PUT", "/repos/" + quote(repo, safe="/") + "/contents/" + LOCK_FILENAME, payload)
    if not isinstance(result, dict) or not isinstance(result.get("content"), dict):
        raise AccountError("GitHub 账户锁上传回执无效；下次同步须确认远端。")
    return _sha(result["content"].get("sha"))


def _digest(document):
    return hashlib.sha256(json.dumps(validate_lock(document), ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _read_state(root, repo):
    value = _read_optional(root, STATE_FILENAME, MAX_LOCK_BYTES)
    if value is None and not _safe_path(root, STATE_FILENAME).exists():
        return None
    fields = {"format_version", "repo", "sha", "digest"}
    if (not isinstance(value, dict) or set(value) not in (fields, fields | {"pending"})
            or type(value["format_version"]) is not int or value["format_version"] != 1
            or not isinstance(value["repo"], str) or value["repo"].casefold() != repo.casefold()):
        raise AccountLockConflict("账户锁同步基线损坏或属于其他仓库；未覆盖任何密码。")
    _sha(value["sha"], optional=True)
    if value["digest"] is not None and (not isinstance(value["digest"], str) or not _DIGEST.fullmatch(value["digest"])):
        raise AccountLockConflict("账户锁同步摘要无效。")
    if (value["sha"] is None) != (value["digest"] is None):
        raise AccountLockConflict("账户锁同步基线不完整。")
    if "pending" in value:
        pending = value["pending"]
        if (not isinstance(pending, dict) or set(pending) != {"sha", "digest"}
                or not isinstance(pending["digest"], str) or not _DIGEST.fullmatch(pending["digest"])):
            raise AccountLockConflict("账户锁待确认上传记录无效。")
        _sha(pending["sha"], optional=True)
    return value


def remember_verified_remote(root, repo, document, sha):
    """Record the exact remote version explicitly accepted at the startup gate."""
    document = validate_lock(document)
    _account_repo(repo, document['github_login'])
    sha = _sha(sha)
    root = Path(root).resolve()
    local = _local_document(root)
    if local != document:
        raise AccountLockConflict("账号验证设置已修改，未记录过期云端基线。")
    _atomic_json(_safe_path(root, STATE_FILENAME),
                 {'format_version': 1, 'repo': repo, 'sha': sha, 'digest': _digest(document)})


def sync_account_lock(settings, github) -> dict:
    """Independent PIN state machine; no Store, AI config, token reads or index.

    Missing local lock disables this feature with zero network calls. Pending
    writes record only repo/SHA/digests. An uncertain PUT is never blindly retried
    against a different remote PIN. Conflict exceptions contain no lock values.
    """
    root = Path(settings.root).resolve()
    local = _local_document(root)
    if local is None or local.get("kind") == "local":
        return {"status": "disabled"}
    login = validate_login(settings.get("github_login"))
    if local["github_login"] != login:
        raise AccountError("本地账户锁与当前 GitHub 账号不匹配。")
    repo = _account_repo(settings.get("repo"), login)
    state = _read_state(root, repo)
    local_digest = _digest(local)
    _check(github)
    remote, remote_sha = fetch_remote_lock(github, repo, login)
    remote_digest = _digest(remote) if remote is not None else None
    _check(github)

    def unchanged_local():
        _check(github)
        current = _local_document(root)
        if current is None or _digest(current) != local_digest:
            raise AccountLockConflict("同步期间本地账户锁已修改；未覆盖任何密码。")
        if _read_state(root, repo) != state:
            raise AccountLockConflict("同步期间账户锁基线已修改；请重试。")

    def save_baseline(sha, digest):
        _check(github)
        _atomic_json(_safe_path(root, STATE_FILENAME),
                     {"format_version": 1, "repo": repo, "sha": sha, "digest": digest},
                     lambda: _check(github))

    unchanged_local()
    if remote_digest == local_digest:
        # Includes recovering a committed-but-unacknowledged PUT, or startup
        # explicitly authenticating/restoring the currently visible remote PIN.
        save_baseline(remote_sha, local_digest)
        return {"status": "unchanged", "sha": remote_sha}
    if state is not None and "pending" in state:
        if remote_digest != state["pending"]["digest"]:
            raise AccountLockConflict("上次密码上传结果不确定，远端密码与待确认版本不同；请重新验证远端密码。")
        # The interrupted upload was confirmed; a subsequent local edit may now
        # CAS against that confirmed remote version, without losing its baseline.
        baseline_digest = remote_digest
    else:
        baseline_digest = state["digest"] if state else None
    if baseline_digest is None and remote is not None:
        raise AccountLockConflict("远端已有不同的账户锁；请先验证远端二次密码，不能直接覆盖。")
    local_changed = local_digest != baseline_digest
    remote_changed = remote_digest != baseline_digest
    if remote is None and baseline_digest is not None:
        raise AccountLockConflict("远端账户锁被移除；已保留本地锁，未自动重建或解除验证。")
    if local_changed and remote_changed:
        raise AccountLockConflict("本地与远端二次密码均有修改；未覆盖任一版本。")
    if remote_changed:
        unchanged_local()
        # Only lock metadata changes. This does not authorize any new Store or
        # change the already-authenticated session's selected profile.
        _atomic_json(_safe_path(root, LOCK_FILENAME), remote, unchanged_local)
        save_baseline(remote_sha, remote_digest)
        return {"status": "downloaded", "sha": remote_sha}
    if local_changed:
        unchanged_local()
        pending = {"format_version": 1, "repo": repo, "sha": remote_sha,
                   "digest": remote_digest,
                   "pending": {"sha": remote_sha, "digest": local_digest}}
        _atomic_json(_safe_path(root, STATE_FILENAME), pending, lambda: _check(github))
        # Persist intent before PUT: any network/cancellation/malformed-receipt
        # failure leaves a digest-only pending record for conservative recovery.
        new_sha = publish_remote_lock(github, repo, local, remote_sha)
        _check(github)
        current = _local_document(root)
        if _read_state(root, repo) != pending:
            raise AccountLockConflict("上传期间账户锁基线已修改；请重新核验远端。")
        if current is None or _digest(current) != local_digest:
            raise AccountLockConflict("上传期间本地二次密码已修改；下次同步将核验已上传版本。")
        save_baseline(new_sha, local_digest)
        return {"status": "uploaded", "sha": new_sha}
    save_baseline(remote_sha, local_digest)
    return {"status": "unchanged", "sha": remote_sha}
