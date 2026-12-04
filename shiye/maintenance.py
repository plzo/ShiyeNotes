"""Explicit, account-scoped maintenance. Never creates a repo or uploads data.

Callers must first save/resolve drafts, wait for *all* Jobs/Sync work, stop timers
and keep the session disabled until the operation finishes. Cloud restore retains
login, PIN, preferences and AI credentials; a fresh session is required afterward.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

from .config import Settings, atomic_json, validate_repo
from .network import Transport
from .store import MAX_DATABASE_BYTES, Store
from .sync import GitHub


_HEX64 = re.compile(r"[0-9a-f]{64}")
_CHUNK_TEMP = re.compile(r"\.chunk-[a-z0-9_]{8}")
_BASE_TEMP = re.compile(r"sync-base-[a-z0-9_]{8}\.tmp")
_OBSOLETE_SECONDS = 24 * 60 * 60
_STATE_NAMES = ("sync-state.json", "sync-base.json", "sync-base.db", "pending-sync.json")


class MaintenanceRecoveryRequired(RuntimeError):
    """Rollback could not finish; keep the session paused and retain staging."""


def _status(path: Path):
    try:
        result = path.lstat()
    except FileNotFoundError:
        return None
    # is_symlink alone misses Windows junctions and other reparse points.
    if stat.S_ISLNK(result.st_mode) or getattr(result, "st_file_attributes", 0) & 0x400:
        raise ValueError("数据路径包含链接或目录联接，已拒绝维护操作。")
    if not (stat.S_ISREG(result.st_mode) or stat.S_ISDIR(result.st_mode)):
        raise ValueError("数据路径不是普通文件或目录，已拒绝维护操作。")
    return result


def _root_path(root: Path) -> Path:
    root = Path(os.path.abspath(root))
    for path in reversed((root, *root.parents)):
        _status(path)
    value = _status(root)
    if value is None or not stat.S_ISDIR(value.st_mode):
        raise ValueError("当前账号的数据目录不存在。")
    return root


def _plain_tree(root: Path) -> None:
    """Preflight before changing anything; never traverse a link, even an unknown one."""
    _root_path(root.parent)
    if _status(root) is None:
        return
    pending = [root]
    while pending:
        path = pending.pop()
        value = _status(path)
        if value is not None and stat.S_ISDIR(value.st_mode):
            pending.extend(path.iterdir())


def _cache_files(root: Path, *, now: float) -> list[Path]:
    cache = root / "cache"
    _plain_tree(cache)
    result = []
    if cache.exists():
        if not cache.is_dir():
            raise ValueError("cache 不是目录，未清理任何数据。")
        for name in ("clean-local.json", "remote-checkpoint.json"):
            path = cache / name
            value = _status(path)
            if value is not None:
                if not stat.S_ISREG(value.st_mode):
                    raise ValueError("缓存文件类型异常，未清理任何数据。")
                result.append(path)
        chunks = cache / "sync-chunks"
        if chunks.exists():
            if not chunks.is_dir():
                raise ValueError("分块缓存不是目录。")
            for scope in chunks.iterdir():
                if not _HEX64.fullmatch(scope.name) or not scope.is_dir():
                    continue
                for path in scope.iterdir():
                    value = _status(path)
                    if not stat.S_ISREG(value.st_mode):
                        continue
                    if _HEX64.fullmatch(path.stem) and path.suffix == ".bin":
                        result.append(path)
                    elif _CHUNK_TEMP.fullmatch(path.name) and now - value.st_mtime >= _OBSOLETE_SECONDS:
                        result.append(path)
    # Only an exact, known sync-base staging format is disposable. Generic *.tmp,
    # tmp*.db, sync-work, backups and unknown files are intentionally not removed.
    for path in root.iterdir():
        if _BASE_TEMP.fullmatch(path.name):
            value = _status(path)
            if stat.S_ISREG(value.st_mode) and now - value.st_mtime >= _OBSOLETE_SECONDS:
                result.append(path)
    return result


def _fingerprint(path: Path):
    value = _status(path)
    if value is None:
        return None
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(part)
    return digest.hexdigest()


def _publish(root: Path, staging: Path, removals: list[Path], replacements: dict[str, Path]) -> None:
    """Move old files aside, publish staged files, rollback any ordinary failure.

    sync-state is removed first and installed last. An interrupted process can at
    worst leave no baseline (which Sync treats as a conflict), never a falsely
    clean old baseline authorizing upload of the reset library. On rollback
    failure the staging directory is retained alongside the mandatory DB backup.
    """
    old = staging / "old"
    old.mkdir()
    moved, installed = [], []
    try:
        for path in removals:
            _root_path(root)
            _plain_tree(path)
            destination = old / path.relative_to(root)
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, destination)
            moved.append((path, destination))
        for name, source in replacements.items():
            path = root / name
            _root_path(root)
            if _status(path) is not None:
                raise ValueError("维护期间数据文件发生变化，已停止并回滚。")
            os.replace(source, path)
            installed.append(path)
    except BaseException:
        failures = []
        for path in reversed(installed):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                failures.append(exc)
        for path, source in reversed(moved):
            # If DB rollback failed, never restore a baseline that could call a
            # missing/partial library a legitimate local edit on next startup.
            if path.name == "sync-state.json" and failures:
                continue
            try:
                os.replace(source, path)
            except OSError as exc:
                failures.append(exc)
        if failures:
            # Preserve the originals for manual recovery; do not clean this folder.
            (staging / "ROLLBACK-FAILED").touch()
            raise MaintenanceRecoveryRequired("维护回滚未完成。请勿继续同步；原文件保留在 " + str(staging)) from failures[0]
        raise


def _remove_staging(staging: Path) -> str:
    if (staging / "ROLLBACK-FAILED").exists():
        return ""
    # A cleanup error after publishing must not be reported as a failed restore:
    # the caller must still restart the old session, not resume stale callbacks.
    try:
        _plain_tree(staging)
        shutil.rmtree(staging)
    except (OSError, ValueError):
        return "维护临时文件未完全清理，保留在 " + str(staging)
    return ""


def clear_rebuildable_cache(root: Path) -> dict:
    """Remove recognized rebuildable caches only; preserve all common baselines.

    Unknown files and directories remain untouched. The caller must keep every
    background job/timer stopped, including when no cloud account is configured.
    """
    root = _root_path(root)
    paths = _cache_files(root, now=time.time())
    count = len(paths)
    size = sum(path.stat().st_size for path in paths)
    if not paths:
        return {"files": 0, "bytes": 0}
    staging = Path(tempfile.mkdtemp(prefix=".maintenance-", dir=root))
    try:
        _publish(root, staging, paths, {})
    finally:
        _remove_staging(staging)
    return {"files": count, "bytes": size}


def restore_account_from_cloud(store: Store, settings: Settings, *, github_factory=GitHub,
                               progress=None) -> dict:
    """Download/validate first, back up without a cap, then replace this account.

    Retains settings/secrets/account locks, other profiles, exports and *all*
    existing backups. Only notes/history/images, the notes sync baseline/pending
    state and recognized cache files change. No GitHub write API is invoked.
    A caller must destroy/recreate the old MainWindow/Sync after success.
    """
    root = _root_path(store.root)
    for previous in root.glob(".maintenance-*"):
        if _status(previous) is not None and previous.is_dir() and (previous / "ROLLBACK-FAILED").exists():
            raise MaintenanceRecoveryRequired("维护回滚未完成。请勿继续同步；原文件保留在 " + str(previous))
    if _root_path(settings.root) != root:
        raise ValueError("设置与笔记不属于同一个账号目录。")
    lock_path = root / "account-lock.json"
    if _status(lock_path) is not None:
        from .accounts import validate_local_lock
        document = json.loads(lock_path.read_text(encoding="utf-8"))
        if isinstance(document, dict) and document.get("kind") == "local":
            validate_local_lock(document)
            raise ValueError("仅本地账号没有云端副本，不能执行云端恢复；请先导出备份。")
    with settings.lock:
        repo = settings.get("repo")
        token = settings.secret("github_token")
        proxy = settings.get("github_proxy", "")
    if not repo or not token:
        raise ValueError("当前账号未配置云端仓库与授权，不能执行云端恢复。")
    validate_repo(repo)
    if Path(os.path.abspath(store.path)) != root / "notes.db":
        raise ValueError("当前数据库路径异常。")
    cache_files = _cache_files(root, now=time.time())
    for name in (*_STATE_NAMES, "notes.db", "settings.json", "secrets.bin", "backups"):
        value = _status(root / name)
        if value is not None and stat.S_ISDIR(value.st_mode) != (name == "backups"):
            raise ValueError("当前账号维护文件类型异常。")
    # Never discard a live/uncertain SQLite journal. Store uses short DELETE-mode
    # connections; any sidecar here requires reopening/recovering before retrying.
    if any(_status(root / ("notes.db" + suffix)) is not None for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("数据库仍有日志文件，请退出并重新打开账号后再恢复。")
    fingerprint = _fingerprint(store.path)
    if fingerprint is None:
        raise ValueError("当前笔记数据库不存在。")
    staging = Path(tempfile.mkdtemp(prefix=".maintenance-", dir=root))
    try:
        def report(stage):
            if progress:
                progress({"stage": stage, "completed": 0, "total": 0})
        report("校验私有仓库并下载云端笔记")
        if github_factory is GitHub:
            github = github_factory(token, Transport(proxy))
        else:
            github = github_factory(token)
        # All download caches/checkpoints are isolated until validation succeeds.
        configure = getattr(github, "configure_storage", None)
        if configure:
            configure(staging / "network")
        github.verify_repo(repo)
        metadata = github.metadata(repo)
        if not isinstance(metadata, dict) or not isinstance(metadata.get("sha"), str) or not metadata["sha"]:
            raise ValueError("云端没有可恢复的笔记快照；未清除本地数据，也不会创建空仓库。")
        data = github.download(repo, metadata)
        if not isinstance(data, bytes) or len(data) > MAX_DATABASE_BYTES:
            raise ValueError("云端笔记超过 512 MiB 恢复安全上限或不是有效快照。")
        report("验证云端笔记、图片和历史")
        fresh = staging / "fresh"
        fresh.mkdir()
        path = fresh / "notes.db"
        path.write_bytes(data)
        Store.validate_database(path)
        remote_store = Store(fresh, migrate_history=False)  # Keep the exact remote history/digest.
        Store.validate_database(path)
        digest = remote_store.digest()
        # Preserve the exact downloaded snapshot as the common version. The live
        # copy may need schema migration, but a common base is never normalized
        # according to a local history-retention policy.
        (fresh / "sync-base.db").write_bytes(data)
        atomic_json(fresh / "sync-base.json", {"repo": repo, "digest": digest,
                                               "sha256": _hash_file(fresh / "sync-base.db")})
        atomic_json(fresh / "sync-state.json", {"repo": repo, "sha": metadata["sha"], "digest": digest})
        latest = github.metadata(repo)
        if not isinstance(latest, dict) or latest.get("sha") != metadata["sha"]:
            raise ValueError("下载期间云端笔记发生变化，未重置本地数据，请重新确认后再试。")
        report("完整备份当前账号并恢复云端副本")
        with store.lock, settings.lock:
            if (settings.get("repo") != repo or settings.secret("github_token") != token
                    or _fingerprint(store.path) != fingerprint):
                raise ValueError("恢复期间本机账号或笔记发生变化，未覆盖数据，请重试。")
            # Repeat preflight after the network, before the backup and every move.
            _root_path(root)
            cache_files = _cache_files(root, now=time.time())
            for name in (*_STATE_NAMES, "notes.db", "backups"):
                _status(root / name)
            backup = store.backup("before-cloud-restore")  # Streaming; no sync snapshot cap.
            replacements = {name: fresh / name for name in
                            ("notes.db", "sync-base.db", "sync-base.json")}
            # Settings are deliberately retained, including any uncertain AI-key
            # publication receipt. Only the notes receipt belongs to this reset.
            pending_path = root / "pending-sync.json"
            if pending_path.exists():
                pending = json.loads(pending_path.read_text(encoding="utf-8"))
                if not isinstance(pending, dict):
                    raise ValueError("同步回执格式异常，未重置本机数据。")
                pending.pop("notes", None)
                if pending:
                    atomic_json(fresh / "pending-sync.json", pending)
                    replacements["pending-sync.json"] = fresh / "pending-sync.json"
            removals = [root / name for name in _STATE_NAMES if (root / name).exists()]
            removals += cache_files + [store.path]
            # New common state is published LAST, only after the full normalized
            # DB/base were installed. Next Sync observes the remote, never uploads.
            replacements["sync-state.json"] = fresh / "sync-state.json"
            _publish(root, staging, removals, replacements)
        return {"status": "success", "notes_changed": True, "backup": backup,
                "repo": repo, "sha": metadata["sha"], "digest": digest,
                "message": "已保留登录并从云端恢复笔记、图片与历史；原笔记已完整备份。设置与 AI Key 保持不变。"}
    finally:
        _remove_staging(staging)
