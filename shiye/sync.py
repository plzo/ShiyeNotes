from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote

from .config import (MAX_AI_CONFIG_BYTES, Settings, ai_config_digest, atomic_json, configs_equivalent,
                     validate_ai_config, validate_repo)
from .network import NetworkError, Transport
from .store import MAX_DATABASE_BYTES, MAX_GITHUB_FILE_BYTES, MAX_LEGACY_DATABASE_BYTES, Store, now


class SyncCancelled(Exception):
    """Cooperative cancellation, deliberately unrelated to network/runtime failures."""


class _GitHubCalls:
    """Check protocol doubles too; never hold a store/settings lock across a request."""
    def __init__(self, github, check):
        self.github, self.check = github, check

    def __getattr__(self, name):
        method = getattr(self.github, name)
        if not callable(method):
            return method

        def checked(*args, **kwargs):
            self.check()
            try:
                result = method(*args, **kwargs)
            finally:
                # A request may have committed remotely even when its response is cancelled.
                self.check()
            return result
        return checked


class GitHub:
    API = "https://api.github.com"

    def __init__(self, token, transport=None):
        if not token.strip():
            raise ValueError("请先填写 GitHub 授权 Token。")
        self.token = token.strip()
        self.transport = transport or Transport()
        self.chunked = None
        self.snapshot_provider = None
        self._repo_info_by_repo = {}

    def configure_storage(self, root, snapshot_provider=None):
        from .chunked import ChunkedRepository
        self.chunked = ChunkedRepository(self, Path(root) / "cache" / "sync-chunks")
        self.snapshot_provider = snapshot_provider
        self.checkpoint_path = Path(root) / "cache" / "remote-checkpoint.json"
        try:
            value = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
            self.chunked.load_checkpoint(value)
        except (OSError, ValueError):
            pass

    def _save_checkpoint(self):
        if self.chunked is not None:
            value = self.chunked.export_checkpoint()
            if value:
                self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(self.checkpoint_path, value)

    def call(self, method, path, payload=None):
        check = getattr(self, "_check_cancel", lambda: None)
        check()
        try:
            headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
            if isinstance(self.transport, Transport):
                return self.transport.request(method, self.API + path, headers, payload, timeout=20)
            return self.transport.request(method, self.API + path, headers, payload)
        finally:
            check()

    def login(self, preferred_repo=None):
        user = self.call("GET", "/user")
        login = user["login"]
        preferred = False
        if preferred_repo:
            validate_repo(preferred_repo)
            preferred = preferred_repo.split("/")[0].casefold() == login.casefold()
        repo = preferred_repo if preferred else login + "/ai-notes"
        try:
            result = self.call("GET", "/repos/" + repo)
        except NetworkError as exc:
            if exc.status != 404 or preferred:
                # A known repository may be inaccessible to a narrower PAT. Never silently
                # create another name (including a version-numbered upgrade repository).
                raise
            result = self.call("POST", "/user/repos", {"name": "ai-notes", "private": True, "description": "拾页 · AI Notes 私有笔记备份", "auto_init": False})
        if result.get("private") is not True or result.get("owner", {}).get("login", "").lower() != login.lower():
            raise ValueError("目标仓库不是当前账号的私有仓库；软件不会向公开或其他账号的仓库上传。")
        return {"login": login, "repo": repo}

    def verify_repo(self, repo):
        cached = self._repo_info_by_repo.get(repo.casefold())
        result = cached if cached is not None else self.call("GET", "/repos/" + quote(repo, safe="/"))
        if result.get("private") is not True:
            raise ValueError("专用仓库已改为公开，已停止同步。请先恢复为私有仓库。")
        self._repo_info_by_repo[repo.casefold()] = result

    def metadata(self, repo):
        if self.chunked is not None:
            value = self.chunked.metadata(repo)
            self._save_checkpoint()
            return value
        try:
            return self.call("GET", "/repos/" + quote(repo, safe="/") + "/contents/notes.db")
        except NetworkError as exc:
            if exc.status == 404:
                return None
            raise

    def download(self, repo, metadata):
        if self.chunked is not None:
            snapshot = self.snapshot_provider() if self.snapshot_provider and metadata.get("_format") == "chunked" else None
            return self.chunked.download(repo, metadata, local_data=snapshot)
        maximum = min(MAX_DATABASE_BYTES, MAX_GITHUB_FILE_BYTES, MAX_LEGACY_DATABASE_BYTES)
        size = metadata.get("size", 0)
        if type(size) is not int or size < 0:
            raise ValueError("远端旧格式数据库大小无效。")
        if size > maximum:
            raise ValueError("旧格式单文件读取限 45 MiB；请用持有完整笔记的旧设备升级并迁移为分块同步。未覆盖本地笔记。")
        blob = self.call("GET", "/repos/" + quote(repo, safe="/") + "/git/blobs/" + quote(metadata["sha"], safe=""))
        if (blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str)
                or len(blob["content"]) > maximum * 2 + 16):
            raise ValueError("远端不是有效的笔记文件，或超过旧格式安全读取限制。")
        try:
            data = base64.b64decode("".join(blob["content"].split()), validate=True)
        except (ValueError, KeyError):
            raise ValueError("远端数据库编码无效。") from None
        if len(data) > maximum:
            raise ValueError("旧格式单文件读取限 45 MiB；请用旧设备升级并迁移为分块同步。未覆盖本地笔记。")
        return data

    def upload(self, repo, data, sha):
        if self.chunked is not None:
            value = self.chunked.upload(repo, data, sha)
            self._save_checkpoint()
            return value
        if len(data) > min(MAX_DATABASE_BYTES, MAX_GITHUB_FILE_BYTES, MAX_LEGACY_DATABASE_BYTES):
            raise ValueError("旧格式单文件同步限 45 MiB（GitHub 单文件 API 上限另为 100 MiB）；请升级并迁移为分块同步，分块快照安全上限 512 MiB。本地笔记已保留。")
        payload = {"message": "Sync Shiye notes", "content": base64.b64encode(data).decode("ascii")}
        if sha:
            payload["sha"] = sha
        result = self.call("PUT", "/repos/" + quote(repo, safe="/") + "/contents/notes.db", payload)
        return result["content"]["sha"]

    def config_metadata(self, repo):
        try:
            return self.call("GET", "/repos/" + quote(repo, safe="/") + "/contents/ai-config.json")
        except NetworkError as exc:
            if exc.status == 404:
                return None
            raise

    def download_config(self, repo, metadata):
        size = metadata.get("size", 0)
        if type(size) is not int or not 0 <= size <= MAX_AI_CONFIG_BYTES:
            raise ValueError("远端 AI 配置超过安全大小限制。")
        blob = self.call("GET", "/repos/" + quote(repo, safe="/") + "/git/blobs/" + quote(metadata["sha"], safe=""))
        if blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str) or len(blob["content"]) > MAX_AI_CONFIG_BYTES * 2:
            raise ValueError("远端 AI 配置编码无效。")
        try:
            data = base64.b64decode("".join(blob["content"].split()), validate=True)
            if len(data) > MAX_AI_CONFIG_BYTES:
                raise ValueError
            config = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("远端 AI 配置不是有效的 JSON 文件或超过大小限制。") from None
        return validate_ai_config(config)

    def upload_config(self, repo, config, sha):
        config = validate_ai_config(config)
        data = json.dumps(config, ensure_ascii=False, indent=2).encode("utf-8")
        if len(data) > MAX_AI_CONFIG_BYTES:
            raise ValueError("AI 配置超过安全大小限制。")
        self._repo_info_by_repo.pop(repo.casefold(), None)
        self.verify_repo(repo)  # Recheck immediately before publishing readable AI credentials.
        payload = {"message": "Sync Shiye AI configuration", "content": base64.b64encode(data).decode("ascii")}
        if sha:
            payload["sha"] = sha
        result = self.call("PUT", "/repos/" + quote(repo, safe="/") + "/contents/ai-config.json", payload)
        return result["content"]["sha"]


