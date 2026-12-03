"""No-op and summary browsing should avoid unnecessary histories, AI and large allocations."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shiye.store import Store, StaleNoteError

ROOT = Path(__file__).resolve().parents[1]


class StoreEfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / '.agent-artifacts')
        self.store = Store(Path(self.temp.name))
    def tearDown(self): self.temp.cleanup()
    def test_identical_save_leaves_version_digest_and_database_fingerprint_unchanged(self):
        note = self.store.save('标题', '正文', '工作', ['记录'])
        fingerprint = self.store.path.stat().st_mtime_ns, self.store.path.stat().st_size
        digest = self.store.digest()
        actual = self.store.save(' 标题 ', '正文', ' 工作 ', [' 记录 ', '记录'], note['id'], note['updated_at'])
        self.assertEqual(actual, note)
        self.assertEqual(self.store.version(note['id']), 1)
        self.assertEqual(self.store.digest(), digest)
        self.assertEqual((self.store.path.stat().st_mtime_ns, self.store.path.stat().st_size), fingerprint)
        with self.assertRaises(StaleNoteError):
            self.store.save('标题', '正文', '工作', ['记录'], note['id'], 'stale')
    def test_ai_same_classification_does_not_manufacture_a_new_version(self):
        note = self.store.save('标题', '正文', '工作', ['记录'])
        digest = self.store.digest()
        self.store.apply([{'action': 'update', 'id': note['id'], 'expected': note['updated_at'], 'category': '工作', 'tags': ['记录']}])
        self.assertEqual(self.store.digest(), digest)
        self.assertEqual(self.store.version(note['id']), 1)
    def test_summary_browsing_caps_body_but_searches_full_text(self):
        text = '长笔记' * 100000 + '正文结尾的独特关键词'
        note = self.store.save('长标题', text, '工作', ['长文'])
        summary = self.store.list(query='独特关键词', summary=True)
        self.assertEqual(len(summary), 1)
        self.assertEqual(len(summary[0]['body']), 400)
        self.assertEqual(summary[0]['updated_at'], note['updated_at'])
        self.assertEqual(self.store.get(note['id'])['body'], text)
        self.assertEqual(self.store.list()[0]['body'], text)
        self.assertEqual(self.store.categories(), ['工作'])
        self.store.delete(note['id'])
        self.assertEqual(self.store.categories(), [])
        self.assertEqual(self.store.categories(trash=True), ['工作'])


if __name__ == '__main__': unittest.main()
