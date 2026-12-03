from __future__ import annotations

import ctypes
import hashlib
import ipaddress
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from .network import normalize_base


AI_CONFIG_VERSION = 2
MAX_AI_CONFIG_BYTES = 64 * 1024
AI_CONFIG_FIELDS = ("base_url", "model", "api_key", "ai_consent", "auto_classify", "classify_confirm")
AI_PREFERENCE_FIELDS = tuple(key for key in AI_CONFIG_FIELDS if key != "api_key")
PORTABLE_PREFERENCE_FIELDS = ("sync_minutes", "sync_ai_config")


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo) or repo.split("/")[-1] in (".", ".."):
        raise ValueError("无效的 GitHub 仓库名称。")
    return repo


def validate_ai_config(config: dict) -> dict:
    """Validate the closed wire schema without upgrading legacy digests."""
    if not isinstance(config, dict):
        raise ValueError("AI 配置字段不完整或包含未允许的字段。")
    version = config.get("format_version")
    if type(version) is not int or version not in (1, AI_CONFIG_VERSION):
        raise ValueError("不支持此 AI 配置格式版本，请升级软件。")
    fields = {"format_version", *AI_CONFIG_FIELDS}
    if version == 2:
        fields.add("preferences")
    if set(config) != fields:
        raise ValueError("AI 配置字段不完整或包含未允许的字段。")
    result = {"format_version": version}
    for key, maximum in (("base_url", 2048), ("model", 256), ("api_key", 8192)):
        value = config[key]
        if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("AI 配置的地址、模型或密钥类型/长度无效。")
        result[key] = value.strip()
    complete = all(result[key] for key in ("base_url", "model", "api_key"))
    present = any(result[key] for key in ("base_url", "model", "api_key"))
    if not complete and (version == 1 or present):
        raise ValueError("AI 配置的地址、模型和密钥须全部填写，或在新版配置中全部留空。")
    if complete:
        try:
            result["base_url"] = normalize_base(result["base_url"])
            parsed = urlsplit(result["base_url"])
            parsed.port  # Validate malformed/out-of-range ports as well as normalize_base's checks.
            if any(c.isspace() for c in result["base_url"]) or "\\" in result["base_url"]:
                raise ValueError
            host = parsed.hostname
            try:
                ipaddress.ip_address(host)
            except ValueError:
                ascii_host = host.encode("idna").decode("ascii")
                labels = ascii_host.rstrip(".").split(".")
                if len(ascii_host) > 253 or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in labels):
                    raise ValueError
        except (ValueError, UnicodeError):
            raise ValueError("AI 配置的 Base URL 无效；仅允许 HTTPS 或本机 HTTP，不能带账号或查询参数。") from None
    for key in ("ai_consent", "auto_classify", "classify_confirm"):
        if type(config[key]) is not bool:
            raise ValueError("AI 配置的开关必须为布尔值。")
        result[key] = config[key]
    if version == 2:
        preferences = config["preferences"]
        if not isinstance(preferences, dict) or set(preferences) != set(PORTABLE_PREFERENCE_FIELDS):
            raise ValueError("偏好设置字段不完整或包含未允许的字段。")
        minutes = preferences["sync_minutes"]
        if type(minutes) is not int or not 0 <= minutes <= 1440:
            raise ValueError("自动同步间隔必须为 0–1440 的整数分钟。")
        if type(preferences["sync_ai_config"]) is not bool:
            raise ValueError("配置同步开关必须为布尔值。")
        result["preferences"] = {key: preferences[key] for key in PORTABLE_PREFERENCE_FIELDS}
    return result


def ai_config_digest(config: dict) -> str:
    return hashlib.sha256(json.dumps(validate_ai_config(config), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def configs_equivalent(a: dict, b: dict) -> bool:
    """Compare AI values across v1/v2; compare preferences when both carry them.

    Legacy files have no opinion on portable preferences. This migration check is
    not a digest or a substitute for revision/CAS checks, nor is it transitive.
    """
    left, right = validate_ai_config(a), validate_ai_config(b)
    if any(left[key] != right[key] for key in AI_CONFIG_FIELDS):
        return False
    return (left["format_version"] == 1 or right["format_version"] == 1
            or left["preferences"] == right["preferences"])


def data_directory() -> Path:
    override = os.environ.get("SHIYE_DATA_DIR")
    if override:
        root = Path(override).expanduser().resolve()
    else:
        executable = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
        if (executable / "portable.flag").exists():
            root = executable / "data"
        elif sys.platform == "win32":
            root = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ShiyeNotes"
        else:
            root = Path.home() / ".local" / "share" / "ShiyeNotes"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _atomic_bytes(path: Path, data: bytes) -> None:
    # Unique staging names also protect independent Settings instances from temp-file races.
    descriptor, filename = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(filename)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def atomic_json(path: Path, value: dict) -> None:
    _atomic_bytes(path, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data: bytes, encrypt: bool) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("此平台未启用系统密钥保护；密钥仅保留到本次退出。")
    buf = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    target = _Blob()
    crypt = ctypes.windll.crypt32
    if encrypt:
        ok = crypt.CryptProtectData(ctypes.byref(source), "ShiyeNotes", None, None, None, 1, ctypes.byref(target))
    else:
        ok = crypt.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target))
    if not ok:
        raise RuntimeError("系统无法解密授权信息，请在本机重新填写密钥并授权。")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))


