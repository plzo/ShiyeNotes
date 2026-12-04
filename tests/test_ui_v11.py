"""Version 1.1 UI regression tests with no network or real user data."""
from pathlib import Path
import hashlib
import tempfile
import unittest
from unittest.mock import patch, Mock

from PySide6.QtCore import QByteArray, QBuffer, QCoreApplication, QEvent, QIODevice, QMimeData, Qt, QUrl
from PySide6.QtGui import QImage, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from shiye.config import Settings
from shiye.editor import NoteEditor, NotePreview
from shiye.store import Store
from shiye.ui_main import MainWindow
from shiye.ui_settings import SettingsDialog

ROOT = Path(__file__).resolve().parents[1]


class DeferredJobs:
    def __init__(self):
        self.tasks = []
    def submit(self, function, success, failure):
        self.tasks.append((function, success, failure))
    @property
    def busy(self):
        return bool(self.tasks)
    def complete(self, result):
        _, success, _ = self.tasks.pop(0)
        success(result)
    def fail(self, message):
        _, _, failure = self.tasks.pop(0)
        failure(message)


class V11UITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        (ROOT / '.agent-artifacts').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / '.agent-artifacts')
        self.root = Path(self.temp.name)
        self.store = Store(self.root)
        self.settings = Settings(self.root)
        self.window = MainWindow(self.store, self.settings)
        self.window.show()
        QTest.qWait(30)

    def tearDown(self):
        self.window.dirty = False
        self.window.close()
        self.window.body.render_timer.stop()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.temp.cleanup()

    def setup_ai(self, confirm=False):
        self.settings.update(base_url='https://example.test/v1', model='test-model', ai_consent=True, auto_classify=True, classify_confirm=confirm)
        self.settings.set_secret('api_key', 'fake-ui-test-key')
        jobs = DeferredJobs()
        self.window.jobs = jobs
        return jobs

    def save(self, title='新记录', body='原内容'):
        self.window.title.setText(title)
        self.window.body.setPlainText(body)
        self.assertTrue(self.window.submit_note())
        return self.store.list()[0]

    def test_background_classification_does_not_clear_next_draft(self):
        jobs = self.setup_ai()
        note = self.save()
        self.assertIsNone(self.window.current)
        self.window.body.insertPlainText('下一条尚未保存的草稿')
        with patch('shiye.ui_main.preview') as preview:
            jobs.complete({'category': '工作', 'tags': ['项目']})
            preview.assert_not_called()
        self.assertEqual(self.store.get(note['id'])['category'], '工作')
        self.assertEqual(self.window.body.toPlainText(), '下一条尚未保存的草稿')
        self.assertTrue(self.window.dirty)
        self.assertEqual(len(self.store.list()), 1)
        self.assertFalse(self.store.history(note['id']))

    def test_auto_classification_confirmation_setting_and_cancel(self):
        jobs = self.setup_ai(confirm=True)
        note = self.save()
        with patch('shiye.ui_main.preview', return_value=False) as preview:
            jobs.complete({'category': '不应应用', 'tags': []})
            preview.assert_called_once()
        self.assertEqual(self.store.get(note['id'])['category'], '未分类')

    def test_stale_and_deleted_classification_cannot_write(self):
        jobs = self.setup_ai()
        note = self.save()
        self.store.save('后来修改', '用户新内容', note_id=note['id'], expected=note['updated_at'])
        jobs.complete({'category': '过期分类', 'tags': []})
        self.assertEqual(self.store.get(note['id'])['body'], '用户新内容')
        self.assertEqual(self.store.get(note['id'])['category'], '未分类')
        note = self.save('第二条')
        self.store.delete(note['id'])
        jobs.complete({'category': '过期分类', 'tags': []})
        self.assertEqual(self.store.get(note['id'])['deleted'], 1)

    def test_ai_failure_keeps_saved_note_and_new_draft(self):
        jobs = self.setup_ai()
        note = self.save()
        self.window.body.insertPlainText('继续写')
        jobs.fail('模拟超时')
        self.assertEqual(self.store.get(note['id'])['body'], '原内容')
        self.assertEqual(self.window.body.toPlainText(), '继续写')
        self.assertIn('已保存', self.window.statusBar().currentMessage())

    def test_pin_button_sort_and_save_preserves_pin(self):
        first = self.store.save('较早', '正文')
        self.store.save('较新', '正文')
        self.window.current = first
        self.window.load_current()
        with patch('shiye.ui_main.confirm', return_value=True):
            self.window.bulk_notes('pin', [first['id']])
        self.assertEqual(self.store.list()[0]['id'], first['id'])
        self.assertEqual(self.store.get(first['id'])['pinned'], 1)
        self.window.body.insertPlainText('补充')
        self.window.submit_note()
        self.assertIsNone(self.window.current)
        self.assertEqual(self.store.get(first['id'])['pinned'], 1)

    def test_markdown_paste_switches_to_rendered_preview(self):
        mime = QMimeData()
        mime.setText('# 标题\n\n**重点**\n\n- 第一项\n- 第二项\n\n```python\nprint(1)\n```')
        self.window.body.source.insertFromMimeData(mime)
        self.assertEqual(self.window.body.tabs.currentIndex(), 1)
        html = self.window.body.preview.toHtml()
        self.assertIn('标题', html)
        self.assertNotIn('**重点**', self.window.body.preview.toPlainText())
        self.assertIn('**重点**', self.window.body.toPlainText())

    def test_clipboard_image_roundtrip_and_no_draft_persistence(self):
        image = QImage(48, 32, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.darkCyan)
        mime = QMimeData()
        mime.setImageData(image)
        self.window.body.source.insertFromMimeData(mime)
        raw = next(iter(self.window.body.draft_images.values()))
        image_id = hashlib.sha256(raw).hexdigest()
        self.assertIsNone(self.store.get_image(image_id))
        self.window.title.setText('含图片的笔记')
        self.window.submit_note()
        note = self.store.list()[0]
        self.assertIn('shiye-image:' + image_id, note['body'])
        self.assertEqual(self.store.get_image(image_id), raw)
        self.assertEqual(self.window.body.draft_images, {})
        self.window.current = note
        self.window.load_current()
        loaded = self.window.body.preview.loadResource(QTextDocument.ResourceType.ImageResource, QUrl('shiye-image:' + image_id))
        self.assertIsInstance(loaded, QImage)
        self.assertFalse(loaded.isNull())
        self.window.body.render()
        self.assertTrue(self.window.grab().save(str(ROOT / '.agent-artifacts/v11-window.png')))

    def test_settings_no_ai_can_save_and_manual_config_directions(self):
        dialog = SettingsDialog(self.window)
        dialog.save()
        self.assertTrue(self.settings.get('auto_classify'))
        self.settings.update(repo='tester/ai-notes', github_login='tester')
        jobs = DeferredJobs()
        self.window.jobs = jobs
        service = Mock()
        expected = {'repo': 'tester/ai-notes', 'sha': 'config-sha', 'digest': None, 'revision': 0}
        service.prepare_config.return_value = {'status': 'success', 'config_status': 'ready', 'config_conflict': expected}
        service.resolve_config.return_value = {'status': 'success', 'message': '已恢复', 'config_status': 'restored'}
        self.window.sync_service = service
        dialog = SettingsDialog(self.window)
        with patch('shiye.ui_settings.confirm', return_value=True):
            dialog.transfer_config('remote')
        self.assertEqual(dialog.pending, 1)
        operation = jobs.tasks[0][0]
        result = operation()
        service.resolve_config.assert_called_once_with('remote', expected)
        jobs.complete(result)
        self.assertEqual(dialog.pending, 0)
        dialog.close()

    def test_close_save_does_not_start_ai_and_keeps_saved_note(self):
        jobs = self.setup_ai()
        self.window.title.setText('关闭前保存')
        self.window.body.insertPlainText('要保留的内容')
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox
        event = QCloseEvent()
        with patch('shiye.ui_main.QMessageBox.question', return_value=QMessageBox.StandardButton.Save):
            self.window.closeEvent(event)
        self.assertTrue(event.isAccepted())
        self.assertEqual(len(self.store.list()), 1)
        self.assertFalse(jobs.tasks)

    def test_preview_blocks_external_and_local_resource_reads(self):
        view = self.window.body.preview
        with patch('urllib.request.urlopen', side_effect=AssertionError('no network')):
            for uri in ('https://example.test/tracker.png', 'file:///C:/Windows/win.ini', 'data:image/png;base64,AA==', '../notes.db'):
                result = view.loadResource(QTextDocument.ResourceType.ImageResource, QUrl(uri))
                self.assertTrue(result.isEmpty())


if __name__ == '__main__':
    unittest.main()
