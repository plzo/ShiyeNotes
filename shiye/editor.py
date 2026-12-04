from __future__ import annotations

import hashlib
import re
from bisect import bisect_right
from pathlib import Path
from typing import NamedTuple

from PySide6.QtCore import QByteArray, QBuffer, QEvent, QIODevice, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import (QColor, QDesktopServices, QFont, QImage, QImageReader,
                           QKeySequence, QPalette, QTextBlockFormat, QTextCharFormat, QTextCursor,
                           QTextDocument, QTextFormat, QTextFrameFormat, QTextImageFormat, QTextLength)
from PySide6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QLabel, QMessageBox,
                               QPlainTextEdit, QPushButton, QSplitter, QTabWidget, QTextBrowser,
                               QVBoxLayout, QWidget)

from .theme import normalize_theme
from .math_markdown import math_markdown

IMAGE_ID = re.compile(r"^[a-f0-9]{64}$")
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 24_000_000
LONG_TEXT_CHARS = 30_000
LONG_TEXT_BLOCKS = 600
PAGE_CHARS = 12_000
PAGE_BLOCKS = 150
PAGE_TABLE_CELLS = 180
LONG_LINE_CHARS = 4096
# Dense tables need paging even below the ordinary size thresholds.
TABLE_PAGE_LINES = 80
# Also recognize nested/list fences conservatively: keeping an extra literal
# range together is preferable to parsing a code continuation as Markdown.
FENCE_START = re.compile(r"^[ \t]*(?:(?:[-+*]|\d+[.)])[ \t]+)?(`{3,}|~{3,})(.*)$")
QUOTE_PREFIX = re.compile(r"^(?: {0,3}>[ \t]?)+")


class PreviewPage(NamedTuple):
    text: str
    plain: bool = False
    hint: str = ""


def needs_paging(text):
    if len(text) > LONG_TEXT_CHARS or text.count("\n") >= LONG_TEXT_BLOCKS:
        return True
    table_lines = table_cells = 0
    for line in text.splitlines():
        if len(line) >= LONG_LINE_CHARS:
            return True
        if line.lstrip().startswith("|"):
            table_lines += 1
            table_cells += max(1, line.count("|") - 1)
            if table_lines > TABLE_PAGE_LINES or table_cells > PAGE_TABLE_CELLS:
                return True
    return False


def preview_pages(text):
    """Lossless, bounded slices; oversized fences are literal, never re-parsed."""
    pages = []
    pending = []
    chars = blocks = cells = 0

    def flush():
        nonlocal chars, blocks, cells
        if pending:
            pages.append(PreviewPage("".join(pending)))
            pending.clear()
        chars = blocks = cells = 0

    def add(unit, count, fenced=False):
        nonlocal chars, blocks, cells
        unit_cells = 0 if fenced or not unit.lstrip().startswith("|") else max(1, unit.count("|") - 1)
        long_line = any(len(line) >= LONG_LINE_CHARS for line in unit.splitlines())
        if long_line or len(unit) > PAGE_CHARS or count > PAGE_BLOCKS or unit_cells > PAGE_TABLE_CELLS:
            flush()
            hint = "超长代码块按纯文本分段显示" if fenced else "超长段落按纯文本分段显示"
            # splitlines retains all separators, including a final newline.
            chunk = []
            size = rows = 0
            for line in unit.splitlines(keepends=True):
                for offset in range(0, len(line), PAGE_CHARS):
                    piece = line[offset:offset + PAGE_CHARS]
                    if chunk and (size + len(piece) > PAGE_CHARS or rows >= PAGE_BLOCKS):
                        pages.append(PreviewPage("".join(chunk), True, hint))
                        chunk = []
                        size = rows = 0
                    chunk.append(piece)
                    size += len(piece)
                    rows += 1
            if chunk:
                pages.append(PreviewPage("".join(chunk), True, hint))
        else:
            if (chars + len(unit) > PAGE_CHARS or blocks + count > PAGE_BLOCKS
                    or cells + unit_cells > PAGE_TABLE_CELLS):
                flush()
            pending.append(unit)
            chars += len(unit)
            blocks += count
            cells += unit_cells

    lines = text.splitlines(keepends=True)
    line_offsets = []
    offset = 0
    for line in lines:
        line_offsets.append(offset)
        offset += len(line)
    # Keep a bounded display formula together at page boundaries, just like a
    # fenced code unit. Source page slices still concatenate byte-for-byte.
    from .math_markdown import math_spans
    display_spans = {bisect_right(line_offsets, span.start) - 1: span
                     for span in math_spans(text) if span.display}
    index = 0
    while index < len(lines):
        line = lines[index]
        formula = display_spans.get(index)
        if formula is not None:
            end = index + 1
            while end < len(lines) and line_offsets[end] < formula.end:
                end += 1
            add(''.join(lines[index:end]), end - index)
            index = end
            continue
        opening = FENCE_START.match(QUOTE_PREFIX.sub("", line).rstrip("\r\n"))
        # Backticks inside a backtick fence's info string are not a fence.
        if opening and not (opening[1][0] == "`" and "`" in opening[2]):
            marker = opening[1]
            closing = re.compile(r"^[ \t]*" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}[ \t]*$")
            end = index + 1
            while end < len(lines):
                if closing.match(QUOTE_PREFIX.sub("", lines[end]).rstrip("\r\n")):
                    end += 1
                    break
                end += 1
            add("".join(lines[index:end]), end - index, fenced=True)
            index = end
        else:
            add(line, 1)
            index += 1
    flush()
    return pages or [PreviewPage("")]


