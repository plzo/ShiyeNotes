"""Background snapshots and no-change round-trip budget, no real GitHub traffic."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shiye.config import Settings
from shiye.store import Store
from shiye.sync import GitHub, Sync
from tests.test_chunked import MemoryGitHub, REPO
from tests.test_chunked_sync import Transport

ROOT = Path(__file__).resolve().parents[1]


class BackgroundSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / '.agent-artifacts')
        self.root = Path(self.temp.name)
        self.remote = MemoryGitHub()
        self.transport = Transport(self.remote)
        self.store, self.settings, self.sync = self.device('office')
    def tearDown(self): self.temp.cleanup()
    def device(self, name):
        root = self.root / name
        store, settings = Store(root), Settings(root)
        settings.update(repo=REPO, sync_ai_config=False)
        settings.set_secret('github_token', 'fake')
        return store, settings, Sync(store, settings, lambda token: GitHub(token, self.transport))
    def baseline(self):
        note = self.store.save('共同笔记', '旧正文')
        self.assertEqual(self.sync.run(background=True)['status'], 'success')
        peer, _, sync = self.device('home')
        self.assertEqual(sync.run(background=True)['status'], 'success')
        return note, peer, sync
    def test_nochange_after_restart_uses_two_small_requests_and_no_editor_data_rewrite(self):
        self.store.save('少量笔记', '测试')
        self.sync.run(background=True)
        # Second run establishes the checked config HEAD. Further runs, including restart,
        # reuse only a fully validated manifest checkpoint, never the old head blindly.
        self.sync.run(background=True)
        reopened = Sync(self.store, self.settings, lambda token: GitHub(token, self.transport))
        self.remote.calls.clear()
        fingerprint = self.store.path.stat().st_mtime_ns
        with patch.object(self.store, 'replace', side_effect=AssertionError('No rewrite on noop')), \
                patch.object(self.store, 'snapshot', side_effect=AssertionError('No full read on unchanged restart')), \
                patch.object(self.store, 'digest', side_effect=AssertionError('No hash on unchanged restart')):
            result = reopened.run(background=True)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(len(self.remote.calls), 2, self.remote.calls)
        self.assertTrue(all(call[0] == 'GET' for call in self.remote.calls))
        self.assertEqual(self.store.path.stat().st_mtime_ns, fingerprint)
        self.assertFalse(reopened.has_pending_changes())
    def test_local_save_during_download_is_merged_not_overwritten(self):
        note, peer, other = self.baseline()
        peer.save('远端新笔记', '从家里添加')
        other.run(background=True)
        fired = []
        def edit(method, path, payload):
            if '/contents/.shiye/chunks/' in path and not fired:
                fired.append(True)
                self.store.save('本地同步期间新建', '不能丢失')
        self.remote.on_call = edit
        result = self.sync.run(background=True)
        self.remote.on_call = None
        self.assertEqual(result['status'], 'success')
        self.assertTrue(fired)
        self.assertTrue(self.store.list(query='本地同步期间新建'))
        self.assertTrue(self.store.list(query='远端新笔记'))
        self.assertTrue(result['local_changes_pending'])
        self.assertEqual(self.sync.run(background=True)['status'], 'success')
        self.assertFalse(self.sync.has_pending_changes())
    def test_same_note_changes_preserve_both_with_conflict_copy(self):
        note, peer, other = self.baseline()
        peer.save('远端改标题', '远端新正文', note_id=note['id'], expected=note['updated_at'])
        other.run(background=True)
        self.store.save('本地改标题', '本地新正文', note_id=note['id'], expected=note['updated_at'])
        result = self.sync.run(background=True)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(result['merge_conflicts'], 1)
        self.assertEqual(self.store.get(note['id'])['body'], '本地新正文')
        copies = self.store.list(query='远端新正文')
        self.assertEqual(len(copies), 1)
        self.assertIn('同步冲突副本', copies[0]['title'])
    def test_unsaved_editor_id_survives_remote_edit_with_expected_token_intact(self):
        note, peer, other = self.baseline()
        peer.save('远端修改', '远端正文', note_id=note['id'], expected=note['updated_at'])
        other.run(background=True)
        self.sync.protected_ids = frozenset({note['id']})
        result = self.sync.run(background=True)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(self.store.get(note['id'])['updated_at'], note['updated_at'])
        self.store.save('草稿保存', '用户未保存草稿', note_id=note['id'], expected=note['updated_at'])
        self.assertTrue(self.store.list(query='远端正文'))
    def test_upload_does_not_include_edit_after_network_begins(self):
        note, _, _ = self.baseline()
        self.store.save('上传前保存', '第一轮内容')
        fired = []
        def edit(method, path, payload):
            if method == 'GET' and not fired:
                fired.append(True)
                self.store.save('下一轮保存', '应只在下轮上传')
        self.remote.on_call = edit
        result = self.sync.run(background=True)
        self.remote.on_call = None
        self.assertEqual(result['status'], 'success')
        check, _, other = self.device('check')
        other.run(background=True)
        self.assertTrue(check.list(query='上传前保存'))
        self.assertFalse(check.list(query='下一轮保存'))
        self.assertTrue(result['local_changes_pending'])
        self.sync.run(background=True)
        other.run(background=True)
        self.assertTrue(check.list(query='下一轮保存'))


if __name__ == '__main__': unittest.main()
