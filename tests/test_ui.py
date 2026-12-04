"""Real Qt window interaction using isolated app data; no external services."""
from pathlib import Path
import sys
import tempfile
import unittest

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from shiye.config import Settings
from shiye.store import Store
from shiye.ui_main import MainWindow
from shiye.ui_settings import SettingsDialog
from shiye.ui_assistant import AssistantDialog

ROOT = Path(__file__).resolve().parents[1]


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        artifacts = ROOT / ".agent-artifacts"
        artifacts.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=artifacts)
        self.store = Store(Path(self.temp.name))
        self.window = MainWindow(self.store, Settings(Path(self.temp.name)))
        self.window.show()
        QTest.qWait(100)

    def tearDown(self):
        self.window.dirty = False
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()

    def test_save_edit_search_and_open_dialogs(self):
        w = self.window
        w.title.setText("跨设备的灵感")
        w.body.setPlainText("今天记下的想法：让记录回归简单。\n离线也能好好写作。")
        w.category.setText("产品设计")
        w.tags.setText("灵感, 桌面软件")
        QTest.mouseClick(w.save_button, Qt.MouseButton.LeftButton)
        self.assertEqual(len(self.store.list()), 1)
        self.assertFalse(w.dirty)
        self.assertEqual(w.list_widget.count(), 1)
        self.assertIsNone(w.current)
        self.assertEqual(w.body.toPlainText(), "")
        note_id = self.store.list()[0]["id"]
        w.current = self.store.get(note_id)
        w.load_current()
        w.body.insertPlainText("\n补充一条后续行动。")
        QTest.keyClick(w.body.source, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        self.assertFalse(w.dirty)
        self.assertEqual(w.current['id'], note_id)
        self.assertEqual(len(self.store.history(note_id)), 0)
        w.query.setText("离线")
        QTest.qWait(300)
        self.assertEqual(w.list_widget.count(), 1)
        w.query.setText("不会匹配的内容")
        QTest.qWait(300)
        self.assertEqual(w.list_widget.count(), 0)
        w.query.clear()
        QTest.qWait(300)
        settings = SettingsDialog(w)
        settings.show()
        QTest.qWait(50)
        self.assertEqual(settings.model.currentText(), "")
        settings.close()
        assistant = AssistantDialog(w)
        assistant.show()
        QTest.qWait(50)
        self.assertEqual(assistant.notes.count(), 1)
        assistant.close()
        self.assertTrue(w.grab().save(str(ROOT / ".agent-artifacts" / "main-window.png")))

    def test_navigate_with_save_of_dirty_note(self):
        w = self.window
        first = self.store.save("第一条", "第一条正文")
        second = self.store.save("第二条", "第二条正文")
        w.reload()
        w.current = first
        w.load_current()
        w.body.setPlainText("第一条更新后的正文")
        old = QMessageBox.question
        QMessageBox.question = lambda *args, **kwargs: QMessageBox.StandardButton.Save
        try:
            target = next(w.list_widget.item(i) for i in range(w.list_widget.count()) if w.list_widget.item(i).data(Qt.ItemDataRole.UserRole) == second["id"])
            # Call the same handler directly so Python exceptions are not swallowed by Qt.
            w.selection_changed(target, None)
        finally:
            QMessageBox.question = old
        self.assertEqual(w.current["id"], second["id"])
        self.assertEqual(self.store.get(first["id"])["body"], "第一条更新后的正文")


if __name__ == "__main__":
    unittest.main()