READING_FAMILIES = ["Microsoft YaHei UI", "Segoe UI", "sans-serif"]
CODE_FAMILIES = ["Cascadia Mono", "Consolas", "monospace"]
BODY_POINTS = 11.5
BODY_LINE_HEIGHT = 160
# Shared parameters drive both native document formats and widget surfaces.
DOCUMENT_COLORS = {
    "light": {
        "base": "#f6f7fa", "surface": "#ffffff", "text": "#253247", "muted": "#748296",
        "border": "#dce2e8", "alternate": "#f0f4f2", "button": "#edf2f0",
        "hover": "#e2eee8", "hover_border": "#9bbbad", "pressed": "#dcebe3",
        "selection": "#cce5dc", "selected_text": "#193f35", "link": "#287c68",
        "visited": "#665789", "code_bg": "#f1f4f7", "code_border": "#d8e0e8",
        "code_text": "#35445a", "table_border": "#d2ddd7", "table_head": "#e8f2ed",
        "table_body": "#ffffff", "quote_bg": "#edf5f1", "quote_text": "#486b5e",
        "inline_bg": "#edf0f5", "inline_text": "#92542e",
        "headings": ("#287c68", "#2d7767", "#3c7167", "#3e5664", "#526475", "#687586"),
    },
    "dark": {
        "base": "#0d1117", "surface": "#111821", "text": "#e6edf3", "muted": "#a1adbb",
        "border": "#2b3544", "alternate": "#151b23", "button": "#1b2532",
        "hover": "#263043", "hover_border": "#58766f", "pressed": "#20322f",
        "selection": "#254b46", "selected_text": "#e6edf3", "link": "#80d3be",
        "visited": "#bed0d9", "code_bg": "#1b2532", "code_border": "#324256",
        "code_text": "#dae5f2", "table_border": "#354454", "table_head": "#20322f",
        "table_body": "#151e29", "quote_bg": "#1b2b2b", "quote_text": "#bbd2cf",
        "inline_bg": "#263043", "inline_text": "#edc6a7",
        "headings": ("#91dfc8", "#80d3be", "#7fc7ba", "#bed0d9", "#b2c4d0", "#a1adbb"),
    },
}
# point size, weight, space before, space after (Qt logical pixels)
HEADING_STYLES = (
    (24, QFont.Weight.Bold, 28, 14),
    (20, QFont.Weight.Bold, 24, 12),
    (17, QFont.Weight.DemiBold, 20, 10),
    (14.5, QFont.Weight.DemiBold, 18, 8),
    (12.5, QFont.Weight.DemiBold, 16, 7),
    (11.5, QFont.Weight.DemiBold, 14, 6),
)


def set_editor_palette(widget, colors):
    # Implicit QTextDocument character colors and placeholders use the palette,
    # not just style-sheet foregrounds. Cover inactive/read-only controls too.
    palette = widget.palette()
    for role, key in (
        (QPalette.ColorRole.Window, "base"),
        (QPalette.ColorRole.WindowText, "text"),
        (QPalette.ColorRole.Base, "surface"),
        (QPalette.ColorRole.AlternateBase, "alternate"),
        (QPalette.ColorRole.Text, "text"),
        (QPalette.ColorRole.PlaceholderText, "muted"),
        (QPalette.ColorRole.Button, "button"),
        (QPalette.ColorRole.ButtonText, "text"),
        (QPalette.ColorRole.Highlight, "selection"),
        (QPalette.ColorRole.HighlightedText, "selected_text"),
        (QPalette.ColorRole.Link, "link"),
        (QPalette.ColorRole.LinkVisited, "visited"),
    ):
        palette.setColor(role, QColor(colors[key]))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(colors["muted"]))
    widget.setPalette(palette)


def text_surface_style(selector, colors):
    return (f"{selector} {{font-family:'Microsoft YaHei UI','Segoe UI'; "
            f"font-size:11.5pt; color:{colors['text']}; background:{colors['surface']}; "
            f"selection-color:{colors['selected_text']}; selection-background-color:{colors['selection']}; "
            f"padding:0; border:1px solid {colors['border']};}}")


def compact_button_style(colors):
    return (f"QPushButton {{color:{colors['text']}; background:{colors['button']}; "
            f"border:1px solid {colors['border']}; border-radius:5px; padding:3px 10px; min-height:20px;}} "
            f"QPushButton:hover {{background:{colors['hover']}; border-color:{colors['hover_border']};}} "
            f"QPushButton:pressed {{background:{colors['pressed']};}} "
            f"QPushButton:disabled {{color:{colors['muted']}; background:{colors['alternate']}; "
            f"border-color:{colors['border']};}}")


def reading_font():
    font = QFont()
    font.setFamilies(READING_FAMILIES)
    font.setPointSizeF(BODY_POINTS)
    return font


def markdown_text(text: str) -> bool:
    return bool(re.search(r"(?m)^(?:#{1,6}\s|[-*+]\s|\d+\.\s|>\s|```|\|.+\|)|!\[|\*\*[^*]+\*\*|\[[^\]]+\]\(", text))


