"""Offline Git graph tests: no real GitHub requests or user databases."""
from __future__ import annotations

import base64
import copy
from functools import wraps
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from shiye.chunked import (CHUNK_PREFIX, CHUNK_SIZE, MANIFEST_PATH,
                           MAX_MANIFEST_BYTES, ChunkedRepository)
from shiye.network import NetworkError
from shiye.store import MAX_DATABASE_BYTES


ARTIFACTS = Path(__file__).resolve().parents[1] / ".agent-artifacts"
REPO = "tester/ai-notes"


def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def manifest_for(data):
    return {"format_version": 1, "chunk_size": CHUNK_SIZE, "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "chunks": [
                {"sha256": hashlib.sha256(data[offset:offset + CHUNK_SIZE]).hexdigest(),
                 "size": len(data[offset:offset + CHUNK_SIZE])}
                for offset in range(0, len(data), CHUNK_SIZE)]}


def locked(function):
    @wraps(function)
    def call(self, *args, **kwargs):
        with self.lock:
            return function(self, *args, **kwargs)
    return call


class MemoryGitHub:
    """Immutable blobs/trees/commits, pinned Contents, non-fast-forward ref writes."""
    def __init__(self):
        self.lock = threading.RLock()
        self.branch = "notes/custom-default"
        self.private = True
        self.head = None
        self.blobs, self.trees, self.commits = {}, {}, {}
        self.calls = []
        self.inline = True
        self.on_call = None
        self.sequence = 0
        self.bad_blob_sha = False
        self.cancelled = False
        self.history = []

    def _check_cancel(self):
        if self.cancelled:
            raise Cancelled()

    @locked
    def oid(self):
        self.sequence += 1
        return hashlib.sha1(str(self.sequence).encode()).hexdigest()

    @locked
    def blob(self, data):
        sha = blob_sha(data)
        self.blobs[sha] = data
        return sha

    @locked
    def tree(self, files):
        sha = self.oid()
        self.trees[sha] = dict(files)
        return sha

    @locked
    def commit(self, tree, parents):
        sha = self.oid()
        self.commits[sha] = {"tree": {"sha": tree}, "parents": list(parents)}
        return sha

    @locked
    def files(self, head=None):
        head = head or self.head
        return dict(self.trees[self.commits[head]["tree"]["sha"]]) if head else {}

    @locked
    def put(self, path, data):
        files = self.files()
        files[path] = self.blob(data)
        self.head = self.commit(self.tree(files), [self.head] if self.head else [])
        self.history.append(self.files())
        return files[path]

    @locked
    def remove(self, path):
        files = self.files()
        del files[path]
        self.head = self.commit(self.tree(files), [self.head])

    def publish_manifest(self, manifest):
        data = manifest if isinstance(manifest, bytes) else json.dumps(manifest).encode()
        return self.put(MANIFEST_PATH, data)

    @locked
    def ancestor(self, old, new):
        if old == new:
            return True
        return any(self.ancestor(old, parent) for parent in self.commits[new]["parents"])

    @locked
    def call(self, method, path, payload=None):
        self.calls.append((method, path, copy.deepcopy(payload)))
        if self.on_call:
            self.on_call(method, path, payload)
        parsed = urlsplit(path)
        base = "/repos/" + REPO
        if not parsed.path.startswith(base):
            raise AssertionError("unexpected repository")
        route = unquote(parsed.path[len(base):])
        if method == "GET" and route == "":
            return {"private": self.private, "default_branch": self.branch,
                    "size": 1 if self.head else 0}
        if method == "GET" and route == "/git/ref/heads/" + self.branch:
            if self.head is None:
                raise NetworkError("empty", 404)
            return {"object": {"sha": self.head}}
        if method == "GET" and route.startswith("/git/commits/"):
            return copy.deepcopy(self.commits[route.rsplit("/", 1)[1]])
        if method == "GET" and route.startswith("/contents/"):
            refs = parse_qs(parsed.query).get("ref")
            if not refs or refs[0] not in self.commits:
                raise AssertionError("Contents must be pinned to a commit")
            sha = self.files(refs[0]).get(route[len("/contents/"):])
            if sha is None:
                raise NetworkError("missing", 404)
            data = self.blobs[sha]
            return {"type": "file", "sha": sha, "size": len(data),
                    "encoding": "base64" if self.inline else "none",
                    "content": base64.b64encode(data).decode() if self.inline else ""}
        if method == "GET" and route.startswith("/git/blobs/"):
            sha = route.rsplit("/", 1)[1]
            data = self.blobs[sha]
            return {"sha": sha, "size": len(data), "encoding": "base64",
                    "content": base64.b64encode(data).decode()}
        if method == "PUT" and route == "/contents/.shiye/README.txt":
            if self.head is not None:
                raise NetworkError("already initialized", 422)
            if payload["branch"] != self.branch:
                raise AssertionError("wrong default branch")
            sha = self.put(".shiye/README.txt", base64.b64decode(payload["content"]))
            return {"content": {"sha": sha}}
        if method == "POST" and route == "/git/blobs":
            data = base64.b64decode(payload["content"], validate=True)
            sha = self.blob(data)
            return {"sha": "f" * 40 if self.bad_blob_sha else sha}
        if method == "POST" and route == "/git/trees":
            files = dict(self.trees[payload["base_tree"]])
            for entry in payload["tree"]:
                if entry.get("sha", "not-delete") is None:
                    del files[entry["path"]]
                else:
                    files[entry["path"]] = (self.blob(entry["content"].encode())
                                             if "content" in entry else entry["sha"])
            return {"sha": self.tree(files)}
        if method == "POST" and route == "/git/commits":
            return {"sha": self.commit(payload["tree"], payload["parents"])}
        if method == "PATCH" and route == "/git/refs/heads/" + self.branch:
            if payload["force"] is not False:
                raise AssertionError("force push forbidden")
            if not self.ancestor(self.head, payload["sha"]):
                raise NetworkError("non-fast-forward", 422)
            self.head = payload["sha"]
            self.history.append(self.files())
            return {"object": {"sha": self.head}}
        raise AssertionError((method, path, payload))


