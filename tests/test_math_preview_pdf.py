"""Formula Markdown scanning and complete PDF export regression tests."""
from pathlib import Path
import tempfile,unittest
from unittest.mock import patch
from PySide6.QtCore import QCoreApplication,QEvent,Qt
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from PySide6.QtGui import QTextDocument
from shiye.math_markdown import math_spans,math_markdown
from shiye.editor import NoteEditor,NotePreview,preview_pages
from shiye.store import Store
from shiye.pdf_export import export_note_pdf
ROOT=Path(__file__).resolve().parents[1]


class MathPreviewPdfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts');self.root=Path(self.temp.name)
        self.store=Store(self.root);self.editor=NoteEditor(self.store);self.editor.show();QTest.qWait(20)
    def tearDown(self):
        self.editor.close();self.editor.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        from tests.fs_helpers import cleanup_temporary
        cleanup_temporary(self.temp)
    def test_scanner_recognizes_math_and_excludes_code_and_escaped_delimiters(self):
        text=r'Inline \(x_1\), $y^2$ and \[\frac{a}{b}\]'+ '\n```tex\n'+r'\(notmath\)'+'\n```\n'+r'`$code$` and \$notmath'
        spans=math_spans(text)
        self.assertEqual([s.expression for s in spans],['x_1','y^2',r'\frac{a}{b}'])
        prepared,items=math_markdown(text);self.assertEqual(len(items),3);self.assertIn('```tex',prepared)
    def test_formula_images_render_in_preview_without_modifying_source(self):
        text=r'# 公式'+'\n\n'+r'行内 \(\mu_{\text{batch}}\) 与 \[\frac{x_i-\mu}{\sqrt{\sigma^2+\epsilon}}\]'
        self.editor.setPlainText(text);self.editor.tabs.setCurrentIndex(1);QTest.qWait(30)
        self.assertEqual(self.editor.toPlainText(),text)
        self.assertEqual(self.editor.preview.math_errors,0)
        self.assertEqual(self.editor.preview.math_rendered_count,2)
        self.assertGreaterEqual(len(self.editor.preview.math_images),2)
        self.assertNotIn('SHIYEMATH',self.editor.preview.toPlainText())
    def test_unsupported_formula_keeps_source_and_code_not_reinterpreted(self):
        text=r'\(\input{private-file}\)'+'\n\n```tex\n'+r'\(x^2\)'+'\n```'
        self.editor.setPlainText(text);self.editor.tabs.setCurrentIndex(1)
        self.assertIn(r'\input{private-file}',self.editor.preview.toPlainText())
        self.assertEqual(self.editor.preview.math_errors,1)
        self.assertFalse(self.editor.preview.math_images)
    def test_display_formula_not_split_at_page_boundary(self):
        formula='\\[\n\\begin{bmatrix}\n1 & 2\\\\\n3 & 4\n\\end{bmatrix}\n\\]\n'
        text='prefix\n'*148+formula+'tail\n'*200
        pages=preview_pages(text);self.assertEqual(''.join(p.text for p in pages),text)
        self.assertEqual(sum(formula in p.text for p in pages),1)
    def test_pdf_exports_full_content_without_touching_note_or_current_page(self):
        text='# 文档\n\n'+('## 一节\n\n正文内容。\n\n'*250)+r'\[\frac{a}{b}\]'
        self.editor.setPlainText(text);self.editor.tabs.setCurrentIndex(1)
        original_page=self.editor._page_index;revision=self.editor.source.document().revision()
        path=self.root/'完整.pdf';export_note_pdf(path,text,self.editor.image,title='完整导出')
        self.assertTrue(path.read_bytes().startswith(b'%PDF-'))
        self.assertGreater(path.stat().st_size,1000)
        self.assertEqual(self.editor.toPlainText(),text);self.assertEqual(self.editor._page_index,original_page)
        self.assertEqual(self.editor.source.document().revision(),revision)
    def test_pdf_two_color_themes_are_distinct_and_invalid_theme_rejected(self):
        from shiye.pdf_export import pdf_colors
        self.assertEqual(pdf_colors('black')['headings'],('#111111',)*6)
        self.assertEqual(pdf_colors('green')['headings'][0],'#287c68')
        self.assertEqual(pdf_colors('green')['base'],'#ffffff')
        for theme in ('black','green'):
            path=self.root/(theme+'.pdf')
            export_note_pdf(path,r'# 标题'+'\n\n'+r'\(x^2\)',self.editor.image,theme=theme)
            self.assertTrue(path.read_bytes().startswith(b'%PDF-'))
        with self.assertRaises(ValueError):export_note_pdf(self.root/'invalid.pdf','正文',self.editor.image,theme='unknown')
        self.assertFalse((self.root/'invalid.pdf').exists())

    def test_pdf_failed_publish_keeps_previous_file(self):
        path=self.root/'保留.pdf';path.write_bytes(b'previous pdf')
        import os
        original=os.replace
        def fail(source,target):
            if Path(target)==path:raise OSError('publish failed')
            return original(source,target)
        with patch('shiye.pdf_export.os.replace',side_effect=fail):
            with self.assertRaises(OSError):export_note_pdf(path,'# 文档',self.editor.image)
        self.assertEqual(path.read_bytes(),b'previous pdf')