class NotePreview(QTextBrowser):
    pasteRequested = Signal()

    def __init__(self, images, parent=None):
        super().__init__(parent)
        self.images = images
        self.math_images = {}
        self._math_cache = {}
        self._math_cache_pixels = 0
        self.math_errors = 0
        self.math_rendered_count = 0
        self.math_skipped_count = 0
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(self.open_link)
        # Local rules outrank the main window's 13px QWidget font. Layout itself
        # is applied below with Qt formats, not unsupported CSS line-height.
        self.set_theme("light")
        self.setFont(reading_font())
        self.document().setDefaultFont(reading_font())
        self.document().setDocumentMargin(24)
        self.document().setIndentWidth(24)
        self.document().setUndoRedoEnabled(False)

    def set_theme(self, name):
        self._colors = DOCUMENT_COLORS[normalize_theme(name)]
        set_editor_palette(self, self._colors)
        self.setStyleSheet(text_surface_style("QTextBrowser", self._colors))

    def set_math_markdown(self, text, *, text_color=None):
        """Native Markdown plus local generated formula images; source is untouched."""
        from .math_render import MathSyntaxError, render_math
        document = self.document()
        self.math_images = {}
        self.math_errors = 0
        self.math_rendered_count = 0
        from .math_markdown import math_spans, MAX_FORMULAS_PER_PAGE
        self.math_skipped_count = max(0, len(math_spans(text)) - MAX_FORMULAS_PER_PAGE)
        prepared, placeholders = math_markdown(text)
        page_pixels = 0
        document.setMarkdown(prepared, QTextDocument.MarkdownFeature.MarkdownDialectGitHub | QTextDocument.MarkdownFeature.MarkdownNoHTML)
        if text_color is not None:
            cursor = QTextCursor(document)
            cursor.select(QTextCursor.SelectionType.Document)
            color_format = QTextCharFormat()
            color_format.setForeground(QColor(text_color))
            cursor.mergeCharFormat(color_format)
        for token, span in placeholders:
            cursor = document.find(token)
            if cursor.isNull():
                continue
            key = (span.expression, self._colors['text'], BODY_POINTS, span.display)
            try:
                rendered = self._math_cache.get(key)
                if rendered is None:
                    rendered = render_math(span.expression, color=self._colors['text'],
                                           point_size=BODY_POINTS + (1.5 if span.display else 0))
                    pixels = rendered.image.width() * rendered.image.height()
                    if len(self._math_cache) >= 128 or self._math_cache_pixels + pixels > 8_000_000:
                        self._math_cache.clear()
                        self._math_cache_pixels = 0
                    self._math_cache[key] = rendered
                    self._math_cache_pixels += pixels
                pixels = rendered.image.width() * rendered.image.height()
                if page_pixels + pixels > 16_000_000:
                    raise MathSyntaxError('当前页公式图像预算已用完。')
                page_pixels += pixels
                identity = hashlib.sha256(repr(key).encode()).hexdigest()
                url = QUrl('shiye-math:' + identity)
                self.math_images[identity] = rendered.image
                document.addResource(QTextDocument.ResourceType.ImageResource, url, rendered.image)
                image_format = QTextImageFormat()
                image_format.setName(url.toString())
                image_format.setWidth(rendered.width)
                image_format.setHeight(rendered.height)
                image_format.setToolTip(span.expression)
                image_format.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
                cursor.insertImage(image_format)
                self.math_rendered_count += 1
            except MathSyntaxError:
                self.math_errors += 1
                cursor.insertText(text[span.start:span.end])
        self.format_markdown()

    @staticmethod
    def _is_code(block):
        # Qt marks both fenced (including language-less) and indented code.
        return block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage)

    def format_markdown(self):
        document = self.document()
        colors = self._colors
        # Code needs a real frame for padding. Collect ranges before inserting
        # frames, then work backwards so earlier cursor positions stay valid.
        code_ranges = []
        block = document.begin()
        while block.isValid():
            if not self._is_code(block):
                block = block.next()
                continue
            start = block.position()
            first_format = block.blockFormat()
            end = block
            block = block.next()
            while block.isValid() and self._is_code(block):
                end = block
                block = block.next()
            code_ranges.append((start, end.position() + end.length() - 1, first_format))

        code_frames = []
        for start, end, first_format in reversed(code_ranges):
            cursor = QTextCursor(document)
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            frame_format = QTextFrameFormat()
            frame_format.setBackground(QColor(colors["code_bg"]))
            frame_format.setBorder(1)
            frame_format.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
            frame_format.setBorderBrush(QColor(colors["code_border"]))
            frame_format.setPadding(12)
            frame_format.setTopMargin(10)
            frame_format.setBottomMargin(14)
            frame = cursor.insertFrame(frame_format)
            # insertFrame moves the first block's format to its outer spacer.
            frame.firstCursorPosition().setBlockFormat(first_format)
            code_frames.append(frame)

        tables = set()
        block = document.begin()
        while block.isValid():
            # Do not advance a cursor by characters through a changing document;
            # a fresh cursor per block cannot overrun the final/table block.
            cursor = QTextCursor(block)
            block_format = block.blockFormat()
            block_format.setLineHeight(BODY_LINE_HEIGHT, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            block_format.setTopMargin(7)
            block_format.setBottomMargin(11)
            heading = block_format.headingLevel()
            quote = block_format.intProperty(QTextFormat.Property.BlockQuoteLevel)
            code = self._is_code(block)
            table = cursor.currentTable()
            cell = table.cellAt(cursor) if table is not None else None

            if table is not None and table.objectIndex() not in tables:
                tables.add(table.objectIndex())
                table_format = table.format()
                table_format.setBorder(1)
                table_format.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
                table_format.setBorderBrush(QColor(colors["table_border"]))
                table_format.setBorderCollapse(True)
                table_format.setCellSpacing(0)
                table_format.setCellPadding(8)
                table_format.setTopMargin(12)
                table_format.setBottomMargin(16)
                table_format.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
                table_format.setHeaderRowCount(1)
                table.setFormat(table_format)
                for row in range(table.rows()):
                    for column in range(table.columns()):
                        table_cell = table.cellAt(row, column)
                        cell_format = table_cell.format().toTableCellFormat()
                        cell_format.setBorder(1)
                        cell_format.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
                        cell_format.setBorderBrush(QColor(colors["table_border"]))
                        cell_format.setTopPadding(6)
                        cell_format.setBottomPadding(6)
                        cell_format.setLeftPadding(10)
                        cell_format.setRightPadding(10)
                        cell_format.setBackground(QColor(colors["table_head"] if row == 0 else colors["table_body"]))
                        table_cell.setFormat(cell_format)

            if block.textList() is not None:
                block_format.setTopMargin(3)
                block_format.setBottomMargin(5)
            if cell is not None and cell.isValid():
                block_format.setTopMargin(2)
                block_format.setBottomMargin(2)
                block_format.setLineHeight(150, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
                # Qt's Markdown importer can leave an empty leading block in
                # the first cell. Keep it, but don't give it a full text line.
                if not block.text() and block.position() < cell.lastCursorPosition().block().position():
                    block_format.setTopMargin(0)
                    block_format.setBottomMargin(0)
                    block_format.setLineHeight(1, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                    spacer_char = QTextCharFormat()
                    spacer_char.setFontPointSize(1)
                    cursor.mergeBlockCharFormat(spacer_char)
            if quote:
                block_format.setBackground(QColor(colors["quote_bg"]))
                block_format.setLeftMargin(20 * quote)
                block_format.setRightMargin(12)
                block_format.setTopMargin(8)
                block_format.setBottomMargin(10)
            if code:
                block_format.setLineHeight(145, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
                block_format.setTopMargin(0)
                block_format.setBottomMargin(0)
                block_format.setLeftMargin(0)
                block_format.setRightMargin(0)
            elif 1 <= heading <= 6:
                size, weight, before, after = HEADING_STYLES[heading - 1]
                color = colors["headings"][heading - 1]
                block_format.setTopMargin(before)
                block_format.setBottomMargin(after)
                block_format.setLineHeight(130, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            cursor.setBlockFormat(block_format)

            cursor.setPosition(block.position())
            cursor.setPosition(block.position() + block.length() - 1, QTextCursor.MoveMode.KeepAnchor)
            char_format = QTextCharFormat()
            if code:
                char_format.setFontFamilies(CODE_FAMILIES)
                char_format.setFontPointSize(10.5)
                char_format.setFontFixedPitch(True)
                char_format.setForeground(QColor(colors["code_text"]))
            elif 1 <= heading <= 6:
                # FontSizeAdjustment overrides even explicit point sizes in Qt.
                # Clear it per fragment without losing inline links/emphasis.
                heading_fragments = []
                fragment_it = block.begin()
                while not fragment_it.atEnd():
                    fragment = fragment_it.fragment()
                    if fragment.isValid():
                        fragment_format = fragment.charFormat()
                        fragment_format.clearProperty(QTextFormat.Property.FontSizeAdjustment)
                        heading_fragments.append((fragment.position(), fragment.length(), fragment_format))
                    fragment_it += 1
                for position, length, fragment_format in heading_fragments:
                    heading_cursor = QTextCursor(document)
                    heading_cursor.setPosition(position)
                    heading_cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
                    heading_cursor.setCharFormat(fragment_format)
                char_format.setFontPointSize(size)
                char_format.setFontWeight(weight)
                char_format.setForeground(QColor(color))
            elif cell is not None and cell.isValid() and cell.row() == 0:
                char_format.setFontWeight(QFont.Weight.DemiBold)
                char_format.setForeground(QColor(colors["text"]))
            elif quote:
                char_format.setForeground(QColor(colors["quote_text"]))
            cursor.mergeCharFormat(char_format)

            if not code:
                # Keep emphasis, anchors and images intact. Snapshot ranges
                # before changing formats; the importer hard-codes dark blue
                # links, so the palette's Link role alone cannot fix contrast.
                inline_code = []
                links = []
                fragment_it = block.begin()
                while not fragment_it.atEnd():
                    fragment = fragment_it.fragment()
                    if fragment.isValid():
                        fragment_format = fragment.charFormat()
                        if fragment_format.fontFixedPitch():
                            inline_code.append((fragment.position(), fragment.length()))
                        if fragment_format.isAnchor() and not fragment_format.isImageFormat():
                            links.append((fragment.position(), fragment.length()))
                    fragment_it += 1
                for position, length in links:
                    link_cursor = QTextCursor(document)
                    link_cursor.setPosition(position)
                    link_cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
                    link_format = QTextCharFormat()
                    link_format.setForeground(QColor(colors["link"]))
                    link_cursor.mergeCharFormat(link_format)
                for position, length in inline_code:
                    inline_cursor = QTextCursor(document)
                    inline_cursor.setPosition(position)
                    inline_cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
                    inline_format = QTextCharFormat()
                    inline_format.setFontFamilies(CODE_FAMILIES)
                    inline_format.setFontPointSize(10.5)
                    inline_format.setBackground(QColor(colors["inline_bg"]))
                    inline_format.setForeground(QColor(colors["inline_text"]))
                    inline_format.setFontLetterSpacingType(QFont.SpacingType.AbsoluteSpacing)
                    inline_format.setFontLetterSpacing(0.2)
                    inline_cursor.mergeCharFormat(inline_format)
            block = block.next()

        for frame in code_frames:
            # Qt requires boundary blocks around frames. Collapse only empty
            # boundary blocks; actual content must never be hidden or removed.
            for spacer in (frame.firstCursorPosition().block().previous(),
                           frame.lastCursorPosition().block().next()):
                if spacer.isValid() and not spacer.text():
                    spacer_cursor = QTextCursor(spacer)
                    spacer_format = QTextBlockFormat()
                    spacer_format.setLineHeight(1, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                    spacer_cursor.setBlockFormat(spacer_format)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Paste):
            self.pasteRequested.emit()
            event.accept()
        else:
            super().keyPressEvent(event)

    def loadResource(self, kind, url):
        # Never resolve Markdown/HTML image URLs against the filesystem or network.
        value = url.toString()
        if kind == QTextDocument.ResourceType.ImageResource and value.startswith('shiye-math:'):
            identity = value[len('shiye-math:'):]
            if IMAGE_ID.fullmatch(identity):
                return self.math_images.get(identity, QByteArray())
        if kind == QTextDocument.ResourceType.ImageResource and value.startswith("shiye-image:"):
            image_id = value[len("shiye-image:"):]
            if IMAGE_ID.fullmatch(image_id):
                data = self.images(image_id)
                if data:
                    buffer = QBuffer()
                    buffer.setData(QByteArray(data))
                    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
                    reader = QImageReader(buffer, b"PNG")
                    size = reader.size()
                    if not size.isValid() or size.width() * size.height() > MAX_IMAGE_PIXELS:
                        return QByteArray()
                    image = reader.read()
                    if not image.isNull():
                        return image.scaledToWidth(720, Qt.TransformationMode.SmoothTransformation) if image.width() > 720 else image
        return QByteArray()

    def open_link(self, url):
        if url.scheme() in ("https", "http") and url.host() and not url.userInfo():
            if QMessageBox.question(self, "打开外部链接", "是否在默认浏览器打开这个链接？\n" + url.toDisplayString(), QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
                QDesktopServices.openUrl(url)
        elif url.toString().startswith("#"):
            self.scrollToAnchor(url.fragment())


class PasteEditor(QPlainTextEdit):
    pasted = Signal(bool)
    imagePasted = Signal(object)

    def _prepare_lines(self, text, reset=False):
        long_line = any(len(line) >= LONG_LINE_CHARS for line in text.splitlines())
        if long_line or reset:
            self.setLineWrapMode(self.LineWrapMode.NoWrap if long_line else self.LineWrapMode.WidgetWidth)

    def setPlainText(self, text):
        self._prepare_lines(text, reset=True)
        super().setPlainText(text)

    def insertPlainText(self, text):
        self._prepare_lines(text)
        super().insertPlainText(text)

    def insertFromMimeData(self, source):
        if self.isReadOnly():
            return
        if source.hasImage():
            self.imagePasted.emit(source.imageData())
            return
        if source.hasUrls():
            local = [url.toLocalFile() for url in source.urls() if url.isLocalFile()]
            if local:
                self.imagePasted.emit(local)
                return
        # Prefer Markdown/plain text over clipboard HTML, which may contain file URLs.
        text = source.text()
        self.insertPlainText(text)
        # Large pastes stay in source; do not scan or render the entire note.
        self.pasted.emit(len(text) <= LONG_TEXT_CHARS and not needs_paging(text) and markdown_text(text))


class NoteEditor(QWidget):
    textChanged = Signal()

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.store = store
        self.draft_images: dict[str, bytes] = {}
        self.readonly = False
        self._rendered_text = None
        self._rendered_revision = -1
        self._pages_revision = -1
        self._preview_source = None
        self._pages = []
        self._page_index = 0
        self._large_document = False
        self.preview_mode = "pages"
        self.split_mode = False
        self._page_offsets = [0]
        self._syncing_scroll = False
        self._switching_layout = False
        self._rendering = False
        self._single_render_requested = False
        self._loading = False
        self._theme = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.help_text = QLabel("Markdown 自动排版 · 支持直接粘贴截图或图片")
        self.help_text.setObjectName("muted")
        tools.addWidget(self.help_text, 1)
        self.help_text.hide()
        self.image_button = QPushButton("插入图片")
        self.image_button.setFixedHeight(28)
        self.image_button.clicked.connect(self.choose_images)
        self.image_button.hide()  # Pasting remains available; no toolbar height is reserved.
        self.tabs = QTabWidget()
        self.source = PasteEditor()
        self.source.setObjectName("body")
        self.source.setFont(reading_font())
        self.source.document().setDefaultFont(reading_font())
        self.source.document().setDocumentMargin(24)
        self.source.setTabStopDistance(32)
        self.preview = NotePreview(self.image)
        self.preview.pasteRequested.connect(lambda: self.source.insertFromMimeData(QApplication.clipboard().mimeData()))
        self.preview.setObjectName("notePreview")
        self.tabs.addTab(self.source, "编辑 Markdown")
        self.tabs.addTab(self.preview, "排版预览")
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.hide()
        self.split_button = QPushButton("左右对照")
        self.split_button.setCheckable(True)
        self.split_button.setAutoDefault(False)
        self.split_button.toggled.connect(self.set_split_mode)
        self.tabs.setCornerWidget(self.split_button, Qt.Corner.TopRightCorner)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.splitter, 1)
        self.page_tools = QWidget()
        page_layout = QHBoxLayout(self.page_tools)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(6)
        self.page_hint = QLabel("长文分段预览，正文完整保留")
        self.page_hint.setWordWrap(True)
        page_layout.addWidget(self.page_hint, 1)
        self.mode_button = QPushButton("切换单页")
        self.mode_button.setAutoDefault(False)
        self.mode_button.clicked.connect(self.toggle_preview_mode)
        page_layout.addWidget(self.mode_button)
        self.refresh_button = QPushButton("刷新单页")
        self.refresh_button.setAutoDefault(False)
        self.refresh_button.clicked.connect(self.refresh_single_preview)
        self.refresh_button.hide()
        page_layout.addWidget(self.refresh_button)
        self.previous_page = QPushButton("上一页")
        self.previous_page.clicked.connect(lambda: self.change_page(-1))
        page_layout.addWidget(self.previous_page)
        self.page_number = QLabel()
        page_layout.addWidget(self.page_number)
        self.next_page = QPushButton("下一页")
        self.next_page.clicked.connect(lambda: self.change_page(1))
        page_layout.addWidget(self.next_page)
        self.page_tools.hide()
        layout.addWidget(self.page_tools)
        self.setFocusProxy(self.source)
        self.render_timer = QTimer(self)
        self.render_timer.setSingleShot(True)
        self.render_timer.setInterval(160)
        self.render_timer.timeout.connect(self.render)
        self.source.textChanged.connect(self.changed)
        self.source.pasted.connect(self.after_paste)
        self.source.imagePasted.connect(self.paste_images)
        self.tabs.currentChanged.connect(self.tab_changed)
        self.scroll_timer = QTimer(self)
        self.scroll_timer.setSingleShot(True)
        self.scroll_timer.setInterval(75)
        self.scroll_timer.timeout.connect(self._sync_from_source)
        self.source.verticalScrollBar().valueChanged.connect(self._source_scrolled)
        self.preview.verticalScrollBar().valueChanged.connect(self._preview_scrolled)
        self.preview.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self._updating_palette = False
        self._theme_widgets = (self, self.source, self.preview, self.image_button,
                               self.previous_page, self.next_page, self.mode_button, self.refresh_button, self.split_button)
        for widget in self._theme_widgets:
            widget.installEventFilter(self)
        self.set_theme("light")

    def eventFilter(self, watched, event):
        # Qt's stylesheet repolish can restore the palette saved for the old
        # theme, even when CSS already paints the new colors. Restore implicit
        # text/placeholder/disabled roles too, without touching the document.
        if (event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange)
                and self._theme is not None and not self._updating_palette):
            self._updating_palette = True
            try:
                set_editor_palette(watched, DOCUMENT_COLORS[self._theme])
            finally:
                self._updating_palette = False
        return super().eventFilter(watched, event)

    def set_theme(self, name):
        """Recolor without editing source text, its undo stack or page/image caches."""
        name = normalize_theme(name)
        if name == self._theme:
            return
        self._theme = name
        colors = DOCUMENT_COLORS[name]
        set_editor_palette(self, colors)
        self.setStyleSheet(f"NoteEditor {{background:{colors['base']}; color:{colors['text']};}}")
        set_editor_palette(self.source, colors)
        self.source.setStyleSheet(text_surface_style("QPlainTextEdit#body", colors))
        self.preview.set_theme(name)
        self.tabs.setStyleSheet(
            f"QTabWidget::pane {{border:0; background:{colors['base']};}} "
            f"QTabBar::tab {{color:{colors['muted']}; background:{colors['base']}; "
            f"border:1px solid {colors['border']}; border-bottom:0; padding:5px 12px;}} "
            f"QTabBar::tab:selected {{color:{colors['text']}; background:{colors['surface']};}} "
            f"QTabBar::tab:hover {{color:{colors['text']}; background:{colors['button']};}}")
        for label in (self.help_text, self.page_hint, self.page_number):
            label.setStyleSheet(f"color:{colors['muted']};")
        for button in (self.image_button, self.previous_page, self.next_page, self.mode_button, self.refresh_button, self.split_button):
            set_editor_palette(button, colors)
            button.setStyleSheet(compact_button_style(colors))
        # Page text/indexing and draft images remain reusable. Only the rendered
        # native formats are stale; hidden previews must not parse even one page.
        self._rendered_text = None
        self._rendered_revision = -1
        if self._preview_visible():
            if self.preview_mode == "single" and self._is_large():
                self._single_render_requested = False
            self.render()

    def _preview_visible(self):
        return self.isVisible() and (self.split_mode or self.tabs.currentIndex() == 1)

    def set_split_mode(self, enabled):
        enabled = bool(enabled)
        if enabled == self.split_mode or self._switching_layout:
            return
        self.render_timer.stop()
        self.scroll_timer.stop()
        cursor = QTextCursor(self.source.textCursor())
        source_v = self.source.verticalScrollBar().value()
        source_h = self.source.horizontalScrollBar().value()
        preview_v = self.preview.verticalScrollBar().value()
        self._switching_layout = True
        self._syncing_scroll = True
        try:
            self.split_mode = enabled
            self.split_button.blockSignals(True)
            self.split_button.setChecked(enabled)
            self.split_button.setText("退出对照" if enabled else "左右对照")
            self.split_button.blockSignals(False)
            if enabled:
                # Move the same documents/widgets; never clone/reset the source.
                self.tabs.removeTab(self.tabs.indexOf(self.preview))
                self.tabs.removeTab(self.tabs.indexOf(self.source))
                self.splitter.addWidget(self.source)
                self.splitter.addWidget(self.preview)
                self.source.show()
                self.preview.show()
                self.splitter.setSizes([max(1, self.width() // 2)] * 2)
                self.splitter.show()
                # The empty tab bar retains the mode button without a third
                # source copy or a hidden page owning one of the editors.
                self.tabs.setMaximumHeight(self.split_button.sizeHint().height() + 8)
            else:
                self.tabs.setMaximumHeight(16777215)
                self.tabs.addTab(self.source, "编辑 Markdown")
                self.tabs.addTab(self.preview, "排版预览")
                self.tabs.setCurrentIndex(0)
                self.splitter.hide()
            self.source.setTextCursor(cursor)
            self.source.verticalScrollBar().setValue(source_v)
            self.source.horizontalScrollBar().setValue(source_h)
            self.preview.verticalScrollBar().setValue(preview_v)
        finally:
            self._syncing_scroll = False
            self._switching_layout = False
        if enabled:
            self.render()
            self.scroll_timer.start()
        else:
            self.page_tools.hide()
        self.source.setFocus()

    def toggle_preview_mode(self):
        self.set_preview_mode("single" if self.preview_mode == "pages" else "pages")

    def set_preview_mode(self, mode):
        if mode not in ("pages", "single"):
            raise ValueError("预览模式必须为 pages 或 single。")
        if mode == self.preview_mode:
            return True
        if mode == "single" and self._is_large():
            answer = QMessageBox.question(
                self, "整篇单页预览", "单页会排版完整正文，大文档可能耗时并暂时无响应。\n"
                "分页模式更流畅；单页编辑后需手动刷新，正文不会截断。是否继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return False
        self.render_timer.stop()
        self.preview_mode = mode
        self._single_render_requested = mode == "single"
        self._rendered_text = None
        self._rendered_revision = -1
        self.render(reset_scroll=True)
        return True

    def refresh_single_preview(self):
        self._single_render_requested = True
        self.render(reset_scroll=False)

    def _source_scrolled(self, *_):
        if self.split_mode and self._preview_visible() and not self._syncing_scroll and not self._rendering:
            self.scroll_timer.start()

    def _sync_from_source(self):
        if (not self.split_mode or not self._preview_visible() or self._syncing_scroll or
                self._pages_revision != self.source.document().revision()):
            return
        self._syncing_scroll = True
        try:
            position = self.source.firstVisibleBlock().position()
            if self.preview_mode == "pages" and self._page_offsets:
                index = min(len(self._pages) - 1, max(0, bisect_right(self._page_offsets, position) - 1))
                if index != self._page_index:
                    self._page_index = index
                    self.render(reset_scroll=True)
                start, end = self._page_offsets[index:index + 2]
                ratio = (position - start) / max(1, end - start)
            else:
                scrollbar = self.source.verticalScrollBar()
                ratio = scrollbar.value() / max(1, scrollbar.maximum())
            target = self.preview.verticalScrollBar()
            target.setValue(round(max(0, min(1, ratio)) * target.maximum()))
        finally:
            self._syncing_scroll = False

    def _preview_scrolled(self, value):
        if (not self.split_mode or not self._preview_visible() or self._syncing_scroll or self._rendering or
                self._pages_revision != self.source.document().revision()):
            return
        self.scroll_timer.stop()
        self._syncing_scroll = True
        try:
            scrollbar = self.preview.verticalScrollBar()
            ratio = value / max(1, scrollbar.maximum())
            target = self.source.verticalScrollBar()
            if self.preview_mode == "pages":
                start, end = self._page_offsets[self._page_index:self._page_index + 2]
                position = round(start + (end - start) * ratio)
                block = self.source.document().findBlock(min(position, self.source.document().characterCount() - 1))
                # QPlainTextEdit's scroll units are source display lines; this is
                # approximate for wrapped lines, exact for unwrapped plain code.
                target.setValue(block.firstLineNumber())
            else:
                target.setValue(round(ratio * target.maximum()))
        finally:
            self._syncing_scroll = False

    def closeEvent(self, event):
        self.render_timer.stop()
        self.scroll_timer.stop()
        super().closeEvent(event)

    def image(self, image_id):
        return self.draft_images.get(image_id) or self.store.get_image(image_id)

    def _is_large(self):
        document = self.source.document()
        return (self._large_document or document.characterCount() > LONG_TEXT_CHARS + 1
                or document.blockCount() > LONG_TEXT_BLOCKS)

    def changed(self):
        # No full-text copy, Markdown detection or indexing on each keystroke.
        self.textChanged.emit()
        if self._loading:
            return
        document = self.source.document()
        if document.isEmpty():
            self._large_document = False
            self.source.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        elif (self.source.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap
              and self.source.textCursor().block().length() > LONG_LINE_CHARS):
            self.source.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        if self._preview_visible():
            if self.preview_mode == "single" and self._is_large():
                # A deliberate whole-document render must not repeat on every
                # debounce after edits. Keep the last result until explicit refresh.
                self.render_timer.stop()
                self._single_render_requested = False
                self._update_page_tools()
            else:
                self.render_timer.start(650 if self._is_large() else 160)
        else:
            self.render_timer.stop()

    def tab_changed(self, index):
        if self._loading or self._switching_layout:
            return
        if index == 1 or self.split_mode:
            self.render()
        else:
            self.render_timer.stop()
            self.scroll_timer.stop()
            self.page_tools.hide()

    def hideEvent(self, event):
        self.render_timer.stop()
        self.scroll_timer.stop()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self._preview_visible():
            self.render_timer.start(650 if self._is_large() else 160)

    def _prepare_pages(self):
        revision = self.source.document().revision()
        if self._pages_revision == revision:
            return
        text = self.source.toPlainText()
        if text != self._preview_source:
            self._large_document = needs_paging(text)
            self._pages = preview_pages(text) if self._large_document else [PreviewPage(text)]
            self._page_offsets = [0]
            for page in self._pages:
                self._page_offsets.append(self._page_offsets[-1] + len(page.text.encode("utf-16-le")) // 2)
            self._page_index = min(self._page_index, len(self._pages) - 1)
            self._preview_source = text
        self._pages_revision = revision

    def _update_page_tools(self):
        self.page_tools.setVisible(self._preview_visible())
        single = self.preview_mode == "single"
        stale = single and self._rendered_revision != self.source.document().revision()
        self.mode_button.setText("切换分页" if single else "切换单页")
        self.refresh_button.setVisible(stale and self._is_large())
        self.previous_page.setVisible(not single)
        self.next_page.setVisible(not single)
        self.previous_page.setEnabled(self._page_index > 0)
        self.next_page.setEnabled(self._page_index + 1 < len(self._pages))
        self.page_number.setText("整篇单页" if single else f"第 {self._page_index + 1} / {max(1, len(self._pages))} 页")
        hint = self._pages[self._page_index].hint if self._pages else ""
        if single:
            text = "整篇单页预览，正文不截断" + (" · 正文或主题已变化，请刷新单页" if stale else "")
        else:
            text = "长文分段预览，正文完整保留" + (" · " + hint if hint else "")
        self.page_hint.setText(text + (" · 部分公式未识别或超出本页预算，已保留源码" if self.preview.math_errors or self.preview.math_skipped_count else "") +
                               (" · 左右滚动近似联动（分页跟随源码位置）" if self.split_mode else ""))

    def change_page(self, delta):
        if not self._preview_visible() or self.preview_mode != "pages":
            return
        self._prepare_pages()
        index = max(0, min(self._page_index + delta, len(self._pages) - 1))
        if index != self._page_index:
            self._page_index = index
            self.render(reset_scroll=True)
            if self.split_mode:
                self._preview_scrolled(0)

    def render(self, reset_scroll=False):
        self.render_timer.stop()
        # Even manually queued callbacks do zero parsing for a hidden preview.
        if self._loading or self._switching_layout or self._rendering or not self._preview_visible():
            return
        revision = self.source.document().revision()
        if revision == self._rendered_revision and not reset_scroll:
            self._update_page_tools()
            return
        if self.preview_mode == "single" and self._is_large() and not self._single_render_requested:
            self._update_page_tools()
            return
        self._prepare_pages()
        page = PreviewPage(self._preview_source) if self.preview_mode == "single" else self._pages[self._page_index]
        if page == self._rendered_text and not reset_scroll:
            self._rendered_revision = revision
            self._update_page_tools()
            return
        vertical = self.preview.verticalScrollBar()
        horizontal = self.preview.horizontalScrollBar()
        position = 0 if reset_scroll else vertical.value()
        horizontal_position = 0 if reset_scroll else horizontal.value()
        at_bottom = not reset_scroll and vertical.maximum() > 0 and position == vertical.maximum()
        self._rendering = True
        busy = self.preview_mode == "single" and self._large_document
        if busy:
            self.page_hint.setText("正在排版完整正文，请稍候；完成后可切回流畅分页…")
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            self.page_tools.repaint()
        self.preview.setUpdatesEnabled(False)
        document = self.preview.document()
        document.setLayoutEnabled(False)
        try:
            if page.plain:
                self.preview.setLineWrapMode(QTextBrowser.LineWrapMode.NoWrap)
                document.setPlainText(page.text)
            else:
                # Single mode is explicitly requested native Markdown, including
                # long code fences that the bounded pages show as plain source.
                self.preview.setLineWrapMode(QTextBrowser.LineWrapMode.WidgetWidth)
                self.preview.set_math_markdown(page.text)
            self._rendered_text = page
            self._rendered_revision = revision
        finally:
            document.setLayoutEnabled(True)
            self.preview.setUpdatesEnabled(True)
            self._single_render_requested = False
            self._rendering = False
            if busy:
                QApplication.restoreOverrideCursor()
        if reset_scroll:
            self.preview.setTextCursor(QTextCursor(document))
        document.documentLayout().documentSizeChanged.emit(document.documentLayout().documentSize())
        was_syncing = self._syncing_scroll
        self._syncing_scroll = True
        try:
            vertical.setValue(vertical.maximum() if at_bottom else position)
            horizontal.setValue(horizontal_position)
        finally:
            self._syncing_scroll = was_syncing
        self._update_page_tools()

    def after_paste(self, is_markdown):
        if is_markdown and not self._is_large() and not self.split_mode:
            self.tabs.setCurrentIndex(1)
            self.render()

    def toPlainText(self):
        return self.source.toPlainText()

    def setPlainText(self, text):
        self.render_timer.stop()
        self.scroll_timer.stop()
        if self.split_mode:
            self.set_split_mode(False)
        self.preview_mode = "pages"
        self._single_render_requested = False
        self.draft_images = {}
        self._rendered_text = None
        self._rendered_revision = -1
        self._pages_revision = -1
        self._preview_source = None
        self._pages = []
        self._page_offsets = [0]
        self._page_index = 0
        self._large_document = needs_paging(text)
        # Change tabs before source replacement so Qt never lays out a stale
        # preview or starts a full-document render during textChanged.
        self._loading = True
        try:
            self.tabs.setCurrentIndex(0)
            self.page_tools.hide()
            self.source.setPlainText(text)
        finally:
            self._loading = False
        self.preview.setTextCursor(QTextCursor(self.preview.document()))
        self.preview.verticalScrollBar().setValue(0)
        self.preview.horizontalScrollBar().setValue(0)
        # Open every note in Markdown source; preview is always an explicit action.

    def insertPlainText(self, text):
        self.source.insertPlainText(text)

    def setReadOnly(self, value):
        self.readonly = value
        self.source.setReadOnly(value)
        self.image_button.setEnabled(not value)

    def setPlaceholderText(self, text):
        self.source.setPlaceholderText(text)

    def setTabStopDistance(self, value):
        self.source.setTabStopDistance(value)

    def images_for_save(self):
        ids = set(re.findall(r"shiye-image:([a-f0-9]{64})", self.toPlainText()))
        return {key: value for key, value in self.draft_images.items() if key in ids}

    def choose_images(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "插入图片", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp *.gif)")
        if paths:
            self.paste_images(paths)

    def paste_images(self, value):
        if self.readonly:
            return
        try:
            images = []
            if isinstance(value, list):
                if len(value) > 10:
                    raise ValueError("一次最多粘贴 10 张图片。")
                for name in value:
                    path = Path(name)
                    if path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif") or not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
                        raise ValueError("只支持不超过 8 MiB 的图片文件；不读取其他类型附件。")
                    reader = QImageReader(str(path))
                    size = reader.size()
                    if not size.isValid() or size.width() * size.height() > MAX_IMAGE_PIXELS:
                        raise ValueError("图片尺寸无效或超过 2400 万像素。")
                    image = reader.read()
                    if image.isNull():
                        raise ValueError("无法读取这张图片。")
                    images.append(image)
            else:
                image = QImage(value)
                if image.isNull():
                    raise ValueError("剪贴板没有可用的图片。")
                images = [image]
            encoded = {}
            for image in images:
                if image.width() * image.height() > MAX_IMAGE_PIXELS:
                    raise ValueError("图片超过 2400 万像素，请缩小后再粘贴。")
                data = QByteArray()
                buffer = QBuffer(data)
                buffer.open(QIODevice.OpenModeFlag.WriteOnly)
                if not image.save(buffer, "PNG"):
                    raise ValueError("无法编码图片。")
                buffer.close()
                raw = bytes(data)
                if len(raw) > MAX_IMAGE_BYTES:
                    raise ValueError("图片编码后超过 8 MiB，请缩小后再粘贴。")
                encoded[hashlib.sha256(raw).hexdigest()] = raw
            self.draft_images.update(encoded)
            text = "\n".join(f"![图片](shiye-image:{image_id})" for image_id in encoded)
            self.source.insertPlainText("\n" + text + "\n")
            if not self.split_mode:
                self.tabs.setCurrentIndex(1)
            self.render()
        except (ValueError, TypeError, OSError) as exc:
            QMessageBox.warning(self, "插入图片", str(exc))