class Cancelled(Exception):
    pass


class ChunkedTests(unittest.TestCase):
    def setUp(self):
        guard = patch("socket.create_connection", side_effect=AssertionError("No networking in tests"))
        guard.start()
        self.addCleanup(guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="chunked-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.gh = MemoryGitHub()
        # These protocol/fault hooks are deliberately deterministic. Separate
        # performance tests exercise the default four-worker implementation.
        self.repository = ChunkedRepository(self.gh, self.root / "cache", workers=1)
        self.data = b"a" * CHUNK_SIZE + b"b" * CHUNK_SIZE + b"c" * 123

    def uploaded(self):
        return [base64.b64decode(payload["content"]) for method, path, payload in self.gh.calls
                if method == "POST" and path.endswith("/git/blobs")]

    def fetched_chunks(self):
        return [path for method, path, _ in self.gh.calls
                if method == "GET" and "/contents/" + CHUNK_PREFIX in path]

    def test_empty_repository_bootstrap_has_no_partial_notes(self):
        self.assertIsNone(self.repository.metadata(REPO))
        sha = self.repository.upload(REPO, self.data, None)
        self.assertEqual(set(self.gh.history[0]), {".shiye/README.txt"})
        self.assertIn(MANIFEST_PATH, self.gh.history[1])
        manifest = json.loads(self.gh.blobs[sha])
        self.assertEqual(manifest, manifest_for(self.data))
        self.assertEqual(self.gh.files()[MANIFEST_PATH], sha)
        self.assertEqual(self.repository.download(REPO, self.repository.metadata(REPO)), self.data)
        self.assertEqual(len(self.gh.history), 2)
        self.assertEqual(len(self.uploaded()), 3)
        self.assertFalse(any(method == "PUT" and MANIFEST_PATH in path
                             for method, path, _ in self.gh.calls))

    def test_legacy_sqlite_download_and_atomic_migration(self):
        connection = sqlite3.connect(self.root / "isolated.db")
        try:
            connection.execute("CREATE TABLE notes(body TEXT)")
            connection.execute("INSERT INTO notes VALUES ('test only')")
            connection.commit()
        finally:
            connection.close()
        data = (self.root / "isolated.db").read_bytes()
        old_sha = self.gh.put("notes.db", data)
        config = self.gh.put("ai-config.json", b"unrelated test config")
        metadata = self.repository.metadata(REPO)
        self.assertEqual(metadata["_format"], "legacy")
        self.assertEqual(metadata["sha"], old_sha)
        self.assertEqual(self.repository.download(REPO, metadata), data)
        self.assertTrue(any("/git/blobs/" + old_sha in path for _, path, _ in self.gh.calls))
        before = len(self.gh.history)
        sha = self.repository.upload(REPO, data, old_sha)
        self.assertEqual(len(self.gh.history), before + 1)
        self.assertNotIn("notes.db", self.gh.files())
        self.assertEqual(self.gh.files()["ai-config.json"], config)
        self.assertEqual(self.repository.metadata(REPO)["sha"], sha)
        self.assertEqual(ChunkedRepository(self.gh, self.root / "peer").download(
            REPO, self.repository.metadata(REPO)), data)

    def test_only_changed_chunk_bytes_uploaded_and_other_files_preserved(self):
        sha = self.repository.upload(REPO, self.data, None)
        config = self.gh.put("ai-config.json", b"config update after snapshot")
        self.gh.calls.clear()
        changed = self.data[:CHUNK_SIZE] + b"x" * CHUNK_SIZE + self.data[2 * CHUNK_SIZE:]
        new_sha = self.repository.upload(REPO, changed, sha)
        self.assertNotEqual(new_sha, sha)
        self.assertEqual(self.uploaded(), [b"x" * CHUNK_SIZE])
        self.assertEqual(self.gh.files()["ai-config.json"], config)
        tree = next(payload for method, path, payload in self.gh.calls
                    if method == "POST" and path.endswith("/git/trees"))
        self.assertEqual(len(tree["tree"]), 3)  # New chunk, obsolete chunk deletion, manifest.
        obsolete = CHUNK_PREFIX + hashlib.sha256(b"b" * CHUNK_SIZE).hexdigest() + ".bin"
        self.assertNotIn(obsolete, self.gh.files())
        peer = ChunkedRepository(self.gh, self.root / "peer")
        self.assertEqual(peer.download(REPO, peer.metadata(REPO)), changed)

    def test_prune_only_parent_manifest_chunks_preserves_history_and_unrelated_paths(self):
        sha = self.repository.upload(REPO, self.data, None)
        previous = self.repository.metadata(REPO)
        unknown = CHUNK_PREFIX + "f" * 64 + ".bin"
        unknown_sha = self.gh.put(unknown, b"unrelated chunk not in parent manifest")
        # Observe the new parent before uploading; a metadata-to-upload HEAD race
        # is intentionally rejected even when only unrelated files changed.
        self.repository.metadata(REPO)
        self.repository.upload(REPO, b"replacement snapshot", sha)
        files = self.gh.files()
        for chunk in previous["manifest"]["chunks"]:
            path = CHUNK_PREFIX + chunk["sha256"] + ".bin"
            self.assertNotIn(path, files)
            self.assertIn(path, self.gh.files(previous["head"]))
        self.assertEqual(files[unknown], unknown_sha)
        peer = ChunkedRepository(self.gh, self.root / "peer-old-head")
        self.assertEqual(peer.download(REPO, previous), self.data)

    def test_two_devices_seed_download_only_missing_chunk(self):
        sha = self.repository.upload(REPO, self.data, None)
        changed = b"z" * CHUNK_SIZE + self.data[CHUNK_SIZE:]
        self.repository.upload(REPO, changed, sha)
        peer = ChunkedRepository(self.gh, self.root / "peer")
        peer.seed(self.data)
        metadata = peer.metadata(REPO)
        self.gh.calls.clear()
        self.assertEqual(peer.download(REPO, metadata), changed)
        self.assertEqual(len(self.fetched_chunks()), 1)
        self.assertIn(hashlib.sha256(b"z" * CHUNK_SIZE).hexdigest(), self.fetched_chunks()[0])
        self.gh.calls.clear()
        self.assertEqual(peer.download(REPO, metadata), changed)
        self.assertEqual(self.gh.calls, [])

    def test_download_local_data_option(self):
        self.repository.upload(REPO, self.data, None)
        peer = ChunkedRepository(self.gh, self.root / "peer")
        metadata = peer.metadata(REPO)
        self.gh.calls.clear()
        self.assertEqual(peer.download(REPO, metadata, local_data=self.data), self.data)
        self.assertEqual(self.gh.calls, [])

    def test_unchanged_upload_has_no_data_transfer_or_new_commit(self):
        sha = self.repository.upload(REPO, self.data, None)
        head = self.gh.head
        self.gh.calls.clear()
        self.assertEqual(self.repository.upload(REPO, self.data, sha), sha)
        self.assertEqual(self.gh.head, head)
        self.assertEqual(self.uploaded(), [])
        self.assertFalse(any(method != "GET" for method, _, _ in self.gh.calls))
        self.assertEqual(self.repository.download(REPO, self.repository.metadata(REPO)), self.data)
        self.assertEqual(self.fetched_chunks(), [])

    def test_duplicate_chunks_uploaded_once_but_assembled_in_order(self):
        data = b"q" * (3 * CHUNK_SIZE)
        self.repository.upload(REPO, data, None)
        self.assertEqual(self.uploaded(), [b"q" * CHUNK_SIZE])
        peer = ChunkedRepository(self.gh, self.root / "peer")
        self.gh.calls.clear()
        self.assertEqual(peer.download(REPO, peer.metadata(REPO)), data)
        self.assertEqual(len(self.fetched_chunks()), 1)

    def test_manifest_and_chunks_encoding_none_use_git_blobs(self):
        self.repository.upload(REPO, self.data, None)
        self.gh.inline = False
        peer = ChunkedRepository(self.gh, self.root / "peer")
        self.gh.calls.clear()
        self.assertEqual(peer.download(REPO, peer.metadata(REPO)), self.data)
        self.assertEqual(sum(method == "GET" and "/git/blobs/" in path
                             for method, path, _ in self.gh.calls), 4)

    def test_all_resources_pinned_to_metadata_head_even_after_concurrent_upload(self):
        sha = self.repository.upload(REPO, self.data, None)
        peer = ChunkedRepository(self.gh, self.root / "peer")
        metadata = peer.metadata(REPO)
        self.repository.upload(REPO, b"new remote version", sha)
        self.gh.calls.clear()
        self.assertEqual(peer.download(REPO, metadata), self.data)
        self.assertTrue(all(path.endswith("?ref=" + metadata["head"])
                            for path in self.fetched_chunks()))

    def test_head_is_pinned_before_manifest_read(self):
        sha = self.repository.upload(REPO, self.data, None)
        old_head = self.gh.head
        changed = False

        def advance(method, path, payload):
            nonlocal changed
            if not changed and method == "GET" and "/contents/" + MANIFEST_PATH in path:
                changed = True
                self.gh.on_call = None
                self.repository.upload(REPO, b"other version", sha)
        self.gh.on_call = advance
        metadata = self.repository.metadata(REPO)
        self.assertEqual(metadata["head"], old_head)
        self.assertEqual(metadata["manifest"]["sha256"], hashlib.sha256(self.data).hexdigest())

    def test_expected_sha_conflict_writes_nothing(self):
        self.repository.upload(REPO, self.data, None)
        head = self.gh.head
        self.gh.calls.clear()
        with self.assertRaises(NetworkError) as raised:
            self.repository.upload(REPO, b"conflicting", "f" * 40)
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(self.gh.head, head)
        self.assertFalse(any(method != "GET" for method, _, _ in self.gh.calls))

    def test_head_race_rejects_non_fast_forward_and_keeps_previous_manifest(self):
        sha = self.repository.upload(REPO, self.data, None)
        raced_head = []

        def race(method, path, payload):
            if method == "PATCH":
                self.gh.put("ai-config.json", b"concurrent configuration")
                raced_head.append(self.gh.head)
        self.gh.on_call = race
        with self.assertRaises(NetworkError) as raised:
            self.repository.upload(REPO, b"new candidate", sha)
        self.assertEqual(raised.exception.status, 422)
        self.assertEqual(self.gh.head, raced_head[0])
        self.assertEqual(self.gh.files()[MANIFEST_PATH], sha)
        self.assertEqual(self.repository.download(REPO, self.repository.metadata(REPO)), self.data)

    def test_cancel_after_blob_before_tree_or_commit_leaves_old_head(self):
        sha = self.repository.upload(REPO, self.data, None)
        head = self.gh.head
        self.gh.calls.clear()

        def cancel(method, path, payload):
            if method == "POST" and path.endswith("/git/blobs"):
                self.gh.cancelled = True
        self.gh.on_call = cancel
        with self.assertRaises(Cancelled):
            self.repository.upload(REPO, b"new snapshot", sha)
        self.assertEqual(self.gh.head, head)
        self.assertEqual(self.gh.files()[MANIFEST_PATH], sha)
        self.assertFalse(any(path.endswith("/git/commits") for _, path, _ in self.gh.calls))

    def test_cancel_after_commit_before_ref_update_leaves_old_head(self):
        sha = self.repository.upload(REPO, self.data, None)
        head = self.gh.head
        self.gh.calls.clear()

        def cancel(method, path, payload):
            if method == "POST" and path.endswith("/git/commits"):
                self.gh.cancelled = True
        self.gh.on_call = cancel
        with self.assertRaises(Cancelled):
            self.repository.upload(REPO, b"new snapshot", sha)
        self.assertEqual(self.gh.head, head)
        self.assertEqual(self.gh.files()[MANIFEST_PATH], sha)
        self.assertFalse(any(method == "PATCH" for method, _, _ in self.gh.calls))

    def test_preexisting_cancel_prevents_network_and_cache_writes(self):
        self.gh.cancelled = True
        for operation in (lambda: self.repository.seed(self.data),
                          lambda: self.repository.metadata(REPO),
                          lambda: self.repository.upload(REPO, self.data, None)):
            with self.assertRaises(Cancelled):
                operation()
        self.assertEqual(self.gh.calls, [])
        self.assertFalse((self.root / "cache").exists())

    def test_cancel_before_atomic_cache_replace_cleans_temporary(self):
        self.repository.upload(REPO, self.data, None)
        peer = ChunkedRepository(self.gh, self.root / "peer", workers=1)
        metadata = peer.metadata(REPO)
        original = peer._check
        writes = 0

        def cancel():
            nonlocal writes
            writes += 1
            # Inject cancellation exactly before the atomic cache publication.
            if any((self.root / "peer").glob("*/.chunk-*")):
                raise Cancelled()
            original()
        peer._check = cancel
        with self.assertRaises(Cancelled):
            peer.download(REPO, metadata)
        self.assertGreater(writes, 0)
        self.assertEqual(list((self.root / "peer").glob("*/.chunk-*")), [])
        self.assertEqual(list((self.root / "peer").glob("*/*.bin")), [])

    def test_malformed_manifest_closed_schema_types_hashes_and_order_sizes(self):
        good = manifest_for(self.data)
        cases = []
        for field, value in (("format_version", True), ("format_version", 2),
                             ("chunk_size", True), ("chunk_size", CHUNK_SIZE + 1),
                             ("size", True), ("size", -1), ("size", MAX_DATABASE_BYTES + 1),
                             ("size", float(len(self.data))), ("sha256", "A" * 64),
                             ("sha256", "../" + "a" * 61), ("chunks", {})):
            cases.append({**good, field: value})
        cases += [{**good, "path": "../../outside"},
                  {key: value for key, value in good.items() if key != "size"},
                  {**good, "chunks": good["chunks"][:-1]}]
        for field, value in (("size", True), ("size", CHUNK_SIZE - 1),
                             ("sha256", "g" * 64), ("path", "../notes.db")):
            value_manifest = copy.deepcopy(good)
            value_manifest["chunks"][0][field] = value
            cases.append(value_manifest)
        reordered_sizes = copy.deepcopy(good)
        reordered_sizes["chunks"].reverse()
        cases.append(reordered_sizes)
        for value in cases:
            with self.subTest(value=value):
                self.gh.publish_manifest(value)
                with self.assertRaises(ValueError):
                    self.repository.metadata(REPO)

    def test_manifest_size_duplicate_keys_and_invalid_json_rejected_without_legacy_fallback(self):
        self.gh.put("notes.db", b"must not fall back")
        for raw in (b"{" + b" " * MAX_MANIFEST_BYTES,
                    b'{"format_version":1,"format_version":1}',
                    b"[]", b"null", b"{bad json", b"\xff", b"[" * 1500):
            with self.subTest(raw=raw[:60]):
                self.gh.publish_manifest(raw)
                self.gh.calls.clear()
                with self.assertRaises(ValueError):
                    self.repository.metadata(REPO)
                self.assertFalse(any("/contents/notes.db" in path for _, path, _ in self.gh.calls))

    def test_manifest_capacity_accepts_snapshot_safety_limit_and_rejects_more(self):
        count = MAX_DATABASE_BYTES // CHUNK_SIZE
        value = {"format_version": 1, "chunk_size": CHUNK_SIZE, "size": MAX_DATABASE_BYTES,
                 "sha256": "a" * 64, "chunks": [{"sha256": "b" * 64, "size": CHUNK_SIZE}] * count}
        self.gh.publish_manifest(value)
        self.assertEqual(self.repository.metadata(REPO)["size"], MAX_DATABASE_BYTES)
        value["size"] += 1
        self.gh.publish_manifest(value)
        with self.assertRaises(ValueError):
            self.repository.metadata(REPO)

    def test_full_database_checksum_and_reordered_equal_size_chunks_rejected(self):
        self.repository.upload(REPO, self.data, None)
        for reorder in (False, True):
            value = manifest_for(self.data)
            if reorder:
                value["chunks"][0], value["chunks"][1] = value["chunks"][1], value["chunks"][0]
            else:
                value["sha256"] = "0" * 64
            self.gh.publish_manifest(value)
            with self.assertRaises(ValueError):
                self.repository.download(REPO, self.repository.metadata(REPO))

    def test_missing_or_hash_mismatched_chunk_fails(self):
        self.repository.upload(REPO, self.data, None)
        digest = hashlib.sha256(self.data[:CHUNK_SIZE]).hexdigest()
        path = CHUNK_PREFIX + digest + ".bin"
        self.gh.remove(path)
        peer = ChunkedRepository(self.gh, self.root / "peer")
        with self.assertRaisesRegex(ValueError, "缺少"):
            peer.download(REPO, peer.metadata(REPO))
        self.gh.put(path, b"wrong content under valid hash name")
        with self.assertRaisesRegex(ValueError, "分片校验"):
            peer.download(REPO, peer.metadata(REPO))

    def test_corrupt_cache_is_removed_then_fetched_and_repaired(self):
        self.repository.upload(REPO, self.data, None)
        metadata = self.repository.metadata(REPO)
        digest = metadata["manifest"]["chunks"][0]["sha256"]
        path = self.repository._cache_path(REPO, digest)
        path.write_bytes(b"corrupt cached bytes")
        self.gh.calls.clear()
        self.assertEqual(self.repository.download(REPO, metadata), self.data)
        self.assertEqual(len(self.fetched_chunks()), 1)
        self.assertEqual(path.read_bytes(), self.data[:CHUNK_SIZE])

    def test_bad_remote_blob_sha_does_not_publish(self):
        self.gh.put("notes.db", b"legacy")
        metadata = self.repository.metadata(REPO)
        head = self.gh.head
        self.gh.bad_blob_sha = True
        with self.assertRaisesRegex(ValueError, "Blob"):
            self.repository.upload(REPO, self.data, metadata["sha"])
        self.assertEqual(self.gh.head, head)
        self.assertNotIn(MANIFEST_PATH, self.gh.files())

    def test_remote_base64_content_and_blob_sha_verified(self):
        self.repository.upload(REPO, self.data, None)
        metadata = self.repository.metadata(REPO)
        original = self.gh.call
        for invalid in ("%", base64.b64encode(b"wrong bytes").decode()):
            def bad_contents(method, path, payload=None):
                value = original(method, path, payload)
                if method == "GET" and "/contents/" + CHUNK_PREFIX in path:
                    value["content"] = invalid
                return value
            self.gh.call = bad_contents
            with self.assertRaises(ValueError):
                ChunkedRepository(self.gh, self.root / "peer").download(REPO, metadata)

    def test_public_repository_upload_and_bootstrap_never_publish(self):
        self.gh.private = False
        with self.assertRaises(ValueError):
            self.repository.upload(REPO, self.data, None)
        self.assertIsNone(self.gh.head)
        self.assertFalse(any(method != "GET" for method, _, _ in self.gh.calls))

    def test_oversize_database_rejected_before_network(self):
        with patch("shiye.chunked.MAX_DATABASE_BYTES", 1024):
            oversized = b"x" * 1025
            with self.assertRaises(ValueError):
                self.repository.upload(REPO, oversized, None)
            with self.assertRaises(ValueError):
                self.repository.seed(oversized)
        self.assertEqual(self.gh.calls, [])

    def test_untrusted_paths_and_cross_repository_metadata_rejected(self):
        self.repository.upload(REPO, self.data, None)
        metadata = self.repository.metadata(REPO)
        with self.assertRaises(ValueError):
            self.repository.download("other/notes", metadata)
        with self.assertRaises(ValueError):
            self.repository._cache_path(REPO, "../../outside")
        with self.assertRaises(ValueError):
            self.repository.metadata("../outside")
        self.assertNotEqual(self.repository._cache_path(REPO, "a" * 64),
                            self.repository._cache_path("other/notes", "a" * 64))

    def test_metadata_parent_reused_for_upload_without_repeated_reads(self):
        sha = self.repository.upload(REPO, self.data, None)
        reader = ChunkedRepository(self.gh, self.root / "reader", workers=1)
        self.gh.calls.clear()
        self.assertEqual(reader.metadata(REPO)["sha"], sha)
        changed = b"one small changed snapshot"
        reader.upload(REPO, changed, sha)
        gets = [path for method, path, _ in self.gh.calls if method == "GET"]
        self.assertEqual(len(gets), 4)  # repo, default ref, commit, inline manifest.
        self.assertEqual(gets.count("/repos/" + REPO), 1)
        self.assertFalse(any("/contents/notes.db" in path for path in gets))

    def test_known_unchanged_manifest_returns_without_any_upload_requests(self):
        sha = self.repository.upload(REPO, self.data, None)
        self.repository.metadata(REPO)
        self.gh.calls.clear()
        self.assertEqual(self.repository.upload(REPO, self.data, sha), sha)
        self.assertEqual(self.gh.calls, [])

    def test_cached_metadata_head_race_rejected_even_for_unrelated_commit(self):
        sha = self.repository.upload(REPO, self.data, None)
        self.repository.metadata(REPO)
        config_sha = self.gh.put("ai-config.json", b"concurrent config")
        raced_head = self.gh.head
        self.gh.calls.clear()
        with self.assertRaises(NetworkError) as raised:
            self.repository.upload(REPO, b"new candidate", sha)
        self.assertEqual(raised.exception.status, 422)
        self.assertEqual(self.gh.head, raced_head)
        self.assertEqual(self.gh.files()[MANIFEST_PATH], sha)
        self.assertEqual(self.gh.files()["ai-config.json"], config_sha)
        self.assertFalse(any(method == "GET" for method, _, _ in self.gh.calls))

    def test_manifest_authoritative_does_not_probe_or_delete_recreated_legacy(self):
        sha = self.repository.upload(REPO, self.data, None)
        legacy_sha = self.gh.put("notes.db", b"unsupported old client version")
        metadata = self.repository.metadata(REPO)
        self.assertEqual(metadata["sha"], sha)
        self.gh.calls.clear()
        self.assertEqual(self.repository.upload(REPO, self.data, sha), sha)
        self.assertEqual(self.gh.calls, [])
        self.repository.upload(REPO, b"changed modern snapshot", sha)
        self.assertEqual(self.gh.files()["notes.db"], legacy_sha)
        self.assertFalse(any("/contents/notes.db" in path for _, path, _ in self.gh.calls))

    def test_caller_cannot_mutate_cached_metadata_or_checkpoint(self):
        sha = self.repository.upload(REPO, self.data, None)
        metadata = self.repository.metadata(REPO)
        metadata["manifest"]["chunks"].clear()
        metadata["sha"] = "f" * 40
        checkpoint = self.repository.export_checkpoint()
        checkpoint["raw"] = "bad"
        self.gh.calls.clear()
        self.assertEqual(self.repository.upload(REPO, self.data, sha), sha)
        self.assertEqual(self.gh.calls, [])

    def test_checkpoint_fresh_head_verification_and_repo_validation(self):
        sha = self.repository.upload(REPO, self.data, None)
        checkpoint = self.repository.export_checkpoint()
        reader = ChunkedRepository(self.gh, self.root / "checkpoint", workers=1)
        self.assertTrue(reader.load_checkpoint(checkpoint))
        checkpoint["raw"] = "mutated caller object"
        self.gh.calls.clear()
        self.assertEqual(reader.metadata(REPO)["sha"], sha)
        self.assertEqual([path for _, path, _ in self.gh.calls], [
            "/repos/" + REPO,
            "/repos/" + REPO + "/git/ref/heads/notes%2Fcustom-default"])
        self.gh.put("ai-config.json", b"later head")
        self.gh.calls.clear()
        latest = reader.metadata(REPO)
        self.assertEqual(latest["head"], self.gh.head)
        self.assertEqual(len(self.gh.calls), 4)
        self.gh.private = False
        self.gh.calls.clear()
        with self.assertRaises(ValueError):
            reader.metadata(REPO)
        self.assertEqual(len(self.gh.calls), 1)

    def test_checkpoint_tracks_current_default_branch_not_previous_branch(self):
        sha = self.repository.upload(REPO, self.data, None)
        checkpoint = self.repository.export_checkpoint()
        reader = ChunkedRepository(self.gh, self.root / "changed-branch", workers=1)
        self.assertTrue(reader.load_checkpoint(checkpoint))
        self.gh.branch = "new/default"
        self.gh.calls.clear()
        metadata = reader.metadata(REPO)
        self.assertEqual(metadata["sha"], sha)
        self.assertEqual(metadata["branch"], "new/default")
        self.assertEqual(len(self.gh.calls), 4)
        self.assertIn("/git/ref/heads/new%2Fdefault", self.gh.calls[1][1])
        self.assertEqual(reader.export_checkpoint()["branch"], "new/default")

    def test_checkpoint_verified_repo_hook_skips_only_repo_read(self):
        self.repository.upload(REPO, self.data, None)
        checkpoint = self.repository.export_checkpoint()
        reader = ChunkedRepository(self.gh, self.root / "checkpoint", workers=1)
        self.assertTrue(reader.load_checkpoint(checkpoint))
        self.gh._repo_info_by_repo = {REPO.casefold(): self.gh.call("GET", "/repos/" + REPO)}
        self.gh.calls.clear()
        self.assertEqual(reader.metadata(REPO)["head"], self.gh.head)
        self.assertEqual(len(self.gh.calls), 1)
        self.assertIn("/git/ref/heads/", self.gh.calls[0][1])
        self.gh._repo_info_by_repo = {"other/notes": {"private": True}}
        self.gh.calls.clear()
        reader.metadata(REPO)
        self.assertEqual(len(self.gh.calls), 2)

    def test_checkpoint_invalid_raw_schema_hash_and_identifiers_ignored(self):
        self.repository.upload(REPO, self.data, None)
        checkpoint = self.repository.export_checkpoint()
        for field, invalid in (("head", "bad"), ("tree", "../bad"), ("sha", "f" * 40),
                               ("repo", "../bad"), ("branch", ""), ("raw", "{}")):
            with self.subTest(field=field):
                reader = ChunkedRepository(self.gh, self.root / "checkpoint", workers=1)
                self.assertFalse(reader.load_checkpoint({**checkpoint, field: invalid}))
                self.assertIsNone(reader.export_checkpoint())
        raw = json.dumps({**manifest_for(self.data), "format_version": 2})
        self.assertFalse(self.repository.load_checkpoint({**checkpoint, "raw": raw,
                                                        "sha": blob_sha(raw.encode())}))

    def test_failed_or_cancelled_publication_does_not_checkpoint_candidate(self):
        sha = self.repository.upload(REPO, self.data, None)
        checkpoint = self.repository.export_checkpoint()
        self.repository.metadata(REPO)
        self.gh.bad_blob_sha = True
        with self.assertRaises(ValueError):
            self.repository.upload(REPO, b"failed candidate", sha)
        self.assertEqual(self.repository.export_checkpoint(), checkpoint)
        self.gh.bad_blob_sha = False

        def cancel(method, path, payload):
            if method == "PATCH":
                self.gh.cancelled = True
        self.gh.on_call = cancel
        with self.assertRaises(Cancelled):
            self.repository.upload(REPO, b"cancelled receipt candidate", sha)
        self.assertNotEqual(self.gh.head, checkpoint["head"])
        self.assertEqual(self.repository.export_checkpoint(), checkpoint)

    def test_workers_validation(self):
        for workers in (0, 5, True, 1.5, "4"):
            with self.assertRaises(ValueError):
                ChunkedRepository(self.gh, self.root / "cache", workers=workers)

    def test_empty_snapshot_is_well_defined_and_has_no_chunks(self):
        self.repository.upload(REPO, b"", None)
        self.assertEqual(self.uploaded(), [])
        peer = ChunkedRepository(self.gh, self.root / "peer")
        self.assertEqual(peer.download(REPO, peer.metadata(REPO)), b"")


if __name__ == "__main__":
    unittest.main()
