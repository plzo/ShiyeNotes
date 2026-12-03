"""Classic sidebar restoration and persistent theme selection without draft loss."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PySide6.QtCore import QCoreApplication,QEvent,Qt
from PySide6.QtGui import QPalette,QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiye.config import Settings
from shiye.store import Store
from shiye.ui_main import MainWindow
from shiye.ui_settings import SettingsDialog

ROOT=Path(__file__).resolve().parents[1]


class ToolbarThemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        self.root=Path(self.temp.name)
        self.settings=Settings(self.root)
        self.store=Store(self.root)
        self.window=MainWindow(self.store,self.settings)
        self.window.show();QTest.qWait(40)
    def tearDown(self):
        self.window.dirty=False;self.window.close();self.window.body.render_timer.stop();self.window.deleteLater()
        from tests.fs_helpers import cleanup_temporary
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete);self.app.processEvents();cleanup_temporary(self.temp)
    def test_light_default_and_main_actions_restore_classic_sidebar(self):
        w=self.window
        self.assertEqual(self.settings.get('theme'),'light')
        self.assertGreater(w.palette().color(QPalette.ColorRole.Window).lightness(),200)
        controls=(w.all_button,w.trash_button,w.new_button,w.assistant_button,w.sync_button,w.storage_button,w.settings_button)
        for control in controls:
            self.assertIs(control.parentWidget(),w.sidebar)
        for control in (w.backup_button,w.restore_button,w.list_toggle):
            self.assertIs(control.parentWidget(),w.header_panel)
        self.assertEqual(w.sidebar.width(),200)
        self.assertGreater(w.editor_panel.width(),w.notes_panel.width())
    def test_settings_changes_theme_immediately_and_persists_without_touching_draft(self):
        w=self.window
        text='# 尚未保存\n\n正文内容。'
        w.body.setPlainText(text)
        w.body.tabs.setCurrentIndex(0)
        cursor=w.body.source.textCursor();cursor.setPosition(4);w.body.source.setTextCursor(cursor)
        settings=SettingsDialog(w)
        settings.theme.setCurrentIndex(settings.theme.findData('dark'))
        settings.save()
        self.assertEqual(w.theme_name,'dark')
        self.assertLess(w.palette().color(QPalette.ColorRole.Window).lightness(),40)
        self.assertEqual(w.body.toPlainText(),text)
        self.assertEqual(w.body.source.textCursor().position(),4)
        self.assertTrue(w.dirty)
        self.assertEqual(Settings(self.root).get('theme'),'dark')
        settings=SettingsDialog(w)
        self.assertEqual(settings.theme.currentData(),'dark')
        settings.theme.setCurrentIndex(settings.theme.findData('light'));settings.save()
        self.assertEqual(w.theme_name,'light')
        self.assertEqual(w.body.toPlainText(),text)
    def test_legacy_data_without_theme_defaults_light(self):
        import json
        (self.root/'settings.json').write_text(json.dumps({'sync_minutes':5,'ai_config_settings_version':1}),encoding='utf-8')
        loaded=Settings(self.root)
        self.assertEqual(loaded.get('theme'),'light')
    def test_sidebar_actions_remain_reachable_at_minimum_width(self):
        w=self.window
        w.resize(1080,680);QTest.qWait(60)
        self.assertLessEqual(w.width(),1100)
        self.assertLessEqual(w.header_panel.mapTo(w,w.header_panel.rect().topRight()).x(),w.width())
        for control in (w.all_button,w.trash_button,w.new_button,w.settings_button):
            self.assertTrue(control.isVisible())
        w.toggle_note_list();QTest.qWait(20)
        self.assertFalse(w.notes_panel.isVisible())
        w.toggle_note_list();self.assertTrue(w.notes_panel.isVisible())


if __name__=='__main__':unittest.main()
