"""Content-addressed remote SQLite snapshots, published by one Git ref update.

Only github.call is used for transport; callers keep responsibility for repository
ownership/authorization and for validating a downloaded SQLite database.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote

from .config import validate_repo
from .network import NetworkError
from .store import MAX_DATABASE_BYTES, MAX_GITHUB_FILE_BYTES, MAX_LEGACY_DATABASE_BYTES

CHUNK_SIZE = 256 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MANIFEST_PATH = "notes-manifest.json"
CHUNK_PREFIX = ".shiye/chunks/"


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def _integer(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def _manifest(value):
    if (not isinstance(value, dict)
            or set(value) != {"format_version", "chunk_size", "size", "sha256", "chunks"}
            or type(value["format_version"]) is not int or value["format_version"] != 1
            or type(value["chunk_size"]) is not int or value["chunk_size"] != CHUNK_SIZE
            or not _integer(value["size"], MAX_DATABASE_BYTES)
            or not _hex(value["sha256"], 64) or not isinstance(value["chunks"], list)
            or len(value["chunks"]) != (value["size"] + CHUNK_SIZE - 1) // CHUNK_SIZE):
        raise ValueError("远端分片清单结构或大小无效。")
    remaining = value["size"]
    for chunk in value["chunks"]:
        if (not isinstance(chunk, dict) or set(chunk) != {"sha256", "size"}
                or not _hex(chunk["sha256"], 64) or type(chunk["size"]) is not int
                or chunk["size"] != min(CHUNK_SIZE, remaining)):
            raise ValueError("远端分片清单的顺序、哈希或分片大小无效。")
        remaining -= chunk["size"]
    return value


def _closed_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("分片清单含重复字段。")
        result[key] = value
    return result


class ChunkedRepository:
    def __init__(self, github, cache_root: Path, *, workers=4):
        if type(workers) is not int or not 1 <= workers <= 4:
            raise ValueError("分片并发数必须为 1 至 4。")
        self.github = github
        self.cache_root = Path(cache_root)
        self.workers = workers
        self._seed_data = b""
        self._seed_chunks = {}
        self._operation = None
        self._checkpoint = None
        self._progress_lock = threading.Lock()
        self._completed_bytes = 0
        self._total_bytes = 0

    def _progress(self, stage, amount=0, *, reset=None):
        callback = getattr(self.github, "_progress", None)
        if callback is None:
            return
        with self._progress_lock:
            if reset is not None:
                self._completed_bytes, self._total_bytes = 0, reset
            else:
                self._completed_bytes += amount
            callback(stage, self._completed_bytes, self._total_bytes)

    def export_checkpoint(self):
        """Return a validated chunked HEAD hint; callers may persist it between runs."""
        return deepcopy(self._checkpoint)

    def load_checkpoint(self, value):
        """Load an untrusted hint. Every metadata call still verifies repo and HEAD."""
        self._checkpoint = None
        self._operation = None
        try:
            if (not isinstance(value, dict)
                    or set(value) != {"repo", "branch", "head", "tree", "sha", "raw"}
                    or not isinstance(value["raw"], str)
                    or len(value["raw"]) > MAX_MANIFEST_BYTES
                    or not self._branch(value["branch"])
                    or not all(_hex(value[key], 40) for key in ("head", "tree", "sha"))):
                return False
            validate_repo(value["repo"])
            raw = value["raw"].encode("utf-8")
            if len(raw) > MAX_MANIFEST_BYTES or _blob_sha(raw) != value["sha"]:
                return False
            _manifest(json.loads(value["raw"], object_pairs_hook=_closed_object))
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return False
        self._checkpoint = deepcopy(value)
        return True

    @staticmethod
    def _branch(value):
        return isinstance(value, str) and bool(value) and len(value) <= 255

    def _check(self):
        check = getattr(self.github, "_check_cancel", None)
        if not callable(check):
            check = getattr(self.github, "check_cancel", None)
        if callable(check):
            check()

    def _call(self, method, path, payload=None):
        self._check()
        try:
            return self.github.call(method, path, payload)
        finally:
            self._check()

    @staticmethod
    def _base(repo):
        return "/repos/" + quote(validate_repo(repo), safe="/")

    def _head(self, repo, info=None):
        base = self._base(repo)
        if info is None:
            # GitHub.verify_repo owns this per-run, repo-scoped cache. Never reuse
            # a previous run's privacy check from our persisted checkpoint.
            verified = getattr(self.github, "_repo_info_by_repo", {})
            if isinstance(verified, dict):
                info = verified.get(repo.casefold())
            if info is None:
                info = self._call("GET", base)
        if not isinstance(info, dict) or info.get("private") is not True:
            raise ValueError("公开仓库禁止同步笔记。")
        branch = info.get("default_branch")
        if not self._branch(branch):
            raise ValueError("GitHub 默认分支无效。")
        state = {"branch": branch, "head": None, "tree": None, "info": info}
        try:
            ref = self._call("GET", base + "/git/ref/heads/" + quote(branch, safe=""))
        except NetworkError as exc:
            # GitHub can return either 404 or 409 for an uninitialized repository.
            if exc.status in (404, 409) and type(info.get("size")) is int and info["size"] == 0:
                return state
            raise
        head = ref.get("object", {}).get("sha")
        if not _hex(head, 40):
            raise ValueError("GitHub 分支版本无效。")
        checkpoint = self._checkpoint
        if (checkpoint and checkpoint["repo"] == repo and checkpoint["branch"] == branch
                and checkpoint["head"] == head):
            tree = checkpoint["tree"]
        else:
            commit = self._call("GET", base + "/git/commits/" + head)
            tree = commit.get("tree", {}).get("sha")
            if not _hex(tree, 40):
                raise ValueError("GitHub 目录版本无效。")
        return {**state, "head": head, "tree": tree}

    def _contents(self, repo, path, head):
        # Paths are exclusively fixed constants or locally validated hash strings.
        try:
            return self._call("GET", self._base(repo) + "/contents/" + path + "?ref=" + head)
        except NetworkError as exc:
            if exc.status == 404:
                return None
            raise

    @staticmethod
    def _file(metadata, maximum):
        if (not isinstance(metadata, dict) or metadata.get("type", "file") != "file"
                or not _hex(metadata.get("sha"), 40)
                or not _integer(metadata.get("size"), maximum)):
            raise ValueError("远端文件版本或大小无效。")
        return metadata["sha"], metadata["size"]

    def _legacy_file(self, metadata):
        maximum = min(MAX_DATABASE_BYTES, MAX_GITHUB_FILE_BYTES, MAX_LEGACY_DATABASE_BYTES)
        if isinstance(metadata, dict) and type(metadata.get("size")) is int and metadata["size"] > maximum:
            raise ValueError("旧格式单文件读取限 45 MiB；请用持有完整笔记的旧设备升级并迁移为分块同步。未覆盖本地笔记。")
        return self._file(metadata, maximum)

    def _decode(self, value, maximum, sha, size):
        self._check()
        if (not isinstance(value, dict) or value.get("encoding") != "base64"
                or not isinstance(value.get("content"), str)
                or len(value["content"]) > maximum * 2 + 16):
            raise ValueError("远端文件编码或大小无效。")
        try:
            data = base64.b64decode("".join(value["content"].split()), validate=True)
        except (ValueError, UnicodeEncodeError):
            raise ValueError("远端文件不是有效的 Base64。") from None
        if len(data) != size or len(data) > maximum or _blob_sha(data) != sha:
            raise ValueError("远端文件校验失败。")
        if "sha" in value and value["sha"] != sha:
            raise ValueError("远端 Blob 版本不一致。")
        self._check()
        return data

    def _blob(self, repo, sha, size, maximum):
        value = self._call("GET", self._base(repo) + "/git/blobs/" + sha)
        return self._decode(value, maximum, sha, size)

    def _content_bytes(self, repo, metadata, maximum):
        sha, size = self._file(metadata, maximum)
        if metadata.get("encoding") == "base64":
            return self._decode(metadata, maximum, sha, size)
        if metadata.get("encoding") == "none":
            return self._blob(repo, sha, size, maximum)
        raise ValueError("远端文件编码无效。")

    def _metadata_at(self, repo, state):
        if state["head"] is None:
            self._check()
            self._checkpoint = None
            return None
        record = {key: state[key] for key in ("head", "tree", "branch")}
        record["_repo"] = repo
        checkpoint = self._checkpoint
        if (checkpoint and checkpoint["repo"] == repo
                and all(checkpoint[key] == state[key] for key in ("branch", "head", "tree"))):
            manifest = _manifest(json.loads(checkpoint["raw"], object_pairs_hook=_closed_object))
            return {**record, "_format": "chunked", "sha": checkpoint["sha"],
                    "size": manifest["size"], "manifest": manifest}
        content = self._contents(repo, MANIFEST_PATH, state["head"])
        if content is not None:
            data = self._content_bytes(repo, content, MAX_MANIFEST_BYTES)
            try:
                manifest = _manifest(json.loads(data.decode("utf-8"), object_pairs_hook=_closed_object))
            except (ValueError, UnicodeDecodeError, RecursionError):
                raise ValueError("远端分片清单不是有效的受支持格式。") from None
            self._remember(repo, state, content["sha"], data)
            return {**record, "_format": "chunked", "sha": content["sha"],
                    "size": manifest["size"], "manifest": manifest}
        legacy = self._contents(repo, "notes.db", state["head"])
        self._check()
        self._checkpoint = None
        if legacy is None:
            return None
        self._legacy_file(legacy)
        return {**legacy, **record, "_format": "legacy"}

    def _remember(self, repo, state, sha, raw):
        self._check()
        self._checkpoint = {"repo": repo, "branch": state["branch"], "head": state["head"],
                            "tree": state["tree"], "sha": sha, "raw": raw.decode("utf-8")}

    def metadata(self, repo):
        """Read the current default-branch HEAD; reuse a hint only if HEAD matches."""
        self._check()
        self._operation = None
        state = self._head(repo)
        current = self._metadata_at(repo, state)
        self._check()
        # A single matching upload may consume this immutable parent snapshot.
        # Never retain caller-owned mutable manifest/Contents objects.
        self._operation = (repo, deepcopy(state), deepcopy(current))
        return current

    def seed(self, data):
        """Reuse the caller's isolated local snapshot without network or Store locks."""
        self._check()
        if not isinstance(data, bytes) or len(data) > MAX_DATABASE_BYTES:
            raise ValueError("本地数据库超过 512 MiB 同步快照安全上限或格式无效；本地笔记已保留。")
        chunks = {}
        for offset in range(0, len(data), CHUNK_SIZE):
            self._check()
            part = data[offset:offset + CHUNK_SIZE]
            chunks[hashlib.sha256(part).hexdigest()] = (offset, len(part))
        self._check()
        self._seed_data, self._seed_chunks = data, chunks

    def _cache_path(self, repo, digest):
        if not _hex(digest, 64):
            raise ValueError("缓存分片哈希无效。")
        validate_repo(repo)
        scope = hashlib.sha256(repo.casefold().encode("utf-8")).hexdigest()
        return self.cache_root / scope / (digest + ".bin")

    def _cached(self, repo, chunk):
        self._check()
        path = self._cache_path(repo, chunk["sha256"])
        try:
            with path.open("rb") as source:
                data = source.read(CHUNK_SIZE + 1)
        except FileNotFoundError:
            return None
        self._check()
        if len(data) == chunk["size"] and hashlib.sha256(data).hexdigest() == chunk["sha256"]:
            return data
        self._check()
        path.unlink(missing_ok=True)
        return None

    def _cache(self, repo, digest, data):
        self._check()
        path = self._cache_path(repo, digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(prefix=".chunk-", dir=path.parent, delete=False) as target:
                temporary = Path(target.name)
                self._check()
                target.write(data)
            self._check()
            os.replace(temporary, path)
            self._check()
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _batch(self, function, items):
        """Run at most four independent requests, without shutdown/join on cancel."""
        if self.workers == 1:
            return [function(item) for item in items]
        done, stopped = threading.Event(), threading.Event()
        lock = threading.Lock()
        results = [None] * len(items)
        errors = []
        remaining = len(items)

        def run(index, item):
            nonlocal remaining
            try:
                if stopped.is_set():
                    return
                self._check()
                value = function(item)
                with lock:
                    results[index] = value
            except BaseException as exc:
                with lock:
                    if not errors:
                        errors.append(exc)
                stopped.set()
                done.set()
            finally:
                with lock:
                    remaining -= 1
                    if remaining == 0:
                        done.set()

        try:
            for index, item in enumerate(items):
                self._check()
                if stopped.is_set():
                    break
                threading.Thread(target=run, args=(index, item),
                                 name="shiye-chunk", daemon=True).start()
            while not done.wait(0.02):
                self._check()
            self._check()
            if errors:
                raise errors[0]
            return results
        finally:
            # In-flight requests may complete/cache immutable blobs. Only the
            # coordinator can create a tree/commit/ref, and it has stopped now.
            stopped.set()

    def _map(self, function, items):
        results = []
        for offset in range(0, len(items), self.workers):
            self._check()
            results.extend(self._batch(function, items[offset:offset + self.workers]))
        self._check()
        return results

    def download(self, repo, metadata, local_data=None):
        self._check()
        if metadata.get("_repo", repo) != repo:
            raise ValueError("远端元数据属于另一仓库。")
        if metadata.get("_format", "legacy") == "legacy":
            sha, size = self._legacy_file(metadata)
            return self._blob(repo, sha, size, min(MAX_DATABASE_BYTES, MAX_GITHUB_FILE_BYTES, MAX_LEGACY_DATABASE_BYTES))
        if metadata.get("_format") != "chunked":
            raise ValueError("不支持的远端笔记格式。")
        manifest = _manifest(metadata.get("manifest"))
        head = metadata.get("head")
        if not _hex(head, 40):
            raise ValueError("分片清单缺少固定的 GitHub 版本。")
        if local_data is not None:
            self.seed(local_data)
        # Deduplicate before scheduling; only independent immutable chunks run
        # concurrently. Assembly and the full database checksum stay ordered.
        chunks = {chunk["sha256"]: chunk for chunk in manifest["chunks"]}
        self._progress("接收数据块", reset=sum(chunk["size"] for chunk in chunks.values()))
        seed_data, seed_chunks = self._seed_data, self._seed_chunks

        def fetch(chunk):
            self._check()
            digest = chunk["sha256"]
            data = self._cached(repo, chunk)
            if data is None:
                seeded = seed_chunks.get(digest)
                if seeded is not None and seeded[1] == chunk["size"]:
                    offset, size = seeded
                    data = seed_data[offset:offset + size]
                else:
                    content = self._contents(repo, CHUNK_PREFIX + digest + ".bin", head)
                    if content is None:
                        raise ValueError("远端缺少所需分片，未替换本地数据库。")
                    data = self._content_bytes(repo, content, CHUNK_SIZE)
                if len(data) != chunk["size"] or hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError("远端分片校验失败。")
                self._cache(repo, digest, data)
            self._check()
            self._progress("接收数据块", len(data))
            return data

        fetched = dict(zip(chunks, self._map(fetch, list(chunks.values()))))
        assembled = bytearray()
        checksum = hashlib.sha256()
        for chunk in manifest["chunks"]:
            self._check()
            data = fetched[chunk["sha256"]]
            assembled.extend(data)
            checksum.update(data)
        self._check()
        if len(assembled) != manifest["size"] or checksum.hexdigest() != manifest["sha256"]:
            raise ValueError("远端数据库完整校验失败。")
        return bytes(assembled)

    def _bootstrap(self, repo, state):
        if state["info"].get("private") is not True:
            raise ValueError("公开仓库禁止初始化笔记同步。")
        # Git Data cannot create the first commit of an empty GitHub repository.
        # Publish no notes or manifest until a complete tree can be committed.
        self._call("PUT", self._base(repo) + "/contents/.shiye/README.txt", {
            "message": "Initialize Shiye storage", "branch": state["branch"],
            "content": base64.b64encode(b"Shiye Notes chunk storage.\n").decode("ascii")})
        return self._head(repo, state["info"])

    def upload(self, repo, data, expected_sha):
        """CAS the parent manifest/legacy SHA and atomically publish all new chunks."""
        self._check()
        if not isinstance(data, bytes) or len(data) > MAX_DATABASE_BYTES:
            raise ValueError("数据库超过 512 MiB 同步快照安全上限或格式无效，同步已停止；本地笔记已保留。")
        if expected_sha is not None and not _hex(expected_sha, 40):
            raise ValueError("同步基线版本无效。")
        validate_repo(repo)
        operation, self._operation = self._operation, None
        if (operation and operation[0] == repo
                and (operation[2]["sha"] if operation[2] else None) == expected_sha):
            _, state, current = operation
        else:
            state = self._head(repo)
            current = self._metadata_at(repo, state)
        if state["info"].get("private") is not True:
            raise ValueError("公开仓库禁止上传笔记。")
        if state["head"] is None:
            if expected_sha is not None:
                raise NetworkError("远端版本已发生变化。", 409)
            state = self._bootstrap(repo, state)
            current = self._metadata_at(repo, state)
        if (current["sha"] if current else None) != expected_sha:
            raise NetworkError("远端版本已发生变化，未覆盖。", 409)
        old_manifest = current["manifest"] if current and current["_format"] == "chunked" else None
        old_hashes = {chunk["sha256"] for chunk in old_manifest["chunks"]} if old_manifest else set()
        manifest = {"format_version": 1, "chunk_size": CHUNK_SIZE, "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(), "chunks": []}
        parts = {}
        for offset in range(0, len(data), CHUNK_SIZE):
            self._check()
            part = data[offset:offset + CHUNK_SIZE]
            digest = hashlib.sha256(part).hexdigest()
            manifest["chunks"].append({"sha256": digest, "size": len(part)})
            parts.setdefault(digest, (offset, len(part)))
        raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ValueError("分片清单超过安全大小限制。")
        # A valid manifest is authoritative. Do not probe/delete a notes.db
        # recreated by an unsupported old client; delete legacy only on migration.
        legacy = current if current and current["_format"] == "legacy" else None
        if old_manifest == manifest:
            self._check()
            return current["sha"]

        self._progress("上传变化块", reset=sum(size for digest, (_, size) in parts.items() if digest not in old_hashes))

        def publish(item):
            digest, (offset, size) = item
            self._check()
            part = data[offset:offset + size]
            self._cache(repo, digest, part)
            if digest in old_hashes:
                return None
            sha = _blob_sha(part)
            result = self._call("POST", self._base(repo) + "/git/blobs", {
                "encoding": "base64", "content": base64.b64encode(part).decode("ascii")})
            if result.get("sha") != sha:
                raise ValueError("GitHub 返回的分片 Blob 校验失败。")
            self._progress("上传变化块", size)
            return {"path": CHUNK_PREFIX + digest + ".bin", "mode": "100644", "type": "blob", "sha": sha}

        entries = [entry for entry in self._map(publish, list(parts.items())) if entry is not None]
        # Keep only currently referenced chunks in the live tree. Immutable older
        # commits remain complete snapshots; never scan or delete unrelated paths.
        for digest in sorted(old_hashes - parts.keys()):
            entries.append({"path": CHUNK_PREFIX + digest + ".bin", "mode": "100644", "type": "blob", "sha": None})
        entries.append({"path": MANIFEST_PATH, "mode": "100644", "type": "blob", "content": raw.decode("utf-8")})
        if legacy is not None:
            entries.append({"path": "notes.db", "mode": "100644", "type": "blob", "sha": None})
        self._check()
        self._progress("提交远端版本", reset=0)
        tree = self._call("POST", self._base(repo) + "/git/trees", {"base_tree": state["tree"], "tree": entries})
        if not _hex(tree.get("sha"), 40):
            raise ValueError("GitHub 返回的目录版本无效。")
        self._check()
        commit = self._call("POST", self._base(repo) + "/git/commits", {
            "message": "Sync Shiye notes", "tree": tree["sha"], "parents": [state["head"]]})
        if not _hex(commit.get("sha"), 40):
            raise ValueError("GitHub 返回的提交版本无效。")
        self._check()
        self._call("PATCH", self._base(repo) + "/git/refs/heads/" + quote(state["branch"], safe=""),
                   {"sha": commit["sha"], "force": False})
        sha = _blob_sha(raw)
        self._remember(repo, {**state, "head": commit["sha"], "tree": tree["sha"]}, sha, raw)
        return sha
