"""Offline simulated RTT/request-count and bounded-daemon concurrency checks."""
from __future__ import annotations

import subprocess
import sys
import threading
import time
import unittest

from shiye.chunked import CHUNK_PREFIX, CHUNK_SIZE, MANIFEST_PATH, ChunkedRepository
from tests import test_chunked as protocol
from tests.test_chunked import (ARTIFACTS, REPO, Cancelled, MemoryGitHub, manifest_for)


class DelayedGitHub(MemoryGitHub):
    """Delay outside the Git graph lock, just as independent HTTP requests wait."""
    def __init__(self, delay=0.1):
        super().__init__()
        self.delay = delay
        self.count_lock = threading.Lock()
        self.active = self.maximum = 0
        self.before_request = None
        self.worker_daemons = []

    def call(self, method, path, payload=None):
        independent = ((method == "POST" and path.endswith("/git/blobs"))
                       or (method == "GET" and "/contents/" + CHUNK_PREFIX in path))
        if independent:
            with self.count_lock:
                self.active += 1
                self.maximum = max(self.maximum, self.active)
                self.worker_daemons.append(threading.current_thread().daemon)
        try:
            if self.before_request:
                self.before_request(method, path, payload)
            threading.Event().wait(self.delay)
            return super().call(method, path, payload)
        finally:
            if independent:
                with self.count_lock:
                    self.active -= 1


def populate(gh, data):
    """Seed a complete fixed HEAD without contributing timed API requests."""
    manifest = manifest_for(data)
    for index, chunk in enumerate(manifest["chunks"]):
        gh.put(CHUNK_PREFIX + chunk["sha256"] + ".bin",
               data[index * CHUNK_SIZE:(index + 1) * CHUNK_SIZE])
    return gh.publish_manifest(manifest)


