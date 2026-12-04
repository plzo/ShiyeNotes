"""Settings save must return immediately; async save must not rerender a large body."""
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from PySide6.QtCore import QCoreApplication,QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QDialog
from shiye.config import Settings
from shiye.store import Store
from shiye.ui_main import MainWindow
from shiye.ui_settings import SettingsDialog
ROOT=Path(__file__).resolve().parents[1]


class UISettingsSaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        self.store=Store(Path(self.temp.name))
        self.settings=Settings(self.store.root)
        self.w=MainWindow(self.store,self.settings)
        self.w.show();QTest.qWait(20)
    def tearDown(self):
        self.w.dirty=False
        self.w.close();self.w.body.render_timer.stop();self.w.deleteLater()
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        self.app.processEvents();self.temp.cleanup()
    def test_save_settings_closes_without_waiting_for_network(self):
        self.settings.update(repo='tester/ai-notes')
        dialog=SettingsDialog(self.w)
        dialog.minutes.setValue(19)
        with patch.object(self.w.sync_service,'sync_config',side_effect=AssertionError('No network in Save dialog')):
            dialog.save()
        self.assertEqual(dialog.result(),QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.pending,0)
        self.assertEqual(self.settings.get('sync_minutes'),19)
        self.assertTrue(self.w.settings_sync_pending)
    def test_token_only_save_queues_authorization_and_preferences_without_modal_network(self):
        dialog=SettingsDialog(self.w)
        dialog.token.setText('fake-entered-token')
        with patch('shiye.ui_settings.GitHub') as github:
            dialog.save()
            github.assert_not_called()
        self.assertEqual(dialog.result(),QDialog.DialogCode.Accepted)
        self.assertTrue(self.w.settings_login_pending)
        self.assertTrue(self.w.settings_sync_pending)
        self.assertEqual(self.settings.secret('github_token'),'fake-entered-token')

    def test_save_avoids_rendering_just_saved_body_and_guard_is_safe(self):
        text='正文'*12000
        self.w.title.setText('大文档')
        self.w.body.setPlainText(text)
        original=self.store.save
        def delayed(*a,**kw):
            time.sleep(.05)
            return original(*a,**kw)
        with patch.object(self.store,'save',side_effect=delayed),patch.object(self.w,'load_current',wraps=self.w.load_current) as load:
            self.assertTrue(self.w.submit_note())
            self.assertTrue(self.w.saving_note)
            self.assertFalse(self.w.guard())
            self.assertEqual(self.w.body.toPlainText(),text)
            deadline=time.monotonic()+3
            while self.w.saving_note and time.monotonic()<deadline: QTest.qWait(10)
            self.assertFalse(self.w.saving_note)
        self.assertEqual(self.store.list()[0]['body'],text)
        self.assertEqual(self.w.body.toPlainText(),'')
        self.assertEqual(load.call_count,1) # Only the new blank note, never old full body.
    def test_save_failure_keeps_exact_long_draft(self):
        text='必须保留的草稿\n'*3000
        self.w.title.setText('保存失败')
        self.w.body.setPlainText(text)
        with patch.object(self.store,'save',side_effect=OSError('mock disk error')),patch('shiye.ui_main.error') as error:
            self.w.submit_note()
            deadline=time.monotonic()+2
            while self.w.saving_note and time.monotonic()<deadline:QTest.qWait(10)
            error.assert_called_once()
        self.assertEqual(self.w.body.toPlainText(),text)
        self.assertTrue(self.w.dirty)
    def test_progress_bar_is_real_transfer_fraction_and_does_not_claim_overall_complete(self):
        self.w.sync_busy=True
        self.w.show_sync_progress({'stage':'上传变化块','completed':1024,'total':4096})
        self.assertEqual(self.w.sync_progress.value(),25)
        self.assertIn('1/4 KiB',self.w.progress_label.text())
        self.w.show_sync_progress({'stage':'提交远端版本','completed':0,'total':0})
        self.assertEqual(self.w.sync_progress.maximum(),0)
        self.assertEqual(self.w.progress_label.text(),'提交远端版本')
        self.w.sync_busy=False


if __name__=='__main__':unittest.main()
