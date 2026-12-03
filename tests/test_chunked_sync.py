"""Real Sync/GitHub transport composition over an in-memory Git graph, no network."""
from pathlib import Path
import copy
import tempfile
import unittest
from urllib.parse import unquote, urlsplit

from shiye.chunked import CHUNK_PREFIX, MANIFEST_PATH
from shiye.config import Settings
from shiye.store import Store
from shiye.sync import GitHub, Sync
from tests.test_chunked import MemoryGitHub, REPO

ROOT = Path(__file__).resolve().parents[1]


class Transport:
    def __init__(self, memory): self.memory = memory
    def request(self, method, url, headers=None, payload=None, timeout=60):
        parsed = urlsplit(url)
        path = parsed.path + ('?' + parsed.query if parsed.query else '')
        if '/contents/ai-config.json' in path:
            from shiye.network import NetworkError
            raise NetworkError('No AI config', 404)
        return self.memory.call(method, path, payload)


class ChunkedSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / '.agent-artifacts')
        self.root = Path(self.temp.name)
        self.remote = MemoryGitHub()
        self.transport = Transport(self.remote)
        self.store, self.settings, self.sync = self.device('work')
    def tearDown(self): self.temp.cleanup()
    def device(self, name):
        root = self.root / name
        store, settings = Store(root), Settings(root)
        settings.update(repo=REPO, sync_ai_config=False)
        settings.set_secret('github_token', 'fake-only')
        sync = Sync(store, settings, lambda token: GitHub(token, self.transport))
        return store, settings, sync
    def test_real_composition_upload_download_edit_and_clean_gate(self):
        note = self.store.save('原笔记', '内容' * 170000)
        self.assertTrue(self.sync.has_pending_changes())
        self.assertEqual(self.sync.run()['status'], 'success')
        self.assertIn(MANIFEST_PATH, self.remote.files())
        self.assertNotIn('notes.db', self.remote.files())
        self.assertFalse(self.sync.has_pending_changes())
        peer, _, other_sync = self.device('home')
        self.assertEqual(other_sync.run()['status'], 'success')
        self.assertEqual(peer.digest(), self.store.digest())
        peer.save('修改标题', note['body'], note_id=note['id'], expected=note['updated_at'])
        self.remote.calls.clear()
        self.assertEqual(other_sync.run()['status'], 'success')
        posted = [call for call in self.remote.calls if call[0] == 'POST' and call[1].endswith('/git/blobs')]
        self.assertGreaterEqual(len(posted), 1)
        self.assertEqual(self.sync.run()['status'], 'success')
        self.assertEqual(peer.digest(), self.store.digest())
        self.assertFalse(self.sync.has_pending_changes())
    def test_legacy_snapshot_migrates_on_first_local_edit(self):
        self.store.save('旧库', '旧格式已有笔记')
        self.remote.put('notes.db', self.store.snapshot())
        peer, _, sync = self.device('new')
        self.assertEqual(sync.run()['status'], 'success')
        self.assertEqual(peer.digest(), self.store.digest())
        note = peer.list()[0]
        peer.save('新标题', note['body'], note_id=note['id'], expected=note['updated_at'])
        self.assertEqual(sync.run()['status'], 'success')
        self.assertIn(MANIFEST_PATH, self.remote.files())
        self.assertNotIn('notes.db', self.remote.files())
    def test_cancel_after_ref_update_recovers_on_new_instance_without_conflict(self):
        self.store.save('首次上传', '正文')
        def cancel_after_publish(method, path, payload):
            if method == 'PATCH':
                # Protocol hook cancels on return: commit is published then response rejected.
                self.sync.cancel()
        self.remote.on_call = cancel_after_publish
        self.assertEqual(self.sync.run()['status'], 'cancelled')
        self.assertTrue((self.store.root / 'pending-sync.json').exists())
        self.assertIn(MANIFEST_PATH, self.remote.files())
        self.remote.on_call = None
        recovered = Sync(self.store, self.settings, lambda token: GitHub(token, self.transport))
        self.assertEqual(recovered.run()['status'], 'success')
        self.assertFalse(recovered.has_pending_changes())
        self.assertFalse((self.store.root / 'pending-sync.json').exists())


if __name__ == '__main__': unittest.main()
