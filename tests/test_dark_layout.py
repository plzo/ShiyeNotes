"""Dark reading-first layout, collapsible list and storage-usage presentation."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PySide6.QtCore import QCoreApplication,QEvent,Qt
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QDialog,QTableWidget
from shiye.config import Settings
from shiye.store import Store
from shiye.ui_main import MainWindow

ROOT=Path(__file__).resolve().parents[1]


class DarkLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        self.store=Store(Path(self.temp.name))
        prefs=Settings(self.store.root)
        prefs.update(theme='dark')
        self.window=MainWindow(self.store,prefs)
        self.window.show();QTest.qWait(60)
    def tearDown(self):
        self.window.dirty=False;self.window.close();self.window.body.render_timer.stop();self.window.deleteLater()
        from tests.fs_helpers import cleanup_temporary
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete);self.app.processEvents();cleanup_temporary(self.temp)
    def test_dark_palette_compact_controls_and_editor_dominates(self):
        w=self.window
        self.assertLess(w.palette().color(QPalette.ColorRole.Window).lightness(),40)
        self.assertEqual(w.sidebar.width(),200)
        self.assertIs(w.all_button.parentWidget(),w.sidebar)
        self.assertIs(w.settings_button.parentWidget(),w.sidebar)
        self.assertGreater(w.editor_panel.width(),w.notes_panel.width())
        self.assertLess(w.save_button.height(),46)
        self.assertGreater(w.body.height(),w.height()*.5)
    def test_collapse_restores_list_width_selection_and_unsaved_draft(self):
        w=self.window
        note=self.store.save('笔记','正文');w.reload();w.select_all_visible()
        w.new_note()
        w.body.insertPlainText('未保存草稿')
        w.list_widget.item(0).setSelected(True)
        width=w.editor_panel.width()
        list_width=w.workspace_split.sizes()[0]
        w.toggle_note_list();QTest.qWait(40)
        self.assertFalse(w.notes_panel.isVisible())
        self.assertGreater(w.editor_panel.width(),width+250)
        self.assertEqual(w.body.toPlainText(),'未保存草稿')
        self.assertTrue(w.dirty)
        self.assertEqual(w.selected_note_ids(),[note['id']])
        w.toggle_note_list();QTest.qWait(40)
        self.assertTrue(w.notes_panel.isVisible())
        self.assertLess(abs(w.workspace_split.sizes()[0]-list_width),50)
        self.assertEqual(w.selected_note_ids(),[note['id']])
    def test_storage_label_uses_stat_without_reading_database(self):
        w=self.window
        with patch.object(self.store,'connect',side_effect=AssertionError('No database scan for label')):
            w.refresh_usage_label()
        self.assertIn('存储',w.storage_button.text())
    def test_storage_dialog_loads_breakdown_in_background(self):
        w=self.window
        self.store.save('待统计','正文')
        class ImmediateJobs:
            def submit(self,operation,done,failure): done(operation())
        w.jobs=ImmediateJobs()
        def inspect(dialog):
            table=dialog.findChild(QTableWidget)
            self.assertGreaterEqual(table.rowCount(),10)
            self.assertEqual(table.item(0,0).text(),'笔记库文件')
            self.assertIn('1 / 0',table.item(1,1).text())
            return QDialog.DialogCode.Rejected
        with patch.object(QDialog,'exec',inspect): w.open_storage_usage()


if __name__=='__main__':unittest.main()
