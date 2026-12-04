"""Explicit save/submit/version actions, focus layout and location views."""
from pathlib import Path
import tempfile,unittest
from unittest.mock import patch
from PySide6.QtCore import QCoreApplication,QEvent,Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiye.config import Settings
from shiye.store import Store
from shiye.ui_main import MainWindow
from shiye.ai import AI,ENRICH_BODY_CHARS
ROOT=Path(__file__).resolve().parents[1]


class SubmitFocusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        self.store=Store(Path(self.temp.name));self.settings=Settings(self.store.root)
        self.w=MainWindow(self.store,self.settings);self.w.show();QTest.qWait(20)
    def tearDown(self):
        self.w.dirty=False;self.w.close();self.w.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        from tests.fs_helpers import cleanup_temporary
        cleanup_temporary(self.temp)
    def test_ctrl_s_keeps_current_no_ai_or_automatic_history(self):
        w=self.w;w.title.setText('当前内容');w.body.setPlainText('# 正文\n保留编辑器')
        with patch.object(w,'request_classification') as ai:
            QTest.keyClick(w.body.source,Qt.Key.Key_S,Qt.KeyboardModifier.ControlModifier)
            self.assertIsNotNone(w.current)
            self.assertEqual(w.body.toPlainText(),'# 正文\n保留编辑器')
            ai.assert_not_called()
        self.assertFalse(w.dirty);self.assertFalse(self.store.history(w.current['id']))
        w.body.insertPlainText('再次保存');w.save_note()
        self.assertFalse(self.store.history(w.current['id']))
    def test_submit_after_ctrl_s_invokes_ai_only_then_and_opens_blank(self):
        w=self.w;self.settings.update(ai_consent=True,base_url='https://example.test/v1',model='fake',auto_classify=True)
        self.settings.set_secret('api_key','fake')
        w.body.setPlainText('正文的标题尚未填写')
        with patch.object(w,'request_classification') as ai:
            w.save_note();ai.assert_not_called()
            note=w.current.copy();self.assertTrue(w.submit_note());ai.assert_called_once()
            self.assertTrue(ai.call_args.kwargs['generate_title'])
        self.assertIsNone(w.current);self.assertFalse(w.body.toPlainText());self.assertFalse(self.store.history(note['id']))
    def test_save_version_snapshots_current_and_does_not_submit(self):
        w=self.w;w.title.setText('版本');w.body.setPlainText('手动快照内容')
        self.assertTrue(w.save_manual_version());note=w.current
        self.assertEqual(len(self.store.history(note['id'])),1)
        self.assertEqual(w.body.toPlainText(),'手动快照内容')
        w.body.insertPlainText('工作稿');w.save_note()
        self.assertEqual(len(self.store.history(note['id'])),1)
        self.assertFalse(hasattr(w,'delete_button'));self.assertFalse(hasattr(w,'pin_button'))
    def test_focus_keeps_same_editor_and_preview_paging_undo_selection(self):
        w=self.w;text='# 标题\n\n'+('长文本预览内容。\n'*5000)
        w.body.setPlainText(text);cursor=w.body.source.textCursor();cursor.setPosition(4);cursor.setPosition(8,QTextCursor.MoveMode.KeepAnchor);w.body.source.setTextCursor(cursor)
        editor=w.body;w.open_fullscreen_editor();QTest.qWait(30)
        self.assertIs(w.body,editor);self.assertFalse(w.sidebar.isVisible());self.assertFalse(w.notes_panel.isVisible())
        self.assertEqual((w.body.source.textCursor().anchor(),w.body.source.textCursor().position()),(4,8))
        w.body.tabs.setCurrentIndex(1);QTest.qWait(30)
        self.assertGreater(len(w.body._pages),1);self.assertTrue(w.body.next_page.isVisible())
        w.body.next_page.click();self.assertEqual(w.body._page_index,1)
        w.body.set_split_mode(True);QTest.qWait(20)
        self.assertTrue(w.fullscreen_button.isVisible())
        self.assertTrue(w.body.split_button.isVisible())
        w.exit_focus_mode();QTest.qWait(30)
        self.assertIs(w.body,editor);self.assertTrue(w.sidebar.isVisible());self.assertEqual(w.body.toPlainText(),text)
    def test_open_note_defaults_source_and_image_button_hidden(self):
        note=self.store.save('Markdown','# 标题\n\n**强调**')
        self.w.current=note;self.w.load_current()
        self.assertEqual(self.w.body.tabs.currentIndex(),0)
        self.assertFalse(self.w.body.image_button.isVisible())
    def test_folder_archive_and_move_out_selection(self):
        a=self.store.save('A','正文A');b=self.store.save('B','正文B')
        folder=self.store.create_folder('项目')
        self.w.reload();versions={n['id']:n['updated_at'] for n in (a,b)}
        self.w.move_selection([a['id']],versions,folder_id=folder['id'])
        self.assertEqual(self.w.list_widget.count(),1)
        self.w.set_location(folder_id=folder['id']);self.assertEqual(self.w.list_widget.count(),1)
        self.w.select_all_visible();self.assertEqual(self.w.selected_note_ids(),[a['id']])
        self.w.move_selection([a['id']],{a['id']:self.store.get(a['id'])['updated_at']})
        self.assertEqual(self.w.list_widget.count(),0)
        self.w.set_trash(False);self.assertEqual(self.w.list_widget.count(),2)
        self.w.move_selection([b['id']],{b['id']:b['updated_at']},archived=True)
        self.assertEqual(self.w.list_widget.count(),1)
        self.w.set_location(archived=True);self.assertEqual(self.w.list_widget.count(),1)
    def test_ai_naming_classification_uses_only_prefix_not_search_or_store(self):
        note={'title':'临时','body':'前'*ENRICH_BODY_CHARS+'后文唯一内容','category':'未分类','tags':[]}
        ai=AI('https://example.test/v1','fake','fake')
        with patch.object(ai,'complete',return_value={'title':'合适标题','category':'测试','tags':['标签']}) as request:
            ai.enrich(note)
            data=request.call_args.args[1]
            self.assertEqual(data['note']['body'],'前'*ENRICH_BODY_CHARS)
            self.assertTrue(data['body_is_excerpt']);self.assertIn('后文唯一内容',note['body'])
