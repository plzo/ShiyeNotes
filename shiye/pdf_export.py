"""PDF export via Qt's native paged painter; no browser or external renderer."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from PySide6.QtCore import QMarginsF
from PySide6.QtGui import QPageLayout, QPageSize, QPdfWriter

from .editor import DOCUMENT_COLORS, NotePreview, set_editor_palette


def pdf_colors(theme='black'):
    if theme not in ('black', 'green'):
        raise ValueError('PDF 配色必须是 black 或 green。')
    colors = dict(DOCUMENT_COLORS['light'])
    colors.update(base='#ffffff', surface='#ffffff')
    if theme == 'black':
        colors.update(text='#111111', muted='#555555', link='#111111', visited='#333333',
                      quote_text='#333333', code_text='#222222', inline_text='#222222',
                      table_head='#eeeeee', quote_bg='#f3f3f3', code_bg='#f5f5f5',
                      inline_bg='#eeeeee', headings=('#111111',) * 6)
    return colors


def export_note_pdf(path: Path, markdown: str, images, *, title='拾页笔记', theme='black') -> Path:
    """Export the complete current Markdown, including local images and formulas.

    Must run in the Qt GUI thread: QTextDocument formatting and image callbacks
    belong to the editor. A temporary file keeps an existing PDF intact on failure.
    """
    colors = pdf_colors(theme)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(prefix='.shiye-pdf-', suffix='.pdf', dir=path.parent)
    os.close(descriptor)
    staging = Path(filename)
    preview = None
    writer = None
    try:
        writer = QPdfWriter(str(staging))
        writer.setTitle(title)
        writer.setCreator('拾页 · AI Notes')
        writer.setResolution(96)
        writer.setPageLayout(QPageLayout(QPageSize(QPageSize.PageSizeId.A4),
                                        QPageLayout.Orientation.Portrait,
                                        QMarginsF(15, 15, 15, 15), QPageLayout.Unit.Millimeter))
        preview = NotePreview(images)
        preview.set_theme('light')
        preview._colors = colors
        set_editor_palette(preview, colors)
        document = preview.document()
        document.setLayoutEnabled(False)
        try:
            preview.set_math_markdown(markdown, text_color=colors['text'])
        finally:
            document.setLayoutEnabled(True)
        document.print_(writer)
        # Close the native PDF stream before atomically publishing on Windows.
        del writer
        writer = None
        if not staging.is_file() or staging.stat().st_size < 100:
            raise OSError('未生成有效 PDF；原文件未更改。')
        os.replace(staging, path)
        return path
    finally:
        writer = None
        if preview is not None:
            preview.deleteLater()
        staging.unlink(missing_ok=True)