class Settings:
    """Local secrets use DPAPI; only explicit AI/portable whitelists leave this device."""

    DEFAULTS = {"base_url": "", "model": "", "auto_classify": True, "classify_confirm": True,
                "ai_consent": False, "sync_ai_config": True, "ai_config_settings_version": 1,
                "local_config_repo": "", "ai_config_digest": "", "ai_config_sha": None,
                "ai_config_dirty": False, "ai_config_revision": 0,
                "sync_minutes": 5, "theme": "light", "github_login": "", "repo": "", "last_sync": ""}

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.values = dict(self.DEFAULTS)
        self.warning = ""
        self.secrets: dict[str, str] = {}
        try:
            if (root / "settings.json").exists():
                loaded = json.loads((root / "settings.json").read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError
                self.values.update(loaded)
                # 1.0 shipped auto_classify=False. Migrate once, then retain explicit opt-outs.
                if "ai_config_settings_version" not in loaded:
                    self.values.update(auto_classify=True, ai_config_settings_version=1)
                    # Legacy keys already used with a known repository must not become an
                    # unbound invitation to publish under a different account after upgrading.
                    old_repo = loaded.get("repo")
                    has_ai = bool(loaded.get("base_url") or loaded.get("model"))
                    if old_repo and (has_ai or (root / "secrets.bin").exists()):
                        try:
                            validate_repo(old_repo)
                        except ValueError:
                            pass
                        else:
                            self.values.update(local_config_repo=old_repo, ai_config_dirty=True)
                    atomic_json(root / "settings.json", self.values)
        except (ValueError, OSError):
            self.values = dict(self.DEFAULTS)
            self.warning = "设置文件无法读取，已使用默认设置；原文件未更改。"
        try:
            if (root / "secrets.bin").exists():
                secrets = json.loads(_dpapi((root / "secrets.bin").read_bytes(), False))
                if not isinstance(secrets, dict) or any(not isinstance(value, str) for value in secrets.values()):
                    raise ValueError("本机密钥格式无效，请重新填写。")
                self.secrets = secrets
        except (RuntimeError, ValueError, OSError) as exc:
            self.warning = str(exc)

    def get(self, key: str, default=None):
        with self.lock:
            return self.values.get(key, default)

    def secret(self, key: str) -> str:
        with self.lock:
            return self.secrets.get(key, "")

    def _changed(self, values: dict) -> None:
        values["ai_config_dirty"] = True
        values["ai_config_revision"] = self.values.get("ai_config_revision", 0) + 1

    def update(self, **values) -> None:
        with self.lock:
            new = {**self.values, **values}
            if any(key in values and values[key] != self.values.get(key)
                   for key in (*AI_PREFERENCE_FIELDS, *PORTABLE_PREFERENCE_FIELDS)):
                self._changed(new)
            atomic_json(self.root / "settings.json", new)
            self.values = new

    def set_secret(self, key: str, value: str) -> None:
        with self.lock:
            new = {**self.secrets, key: value}
            changed = key == "api_key" and value != self.secrets.get(key, "")
            if sys.platform == "win32":
                protected = _dpapi(json.dumps(new).encode("utf-8"), True)
                _atomic_bytes(self.root / "secrets.bin", protected)
            else:
                self.warning = "此平台的密钥仅在本次运行有效；Windows 版使用 DPAPI 加密保存。"
            self.secrets = new
            if changed:
                # The API digest is checked too, so even an interrupted dirty-state write is safe.
                updated = dict(self.values)
                self._changed(updated)
                atomic_json(self.root / "settings.json", updated)
                self.values = updated

    def mark_ai_config_changed(self) -> None:
        """Call after an explicit AI-settings save, including an unchanged save on a new account."""
        with self.lock:
            new = dict(self.values)
            repo = self.values.get("repo", "")
            if repo:
                validate_repo(repo)
                if new.get("local_config_repo", "").casefold() != repo.casefold():
                    new.update(ai_config_digest="", ai_config_sha=None)
                new["local_config_repo"] = repo
            # Saving while logged out must never unbind another account's credentials.
            self._changed(new)
            atomic_json(self.root / "settings.json", new)
            self.values = new

    def export_ai_config(self) -> dict:
        with self.lock:
            return validate_ai_config({"format_version": AI_CONFIG_VERSION,
                                       **{key: self.values[key] for key in AI_PREFERENCE_FIELDS},
                                       "api_key": self.secrets.get("api_key", ""),
                                       "preferences": {key: self.values[key] for key in PORTABLE_PREFERENCE_FIELDS}})

    def import_ai_config(self, config: dict, repo: str) -> None:
        config = validate_ai_config(config)
        validate_repo(repo)
        with self.lock:
            new_values = {**self.values, **{key: config[key] for key in AI_PREFERENCE_FIELDS},
                          **config.get("preferences", {}),
                          "local_config_repo": repo, "ai_config_dirty": False,
                          "ai_config_digest": ai_config_digest(config), "ai_config_sha": None,
                          "ai_config_revision": self.values.get("ai_config_revision", 0) + 1}
            new_secrets = {**self.secrets, "api_key": config["api_key"]}
            secret_path = self.root / "secrets.bin"
            previous = secret_path.read_bytes() if secret_path.exists() else None
            # Validate/encrypt everything before touching either file or publishing in-memory values.
            protected = _dpapi(json.dumps(new_secrets).encode("utf-8"), True) if sys.platform == "win32" else None
            if protected is not None:
                _atomic_bytes(secret_path, protected)
            try:
                atomic_json(self.root / "settings.json", new_values)
            except Exception:
                if protected is not None:
                    if previous is None:
                        secret_path.unlink(missing_ok=True)
                    else:
                        _atomic_bytes(secret_path, previous)
                raise
            self.values, self.secrets = new_values, new_secrets
            if protected is None:
                self.warning = "此平台的密钥仅在本次运行有效；Windows 版使用 DPAPI 加密保存。"
