"""Large-note UI regressions with synthetic text, visible Qt windows and no I/O."""
import hashlib
from time import perf_counter
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QTimer, Qt, QUrl
from PySide6.QtGui import QImage, QTextCursor, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from shiye.editor import (LONG_TEXT_CHARS, PAGE_BLOCKS, PAGE_CHARS, NoteEditor,
                          needs_paging, preview_pages)


class LargeEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.store = Mock()
        self.store.get_image.return_value = None
        self.editor = NoteEditor(self.store)
        self.editor.resize(820, 660)
        self.editor.show()
        QTest.qWait(15)

    def tearDown(self):
        self.editor.render_timer.stop()
        self.editor.close()
        self.editor.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    @staticmethod
    def note(size):
        line = "# Heading\n\nA paragraph **bold** and `code`.\n\n"
        return (line * (size // len(line) + 1))[:size]

    def assert_pages_bounded(self, pages):
        for page in pages:
            self.assertLessEqual(len(page.text), PAGE_CHARS)
            self.assertLessEqual(len(page.text.splitlines()), PAGE_BLOCKS)

    def test_hidden_source_edits_never_copy_or_parse_full_text(self):
        self.editor.setPlainText("ordinary text")
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown, \
                patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("full-text copy on edit")), \
                patch.object(self.editor, "toPlainText", side_effect=AssertionError("full-text copy on edit")):
            self.editor.insertPlainText(" typing")
            QTest.qWait(720)
            self.editor.render()
            self.assertFalse(self.editor.render_timer.isActive())
            markdown.assert_not_called()

    def test_plain_load_and_tab_changes_never_reparse_hidden_content(self):
        self.editor.setPlainText("# Previous markdown")
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown, \
                patch.object(self.editor.preview, "format_markdown", wraps=self.editor.preview.format_markdown) as formatting:
            self.editor.setPlainText("ordinary plain text")
            QTest.qWait(200)
            self.assertEqual(self.editor.tabs.currentIndex(), 0)
            markdown.assert_not_called()
            formatting.assert_not_called()

    def test_hidden_widget_cannot_render_even_with_preview_selected(self):
        self.editor.hide()
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.setPlainText("# A short heading\n\n**Bold**")
            self.editor.tabs.setCurrentIndex(1)
            self.editor.insertPlainText(" changed")
            self.editor.render()
            QTest.qWait(200)
            markdown.assert_not_called()
        self.editor.show()
        QTest.qWait(220)
        self.assertIn("A short heading", self.editor.preview.toPlainText())

    def test_short_markdown_load_stays_source_and_paste_can_preview(self):
        self.editor.setPlainText("# Heading\n\n**Bold**")
        self.assertEqual(self.editor.tabs.currentIndex(), 0)
        self.editor.tabs.setCurrentIndex(1)
        self.assertIn("Bold", self.editor.preview.toPlainText())
        self.assertNotIn("**Bold**", self.editor.preview.toPlainText())
        self.editor.setPlainText("")
        mime = QMimeData()
        mime.setText("# Pasted\n\n- item")
        self.editor.source.insertFromMimeData(mime)
        self.assertEqual(self.editor.tabs.currentIndex(), 1)
        self.assertIn("Pasted", self.editor.preview.toPlainText())
        self.assertEqual(self.editor.toPlainText(), mime.text())

    def test_large_loads_never_parse_hidden_document_and_render_bounded_pages(self):
        for size in (25_000, 100_000, 500_000):
            with self.subTest(size=size):
                text = self.note(size)
                document = self.editor.preview.document()
                with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
                    self.editor.setPlainText(text)
                    self.assertEqual(self.editor.tabs.currentIndex(), 0)
                    markdown.assert_not_called()
                    self.assertEqual(self.editor.toPlainText(), text)
                    self.editor.tabs.setCurrentIndex(1)
                    self.assertTrue(markdown.called)
                    self.assertLessEqual(len(markdown.call_args.args[0]), PAGE_CHARS)
                self.assert_pages_bounded(self.editor._pages)
                self.assertEqual("".join(page.text for page in self.editor._pages), text)
                self.assertIn("长文分段预览，正文完整保留", self.editor.page_hint.text())
                self.assertTrue(self.editor.page_tools.isVisible())

    def test_all_pages_are_reachable_and_buttons_preserve_complete_source(self):
        text = self.note(25_000) + "\nFINAL_SENTINEL"
        self.editor.setPlainText(text)
        self.editor.tabs.setCurrentIndex(1)
        seen = []
        count = len(self.editor._pages)
        self.assertFalse(self.editor.previous_page.isEnabled())
        for index in range(count):
            self.assertEqual(self.editor._page_index, index)
            seen.append(self.editor._pages[index].text)
            self.assertEqual(self.editor.page_number.text(), f"第 {index + 1} / {count} 页")
            if index + 1 < count:
                QTest.mouseClick(self.editor.next_page, Qt.MouseButton.LeftButton)
        self.assertFalse(self.editor.next_page.isEnabled())
        self.assertIn("FINAL_SENTINEL", self.editor.preview.toPlainText())
        self.editor.tabs.setCurrentIndex(0)
        self.assertFalse(self.editor.page_tools.isVisible())
        self.editor.tabs.setCurrentIndex(1)
        self.assertTrue(self.editor.page_tools.isVisible())
        self.assertEqual("".join(seen), text)
        for index in reversed(range(count - 1)):
            QTest.mouseClick(self.editor.previous_page, Qt.MouseButton.LeftButton)
            self.assertEqual(self.editor._page_index, index)
        self.assertEqual(self.editor.toPlainText(), text)

    def test_dense_tables_below_character_and_block_limits_are_paged(self):
        table = "| A | B | C | D | E | F |\n|---|---|---|---|---|---|\n"
        text = "# Report\n\n" + table + ("| value | value | value | value | value | value |\n" * 220)
        self.assertLess(len(text), LONG_TEXT_CHARS)
        self.assertLess(text.count("\n"), 600)
        self.assertTrue(needs_paging(text))
        self.editor.setPlainText(text)
        self.assertEqual(self.editor.tabs.currentIndex(), 0)
        self.editor.tabs.setCurrentIndex(1)
        self.assertGreater(len(self.editor._pages), 5)
        self.assertEqual("".join(page.text for page in self.editor._pages), text)

    def test_page_splitting_preserves_fences_unicode_and_every_separator(self):
        prefix = ("paragraph\n" * 145)
        fence = "````python\n" + ("print('😀')\r\n" * 20) + "````\n"
        suffix = "tail\n" * 500
        text = prefix + fence + suffix
        pages = preview_pages(text)
        self.assert_pages_bounded(pages)
        self.assertEqual("".join(page.text for page in pages), text)
        self.assertEqual(sum(fence in page.text for page in pages), 1)
        self.assertTrue(all(not page.plain for page in pages))
        # Quoted fences remain indivisible too; their content cannot turn into
        # headings or HTML after a page boundary.
        quoted = "> ```python\n" + "> literal code\n" * 20 + "> ```\n"
        pages = preview_pages(prefix + quoted + suffix)
        self.assertEqual(sum(quoted in page.text for page in pages), 1)
        # A longer tilde closer is legal; an unclosed fence consumes the tail.
        for fenced in ("~~~text\na\n~~~~\n", "```text\na\nno closing fence"):
            pages = preview_pages(prefix + fenced + suffix)
            self.assertEqual("".join(page.text for page in pages), prefix + fenced + suffix)

    def test_huge_fence_uses_literal_pages_and_never_imports_code_as_markdown(self):
        text = "```text\n" + ("# literal **not bold** <img src='file:///blocked'>\n" * 1000) + "```\n"
        pages = preview_pages(text)
        self.assert_pages_bounded(pages)
        self.assertTrue(all(page.plain for page in pages))
        self.assertEqual("".join(page.text for page in pages), text)
        self.editor.setPlainText(text)
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.tabs.setCurrentIndex(1)
            self.editor.next_page.click()
            markdown.assert_not_called()
        self.assertIn("按纯文本分段显示", self.editor.page_hint.text())
        self.assertIn("**not bold**", self.editor.preview.toPlainText())

    def test_huge_single_line_has_no_wrap_and_lossless_literal_pages(self):
        text = "长文😀<tag>" * 50_000
        self.editor.setPlainText(text)
        self.assertEqual(self.editor.toPlainText(), text)
        self.assertEqual(self.editor.source.lineWrapMode(), QPlainTextEdit.LineWrapMode.NoWrap)
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.tabs.setCurrentIndex(1)
            self.editor.next_page.click()
            markdown.assert_not_called()
        self.assertEqual("".join(page.text for page in self.editor._pages), text)
        self.assert_pages_bounded(self.editor._pages)
        self.editor.setPlainText("normal lines wrap again")
        self.assertEqual(self.editor.source.lineWrapMode(), QPlainTextEdit.LineWrapMode.WidgetWidth)

    def test_large_paste_stays_source_and_visible_preview_uses_long_debounce(self):
        mime = QMimeData()
        mime.setText(self.note(100_000))
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.source.insertFromMimeData(mime)
            self.assertEqual(self.editor.tabs.currentIndex(), 0)
            QTest.qWait(200)
            markdown.assert_not_called()
        self.editor.tabs.setCurrentIndex(1)
        with patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("copy per keystroke")):
            self.editor.insertPlainText("edit")
            self.assertTrue(self.editor.render_timer.isActive())
            self.assertGreaterEqual(self.editor.render_timer.interval(), 600)
        self.editor.tabs.setCurrentIndex(0)
        self.assertFalse(self.editor.render_timer.isActive())

    def test_deleting_large_source_is_immediate_and_does_not_render(self):
        self.editor.setPlainText(self.note(100_000))
        self.editor.tabs.setCurrentIndex(1)
        self.editor.tabs.setCurrentIndex(0)
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            self.editor.source.selectAll()
            QTest.keyClick(self.editor.source, Qt.Key.Key_Backspace)
            QTest.qWait(720)
            self.assertEqual(self.editor.toPlainText(), "")
            self.assertFalse(self.editor.render_timer.isActive())
            markdown.assert_not_called()

    def test_unchanged_render_and_navigation_reuse_page_index(self):
        self.editor.setPlainText(self.note(25_000))
        self.editor.tabs.setCurrentIndex(1)
        pages = self.editor._pages
        with patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("unnecessary full copy")), \
                patch.object(self.editor.preview, "format_markdown", wraps=self.editor.preview.format_markdown) as formatting:
            self.editor.render()
            formatting.assert_not_called()
            self.editor.next_page.click()
            self.assertTrue(formatting.called)
        self.assertIs(self.editor._pages, pages)

    def test_paged_images_readonly_and_nohtml_keep_security_contract(self):
        text = self.note(25_000)
        self.editor.setPlainText(text)
        image = QImage(24, 16, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.darkCyan)
        self.editor.source.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.paste_images(image)
        raw = next(iter(self.editor.draft_images.values()))
        image_id = hashlib.sha256(raw).hexdigest()
        for _ in range(len(self.editor._pages)):
            self.editor.next_page.click()
        loaded = self.editor.preview.document().resource(QTextDocument.ResourceType.ImageResource,
                                                          QUrl("shiye-image:" + image_id))
        self.assertIsInstance(loaded, QImage)
        self.assertFalse(loaded.isNull())
        self.assertEqual(self.editor.images_for_save(), {image_id: raw})
        self.store.get_image.assert_not_called()
        before = self.editor.toPlainText()
        self.editor.setReadOnly(True)
        mime = QMimeData()
        mime.setText("forbidden")
        self.editor.source.insertFromMimeData(mime)
        self.editor.paste_images(image)
        self.assertEqual(self.editor.toPlainText(), before)
        self.assertFalse(self.editor.image_button.isEnabled())
        self.editor.setReadOnly(False)
        self.editor.setPlainText(text + "\n<h1>literal html</h1>\n![x](file:///blocked)")
        self.editor.tabs.setCurrentIndex(1)
        for _ in range(len(self.editor._pages)):
            self.editor.next_page.click()
        self.assertIn("<h1>", self.editor.preview.toPlainText())
        for uri in ("file:///blocked", "https://example.test/x", "shiye-image:../blocked"):
            result = self.editor.preview.loadResource(QTextDocument.ResourceType.ImageResource, QUrl(uri))
            self.assertTrue(result.isEmpty())

    def test_close_stops_pending_render_timer(self):
        self.editor.setPlainText("# Heading")
        self.editor.tabs.setCurrentIndex(1)
        self.editor.insertPlainText(" changed")
        self.assertTrue(self.editor.render_timer.isActive())
        self.editor.close()
        self.assertFalse(self.editor.render_timer.isActive())

    def test_visible_large_loads_keep_event_loop_alive_without_seconds_of_stall(self):
        gaps = []
        last = [perf_counter()]
        def pulse():
            now = perf_counter()
            gaps.append(now - last[0])
            last[0] = now
        timer = QTimer(self.editor)
        timer.setInterval(10)
        timer.timeout.connect(pulse)
        timer.start()
        elapsed = []
        try:
            for size in (25_000, 100_000, 500_000):
                start = perf_counter()
                self.editor.setPlainText(self.note(size))
                elapsed.append(perf_counter() - start)
                QTest.qWait(25)
                start = perf_counter()
                self.editor.tabs.setCurrentIndex(1)
                elapsed.append(perf_counter() - start)
                QTest.qWait(25)
                self.editor.next_page.click()
                QTest.qWait(25)
        finally:
            timer.stop()
        self.assertGreater(len(gaps), 8)
        # A regression guard against seconds-long freezes, not a 100ms SLA.
        self.assertLess(max(elapsed), 1.5)
        self.assertLess(max(gaps), 1.5)


if __name__ == "__main__":
    unittest.main()
