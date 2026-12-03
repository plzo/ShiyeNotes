"""Native Qt Markdown layout and security regressions, without external services."""
import hashlib
import struct
import unittest
import zlib
from unittest.mock import Mock, patch

from PySide6.QtCore import (QByteArray, QBuffer, QCoreApplication, QEvent,
                            QIODevice, QMimeData, Qt, QUrl)
from PySide6.QtGui import QImage, QTextBlockFormat, QTextCursor, QTextDocument, QTextFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from shiye.editor import NoteEditor


class MarkdownLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.store = Mock()
        self.store.get_image.return_value = None
        self.editor = NoteEditor(self.store)
        self.editor.set_theme("dark")
        # Exercise font inheritance under the application's smaller global font.
        self.editor.setStyleSheet("QWidget {font-size:13px;}")
        self.editor.resize(820, 660)
        self.editor.show()
        QTest.qWait(10)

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
        result = []
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                result.append(fragment)
            iterator += 1
        return result

    def test_body_uses_real_line_height_paragraph_spacing_and_reading_margins(self):
        text = "正文第一段，给每一条想法留出呼吸空间。\n\n第二段内容。"
        document = self.render(text)
        self.assertAlmostEqual(document.defaultFont().pointSizeF(), 11.5)
        self.assertEqual(document.documentMargin(), 24)
        self.assertEqual(self.editor.source.document().documentMargin(), 24)
        self.assertAlmostEqual(self.editor.source.font().pointSizeF(), 11.5)
        for block in self.blocks(document):
            fmt = block.blockFormat()
            self.assertEqual(fmt.lineHeightType(), QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            self.assertEqual(fmt.lineHeight(), 160)
            self.assertEqual(fmt.topMargin(), 7)
            self.assertEqual(fmt.bottomMargin(), 11)
        first, second = list(self.blocks(document))
        first_rect = document.documentLayout().blockBoundingRect(first)
        second_rect = document.documentLayout().blockBoundingRect(second)
        self.assertGreater(second_rect.top() - first_rect.top(), first_rect.height() * 1.5)
        self.assertEqual(self.editor.toPlainText(), text)

    def test_all_six_heading_levels_have_effective_fonts_colors_and_spacing(self):
        document = self.render("\n\n".join("#" * level + f" 标题 {level}" for level in range(1, 7)))
        expected = [(24, 700, "#91dfc8", 28, 14), (20, 700, "#80d3be", 24, 12),
                    (17, 600, "#7fc7ba", 20, 10), (14.5, 600, "#bed0d9", 18, 8),
                    (12.5, 600, "#b2c4d0", 16, 7), (11.5, 600, "#a1adbb", 14, 6)]
        for level, (size, weight, color, before, after) in enumerate(expected, 1):
            block = self.block(f"标题 {level}")
            fmt = block.blockFormat()
            self.assertEqual(fmt.headingLevel(), level)
            self.assertEqual((fmt.topMargin(), fmt.bottomMargin(), fmt.lineHeight()), (before, after, 130))
            char = self.fragments(block)[0].charFormat()
            self.assertAlmostEqual(char.font().pointSizeF(), size)
            self.assertEqual(char.fontWeight(), weight)
            self.assertEqual(char.foreground().color().name(), color)
            self.assertFalse(char.hasProperty(QTextFormat.Property.FontSizeAdjustment))
        layout = document.documentLayout()
        self.assertGreater(layout.blockBoundingRect(self.block("标题 1")).height(),
                           layout.blockBoundingRect(self.block("标题 6")).height())

    def test_lists_quotes_inline_code_and_links_keep_their_semantics(self):
        self.render("- 第一项\n  - 嵌套项\n- 第二项\n\n> 引用与 `inline()`\n\n"
                    "正文 **重点** 与 [链接](https://example.test/read)。")
        self.assertEqual(self.editor.preview.document().indentWidth(), 24)
        for text, indent in (("第一项", 1), ("嵌套项", 2), ("第二项", 1)):
            block = self.block(text)
            self.assertEqual(block.textList().format().indent(), indent)
            fmt = block.blockFormat()
            self.assertEqual((fmt.lineHeight(), fmt.topMargin(), fmt.bottomMargin()), (160, 3, 5))
        quote = self.block("引用与 inline()")
        self.assertEqual(quote.blockFormat().background().color().name(), "#1b2b2b")
        self.assertEqual(quote.blockFormat().leftMargin(), 20)
        inline = next(f.charFormat() for f in self.fragments(quote) if f.text() == "inline()")
        self.assertTrue(inline.fontFixedPitch())
        self.assertEqual(inline.fontPointSize(), 10.5)
        self.assertEqual(inline.background().color().name(), "#263043")
        self.assertGreater(inline.fontLetterSpacing(), 0)
        fragments = self.fragments(self.block("正文 重点 与 链接。"))
        self.assertEqual(next(f.charFormat().fontWeight() for f in fragments if f.text() == "重点"), 700)
        self.assertEqual(next(f.charFormat().anchorHref() for f in fragments if f.text() == "链接"),
                         "https://example.test/read")

    def test_code_has_native_frame_padding_and_handles_blank_or_indented_blocks(self):
        markdown = "```python\nprint(1)\n\nprint(2)\n```\n\n正文\n\n~~~\nplain code\n~~~\n\n    indented code"
        document = self.render(markdown)
        for text in ("print(1)", "print(2)", "plain code", "indented code"):
            block = self.block(text)
            self.assertTrue(block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage))
            fmt = block.blockFormat()
            self.assertEqual((fmt.lineHeight(), fmt.topMargin(), fmt.bottomMargin()), (145, 0, 0))
            frame = QTextCursor(block).currentFrame()
            self.assertIsNot(frame, document.rootFrame())
            self.assertEqual(frame.frameFormat().padding(), 12)
            self.assertEqual(frame.frameFormat().background().color().name(), "#1b2532")
            char = self.fragments(block)[0].charFormat()
            self.assertTrue(char.fontFixedPitch())
            self.assertEqual(char.font().pointSizeF(), 10.5)
        self.assertEqual(self.editor.toPlainText(), markdown)
        self.assertEqual(self.block("print(1)").next().text(), "")
        self.assertEqual(self.block("print(1)").next().blockFormat().lineHeight(), 145)

    def test_table_has_native_padding_borders_header_and_aligned_first_row(self):
        document = self.render("```\ncode\n```\n\n| 项目 | 说明 |\n|---|---|\n| 正文单元格 | 内容 |")
        first = self.block("项目")
        second = self.block("说明")
        table = QTextCursor(first).currentTable()
        self.assertIsNotNone(table)
        fmt = table.format()
        self.assertEqual(fmt.headerRowCount(), 1)
        self.assertEqual((fmt.cellPadding(), fmt.cellSpacing(), fmt.topMargin(), fmt.bottomMargin()), (8, 0, 12, 16))
        self.assertEqual(fmt.border(), 1)
        for row in range(2):
            for column in range(2):
                cell = table.cellAt(row, column).format().toTableCellFormat()
                self.assertEqual((cell.topPadding(), cell.bottomPadding(), cell.leftPadding(), cell.rightPadding()),
                                 (6, 6, 10, 10))
                self.assertEqual(cell.leftBorder(), 1)
                self.assertEqual(cell.background().color().name(), "#20322f" if row == 0 else "#151e29")
        self.assertEqual(self.fragments(first)[0].charFormat().fontWeight(), 600)
        self.assertEqual(self.fragments(self.block("正文单元格"))[0].charFormat().fontWeight(), 400)
        body_format = self.block("正文单元格").blockFormat()
        self.assertEqual((body_format.lineHeight(), body_format.topMargin(), body_format.bottomMargin()), (150, 2, 2))
        layout = document.documentLayout()
        self.assertLessEqual(abs(layout.blockBoundingRect(first).top() - layout.blockBoundingRect(second).top()), 3)

    def test_render_never_changes_source_selection_undo_modified_or_signals(self):
        source = self.editor.source
        self.render("# 原始标题\n\n**原文** 与 `code`\n")
        cursor = source.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        source.setTextCursor(cursor)
        source.insertPlainText("\n> 新段落")
        source.document().setModified(True)
        cursor = source.textCursor()
        cursor.setPosition(2)
        cursor.setPosition(6, QTextCursor.MoveMode.KeepAnchor)
        source.setTextCursor(cursor)
        text = source.toPlainText()
        undo = source.document().isUndoAvailable()
        with patch.object(self.editor, "textChanged") as changed:
            self.editor.render()
            self.assertFalse(changed.emit.called)
        self.assertEqual(source.toPlainText(), text)
        self.assertEqual((source.textCursor().anchor(), source.textCursor().position()), (2, 6))
        self.assertTrue(source.document().isModified())
        self.assertEqual(source.document().isUndoAvailable(), undo)
        source.undo()
        self.assertNotIn("新段落", source.toPlainText())

    def test_unchanged_content_is_not_rendered_again(self):
        document = self.render("# 标题\n\n内容")
        revision = document.revision()
        with patch.object(self.editor.preview, "format_markdown", wraps=self.editor.preview.format_markdown) as formatting:
            self.editor.render()
            self.editor.tabs.setCurrentIndex(0)
            self.editor.tabs.setCurrentIndex(1)
            self.editor.render()
            formatting.assert_not_called()
        self.assertEqual(document.revision(), revision)
        self.assertFalse(self.editor.render_timer.isActive())

    def test_rerender_keeps_scroll_position_and_bottom_following(self):
        self.render("\n\n".join(f"第 {i} 段：阅读进度应保持。" for i in range(100)))
        scroll = self.editor.preview.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 1000)
        self.assertEqual(scroll.value(), 0)
        scroll.setValue(scroll.maximum() // 2)
        position = scroll.value()
        self.editor.source.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.insertPlainText("\n\n追加一段")
        self.editor.render()
        self.app.processEvents()
        self.assertLessEqual(abs(scroll.value() - position), 1)
        scroll.setValue(scroll.maximum())
        self.editor.insertPlainText("\n\n底部新增")
        self.editor.render()
        self.app.processEvents()
        self.assertEqual(scroll.value(), scroll.maximum())
        self.editor.tabs.setCurrentIndex(0)
        self.editor.setPlainText("\n\n".join(f"另一条笔记 {i}" for i in range(100)))
        self.editor.tabs.setCurrentIndex(1)
        self.app.processEvents()
        self.assertGreater(scroll.maximum(), 1000)
        self.assertEqual(scroll.value(), 0)

    def test_pasted_image_remains_whitelisted_scaled_and_not_persisted(self):
        image = QImage(1440, 80, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.darkCyan)
        mime = QMimeData()
        mime.setImageData(image)
        self.editor.source.insertFromMimeData(mime)
        self.app.processEvents()
        raw = next(iter(self.editor.draft_images.values()))
        image_id = hashlib.sha256(raw).hexdigest()
        url = QUrl("shiye-image:" + image_id)
        loaded = self.editor.preview.document().resource(QTextDocument.ResourceType.ImageResource, url)
        self.assertIsInstance(loaded, QImage)
        self.assertEqual((loaded.width(), loaded.height()), (720, 40))
        self.assertTrue(any(f.charFormat().isImageFormat() for b in self.blocks(self.editor.preview.document())
                            for f in self.fragments(b)))
        self.assertEqual(self.editor.images_for_save(), {image_id: raw})
        self.assertIn("![图片](shiye-image:" + image_id + ")", self.editor.toPlainText())
        self.store.get_image.assert_not_called()

    def test_nohtml_and_external_local_resources_stay_blocked(self):
        uris = ("https://example.test/tracker.png", "http://example.test/a.png",
                "file:///C:/Windows/win.ini", "../notes.db", "data:image/png;base64,AA==",
                "qrc:/secret.png", "shiye-image:../../secret", "shiye-image:" + "a" * 63)
        raw_html = '<h1>不应成为标题</h1>\n<img src="file:///C:/Windows/win.ini">'
        with patch("urllib.request.urlopen", side_effect=AssertionError("No network allowed")):
            document = self.render(raw_html + "\n\n" + "\n\n".join(f"![blocked]({uri})" for uri in uris))
            self.assertIn("<h1>", document.toPlainText())
            self.assertTrue(all(b.blockFormat().headingLevel() == 0 for b in self.blocks(document)))
            for uri in uris:
                for kind in (QTextDocument.ResourceType.ImageResource, QTextDocument.ResourceType.StyleSheetResource):
                    result = self.editor.preview.loadResource(kind, QUrl(uri))
                    self.assertIsInstance(result, QByteArray)
                    self.assertTrue(result.isEmpty())
        self.store.get_image.assert_not_called()

    def test_image_size_check_happens_before_decoding(self):
        image = QImage(4, 4, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.white)
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        buffer.close()
        # A valid oversized IHDR must be rejected before pixel decoding.
        raw = bytes(data)
        header = raw[12:16] + struct.pack(">II", 100_000, 100_000) + raw[24:29]
        oversized = raw[:12] + header + struct.pack(">I", zlib.crc32(header)) + raw[33:]
        self.store.get_image.return_value = oversized
        result = self.editor.preview.loadResource(QTextDocument.ResourceType.ImageResource,
                                                 QUrl("shiye-image:" + "a" * 64))
        self.assertIsInstance(result, QByteArray)
        self.assertTrue(result.isEmpty())

    def test_external_links_still_require_confirmation_and_reject_local_urls(self):
        view = self.editor.preview
        with patch("shiye.editor.QDesktopServices.openUrl") as opened, \
                patch("shiye.editor.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as question:
            view.open_link(QUrl("https://example.test/read"))
            question.assert_called_once()
            opened.assert_not_called()
        with patch("shiye.editor.QDesktopServices.openUrl") as opened, \
                patch("shiye.editor.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            view.open_link(QUrl("https://example.test/read"))
            opened.assert_called_once()
            opened.reset_mock()
            for uri in ("file:///C:/Windows/win.ini", "javascript:alert(1)", "https://user:pass@example.test/"):
                view.open_link(QUrl(uri))
            opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
