"""Visible native light/dark switching without source edits or eager long parsing."""
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QUrl
from PySide6.QtGui import QColor, QImage, QPalette, QTextCursor, QTextDocument, QTextFormat
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from shiye.editor import NoteEditor, PAGE_CHARS
from shiye.theme import STYLE, dark_palette, normalize_theme, palette_for, style_for


COLORS = {
    "light": {
        "surface": "#ffffff", "text": "#253247", "muted": "#748296", "link": "#287c68",
        "headings": ("#287c68", "#2d7767", "#3c7167", "#3e5664", "#526475", "#687586"),
        "code_bg": "#f1f4f7", "code_border": "#d8e0e8", "code_text": "#35445a",
        "table_border": "#d2ddd7", "table_head": "#e8f2ed", "table_body": "#ffffff",
        "quote_bg": "#edf5f1", "quote_text": "#486b5e", "inline_bg": "#edf0f5", "inline_text": "#92542e",
    },
    "dark": {
        "surface": "#111821", "text": "#e6edf3", "muted": "#a1adbb", "link": "#80d3be",
        "headings": ("#91dfc8", "#80d3be", "#7fc7ba", "#bed0d9", "#b2c4d0", "#a1adbb"),
        "code_bg": "#1b2532", "code_border": "#324256", "code_text": "#dae5f2",
        "table_border": "#354454", "table_head": "#20322f", "table_body": "#151e29",
        "quote_bg": "#1b2b2b", "quote_text": "#bbd2cf", "inline_bg": "#263043", "inline_text": "#edc6a7",
    },
}


class ThemeSwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.store = Mock()
        self.store.get_image.return_value = None
        self.editor = NoteEditor(self.store)
        self.editor.setStyleSheet("QWidget {font-size:13px;}")
        self.editor.resize(820, 720)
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

    def block(self, text):
        block = self.editor.preview.document().begin()
        while block.isValid():
            if block.text() == text:
                return block
            block = block.next()
        self.fail(f"Missing native block {text!r}")

    @staticmethod
    def fragments(block):
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                yield fragment
            iterator += 1

    def assert_painted(self, widget, *colors):
        self.app.processEvents()
        image = widget.viewport().grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        raw = bytes(image.constBits())
        for color in colors:
            expected = QColor(color)
            pixel = bytes((expected.red(), expected.green(), expected.blue(), 255))
            self.assertGreaterEqual(raw.count(pixel), 5, f"{color} missing from shown {type(widget).__name__}")

    def test_theme_factories_default_light_and_keep_dark_compatibility(self):
        for name in (None, "", "unknown", "system", [], 123, "light", " LIGHT "):
            with self.subTest(name=name):
                self.assertEqual(normalize_theme(name), "light")
                self.assertEqual(style_for(name), style_for("light"))
                self.assertEqual(palette_for(name).color(QPalette.ColorRole.Window).name(), "#f6f7fa")
        for name in ("dark", "DARK", " dark "):
            self.assertEqual(normalize_theme(name), "dark")
        self.assertIn("#287c68", style_for("light"))
        self.assertEqual(STYLE, style_for("dark"))
        self.assertEqual(dark_palette(), palette_for("dark"))
        for theme, window, text, base in (("light", "#f6f7fa", "#253247", "#ffffff"),
                                          ("dark", "#0d1117", "#e6edf3", "#141c27")):
            palette = palette_for(theme)
            for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                for role, value in ((QPalette.ColorRole.Window, window), (QPalette.ColorRole.Text, text),
                                    (QPalette.ColorRole.Base, base)):
                    self.assertEqual(palette.color(group, role).name(), value)
            self.assertIn("QToolBar#topbar", style_for(theme))
            self.assertIn("QToolButton", style_for(theme))
        palette = palette_for("light")
        palette.setColor(QPalette.ColorRole.Text, QColor("red"))
        self.assertEqual(palette_for("light").color(QPalette.ColorRole.Text).name(), "#253247")

    def test_default_light_and_both_directions_paint_source_preview_and_native_palettes(self):
        self.editor.setPlainText("MMMM implicit body text 正文")
        for theme in ("light", "dark", "light", "dark"):
            self.editor.set_theme(theme)
            colors = COLORS[theme]
            for index, widget in ((0, self.editor.source), (1, self.editor.preview)):
                self.editor.tabs.setCurrentIndex(index)
                widget.clearFocus()
                self.app.processEvents()
                for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                    for role, key in ((QPalette.ColorRole.Base, "surface"), (QPalette.ColorRole.Text, "text"),
                                      (QPalette.ColorRole.PlaceholderText, "muted"), (QPalette.ColorRole.Link, "link")):
                        self.assertEqual(widget.palette().color(group, role).name(), colors[key])
                first = next(self.fragments(widget.document().begin())).charFormat()
                self.assertFalse(first.hasProperty(QTextFormat.Property.ForegroundBrush))
                self.assert_painted(widget, colors["surface"], colors["text"])
                self.assertAlmostEqual(widget.document().defaultFont().pointSizeF(), 11.5)
                self.assertEqual(widget.document().documentMargin(), 24)

    def test_placeholder_readonly_and_compact_controls_follow_theme_after_parent_repolish(self):
        self.editor.setPlaceholderText("MMMM 从这里开始记录")
        for theme in ("dark", "light", "dark"):
            self.editor.set_theme(theme)
            self.editor.setStyleSheet("QWidget {font-size:13px;} QPushButton {padding:9px 16px; min-height:30px;}")
            colors = COLORS[theme]
            self.editor.setPlainText("")
            self.editor.source.clearFocus()
            self.assert_painted(self.editor.source, colors["muted"], colors["surface"])
            self.editor.setPlainText("MMMM saved body")
            self.editor.setReadOnly(True)
            self.assert_painted(self.editor.source, colors["text"], colors["surface"])
            self.app.processEvents()
            for button in (self.editor.image_button, self.editor.previous_page, self.editor.next_page):
                self.assertLessEqual(button.sizeHint().height(), 30)
                self.assertEqual(button.palette().color(QPalette.ColorRole.ButtonText).name(),
                                 colors["text"] if button.isEnabled() else colors["muted"])
            self.editor.setReadOnly(False)

    def test_six_headings_switch_native_formats_and_actual_pixels_without_size_changes(self):
        document = self.render("\n\n".join("#" * level + f" MMMM heading {level}" for level in range(1, 7)))
        for theme in ("light", "dark", "light"):
            self.editor.set_theme(theme)
            for level, size in enumerate((24, 20, 17, 14.5, 12.5, 11.5), 1):
                block = self.block(f"MMMM heading {level}")
                fmt = next(self.fragments(block)).charFormat()
                color = COLORS[theme]["headings"][level - 1]
                self.assertEqual(fmt.foreground().color().name(), color)
                self.assertAlmostEqual(fmt.fontPointSize(), size)
                self.assertEqual(block.blockFormat().lineHeight(), 130)
                self.assert_painted(self.editor.preview, color)
            self.assertAlmostEqual(document.defaultFont().pointSizeF(), 11.5)
            self.assertEqual(document.documentMargin(), 24)

    def test_code_quote_inline_table_and_links_switch_native_formats_and_pixels(self):
        self.render("```python\nMMMM = 42\n```\n\n> MMMM quote\n\n"
                    "body `MMMM inline()` and [MMMM link](https://example.test/read) "
                    "and [`MMMM linked()`](https://example.test/code)\n\n"
                    "| MMMM header | Details |\n|---|---|\n| MMMM row | Value |")
        for theme in ("light", "dark", "light"):
            self.editor.set_theme(theme)
            colors = COLORS[theme]
            code = self.block("MMMM = 42")
            frame = QTextCursor(code).currentFrame().frameFormat()
            self.assertEqual(frame.background().color().name(), colors["code_bg"])
            self.assertEqual(frame.borderBrush().color().name(), colors["code_border"])
            self.assertEqual(frame.padding(), 12)
            self.assertEqual(next(self.fragments(code)).charFormat().foreground().color().name(), colors["code_text"])
            quote = self.block("MMMM quote")
            self.assertEqual(quote.blockFormat().background().color().name(), colors["quote_bg"])
            self.assertEqual(next(self.fragments(quote)).charFormat().foreground().color().name(), colors["quote_text"])
            body = self.block("body MMMM inline() and MMMM link and MMMM linked()")
            formats = {fragment.text(): fragment.charFormat() for fragment in self.fragments(body)}
            self.assertEqual(formats["MMMM link"].foreground().color().name(), colors["link"])
            self.assertEqual(formats["MMMM link"].anchorHref(), "https://example.test/read")
            for name in ("MMMM inline()", "MMMM linked()"):
                self.assertEqual(formats[name].background().color().name(), colors["inline_bg"])
                self.assertEqual(formats[name].foreground().color().name(), colors["inline_text"])
                self.assertTrue(formats[name].fontFixedPitch())
                self.assertEqual(formats[name].fontPointSize(), 10.5)
            self.assertEqual(formats["MMMM linked()"].anchorHref(), "https://example.test/code")
            table = QTextCursor(self.block("MMMM header")).currentTable()
            self.assertEqual(table.format().borderBrush().color().name(), colors["table_border"])
            for row in range(2):
                cell = table.cellAt(row, 0).format().toTableCellFormat()
                self.assertEqual(cell.background().color().name(), colors["table_head"] if row == 0 else colors["table_body"])
                self.assertEqual(cell.leftBorderBrush().color().name(), colors["table_border"])
            self.assert_painted(self.editor.preview, *(colors[key] for key in (
                "surface", "text", "code_bg", "code_border", "code_text", "quote_bg", "quote_text",
                "inline_bg", "inline_text", "link", "table_border", "table_head", "table_body")))

    def test_switch_preserves_source_selection_undo_modified_revision_and_emits_no_changes(self):
        original = "# Original heading\n\nA source paragraph."
        self.render(original)
        source = self.editor.source
        source.moveCursor(QTextCursor.MoveOperation.End)
        source.insertPlainText("\n\nEdited **body**.")
        cursor = source.textCursor()
        cursor.setPosition(18)
        cursor.setPosition(3, QTextCursor.MoveMode.KeepAnchor)
        source.setTextCursor(cursor)
        expected = source.toPlainText()
        revision = source.document().revision()
        changed = QSignalSpy(self.editor.textChanged)
        source_changed = QSignalSpy(source.textChanged)
        with patch.object(source, "setPlainText", side_effect=AssertionError("theme replaced source")), \
                patch.object(source.document(), "setPlainText", side_effect=AssertionError("theme replaced source document")):
            for theme in ("dark", "light", "dark"):
                self.editor.set_theme(theme)
                self.app.processEvents()
                self.assertEqual(source.toPlainText(), expected)
                self.assertEqual((source.textCursor().anchor(), source.textCursor().position()), (18, 3))
                self.assertEqual(source.document().revision(), revision)
                self.assertTrue(source.document().isModified())
                self.assertTrue(source.document().isUndoAvailable())
        self.assertEqual(changed.count(), 0)
        self.assertEqual(source_changed.count(), 0)
        source.undo()
        self.assertEqual(source.toPlainText(), original)
        source.redo()
        self.assertEqual(source.toPlainText(), expected)

    def test_source_scroll_selection_and_redo_survive_switch_when_preview_is_hidden(self):
        self.editor.setPlainText("\n".join(f"Source line {index}" for index in range(300)))
        source = self.editor.source
        source.moveCursor(QTextCursor.MoveOperation.End)
        source.insertPlainText(" edit")
        source.undo()
        self.assertTrue(source.document().isRedoAvailable())
        cursor = source.textCursor()
        cursor.setPosition(25)
        cursor.setPosition(10, QTextCursor.MoveMode.KeepAnchor)
        source.setTextCursor(cursor)
        source.verticalScrollBar().setValue(source.verticalScrollBar().maximum() // 2)
        position = source.verticalScrollBar().value()
        with patch.object(self.editor, "render", side_effect=AssertionError("hidden preview rendered")), \
                patch.object(source, "toPlainText", side_effect=AssertionError("hidden theme copied full source")):
            for theme in ("dark", "light"):
                self.editor.set_theme(theme)
                self.app.processEvents()
                self.assertEqual(source.verticalScrollBar().value(), position)
                self.assertEqual((source.textCursor().anchor(), source.textCursor().position()), (25, 10))
                self.assertTrue(source.document().isRedoAvailable())
        source.redo()
        self.assertTrue(source.toPlainText().endswith(" edit"))

    def test_visible_preview_switch_preserves_middle_scroll_and_bottom_following(self):
        self.render("\n\n".join(f"Paragraph {index}: MMMM reading position." for index in range(100)))
        scroll = self.editor.preview.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 1000)
        scroll.setValue(scroll.maximum() // 2)
        position = scroll.value()
        document = self.editor.preview.document()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            for theme in ("dark", "light"):
                self.editor.set_theme(theme)
                self.app.processEvents()
                self.assertLessEqual(abs(scroll.value() - position), 1)
            self.assertEqual(markdown.call_count, 2)
        scroll.setValue(scroll.maximum())
        for theme in ("dark", "light"):
            self.editor.set_theme(theme)
            self.app.processEvents()
            self.assertEqual(scroll.value(), scroll.maximum())

    def test_hidden_widget_only_invalidates_render_and_parses_once_when_shown(self):
        self.render("# MMMM heading\n\nBody text.")
        self.editor.hide()
        document = self.editor.preview.document()
        pages = self.editor._pages
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown, \
                patch.object(self.editor.preview, "format_markdown", wraps=self.editor.preview.format_markdown) as formatting, \
                patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("hidden full-text copy")):
            self.editor.set_theme("dark")
            self.editor.set_theme("light")
            self.editor.set_theme("dark")
            self.editor.render()
            QTest.qWait(180)
            markdown.assert_not_called()
            formatting.assert_not_called()
            self.assertEqual(self.editor._rendered_revision, -1)
            self.assertIsNone(self.editor._rendered_text)
            self.assertIs(self.editor._pages, pages)
            self.editor.show()
            QTest.qWait(200)
            self.assertEqual(markdown.call_count, 1)
        self.assert_painted(self.editor.preview, COLORS["dark"]["headings"][0], COLORS["dark"]["surface"])

    def test_long_current_page_recolors_without_reindexing_or_losing_image_drafts(self):
        text = "# MMMM Heading\n\nA paragraph **bold** and `code`.\n\n" * 2000
        self.editor.setPlainText(text)
        image = QImage(24, 16, QImage.Format.Format_ARGB32)
        image.fill(QColor("#ff00ff"))
        self.editor.source.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.paste_images(image)
        self.editor.change_page(2)
        self.app.processEvents()
        pages = self.editor._pages
        drafts = self.editor.draft_images
        index = self.editor._page_index
        page_source = self.editor._preview_source
        page_revision = self.editor._pages_revision
        scroll = self.editor.preview.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 2)
        position = scroll.value()
        changed = QSignalSpy(self.editor.textChanged)
        document = self.editor.preview.document()
        with patch.object(self.editor.source, "toPlainText", side_effect=AssertionError("switch reindexed full long source")), \
                patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            for theme in ("dark", "light"):
                self.editor.set_theme(theme)
                self.app.processEvents()
                self.assertIs(self.editor._pages, pages)
                self.assertIs(self.editor._preview_source, page_source)
                self.assertIs(self.editor.draft_images, drafts)
                self.assertEqual(self.editor._pages_revision, page_revision)
                self.assertEqual(self.editor._page_index, index)
                self.assertLessEqual(abs(scroll.value() - position), 1)
                self.assertTrue(self.editor.page_tools.isVisible())
                self.assert_painted(self.editor.preview, COLORS[theme]["surface"], COLORS[theme]["headings"][0])
            self.assertEqual(markdown.call_count, 2)
            for call in markdown.call_args_list:
                self.assertEqual(call.args[0], pages[index].text)
                self.assertLessEqual(len(call.args[0]), PAGE_CHARS)
        self.assertEqual(changed.count(), 0)
        self.assertEqual("".join(page.text for page in pages), self.editor.toPlainText())
        self.assertEqual(self.editor.images_for_save(), drafts)
        self.store.get_image.assert_not_called()

    def test_plain_long_page_switch_keeps_literal_content_and_horizontal_scroll(self):
        text = "MMMM literal **not bold** <tag> " * 2000
        self.render(text)
        self.assertTrue(self.editor._pages[0].plain)
        document = self.editor.preview.document()
        scroll = self.editor.preview.horizontalScrollBar()
        self.assertGreater(scroll.maximum(), 1000)
        scroll.setValue(80)
        with patch.object(document, "setMarkdown", side_effect=AssertionError("literal page parsed")):
            for theme in ("dark", "light"):
                self.editor.set_theme(theme)
                self.app.processEvents()
                self.assertEqual(scroll.value(), 80)
                self.assertIn("**not bold**", self.editor.preview.toPlainText())
                self.assert_painted(self.editor.preview, COLORS[theme]["surface"], COLORS[theme]["text"])
        self.assertEqual(self.editor.toPlainText(), text)

    def test_images_stay_original_and_nohtml_external_resource_rules_hold_in_both_themes(self):
        image = QImage(60, 24, QImage.Format.Format_ARGB32)
        image.fill(QColor("#ffffff"))
        image.setPixelColor(0, 0, QColor("#000000"))
        image.setPixelColor(1, 0, QColor("#00ff00"))
        self.editor.paste_images(image)
        image_id = next(iter(self.editor.draft_images))
        drafts = self.editor.draft_images.copy()
        for theme in ("dark", "light", "dark"):
            self.editor.set_theme(theme)
            loaded = self.editor.preview.document().resource(
                QTextDocument.ResourceType.ImageResource, QUrl("shiye-image:" + image_id))
            self.assertIsInstance(loaded, QImage)
            for x, expected in ((0, "#000000"), (1, "#00ff00"), (2, "#ffffff")):
                self.assertEqual(loaded.pixelColor(x, 0).name(), expected)
            self.assertEqual(self.editor.draft_images, drafts)
            self.assert_painted(self.editor.preview, "#ffffff")
        with patch("urllib.request.urlopen", side_effect=AssertionError("No network allowed")):
            self.render('<h1>literal HTML</h1>\n\n![blocked](file:///blocked)')
            for theme in ("light", "dark"):
                self.editor.set_theme(theme)
                self.assertIn("<h1>", self.editor.preview.toPlainText())
                self.assertEqual(self.editor.preview.document().begin().blockFormat().headingLevel(), 0)
                for uri in ("file:///blocked", "https://example.test/x", "shiye-image:../blocked"):
                    self.assertTrue(self.editor.preview.loadResource(QTextDocument.ResourceType.ImageResource, QUrl(uri)).isEmpty())
        self.store.get_image.assert_not_called()

    def test_same_or_normalized_theme_does_not_rerender_unchanged_document(self):
        document = self.render("# MMMM heading\n\nBody")
        revision = document.revision()
        with patch.object(document, "setMarkdown", wraps=document.setMarkdown) as markdown:
            for name in ("light", None, "unknown", " LIGHT "):
                self.editor.set_theme(name)
            self.assertEqual(document.revision(), revision)
            markdown.assert_not_called()
            self.editor.set_theme("dark")
            self.assertEqual(markdown.call_count, 1)
            self.editor.set_theme(" DARK ")
            self.editor.render()
            self.assertEqual(markdown.call_count, 1)
            self.editor.set_theme("unknown")
            self.assertEqual(markdown.call_count, 2)
        self.assert_painted(self.editor.preview, COLORS["light"]["surface"], COLORS["light"]["headings"][0])


if __name__ == "__main__":
    unittest.main()