class Sync:
    def __init__(self, store: Store, settings: Settings, github_factory=GitHub):
        self.store, self.settings = store, settings
        self.factory = github_factory
        self.running = threading.Lock()
        self.state_path = store.root / "sync-state.json"
        self.pending_path = store.root / "pending-sync.json"
        self._cancel = threading.Event()
        self._notes_cache = None
        self.progress_callback = None
        self._progress_lock = threading.Lock()
        self._operation_github = None
        self._notes_head = None
        self.protected_ids = frozenset()
        self.background = False
        self.base_path = store.root / "sync-base.db"
        self.base_info_path = store.root / "sync-base.json"
        self.clean_path = store.root / "cache" / "clean-local.json"
        try:
            cached = self._read_json(self.clean_path)
            repo = self.settings.get("repo")
            fingerprint = self._notes_fingerprint()
            if cached.get("repo") == repo and cached.get("fingerprint") == json.loads(json.dumps(fingerprint)) and self._read_state(repo):
                self._notes_cache = (repo, fingerprint)
        except (OSError, ValueError):
            pass

    def _progress(self, stage, completed=0, total=0, **extra):
        callback = self.progress_callback
        if callback is not None:
            event = {"stage": stage, "completed": completed, "total": total, **extra}
            with self._progress_lock:
                try:
                    callback(event)
                except RuntimeError:
                    pass  # Main window may have been destroyed during cancellation.

    def cancel(self) -> None:
        """Nonblocking and sticky, including jobs queued before shutdown."""
        self._cancel.set()

    def reset_cancel(self) -> None:
        """The caller must reset before scheduling a NEW job, not inside that job."""
        if self.running.locked():
            raise RuntimeError("同步尚未结束，不能重置取消状态。")
        self._cancel.clear()

    def _check_cancel(self):
        if self._cancel.is_set():
            raise SyncCancelled()

    def _github(self):
        self._check_cancel()
        if self._operation_github is not None:
            return self._operation_github
        gh = self.factory(self.settings.secret("github_token"))
        if isinstance(gh, GitHub):
            # Private status caches only within one operation, never across sessions.
            gh = copy.copy(gh)
            gh._repo_info_by_repo = {}
            if isinstance(gh.transport, Transport):
                gh.transport = Transport(self.settings.get("github_proxy", ""))
            gh._check_cancel = self._check_cancel
            gh._progress = self._progress
            configure = getattr(gh, "configure_storage", None)
            if callable(configure):
                configure(self.store.root, self.store.snapshot)
        self._operation_github = _GitHubCalls(gh, self._check_cancel)
        return self._operation_github

    @staticmethod
    def _stat(path):
        try:
            value = path.stat()
            return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns
        except FileNotFoundError:
            return None

    def _notes_fingerprint(self):
        return (self._stat(self.store.path), self._stat(self.state_path),
                self._stat(self.pending_path))

    @staticmethod
    def _read_json(path):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (ValueError, OSError):
            return {}

    @staticmethod
    def _is_digest(value):
        return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)

    def _read_state(self, repo):
        state = self._read_json(self.state_path)
        if (state.get("repo") != repo or not self._is_digest(state.get("digest"))
                or not isinstance(state.get("sha"), str) or not state["sha"]):
            return {}
        return state

    def has_pending_changes(self) -> bool:
        """UI-safe gate: stats and small configuration hashes only; never read notes.db.

        Cold/changed fingerprints conservatively schedule a worker. That worker verifies
        the logical digest and publishes the fingerprint, so idle ticks stay O(1).
        """
        repo = self.settings.get("repo")
        if not repo:
            return False
        try:
            validate_repo(repo)
            fingerprint = self._notes_fingerprint()
        except (ValueError, OSError):
            return True
        if self._notes_cache != (repo, fingerprint):
            return True
        lock_path = self.settings.root / "account-lock.json"
        if lock_path.exists():
            import hashlib
            account_state = self._read_json(self.settings.root / "account-lock-state.json")
            try:
                from .accounts import validate_lock
                lock = validate_lock(self._read_json(lock_path))
                lock_digest = hashlib.sha256(json.dumps(lock, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
                if account_state.get("repo") != repo or account_state.get("digest") != lock_digest or account_state.get("pending"):
                    return True
            except ValueError:
                return True
        with self.settings.lock:
            if not self.settings.get("sync_ai_config"):
                return False
            local, _, digest, _ = self._config_snapshot()
            bound = self.settings.get("local_config_repo", "")
            # Account switching alone must never schedule publication of another repo's key.
            if local is None or not any(local[key] for key in ("base_url", "model", "api_key")) and not self.settings.get("ai_config_dirty") and not self.settings.get("ai_config_digest") or bound and bound.casefold() != repo.casefold():
                return False
            baseline = self.settings.get("ai_config_digest")
            sha = self.settings.get("ai_config_sha")
            return bool(self._read_pending("config", repo)
                        or not bound or not self._is_digest(baseline)
                        or not isinstance(sha, str) or not sha or digest != baseline)

    def _persist_clean(self, repo, fingerprint):
        self.clean_path.parent.mkdir(parents=True, exist_ok=True)
        self._check_cancel()
        atomic_json(self.clean_path, {"repo": repo, "fingerprint": fingerprint})

    def _cache_notes(self, repo, digest):
        # Capture stats BEFORE digest so an edit after digest can never be cached clean.
        # This runs only in a worker, never from has_pending_changes().
        self._check_cancel()
        try:
            current_fingerprint = self._notes_fingerprint()
            state = self._read_state(repo)
            if (self._notes_cache and self._notes_cache[0] == repo
                    and self._notes_cache[1][0] == current_fingerprint[0]
                    and self._notes_cache[1][2] == current_fingerprint[2]
                    and state.get("digest") == digest and not self._read_pending("notes", repo)):
                self._notes_cache = (repo, current_fingerprint)
                self._persist_clean(repo, current_fingerprint)
                return
        except OSError:
            pass
        with self.store.lock:
            self._check_cancel()
            before = self._notes_fingerprint()
            actual = self.store.digest()
            after = self._notes_fingerprint()
        self._check_cancel()
        if (before == after and actual == digest and self._read_state(repo).get("digest") == digest
                and not self._read_pending("notes", repo)):
            self._notes_cache = (repo, after)
            self._persist_clean(repo, after)
        else:
            self._notes_cache = None

    def _read_pending(self, kind, repo):
        record = self._read_json(self.pending_path).get(kind)
        if (not isinstance(record, dict) or record.get("repo") != repo
                or not self._is_digest(record.get("digest"))
                or "sha" not in record or record["sha"] is not None and not isinstance(record["sha"], str)):
            return None
        return record

    def _mark_pending(self, kind, repo, digest, sha):
        pending = self._read_json(self.pending_path)
        pending[kind] = {"repo": repo, "digest": digest, "sha": sha}
        self._check_cancel()
        atomic_json(self.pending_path, pending)

    def _clear_pending(self, kind):
        pending = self._read_json(self.pending_path)
        if kind not in pending:
            return
        pending.pop(kind)
        self._check_cancel()
        if pending:
            atomic_json(self.pending_path, pending)
        else:
            self.pending_path.unlink(missing_ok=True)

    def _save_state(self, repo, sha, digest):
        self._check_cancel()
        old = self._read_state(repo)
        atomic_json(self.state_path, {**old, "repo": repo, "sha": sha, "digest": digest})

    def _store_base(self, repo, data, digest):
        self._check_cancel()
        descriptor, filename = tempfile.mkstemp(prefix="sync-base-", suffix=".tmp", dir=self.store.root)
        staging = Path(filename)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
            self._check_cancel()
            os.replace(staging, self.base_path)
            atomic_json(self.base_info_path, {"repo": repo, "digest": digest,
                        "sha256": hashlib.sha256(data).hexdigest()})
        finally:
            staging.unlink(missing_ok=True)

    def _load_base(self, repo, digest):
        info = self._read_json(self.base_info_path)
        if info.get("repo") != repo or info.get("digest") != digest:
            return None
        try:
            if self.base_path.stat().st_size > MAX_DATABASE_BYTES:
                return None
            data = self.base_path.read_bytes()
            return data if len(data) <= MAX_DATABASE_BYTES and hashlib.sha256(data).hexdigest() == info.get("sha256") else None
        except OSError:
            return None

    def _download_digest(self, data):
        """Validate/migrate only an isolated copy, never replace the user's database."""
        self._check_cancel()
        with tempfile.TemporaryDirectory(prefix="sync-verify-", dir=self.store.root) as directory:
            path = Path(directory) / "notes.db"
            self._check_cancel()
            path.write_bytes(data)
            Store.validate_database(path)
            self._check_cancel()
            isolated = Store(Path(directory), migrate_history=False)
            digest = isolated.digest()
        self._check_cancel()
        return digest

    def run(self, resolution=None, *, background=False):
        return self._execute(resolution=resolution, background=background)

    def sync_config(self):
        """Settings/login-only path: never reads or replaces the notes database."""
        return self._execute(config_only=True)

    def prepare_config(self):
        """Read current versions for a user-selected upload/restore; do not change AI settings."""
        return self._execute(preview=True, config_only=True)

    def resolve_config(self, choice, expected):
        """Explicit choice; expected is the entire prepare/config_conflict version dictionary."""
        if choice not in ("local", "remote") or not isinstance(expected, dict):
            raise ValueError("无效的 AI 配置冲突选择或版本。")
        return self._execute(choice=choice, expected=expected, config_only=True)

    def _execute(self, resolution=None, choice=None, expected=None, preview=False, config_only=False, background=False):
        if self._cancel.is_set():
            return self._cancelled_result()
        if not self.running.acquire(blocking=False):
            return {"status": "busy", "message": "同步正在进行。"}
        self._operation_github = None
        self._notes_head = None
        self.background = background
        try:
            self._check_cancel()
            self._progress("检查设置" if config_only else "检查本地与远端")
            result = {"status": "success", "message": ""} if config_only else self._run(resolution)
            self._check_cancel()
            if result["status"] == "success" and not preview and (self.settings.root / "account-lock.json").exists():
                from .accounts import sync_account_lock
                state = self._read_state(self.settings.get('repo'))
                account_state = self._read_json(self.settings.root / 'account-lock-state.json')
                unchanged = self._notes_head and state.get('account_checked_head') == self._notes_head
                try:
                    from .accounts import validate_lock
                    local_lock = validate_lock(self._read_json(self.settings.root / 'account-lock.json'))
                    lock_digest = hashlib.sha256(json.dumps(local_lock,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
                    unchanged = unchanged and account_state.get('digest') == lock_digest and not account_state.get('pending')
                    if not unchanged:
                        self._progress("同步账号验证设置")
                        lock_result = sync_account_lock(self.settings, self._github())
                        result["account_lock_status"] = lock_result["status"]
                        if self._notes_head and lock_result['status'] in ('unchanged','downloaded') and state:
                            self._check_cancel()
                            atomic_json(self.state_path,{**state,'account_checked_head':self._notes_head})
                    else:
                        result['account_lock_status']='unchanged'
                except (ValueError, OSError, NetworkError):
                    result["account_lock_status"] = "error"
                    result["message"] += " 账号密码同步未完成，请在设置中检查后重试。"
            if result["status"] == "success":
                try:
                    if not config_only and self._config_head_unchanged():
                        config_result = {"config_status": "current", "message": ""}
                    else:
                        self._progress("同步设置")
                        config_result = self._sync_config(choice, expected, preview)
                    if not config_only and self._notes_head and config_result.get("config_status") in ("current", "restored", "empty", "disabled"):
                        repo = self.settings.get("repo")
                        state = self._read_state(repo)
                        if state:
                            self._check_cancel()
                            atomic_json(self.state_path, {**state, "config_checked_head": self._notes_head})
                except (NetworkError, ValueError, OSError, RuntimeError) as exc:
                    # SyncCancelled is intentionally NOT a RuntimeError/NetworkError.
                    self._check_cancel()
                    # Never roll back successful notes or claim the configuration also succeeded.
                    config_result = {"config_status": "error", "message": "AI 配置同步失败，未确认完成；请检查网络、权限及 AI 配置后重试。"}
                    if isinstance(exc, NetworkError) and exc.status in (409, 422):
                        config_result["message"] = "AI 配置远端版本已变化，未覆盖；请重新同步并选择。"
                    if not config_only:
                        config_result["message"] += " 已完成的笔记同步不受影响。"
                result["message"] = (result["message"] + " " + config_result.pop("message", "")).strip()
                result.update(config_result)
                if config_only and result.get("config_status") in ("error", "conflict"):
                    result["status"] = result["config_status"]
            self._check_cancel()
            if not config_only and result["status"] == "success":
                repo = self.settings.get("repo")
                state = self._read_state(repo)
                if state:
                    self._cache_notes(repo, state["digest"])
            self._check_cancel()
            return result
        except SyncCancelled:
            return self._cancelled_result()
        finally:
            self._operation_github = None
            self.running.release()

    def _config_head_unchanged(self):
        if not self._notes_head:
            return False
        repo = self.settings.get("repo")
        state = self._read_state(repo)
        if state.get("config_checked_head") != self._notes_head or self._read_pending("config", repo):
            return False
        with self.settings.lock:
            if not self.settings.get("sync_ai_config"):
                return True
            local, present, digest, _ = self._config_snapshot()
            if not present:
                return True
            return bool(local and self.settings.get("local_config_repo", "").casefold() == repo.casefold()
                        and digest == self.settings.get("ai_config_digest"))

    @staticmethod
    def _cancelled_result():
        return {"status": "cancelled", "message": "同步已取消，未继续后续操作。已完成的原子写入不会回滚；未确认的上传将在下次同步时核对。"}

    def _config_snapshot(self):
        # Called under settings.lock; invalid/partial local configuration still has a version
        # so an explicit restore cannot overwrite an edit made while the request was in flight.
        settings = self.settings
        raw = {key: settings.get(key) for key in ("base_url", "model", "ai_consent", "auto_classify", "classify_confirm")}
        raw["api_key"] = settings.secret("api_key")
        present = any(raw[key] for key in ("base_url", "model", "api_key"))
        try:
            config = settings.export_ai_config()
            present = present or bool(settings.get("ai_config_dirty"))
        except ValueError:
            config = None
        digest = ai_config_digest(config) if config else (
            hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest() if present else None)
        return config, present, digest, settings.get("ai_config_revision", 0)

    def _sync_config(self, choice=None, expected=None, preview=False):
        settings = self.settings
        if not settings.get("sync_ai_config"):
            return {"config_status": "disabled", "message": "AI 配置同步未启用。"}
        repo = settings.get("repo")
        if not repo:
            raise ValueError("请先在设置中登录 GitHub。")
        validate_repo(repo)
        gh = self._github()
        # Old notes-only protocol doubles remain supported, without suppressing AttributeError
        # raised inside an implementation that actually advertises the config protocol.
        methods = ("config_metadata", "download_config", "upload_config")
        if not all(callable(getattr(gh, name, None)) for name in methods):
            return {"config_status": "unsupported", "message": "当前同步端未提供 AI 配置同步。"}
        gh.verify_repo(repo)
        metadata = gh.config_metadata(repo)
        sha = metadata["sha"] if metadata else None
        with settings.lock:
            local, present, digest, revision = self._config_snapshot()
            current = {"repo": repo, "sha": sha, "digest": digest, "revision": revision}
            bound = settings.get("local_config_repo", "")
            baseline_digest = settings.get("ai_config_digest", "")
            baseline_sha = settings.get("ai_config_sha")
            dirty = settings.get("ai_config_dirty")
        def conflict(message):
            return {"config_status": "conflict", "config_conflict": current, "message": message}
        if expected is not None and any(expected.get(key) != value for key, value in current.items()):
            return conflict("确认期间 AI 配置或仓库已变化，原选择已失效，请重新选择。")
        if preview:
            return {"config_status": "ready", "config_conflict": current, "message": "已读取 AI 配置版本；尚未上传或恢复 AI 配置。"}
        other_repo = bool(bound and bound.casefold() != repo.casefold())
        if other_repo and choice != "remote":
            return conflict("本机 AI 配置属于另一仓库，未上传；请先明确保存 AI 设置重新绑定，或选择恢复当前仓库的云端配置。")
        if choice == "local" and local is None:
            return {"config_status": "error", "message": "本机没有完整有效的 AI 配置，未上传。"}
        if choice == "remote" and not metadata:
            return {"config_status": "error", "message": "云端没有 AI 配置文件，未更改本机配置。"}
        remote = gh.download_config(repo, metadata) if metadata and choice != "local" else None
        remote_digest = ai_config_digest(remote) if remote else None
        pending = self._read_pending("config", repo)
        if choice is None and pending and sha != pending["sha"]:
            if remote_digest != pending["digest"]:
                return conflict("上次 AI 配置上传未确认，云端内容与上传凭据不一致；已保留两端，请明确选择。")
            latest = gh.config_metadata(repo)
            if (latest["sha"] if latest else None) != sha:
                return conflict("核对上次上传期间云端 AI 配置已变化，未更新基线，请重试。")
            with settings.lock:
                if settings.get("repo") != repo or self._config_snapshot()[2:] != (digest, revision):
                    return conflict("核对上次上传期间本机 AI 配置或账号已变化，请重新同步。")
                self._check_cancel()
                settings.update(local_config_repo=repo, ai_config_digest=pending["digest"],
                                ai_config_sha=sha, ai_config_dirty=digest != pending["digest"])
                self._clear_pending("config")
            bound, baseline_digest, baseline_sha = repo, pending["digest"], sha
            dirty = digest != pending["digest"]
        if choice is None:
            empty_default = bool(local and not any(local[key] for key in ("base_url", "model", "api_key"))
                                 and local.get("preferences", {}).get("sync_minutes", 5) == 5)
            if remote is not None and not bound and empty_default:
                choice = "remote"  # New-device Token save must restore, not fork default settings.
            elif not present:
                if remote is None:
                    return {"config_status": "empty", "message": "两端均无可迁移设置，未上传配置文件。"}
                if local and digest == baseline_digest and not dirty:
                    choice = "same" if digest == remote_digest else "remote"
                else:
                    choice = "remote"
            elif local is None:
                return conflict("本机 AI 配置不完整或格式无效；未覆盖任一端，请在设置中修正或明确恢复云端配置。")
            elif digest == remote_digest:
                choice = "same"
            elif remote and local and remote.get("format_version") == 1 and configs_equivalent(local, remote):
                # V1 had no portable preferences: publish V2 without treating new fields as a fork.
                choice = "local"
            elif remote and local and not dirty and remote.get("format_version") == 1 and remote_digest == baseline_digest:
                choice = "local"
            elif not bound:
                # A legacy/unbound config gets exactly one initial publication opportunity.
                # Bind before upload so an interrupted request cannot leak it to another account.
                if remote is not None:
                    return conflict("两端 AI 配置没有共同基线，未覆盖；请明确选择上传本机或恢复云端。")
                choice = "local"
            elif not baseline_digest:
                # Explicit save can rebind, but must not overwrite an existing unrelated remote.
                if remote is not None:
                    return conflict("两端 AI 配置没有共同基线，未覆盖；请明确选择上传本机或恢复云端。")
                choice = "local" if dirty else None
            else:
                # Dirty is an edit hint, not proof of different content. A reverted/same-value
                # explicit save must not overwrite a remote edit or upload identical keys.
                if remote and remote.get("format_version") == 1:
                    from .config import AI_CONFIG_FIELDS
                    legacy_local = {"format_version": 1, **{key: local[key] for key in AI_CONFIG_FIELDS}}
                    try:
                        local_changed = bool(dirty) or ai_config_digest(legacy_local) != baseline_digest
                    except ValueError:
                        local_changed = True
                else:
                    local_changed = digest != baseline_digest
                remote_changed = sha != baseline_sha
                if local_changed and remote_changed or remote is None and baseline_sha is not None:
                    return conflict("本机和云端 AI 配置均有变化或云端已删除；已保留两端，请明确选择上传本机或恢复云端。")
                if remote_changed:
                    choice = "remote"
                elif local_changed:
                    choice = "local"
                else:
                    choice = "same"
        if choice is None:
            return {"config_status": "empty", "message": "没有需要上传的 AI 配置。"}
        with settings.lock:
            if settings.get("repo") != repo or self._config_snapshot()[2:] != (digest, revision):
                return conflict("请求期间本机 AI 配置或账号已变化，未覆盖，请重新同步。")
            if choice == "local" and not bound:
                # Bind before sending, even if the later network/CAS operation fails.
                self._check_cancel()
                settings.update(local_config_repo=repo)
        if choice == "local":
            self._mark_pending("config", repo, digest, sha)
            new_sha = gh.upload_config(repo, local, sha)
            with settings.lock:
                if settings.get("repo") != repo or self._config_snapshot()[2:] != (digest, revision):
                    return conflict("AI 配置上传期间本机有更改，上传已完成但尚未确认基线；下次同步会核对上传版本后处理新修改。")
                self._check_cancel()
                settings.update(local_config_repo=repo, ai_config_digest=digest,
                                ai_config_sha=new_sha, ai_config_dirty=False)
                self._clear_pending("config")
            return {"config_status": "uploaded", "message": "已上传 AI 配置（包含可读取的 API Key）到当前 GitHub 私有仓库。"}
        # A download is by immutable blob SHA, but confirm the path still references that
        # version before replacing local secrets; PUT uses GitHub's native CAS instead.
        # Network requests never hold settings.lock (the GUI also reads these settings).
        latest = gh.config_metadata(repo)
        if (latest["sha"] if latest else None) != sha:
            return conflict("读取期间云端 AI 配置已变化，未覆盖本机，请重新选择。")
        with settings.lock:
            if settings.get("repo") != repo or self._config_snapshot()[2:] != (digest, revision):
                return conflict("读取期间本机 AI 配置或账号已变化，未覆盖，请重新同步。")
            if choice == "remote":
                self._check_cancel()
                settings.import_ai_config(remote, repo)
                self._check_cancel()
                settings.update(ai_config_sha=sha)
                self._clear_pending("config")
                return {"config_status": "restored", "message": "已从 GitHub 私有仓库恢复 AI 地址、模型、完整 API Key 和分类设置。"}
            self._check_cancel()
            settings.update(local_config_repo=repo, ai_config_digest=digest,
                            ai_config_sha=sha, ai_config_dirty=False)
            self._clear_pending("config")
            return {"config_status": "current", "message": "AI 配置已是最新。"}

    def _apply_remote_background(self, repo, remote_sha, base, remote):
        from .reconcile import reconcile_snapshots
        self._progress("校验并合并")
        remote_digest = self._download_digest(remote)
        for _ in range(3):
            self._check_cancel()
            with self.store.lock:
                before = self.store.digest()
                local = self.store.snapshot()
                protected = frozenset(self.protected_ids)
            result = reconcile_snapshots(base, local, remote, self.store.root / "sync-work", protected_ids=protected)
            self._check_cancel()
            with self.store.lock:
                if before != self.store.digest() or protected != frozenset(self.protected_ids):
                    continue
                if result["data"] != local:
                    self.store.replace(result["data"], "before-background-merge")
            self._store_base(repo, remote, remote_digest)
            self._save_state(repo, remote_sha, remote_digest)
            self._clear_pending("notes")
            self.settings.update(last_sync=now())
            conflicts = result["conflicts"]
            return {"status": "success", "message": "已后台更新笔记；同步期间的本地修改已保留。" + (f" {conflicts} 条冲突已保留副本。" if conflicts else ""),
                    "merge_conflicts": conflicts, "notes_changed": result["data"] != local,
                    "local_changes_pending": self.store.digest() != remote_digest}
        return {"status": "retry", "message": "正在持续编辑，远端数据已下载，稍后后台重试合并；本地修改未受影响。"}

    def _run(self, resolution):
        repo = self.settings.get("repo")
        if not repo:
            raise ValueError("请先在设置中登录 GitHub。")
        validate_repo(repo)
        # Snapshot before any network: later saves are outside this immutable batch.
        with self.store.lock:
            self._check_cancel()
            capture_fingerprint = self._notes_fingerprint()
            if self._notes_cache == (repo, capture_fingerprint):
                snapshot = None
                local_digest = self._read_state(repo).get("digest")
            else:
                snapshot = self.store.snapshot()
                local_digest = self.store.digest()
            initial_digest = local_digest
            local_empty = (not self.store.list(summary=True, all_locations=True)
                           and not self.store.list(trash=True, summary=True) and not self.store.folders())
        gh = self._github()
        gh.verify_repo(repo)
        metadata = gh.metadata(repo)
        self._notes_head = metadata.get("head") if metadata else None
        remote_sha = metadata["sha"] if metadata else None
        state = self._read_state(repo)
        current = {"repo": repo, "sha": remote_sha, "digest": local_digest}
        if resolution and any(resolution.get(k) != v for k, v in current.items()):
            return {"status": "conflict", "message": "确认期间本地或远端已变化，原冲突选择失效，请重新选择。", **current}

        # Resolve an uncertain response by content, NEVER by guessing from a changed SHA.
        # Even if edits followed the upload, its exact snapshot remains the common baseline.
        pending = self._read_pending("notes", repo)
        uncertain_conflict = False
        if pending and remote_sha != pending["sha"]:
            recovered_data = gh.download(repo, metadata) if metadata else None
            matches = recovered_data is not None and self._download_digest(recovered_data) == pending["digest"]
            uncertain_conflict = not matches
            if not matches and not resolution:
                return {"status": "conflict", "message": "上次笔记上传未确认，云端内容与上传凭据不一致；已保留两端，请明确选择。", **current}
            if matches:
                latest = gh.metadata(repo)
                if (latest["sha"] if latest else None) != remote_sha:
                    return {"status": "retry", "message": "核对上次上传期间远端已变化，未更新基线，请重试。"}
                if self.settings.get("repo") != repo:
                    return {"status": "retry", "message": "核对上次上传期间账号已变化，未更新基线，请重试。"}
                self._store_base(repo, recovered_data, pending["digest"])
                self._save_state(repo, remote_sha, pending["digest"])
                self._clear_pending("notes")
                state = {"repo": repo, "sha": remote_sha, "digest": pending["digest"]}
                # Verification itself can take time; refresh edits made during it.
                with self.store.lock:
                    self._check_cancel()
                    local_digest = self.store.digest()
                if resolution and resolution.get("digest") != local_digest:
                    return {"status": "retry", "message": "核对上次上传期间本机有编辑，原选择已失效，请重试。"}
        local_changed = local_digest != state.get("digest")
        remote_changed = remote_sha != state.get("sha")
        conflict = uncertain_conflict
        if conflict:
            pass  # Only the version-bound explicit choice below may resolve this receipt.
        elif state:
            if local_changed and remote_changed or remote_sha is None and state.get("sha") is not None:
                conflict = True
            elif not local_changed and not remote_changed:
                self._check_cancel()
                self.settings.update(last_sync=now())
                self._clear_pending("notes")
                return {"status": "success", "message": "已是最新，无需传输。", "notes_changed": False,
                        "local_changes_pending": self._stat(self.store.path) != capture_fingerprint[0]}
            elif remote_changed:
                direction = "remote"
            else:
                direction = "local"
        elif remote_sha is None:
            direction = "local"
        elif local_empty:
            direction = "remote"
        else:
            conflict = True
        if conflict and self.background and not resolution and state:
            base = self._load_base(repo, state["digest"])
            if base is not None and metadata:
                data = gh.download(repo, metadata)
                return self._apply_remote_background(repo, remote_sha, base, data)
        if conflict:
            current = {"repo": repo, "sha": remote_sha, "digest": local_digest}
            if not resolution or any(resolution.get(k) != v for k, v in current.items()):
                return {"status": "conflict", "message": "两端数据没有共同基线或均有变化。已暂停同步，请选择保留哪一端；另一端会先备份。", **current}
            direction = resolution.get("choice")
            if direction not in ("local", "remote"):
                raise ValueError("无效的冲突选择。")
        if direction == "remote":
            if not metadata:
                raise ValueError("远端笔记文件已删除。为防止数据丢失，无法用空远端覆盖本地；可选择保留本地重新上传。")
            data = gh.download(repo, metadata)
            if self.background and not resolution:
                base = snapshot if snapshot is not None and initial_digest == state.get("digest") else self._load_base(repo, state.get("digest"))
                if base is None:
                    # On first upgrade there may be no persisted common snapshot yet.
                    # Use the current DB only if it still equals the captured baseline;
                    # never silently replace an edited draft just because no saved row changed.
                    with self.store.lock:
                        if self.store.digest() == initial_digest:
                            base = self.store.snapshot()
                if base is not None:
                    return self._apply_remote_background(repo, remote_sha, base, data)
                return {"status": "retry", "message": "本地已在后台检查期间变化，尚无可用共同快照，未覆盖本地；请稍后同步。"}
            digest = self._download_digest(data)
            with self.store.lock:
                if self.store.digest() != local_digest:
                    return {"status": "retry", "message": "下载期间本地有编辑，未覆盖数据，请重新同步。"}
                self._check_cancel()
                # Store.replace is an indivisible validated/backup/atomic-replace operation.
                self.store.replace(data)
            message = "已下载最新笔记；替换前的本地数据已自动备份。"
        else:
            # Before overwriting a divergent remote, preserve its exact bytes locally.
            if conflict and metadata:
                remote = gh.download(repo, metadata)
                directory = self.store.root / "backups"
                self._check_cancel()
                directory.mkdir(exist_ok=True)
                from datetime import datetime
                import uuid
                self._check_cancel()
                (directory / f"remote-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}.db").write_bytes(remote)
            with self.store.lock:
                self._check_cancel()
                if resolution and self.store.digest() != local_digest:
                    return {"status": "retry", "message": "选择冲突策略后本地有编辑，请重新同步。"}
                data = snapshot if snapshot is not None else self.store.snapshot()
                digest = initial_digest if snapshot is not None else self.store.digest()
            self._mark_pending("notes", repo, digest, remote_sha)
            remote_sha = gh.upload(repo, data, remote_sha)  # SHA CAS rejects concurrent writes.
            message = ("已按变化数据块同步到 GitHub 私有仓库。" if isinstance(metadata, dict) and metadata.get("_format") == "chunked"
                       else "已同步到 GitHub 私有仓库（新版存储仅传变化块）。")
        self._store_base(repo, data, digest)
        self._save_state(repo, remote_sha, digest)
        self._check_cancel()
        self.settings.update(last_sync=now())
        self._clear_pending("notes")
        return {"status": "success", "message": message, "notes_changed": direction == "remote",
                "local_changes_pending": self.store.digest() != digest}
