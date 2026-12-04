"""Displayed Qt source/split and lossless paged/whole preview modes."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QUrl
from PySide6.QtGui import QImage, QTextCursor, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from shiye.editor import NoteEditor, PAGE_CHARS
from shiye.store import Store

ROOT = Path(__file__).resolve().parents[1]


class EditorModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        artifacts = ROOT / ".agent-artifacts"
        artifacts.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=artifacts)
        self.editor = NoteEditor(Store(Path(self.temp.name)))
        self.editor.resize(1080, 720)
        self.editor.show()
        QTest.qWait(20)

    def tearDown(self):
        self.editor.close()
        self.editor.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        from tests.fs_helpers import cleanup_temporary
        cleanup_temporary(self.temp)

    @staticmethod
    def long_text():
        return "# 开头\n\n" + "普通段落 **加粗** 与 `code`。\n\n" * 1500 + "\nEND_SENTINEL"

    def test_open_always_source_and_hidden_preview_performs_no_work(self):
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.setPlainText("# 短Markdown\n\n**内容**")
            self.assertEqual(self.editor.tabs.currentIndex(), 0)
            self.editor.insertPlainText("修改")
            self.editor.render()
            QTest.qWait(200)
            markdown.assert_not_called()
        with patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("hidden full copy")):
            self.editor.insertPlainText("输入")
            self.editor.render()
            self.assertFalse(self.editor.render_timer.isActive())

    def test_default_long_preview_paged_and_whole_switch_is_lossless(self):
        text = self.long_text()
        self.editor.setPlainText(text)
        self.editor.tabs.setCurrentIndex(1)
        self.assertEqual(self.editor.preview_mode, "pages")
        self.assertGreater(len(self.editor._pages), 1)
        self.assertLessEqual(len(self.editor._rendered_text.text), PAGE_CHARS)
        self.assertEqual("".join(page.text for page in self.editor._pages), text)
        with patch("shiye.editor.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            self.assertTrue(self.editor.set_preview_mode("single"))
        self.assertEqual(self.editor._rendered_text.text, text)
        self.assertIn("END_SENTINEL", self.editor.preview.toPlainText())
        self.assertEqual(self.editor.mode_button.text(), "切换分页")
        self.assertFalse(self.editor.next_page.isVisible())
        self.editor.mode_button.click()
        self.assertEqual(self.editor.preview_mode, "pages")
        self.assertLessEqual(len(self.editor._rendered_text.text), PAGE_CHARS)
        self.assertEqual(self.editor.toPlainText(), text)

    def test_whole_preview_warning_can_cancel_without_rendering(self):
        self.editor.setPlainText(self.long_text())
        self.editor.tabs.setCurrentIndex(1)
        document = self.editor.preview.document()
        with patch("shiye.editor.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as warning, \
                patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.assertFalse(self.editor.set_preview_mode("single"))
            warning.assert_called_once()
            markdown.assert_not_called()
        self.assertEqual(self.editor.preview_mode, "pages")

    def test_single_large_edits_require_explicit_refresh_not_per_key_copy(self):
        self.editor.setPlainText(self.long_text())
        self.editor.tabs.setCurrentIndex(1)
        with patch("shiye.editor.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.set_preview_mode("single")
        self.editor.set_split_mode(True)
        document = self.editor.preview.document()
        with patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("per-key copy")), \
                patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.source.moveCursor(QTextCursor.MoveOperation.End)
            self.editor.insertPlainText("\nEDIT_SENTINEL")
            QTest.qWait(720)
            self.editor.render()
            markdown.assert_not_called()
            self.assertFalse(self.editor.render_timer.isActive())
        self.assertTrue(self.editor.refresh_button.isVisible())
        self.assertIn("请刷新", self.editor.page_hint.text())
        self.editor.refresh_button.click()
        self.assertIn("EDIT_SENTINEL", self.editor.preview.toPlainText())
        self.assertFalse(self.editor.refresh_button.isVisible())
        self.editor.mode_button.click()
        self.assertEqual(self.editor.preview_mode, "pages")

    def test_split_same_widgets_visible_and_exit_preserves_draft_undo_selection(self):
        self.editor.setPlainText("# 原始标题\n\n正文")
        source, preview = self.editor.source, self.editor.preview
        source.moveCursor(QTextCursor.MoveOperation.End)
        source.insertPlainText("草稿补充")
        cursor = source.textCursor()
        cursor.setPosition(3)
        cursor.setPosition(7, QTextCursor.MoveMode.KeepAnchor)
        source.setTextCursor(cursor)
        expected = (cursor.position(), cursor.anchor(), self.editor.toPlainText())
        revision = source.document().revision()
        self.editor.split_button.click()
        QTest.qWait(30)
        self.assertTrue(self.editor.split_mode)
        self.assertIs(self.editor.source, source)
        self.assertIs(self.editor.preview, preview)
        self.assertTrue(source.isVisible())
        self.assertTrue(preview.isVisible())
        self.assertGreater(preview.mapTo(self.editor, preview.rect().topLeft()).x(), source.mapTo(self.editor, source.rect().topLeft()).x())
        self.assertEqual((source.textCursor().position(), source.textCursor().anchor(), self.editor.toPlainText()), expected)
        self.editor.split_button.click()
        self.assertFalse(self.editor.split_mode)
        self.assertIs(self.editor.tabs.widget(0), source)
        self.assertIs(self.editor.tabs.widget(1), preview)
        self.assertEqual(source.document().revision(), revision)
        self.assertTrue(source.document().isUndoAvailable())
        self.assertEqual((source.textCursor().position(), source.textCursor().anchor()), expected[:2])
        source.undo()
        self.assertEqual(self.editor.toPlainText(), "# 原始标题\n\n正文")

    def test_split_paged_scroll_changes_page_and_reverse_stays_in_current_range(self):
        self.editor.setPlainText(self.long_text())
        self.editor.set_split_mode(True)
        QTest.qWait(100)
        source_scroll = self.editor.source.verticalScrollBar()
        source_scroll.setValue(source_scroll.maximum() // 2)
        QTest.qWait(110)
        self.assertGreater(self.editor._page_index, 0)
        index = self.editor._page_index
        preview_scroll = self.editor.preview.verticalScrollBar()
        preview_scroll.setValue(preview_scroll.maximum() // 2)
        self.assertEqual(self.editor._page_index, index)
        start, end = self.editor._page_offsets[index:index + 2]
        position = self.editor.source.firstVisibleBlock().position()
        self.assertGreaterEqual(position, max(0, start - 100))
        self.assertLessEqual(position, end + 100)
        self.assertFalse(self.editor._syncing_scroll)
        self.editor.change_page(1)
        self.assertEqual(self.editor._page_index, index + 1)
        QTest.qWait(100)
        self.assertEqual(self.editor._page_index, index + 1)
        self.assertIn("近似联动", self.editor.page_hint.text())

    def test_single_split_ratio_scroll_both_directions_and_no_feedback(self):
        self.editor.setPlainText("# 顶部\n\n" + "段落正文。\n\n" * 180)
        self.editor.tabs.setCurrentIndex(1)
        self.editor.set_preview_mode("single")
        self.editor.set_split_mode(True)
        QTest.qWait(100)
        source = self.editor.source.verticalScrollBar()
        preview = self.editor.preview.verticalScrollBar()
        source.setValue(source.maximum() // 2)
        QTest.qWait(100)
        self.assertAlmostEqual(preview.value() / preview.maximum(), source.value() / source.maximum(), delta=0.03)
        preview.setValue(preview.maximum())
        self.assertEqual(source.value(), source.maximum())
        QTest.qWait(100)
        self.assertEqual(preview.value(), preview.maximum())
        self.assertFalse(self.editor._syncing_scroll)
        self.assertFalse(self.editor.scroll_timer.isActive())

    def test_split_debounced_edits_do_not_copy_full_source_per_key(self):
        self.editor.setPlainText(self.long_text())
        self.editor.set_split_mode(True)
        document = self.editor.preview.document()
        with patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("per-key copy")), \
                patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.insertPlainText("输入")
            self.assertTrue(self.editor.render_timer.isActive())
            self.assertGreaterEqual(self.editor.render_timer.interval(), 600)
            markdown.assert_not_called()
        self.editor.render()
        self.assertLessEqual(len(self.editor._rendered_text.text), PAGE_CHARS)

    def test_hidden_split_and_mode_changes_never_parse(self):
        self.editor.setPlainText("# Markdown\n\n正文")
        self.editor.set_split_mode(True)
        self.editor.hide()
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown, \
                patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("hidden copy")):
            self.editor.insertPlainText("隐藏编辑")
            self.editor.set_preview_mode("single")
            self.editor.render()
            QTest.qWait(220)
            markdown.assert_not_called()
        self.editor.show()
        QTest.qWait(220)
        self.assertIn("隐藏编辑", self.editor.preview.toPlainText())

    def test_open_new_note_resets_source_and_paged_not_whole_render(self):
        self.editor.setPlainText("# 旧笔记")
        self.editor.set_split_mode(True)
        self.editor.set_preview_mode("single")
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.setPlainText(self.long_text())
            markdown.assert_not_called()
        self.assertFalse(self.editor.split_mode)
        self.assertEqual(self.editor.preview_mode, "pages")
        self.assertEqual(self.editor.tabs.currentIndex(), 0)

    def test_whole_long_fence_uses_native_markdown_nohtml_and_safe_images(self):
        text = "```text\n" + "code_line\n" * 800 + "```\n\n<script>alert(1)</script>\n![外部](file:///C:/not-readable.png)\nEND"
        self.editor.setPlainText(text)
        self.editor.tabs.setCurrentIndex(1)
        self.assertTrue(self.editor._pages[0].plain)
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown, \
                patch("shiye.editor.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            self.editor.set_preview_mode("single")
            self.assertEqual(markdown.call_args.args[0], text)
            self.assertTrue(markdown.call_args.args[1] & QTextDocument.MarkdownFeature.MarkdownNoHTML)
        self.assertIn("END", self.editor.preview.toPlainText())
        blocked = self.editor.preview.loadResource(QTextDocument.ResourceType.ImageResource, QUrl("file:///C:/not-readable.png"))
        self.assertFalse(blocked)
        self.assertEqual(self.editor.toPlainText(), text)

    def test_modes_keep_draft_images_and_readonly(self):
        self.editor.setPlainText("# 带图片")
        image = QImage(20, 10, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.darkCyan)
        self.editor.paste_images(image)
        drafts = self.editor.draft_images.copy()
        source = self.editor.toPlainText()
        self.editor.set_split_mode(True)
        self.editor.set_preview_mode("single")
        self.editor.setReadOnly(True)
        self.editor.set_split_mode(False)
        self.assertTrue(self.editor.source.isReadOnly())
        self.assertEqual(self.editor.draft_images, drafts)
        self.assertEqual(self.editor.toPlainText(), source)
        self.assertEqual(self.editor.images_for_save(), drafts)

    def test_render_exception_restores_layout_busy_cursor_and_guard(self):
        self.editor.setPlainText(self.long_text())
        self.editor.tabs.setCurrentIndex(1)
        document = self.editor.preview.document()
        with patch("shiye.editor.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(document, "setMarkdown", side_effect=ValueError("模拟排版失败")):
            with self.assertRaisesRegex(ValueError, "模拟排版失败"):
                self.editor.set_preview_mode("single")
        self.assertTrue(document.isLayoutEnabled())
        self.assertTrue(self.editor.preview.updatesEnabled())
        self.assertFalse(self.editor._rendering)
        self.assertIsNone(QApplication.overrideCursor())


if __name__ == "__main__":
    unittest.main()
