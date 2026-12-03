"""Visible native Qt dark colors, including implicit text and unchanged PNGs."""
import unittest
from unittest.mock import Mock

from PySide6.QtCore import QCoreApplication, QEvent, QUrl
from PySide6.QtGui import QColor, QImage, QPalette, QTextCursor, QTextDocument, QTextFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from shiye.editor import NoteEditor


class EditorDarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        store = Mock()
        store.get_image.return_value = None
        self.editor = NoteEditor(store)
        self.editor.set_theme("dark")
        # Match the global font rule without letting it shrink reading text.
        self.editor.setStyleSheet("QWidget {font-size:13px;}")
        self.editor.resize(820, 660)
        self.editor.show()
        QTest.qWait(15)

    def tearDown(self):
        self.editor.render_timer.stop()
        self.editor.close()
        self.editor.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def render(self, markdown):
        self.editor.setPlainText(markdown)
        self.editor.tabs.setCurrentIndex(1)
        self.app.processEvents()
        return self.editor.preview.document()

    @staticmethod
    def blocks(document):
        block = document.begin()
        while block.isValid():
            yield block
            block = block.next()

    def block(self, text):
        return next(block for block in self.blocks(self.editor.preview.document()) if block.text() == text)

    @staticmethod
    def fragments(block):
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                yield fragment
            iterator += 1

    def assert_painted(self, widget, color, minimum=5):
        # Inspect the real, shown viewport rather than relying on a CSS string.
        self.app.processEvents()
        image = widget.viewport().grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        expected = QColor(color)
        pixel = bytes((expected.red(), expected.green(), expected.blue(), 255))
        self.assertGreaterEqual(bytes(image.constBits()).count(pixel), minimum,
                                f"{color} missing from visible {type(widget).__name__}")

    def test_implicit_body_text_and_source_use_dark_palette_and_actual_pixels(self):
        self.editor.setPlainText("MMMM default body text 正文")
        self.editor.source.clearFocus()
        for widget in (self.editor.source, self.editor.preview):
            with self.subTest(widget=type(widget).__name__):
                if widget is self.editor.preview:
                    self.editor.tabs.setCurrentIndex(1)
                self.app.processEvents()
                for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                    self.assertEqual(widget.palette().color(group, QPalette.ColorRole.Text).name(), "#e6edf3")
                    self.assertEqual(widget.palette().color(group, QPalette.ColorRole.Base).name(), "#111821")
                    self.assertEqual(widget.palette().color(group, QPalette.ColorRole.PlaceholderText).name(), "#a1adbb")
                fragment = next(self.fragments(widget.document().begin()))
                self.assertFalse(fragment.charFormat().hasProperty(QTextFormat.Property.ForegroundBrush))
                self.assert_painted(widget, "#111821", 1000)
                self.assert_painted(widget, "#e6edf3")
                self.assertAlmostEqual(widget.document().defaultFont().pointSizeF(), 11.5)
                self.assertEqual(widget.document().documentMargin(), 24)

    def test_placeholder_remains_readable_and_readonly_text_does_not_turn_black(self):
        self.editor.setPlainText("")
        self.editor.setPlaceholderText("MMMM 从这里开始记录")
        self.editor.source.clearFocus()
        self.assert_painted(self.editor.source, "#a1adbb")
        self.editor.setPlainText("MMMM saved body")
        self.editor.setReadOnly(True)
        self.assert_painted(self.editor.source, "#e6edf3")
        self.assert_painted(self.editor.source, "#111821", 1000)

    def test_six_heading_formats_are_actually_painted_in_dark_colors(self):
        colors = ("#91dfc8", "#80d3be", "#7fc7ba", "#bed0d9", "#b2c4d0", "#a1adbb")
        for level, color in enumerate(colors, 1):
            with self.subTest(level=level):
                self.render("#" * level + " MMMM 标题")
                block = self.block("MMMM 标题")
                self.assertEqual(block.blockFormat().headingLevel(), level)
                self.assertEqual(next(self.fragments(block)).charFormat().foreground().color().name(), color)
                self.assert_painted(self.editor.preview, color)
                self.assert_painted(self.editor.preview, "#111821", 1000)

    def test_code_and_table_native_formats_and_visible_pixels_are_dark(self):
        self.render("```python\nMMMM = 42\n```\n\n| MMMM header | Details |\n|---|---|\n| MMMM row | Value |")
        code = self.block("MMMM = 42")
        code_frame = QTextCursor(code).currentFrame().frameFormat()
        self.assertEqual(code_frame.background().color().name(), "#1b2532")
        self.assertEqual(code_frame.borderBrush().color().name(), "#324256")
        self.assertEqual(next(self.fragments(code)).charFormat().foreground().color().name(), "#dae5f2")
        table = QTextCursor(self.block("MMMM header")).currentTable()
        self.assertEqual(table.format().borderBrush().color().name(), "#354454")
        for row, color in ((0, "#20322f"), (1, "#151e29")):
            for column in range(table.columns()):
                cell = table.cellAt(row, column)
                fmt = cell.format().toTableCellFormat()
                self.assertEqual(fmt.background().color().name(), color)
                self.assertEqual(fmt.leftBorderBrush().color().name(), "#354454")
        for color in ("#1b2532", "#324256", "#dae5f2", "#20322f", "#151e29", "#354454", "#e6edf3"):
            with self.subTest(color=color):
                self.assert_painted(self.editor.preview, color)

    def test_quote_and_inline_code_have_real_dark_formats_and_pixels(self):
        self.render("> MMMM 引用正文\n\n正文 `MMMM inline()`")
        quote = self.block("MMMM 引用正文")
        self.assertEqual(quote.blockFormat().background().color().name(), "#1b2b2b")
        self.assertEqual(next(self.fragments(quote)).charFormat().foreground().color().name(), "#bbd2cf")
        inline = next(fragment for fragment in self.fragments(self.block("正文 MMMM inline()"))
                      if fragment.text() == "MMMM inline()")
        self.assertEqual(inline.charFormat().background().color().name(), "#263043")
        self.assertEqual(inline.charFormat().foreground().color().name(), "#edc6a7")
        for color in ("#1b2b2b", "#bbd2cf", "#263043", "#edc6a7"):
            with self.subTest(color=color):
                self.assert_painted(self.editor.preview, color)

    def test_links_replace_importer_dark_blue_without_losing_anchor_or_inline_code(self):
        self.render("[MMMM link](https://example.test/read) and [`MMMM code`](https://example.test/code)")
        fragments = list(self.fragments(self.editor.preview.document().begin()))
        link = next(fragment.charFormat() for fragment in fragments if fragment.text() == "MMMM link")
        self.assertEqual(link.anchorHref(), "https://example.test/read")
        self.assertEqual(link.foreground().color().name(), "#80d3be")
        inline = next(fragment.charFormat() for fragment in fragments if fragment.text() == "MMMM code")
        self.assertEqual(inline.anchorHref(), "https://example.test/code")
        self.assertTrue(inline.fontFixedPitch())
        self.assertEqual(inline.foreground().color().name(), "#edc6a7")
        self.assert_painted(self.editor.preview, "#80d3be")
        self.assert_painted(self.editor.preview, "#edc6a7")

    def test_plain_long_document_page_uses_same_light_text_on_dark_surface(self):
        text = "MMMM literal **not bold** <tag> " * 1000
        self.editor.setPlainText(text)
        self.editor.tabs.setCurrentIndex(1)
        self.assertTrue(self.editor._pages[0].plain)
        self.assertIn("**not bold**", self.editor.preview.toPlainText())
        self.assert_painted(self.editor.preview, "#e6edf3")
        self.assert_painted(self.editor.preview, "#111821", 1000)
        self.assertEqual(self.editor.toPlainText(), text)

    def test_png_pixels_are_not_recolored_or_inverted(self):
        image = QImage(60, 24, QImage.Format.Format_ARGB32)
        image.fill(QColor("#ffffff"))
        image.setPixelColor(0, 0, QColor("#000000"))
        image.setPixelColor(1, 0, QColor("#00ff00"))
        self.editor.paste_images(image)
        image_id = next(iter(self.editor.draft_images))
        loaded = self.editor.preview.document().resource(
            QTextDocument.ResourceType.ImageResource, QUrl("shiye-image:" + image_id))
        self.assertIsInstance(loaded, QImage)
        for x, expected in ((0, "#000000"), (1, "#00ff00"), (2, "#ffffff")):
            self.assertEqual(loaded.pixelColor(x, 0).name(), expected)
        self.assert_painted(self.editor.preview, "#ffffff", 100)
        self.assert_painted(self.editor.preview, "#111821", 1000)

    def test_editor_tool_buttons_remain_compact_under_inherited_button_padding(self):
        self.editor.setStyleSheet("QWidget {font-size:13px;} QPushButton {padding:9px 16px; min-height:30px;}")
        self.render(("# MMMM\n\nparagraph\n\n" * 1000))
        for button in (self.editor.image_button, self.editor.previous_page, self.editor.next_page):
            with self.subTest(button=button.text()):
                self.assertLessEqual(button.height(), 30)
                self.assertEqual(button.palette().color(QPalette.ColorRole.ButtonText).name(),
                                 "#e6edf3" if button.isEnabled() else "#a1adbb")


if __name__ == "__main__":
    unittest.main()