class ChunkedPerformanceTests(unittest.TestCase):
    # Reuse only fixture management, not the protocol test cases themselves.
    setUp = protocol.ChunkedTests.setUp

    def test_small_upload_100ms_rtt_has_four_reads_and_four_writes(self):
        gh = DelayedGitHub()
        data = b"small existing database"
        sha = populate(gh, data)
        reader = ChunkedRepository(gh, self.root / "timed")
        start = time.monotonic()
        metadata = reader.metadata(REPO)
        self.assertEqual(metadata["sha"], sha)
        reader.upload(REPO, b"small edited database", sha)
        elapsed = time.monotonic() - start
        self.assertEqual(len(gh.calls), 8)
        self.assertEqual(sum(method == "GET" for method, _, _ in gh.calls), 4)
        self.assertEqual(sum(path == "/repos/" + REPO for _, path, _ in gh.calls), 1)
        self.assertFalse(any("/contents/notes.db" in path for _, path, _ in gh.calls))
        # No speed ratio assertion: fake 100 ms RTT is not real GitHub latency.
        self.assertGreaterEqual(elapsed, 0.7)

    def test_small_unchanged_100ms_rtt_has_four_reads_no_upload_requests(self):
        gh = DelayedGitHub()
        data = b"unchanged small database"
        sha = populate(gh, data)
        reader = ChunkedRepository(gh, self.root / "timed")
        start = time.monotonic()
        reader.metadata(REPO)
        self.assertEqual(reader.upload(REPO, data, sha), sha)
        elapsed = time.monotonic() - start
        self.assertEqual(len(gh.calls), 4)
        self.assertTrue(all(method == "GET" for method, _, _ in gh.calls))
        self.assertGreaterEqual(elapsed, 0.35)

    def test_checkpoint_noop_100ms_rtt_has_fresh_repo_and_ref_only(self):
        gh = DelayedGitHub()
        data = b"same small database next run"
        sha = populate(gh, data)
        reader = ChunkedRepository(gh, self.root / "first")
        reader.metadata(REPO)
        checkpoint = reader.export_checkpoint()
        next_run = ChunkedRepository(gh, self.root / "second")
        self.assertTrue(next_run.load_checkpoint(checkpoint))
        gh.calls.clear()
        # Simulate the host's current-run verify_repo hook, including its RTT.
        start = time.monotonic()
        gh._repo_info_by_repo = {REPO.casefold(): gh.call("GET", "/repos/" + REPO)}
        metadata = next_run.metadata(REPO)
        self.assertEqual(metadata["head"], gh.head)
        self.assertEqual(next_run.upload(REPO, data, sha), sha)
        elapsed = time.monotonic() - start
        self.assertEqual(len(gh.calls), 2)
        self.assertEqual(gh.calls[0][1], "/repos/" + REPO)
        self.assertIn("/git/ref/heads/", gh.calls[1][1])
        self.assertGreaterEqual(elapsed, 0.18)

    def test_ten_blocks_upload_download_maximum_four_workers_and_order(self):
        gh = DelayedGitHub()
        gh.put("unrelated.txt", b"keep")
        data = b"".join(bytes([index]) * CHUNK_SIZE for index in range(10))
        repository = ChunkedRepository(gh, self.root / "parallel-upload")
        repository.metadata(REPO)
        gh.calls.clear()
        repository.upload(REPO, data, None)
        self.assertEqual(gh.maximum, 4)
        self.assertTrue(all(gh.worker_daemons))
        self.assertEqual(sum(method == "POST" and path.endswith("/git/blobs")
                             for method, path, _ in gh.calls), 10)
        self.assertEqual(sum(method == "PATCH" for method, _, _ in gh.calls), 1)
        gh.maximum = 0
        gh.worker_daemons.clear()
        peer = ChunkedRepository(gh, self.root / "parallel-download")
        metadata = peer.metadata(REPO)
        gh.calls.clear()
        self.assertEqual(peer.download(REPO, metadata), data)
        self.assertEqual(gh.maximum, 4)
        self.assertTrue(all(gh.worker_daemons))
        self.assertEqual(sum("/contents/" + CHUNK_PREFIX in path
                             for _, path, _ in gh.calls), 10)
        self.assertTrue(all(path.endswith("?ref=" + metadata["head"])
                            for _, path, _ in gh.calls))
        self.assertEqual(list((self.root / "parallel-download").glob("*/.chunk-*")), [])

    def test_cancel_blocked_upload_returns_without_join_or_publish(self):
        gh = DelayedGitHub(delay=0)
        gh.put("notes.db", b"legacy")
        repository = ChunkedRepository(gh, self.root / "blocked")
        metadata = repository.metadata(REPO)
        old_head = gh.head
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        errors = []

        def block(method, path, payload):
            if method == "POST" and path.endswith("/git/blobs"):
                started.set()
                release.wait()
        gh.before_request = block

        def upload():
            try:
                repository.upload(REPO, b"new snapshot", metadata["sha"])
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()
        coordinator = threading.Thread(target=upload, daemon=True)
        coordinator.start()
        try:
            self.assertTrue(started.wait(2))
            gh.cancelled = True
            self.assertTrue(finished.wait(0.5), "cancel must not join a blocked HTTP request")
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], Cancelled)
            self.assertTrue(all(gh.worker_daemons))
            self.assertEqual(gh.head, old_head)
        finally:
            release.set()
            coordinator.join(2)
        # Drain only in the test so fixture deletion does not race cache cleanup.
        deadline = time.monotonic() + 2
        while gh.active and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        self.assertEqual(gh.active, 0)
        self.assertFalse(any(method in ("POST", "PATCH") and not path.endswith("/git/blobs")
                             for method, path, _ in gh.calls))
        self.assertNotIn(MANIFEST_PATH, gh.files())

    def test_cancel_blocked_download_returns_without_join_or_assembly(self):
        gh = DelayedGitHub(delay=0)
        data = b"a" * CHUNK_SIZE + b"b" * CHUNK_SIZE
        populate(gh, data)
        peer = ChunkedRepository(gh, self.root / "download-cancel")
        metadata = peer.metadata(REPO)
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        errors, results = [], []

        def block(method, path, payload):
            if method == "GET" and "/contents/" + CHUNK_PREFIX in path:
                started.set()
                release.wait()
        gh.before_request = block

        def download():
            try:
                results.append(peer.download(REPO, metadata))
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()
        coordinator = threading.Thread(target=download, daemon=True)
        coordinator.start()
        try:
            self.assertTrue(started.wait(2))
            gh.cancelled = True
            self.assertTrue(finished.wait(0.5))
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], Cancelled)
            self.assertEqual(results, [])
        finally:
            release.set()
            coordinator.join(2)
        deadline = time.monotonic() + 2
        while gh.active and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        self.assertEqual(gh.active, 0)
        self.assertEqual(list((self.root / "download-cancel").glob("*/*.bin")), [])

    def test_error_does_not_wait_for_other_blocked_worker_or_publish(self):
        gh = DelayedGitHub(delay=0)
        gh.put("notes.db", b"legacy")
        repository = ChunkedRepository(gh, self.root / "error")
        metadata = repository.metadata(REPO)
        old_head = gh.head
        blocked, release, finished = threading.Event(), threading.Event(), threading.Event()
        errors = []
        first_content = None

        def fail_or_block(method, path, payload):
            nonlocal first_content
            if method != "POST" or not path.endswith("/git/blobs"):
                return
            with gh.count_lock:
                if first_content is None:
                    first_content = payload["content"]
                first = first_content == payload["content"]
            if first:
                blocked.set()
                release.wait()
            else:
                raise ValueError("simulated blob failure")
        gh.before_request = fail_or_block

        def upload():
            try:
                repository.upload(REPO, b"a" * CHUNK_SIZE + b"b" * CHUNK_SIZE,
                                  metadata["sha"])
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()
        coordinator = threading.Thread(target=upload, daemon=True)
        coordinator.start()
        try:
            self.assertTrue(blocked.wait(2))
            self.assertTrue(finished.wait(0.5))
            self.assertEqual(str(errors[0]), "simulated blob failure")
            self.assertEqual(gh.head, old_head)
        finally:
            release.set()
            coordinator.join(2)
        deadline = time.monotonic() + 2
        while gh.active and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        self.assertEqual(gh.active, 0)
        self.assertFalse(any(path.endswith(("/git/trees", "/git/commits")) or method == "PATCH"
                             for method, path, _ in gh.calls))

    def test_blocked_daemon_request_does_not_delay_process_exit(self):
        script = '''
import sys, threading
from pathlib import Path
from shiye.chunked import ChunkedRepository
from tests.test_chunked import MemoryGitHub, REPO, Cancelled

gh = MemoryGitHub()
gh.put("notes.db", b"legacy")
repository = ChunkedRepository(gh, Path(sys.argv[1]))
metadata = repository.metadata(REPO)
original = gh.call
blocked = threading.Event()
def call(method, path, payload=None):
    if method == "POST" and path.endswith("/git/blobs"):
        blocked.set()
        threading.Event().wait()
    return original(method, path, payload)
gh.call = call
def cancel():
    blocked.wait()
    gh.cancelled = True
threading.Thread(target=cancel, daemon=True).start()
try:
    repository.upload(REPO, b"new snapshot", metadata["sha"])
except Cancelled:
    pass
else:
    raise AssertionError("cancellation not propagated")
'''
        result = subprocess.run([sys.executable, "-B", "-c", script,
                                 str(self.root / "child")], cwd=ARTIFACTS.parent,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
