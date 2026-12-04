"""List multiselect, local versions, purge and auto-title regressions. No real network."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QItemSelectionModel, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QComboBox

from shiye.config import Settings
from shiye.store import Store
from shiye.ui_main import MainWindow
from shiye.ai import AI

ROOT = Path(__file__).resolve().parents[1]


class PendingJobs:
    def __init__(self): self.tasks = []
    def submit(self, operation, success, failure): self.tasks.append((operation, success, failure))
    @property
    def busy(self): return bool(self.tasks)
    def complete(self, result): self.tasks.pop(0)[1](result)
    def fail(self, message): self.tasks.pop(0)[2](message)


class ListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app = QApplication.instance() or QApplication([])
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / '.agent-artifacts')
        self.root = Path(self.temporary.name)
        self.store = Store(self.root)
        self.settings = Settings(self.root)
        self.w = MainWindow(self.store, self.settings)
        self.w.show()
        QTest.qWait(30)
    def tearDown(self):
        self.w.dirty = False
        self.w.close()
        self.w.body.render_timer.stop()
        self.w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        from tests.fs_helpers import cleanup_temporary
        cleanup_temporary(self.temporary)
    def seed(self, count=5):
        notes = [self.store.save(f'笔记{i}', f'正文{i}') for i in range(count)]
        self.w.reload()
        QTest.qWait(30)
        return notes
    def click(self, row, modifier=Qt.KeyboardModifier.NoModifier):
        item = self.w.list_widget.item(row)
        self.w.list_widget.scrollToItem(item)
        point = self.w.list_widget.visualItemRect(item).center()
        QTest.mouseClick(self.w.list_widget.viewport(), Qt.MouseButton.LeftButton, modifier, point)
        self.app.processEvents()
    def test_ctrl_shift_and_ctrl_a_both_views(self):
        notes = self.seed()
        self.click(0)
        self.click(2, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(len(self.w.selected_note_ids()), 2)
        self.click(3, Qt.KeyboardModifier.ShiftModifier)
        self.assertGreaterEqual(len(self.w.selected_note_ids()), 2)
        self.w.list_widget.setFocus()
        QTest.keyClick(self.w.list_widget, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(len(self.w.selected_note_ids()), 5)
        with patch('shiye.ui_main.confirm', return_value=True): self.w.bulk_notes('trash')
        self.assertEqual(self.store.list(), [])
        self.w.set_trash(True)
        self.click(0)
        self.click(2, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(len(self.w.selected_note_ids()), 2)
        QTest.mouseClick(self.w.select_all_checkbox, Qt.MouseButton.LeftButton)
        self.assertEqual(len(self.w.selected_note_ids()), 5)
        self.assertTrue(self.w.select_all_checkbox.isChecked())
        QTest.mouseClick(self.w.select_all_checkbox, Qt.MouseButton.LeftButton)
        self.assertEqual(self.w.selected_note_ids(), [])
        self.assertFalse(self.w.select_all_checkbox.isChecked())
    def test_batch_pin_preserves_selection_and_restore_purge(self):
        self.seed(3)
        self.w.select_all_visible()
        selected = set(self.w.selected_note_ids())
        with patch('shiye.ui_main.confirm', return_value=True):
            self.w.bulk_notes('pin')
            self.assertEqual(set(self.w.selected_note_ids()), selected)
            self.assertTrue(all(n['pinned'] for n in self.store.list()))
            self.w.bulk_notes('unpin')
            self.assertTrue(all(not n['pinned'] for n in self.store.list()))
            self.w.bulk_notes('trash')
            self.w.set_trash(True)
            self.w.select_all_visible()
            self.w.bulk_notes('restore')
            self.assertEqual(len(self.store.list()), 3)
            self.assertEqual(self.store.list(trash=True), [])
            self.w.set_trash(False)
            self.w.select_all_visible()
            self.w.bulk_notes('trash')
            self.w.set_trash(True)
            self.w.select_all_visible()
            self.w.bulk_notes('purge')
        self.assertEqual(self.store.list(trash=True), [])
        self.assertIsNone(self.w.current)
        self.assertTrue(list((self.root / 'backups').glob('*purge*.db')))
    def test_select_all_only_filtered_and_cancel_delete_keeps_data(self):
        notes = self.seed(3)
        self.w.query.setText('正文1')
        self.w.keyword_refresh()
        self.w.select_all_visible()
        self.assertEqual(self.w.selected_note_ids(), [notes[1]['id']])
        with patch('shiye.ui_main.confirm', return_value=False): self.w.bulk_notes('trash')
        self.assertEqual(len(self.store.list()), 3)
    def test_dirty_multiselect_cancel_then_save_preserves_selection(self):
        self.seed(3)
        self.click(0)
        first_id = self.w.current['id']
        self.w.body.insertPlainText('未保存修改')
        from PySide6.QtWidgets import QMessageBox
        with patch('shiye.ui_main.QMessageBox.question', return_value=QMessageBox.StandardButton.Cancel):
            self.click(1, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.w.current['id'], first_id)
        self.assertTrue(self.w.dirty)
        self.assertIn('未保存修改', self.w.body.toPlainText())
        with patch('shiye.ui_main.QMessageBox.question', return_value=QMessageBox.StandardButton.Save):
            self.click(2, Qt.KeyboardModifier.ControlModifier)
        self.assertFalse(self.w.dirty)
        self.assertIn('未保存修改', self.store.get(first_id)['body'])
        self.assertGreaterEqual(len(self.w.selected_note_ids()), 2)

    def test_delete_key_is_scoped_to_list_and_purge_requires_confirmation(self):
        self.seed(2)
        self.w.select_all_visible()
        with patch('shiye.ui_main.confirm', return_value=False) as confirm:
            QTest.keyClick(self.w.list_widget, Qt.Key.Key_Delete)
            confirm.assert_called_once()
        self.assertEqual(len(self.store.list()), 2)
        with patch('shiye.ui_main.confirm', return_value=True):
            QTest.keyClick(self.w.list_widget, Qt.Key.Key_Delete)
        self.w.set_trash(True)
        self.w.select_all_visible()
        with patch('shiye.ui_main.confirm', return_value=False) as confirm:
            QTest.keyClick(self.w.list_widget, Qt.Key.Key_Delete)
            self.assertIn('已有备份', confirm.call_args.args[2])
        self.assertEqual(len(self.store.list(trash=True)), 2)

    def test_stale_batch_rejects_all(self):
        notes = self.seed(2)
        self.w.select_all_visible()
        note = notes[0]
        self.store.save('外部更新', '新内容', note_id=note['id'], expected=note['updated_at'])
        with patch('shiye.ui_main.confirm', return_value=True), patch('shiye.ui_main.error') as error:
            self.w.bulk_notes('trash')
            error.assert_called_once()
        self.assertEqual(len(self.store.list()), 2)
    def test_history_numbers_and_current_first_from_v1(self):
        first, second = self.seed(2)
        self.store.save_version(second['id'])
        self.store.save('第二条更新', '内容', note_id=second['id'])
        self.store.save_version(first['id'])
        self.store.save('第一条更新', '内容', note_id=first['id'])
        records = self.w.history_records(first['id'])
        self.assertEqual([r['version'] for r in records], [2, 1])
        self.assertTrue(records[0]['current'])
        self.assertGreater(records[1]['seq'], 1)
        self.w.current = self.store.get(first['id'])
        self.w.load_current()
        def inspect(dialog):
            combo = dialog.findChild(QComboBox)
            self.assertIn('第 2 版（当前）', combo.itemText(0))
            self.assertIn('第 1 版', combo.itemText(1))
            return QDialog.DialogCode.Rejected
        with patch.object(QDialog, 'exec', inspect): self.w.show_history()
    def test_untitled_ai_naming_is_automatic_even_classification_disabled(self):
        self.settings.update(base_url='https://example.test/v1', model='fake', ai_consent=True, auto_classify=False)
        self.settings.set_secret('api_key', 'fake-test')
        jobs = PendingJobs()
        self.w.jobs = jobs
        self.w.body.setPlainText('这里是正文，用于生成一个概括性标题。')
        self.assertTrue(self.w.submit_note())
        note = self.store.list()[0]
        self.w.body.insertPlainText('新的未保存草稿')
        with patch('shiye.ui_main.preview') as preview:
            jobs.complete({'title': '自动生成的合适标题', 'category': '不允许写入'})
            preview.assert_not_called()
        self.assertEqual(self.store.get(note['id'])['title'], '自动生成的合适标题')
        self.assertEqual(self.store.get(note['id'])['category'], '未分类')
        self.assertEqual(self.w.body.toPlainText(), '新的未保存草稿')
    def test_explicit_title_never_overwritten_and_fallback_on_failure(self):
        self.settings.update(base_url='https://example.test/v1', model='fake', ai_consent=True, auto_classify=True, classify_confirm=False)
        self.settings.set_secret('api_key', 'fake-test')
        jobs = PendingJobs()
        self.w.jobs = jobs
        self.w.title.setText('自己的标题')
        self.w.body.setPlainText('正文')
        self.w.submit_note()
        note = self.store.list()[0]
        jobs.complete({'title': '不允许', 'category': '工作', 'tags': []})
        self.assertEqual(self.store.get(note['id'])['title'], '自己的标题')
        self.w.body.setPlainText('前面几个字符' * 10)
        self.w.submit_note()
        newest = self.store.list()[0]
        jobs.fail('模拟失败')
        self.assertEqual(len(newest['title']), 24)
        self.assertEqual(self.store.get(newest['id'])['title'], newest['title'])


class EnrichTests(unittest.TestCase):
    def test_generated_title_schema_and_whitelist(self):
        ai = AI('https://example.test/v1', 'fake', 'fake')
        note = {'title': '临时', 'body': '正文'}
        with patch.object(ai, 'complete', return_value={'title': '合适标题', 'category': '工作', 'tags': ['记录'], 'body': '恶意正文'}):
            self.assertEqual(ai.enrich(note), {'title': '合适标题', 'category': '工作', 'tags': ['记录']})
        for title in ('', 'a\nb', None, 99, 'x' * 201):
            with self.subTest(title=title), patch.object(ai, 'complete', return_value={'title': title}):
                with self.assertRaises(ValueError): ai.enrich(note, classify=False)


if __name__ == '__main__': unittest.main()
