"""Numbered, compact, sortable note lists and pixel-wheel scrolling."""
from pathlib import Path
from unittest.mock import patch
import tempfile,unittest
from PySide6.QtCore import QCoreApplication,QEvent,Qt,QPoint,QPointF
from PySide6.QtGui import QContextMenuEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QAbstractItemView
from shiye.config import Settings
from shiye.store import Store
from shiye.ui_main import MainWindow
ROOT=Path(__file__).resolve().parents[1]


class NoteListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        self.root=Path(self.temp.name);self.store=Store(self.root);self.settings=Settings(self.root)
        for i in range(25):self.store.save(f'笔记{i:02d}','这是用于紧凑列表测试的一小段摘要。')
        self.w=MainWindow(self.store,self.settings);self.w.show();QTest.qWait(50)
    def tearDown(self):
        self.w.dirty=False;self.w.close();self.w.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        from tests.fs_helpers import cleanup_temporary
        cleanup_temporary(self.temp)
    def test_numbers_follow_sort_and_pin_stays_first(self):
        w=self.w
        self.assertTrue(w.list_widget.item(0).text().startswith('01.'))
        newest=w.list_widget.item(0).data(Qt.ItemDataRole.UserRole)
        QTest.mouseClick(w.sort_button, Qt.MouseButton.LeftButton)
        self.assertNotEqual(w.list_widget.item(0).data(Qt.ItemDataRole.UserRole),newest)
        self.store.set_pinned(newest,True);w.reload()
        self.assertEqual(w.list_widget.item(0).data(Qt.ItemDataRole.UserRole),newest)
        self.assertEqual(self.settings.get('list_sort'),'asc')
    def test_summary_and_single_line_modes_are_compact_and_persistent(self):
        w=self.w
        self.assertEqual(len(w.list_widget.item(0).text().splitlines()),3)
        self.assertLessEqual(w.list_widget.visualItemRect(w.list_widget.item(0)).height(),90)
        w.list_view_mode.setCurrentIndex(1);QTest.qWait(30)
        self.assertNotIn('\n',w.list_widget.item(0).text())
        self.assertLessEqual(w.list_widget.visualItemRect(w.list_widget.item(0)).height(),40)
        self.assertTrue(w.list_widget.item(0).toolTip())
        self.assertEqual(Settings(self.root).get('list_view_mode'),'titles')
    def test_compact_toolbar_frees_list_height_at_minimum_window_size(self):
        w = self.w
        w.resize(1080, 680)
        QTest.qWait(30)
        self.assertIs(w.query.parentWidget(), w.search_panel)
        self.assertIs(w.search_panel.parentWidget(), w.editor_panel)
        self.assertGreater(w.query.mapTo(w, QPoint(0, 0)).x(),
                           w.notes_panel.mapTo(w, w.notes_panel.rect().topRight()).x())
        self.assertLessEqual(w.list_widget.mapTo(w.notes_panel, QPoint(0, 0)).y(), 115)
        self.assertGreater(w.list_widget.viewport().height(), 390)
        self.assertLessEqual(w.sort_button.width(), 70)
        self.assertFalse(hasattr(w, 'bulk_bar'))
        self.assertFalse(hasattr(w, 'select_all_button'))

    def test_select_all_checkbox_tracks_native_and_filtered_selection(self):
        w = self.w
        w.list_widget.item(0).setSelected(True)
        self.assertFalse(w.select_all_checkbox.isChecked())
        QTest.mouseClick(w.select_all_checkbox, Qt.MouseButton.LeftButton)
        self.assertEqual(len(w.selected_note_ids()), 25)
        self.assertTrue(w.select_all_checkbox.isChecked())
        QTest.mouseClick(w.select_all_checkbox, Qt.MouseButton.LeftButton)
        self.assertFalse(w.selected_note_ids())
        w.query.setText('笔记00')
        w.keyword_refresh()
        QTest.mouseClick(w.select_all_checkbox, Qt.MouseButton.LeftButton)
        self.assertEqual(len(w.selected_note_ids()), 1)
        self.assertTrue(w.select_all_checkbox.isChecked())
        w.query.setText('找不到的标题')
        w.keyword_refresh()
        self.assertFalse(w.select_all_checkbox.isEnabled())
        self.assertFalse(w.select_all_checkbox.isChecked())

    def test_context_menu_uses_whole_multiselection_and_has_trash_actions(self):
        from PySide6.QtWidgets import QMenu
        w = self.w
        selected = [w.list_widget.item(i) for i in range(2)]
        for item in selected:
            item.setSelected(True)
        ids = set(w.selected_note_ids())
        point = w.list_widget.visualItemRect(selected[0]).center()
        menu = w.open_note_menu(point)
        actions = {action.text(): action for action in menu.actions()}
        self.assertIn('删除（移入回收站）', actions)
        with patch('shiye.ui_main.confirm', return_value=True):
            actions['置顶'].trigger()
        menu.close()
        self.assertEqual(set(w.selected_note_ids()), ids)
        self.assertTrue(all(self.store.get(note_id)['pinned'] for note_id in ids))
        with patch('shiye.ui_main.confirm', return_value=True):
            w.bulk_notes('trash')
        w.set_trash(True)
        item = w.list_widget.item(0)
        menu = w.open_note_menu(w.list_widget.visualItemRect(item).center())
        self.assertEqual({a.text() for a in menu.actions() if not a.isSeparator()}, {'置顶', '取消置顶', '恢复', '彻底删除…'})
        menu.close()

    def test_delete_in_editor_only_edits_text_not_selected_notes(self):
        w = self.w
        w.select_all_visible()
        w.body.setPlainText('正文删除键测试')
        cursor = w.body.source.textCursor()
        cursor.setPosition(0)
        w.body.source.setTextCursor(cursor)
        w.body.source.setFocus()
        with patch.object(w, 'bulk_notes') as bulk:
            QTest.keyClick(w.body.source, Qt.Key.Key_Delete)
            bulk.assert_not_called()
        self.assertEqual(w.body.toPlainText(), '文删除键测试')
        self.assertEqual(len(self.store.list()), 25)

    def test_context_menu_binds_versions_even_if_list_refreshes_while_open(self):
        w = self.w
        item = w.list_widget.item(0)
        note_id = item.data(Qt.ItemDataRole.UserRole)
        menu = w.open_note_menu(w.list_widget.visualItemRect(item).center())
        pin_action = next(action for action in menu.actions() if action.text() == '置顶')
        note = self.store.get(note_id)
        self.store.save('后台改变过的标题', note['body'], note_id=note_id, expected=note['updated_at'])
        w.reload()
        with patch('shiye.ui_main.confirm', return_value=True), patch('shiye.ui_main.error') as error:
            pin_action.trigger()
            error.assert_called_once()
        menu.close()
        self.assertFalse(self.store.get(note_id)['pinned'])

    def test_right_click_other_row_does_not_discard_dirty_draft_or_use_old_item(self):
        from PySide6.QtWidgets import QMenu
        w = self.w
        w.list_widget.setCurrentRow(0)
        w.body.insertPlainText('保留未保存草稿')
        self.assertTrue(w.dirty)
        original = w.current['id']
        item = w.list_widget.item(1)
        target = item.data(Qt.ItemDataRole.UserRole)
        point = w.list_widget.visualItemRect(item).center()
        QTest.mouseClick(w.list_widget.viewport(), Qt.MouseButton.RightButton,
                         Qt.KeyboardModifier.NoModifier, point)
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point,
                                  w.list_widget.viewport().mapToGlobal(point))
        QApplication.sendEvent(w.list_widget.viewport(), event)
        menu = w.list_widget.findChild(QMenu, 'noteContextMenu')
        self.assertIsNotNone(menu)
        menu.close()
        self.assertEqual(w.selected_note_ids(), [target])
        self.assertEqual(w.current['id'], original)
        self.assertIn('保留未保存草稿', w.body.toPlainText())
        self.assertTrue(w.dirty)

    def test_scrolling_uses_pixels_and_keeps_anchor_on_reload(self):
        w=self.w;view=w.list_widget
        self.assertEqual(view.verticalScrollMode(),QAbstractItemView.ScrollMode.ScrollPerPixel)
        view.verticalScrollBar().setValue(300);self.app.processEvents()
        first=view.itemAt(2,2).data(Qt.ItemDataRole.UserRole)
        w.reload();self.app.processEvents()
        self.assertEqual(view.itemAt(2,2).data(Qt.ItemDataRole.UserRole),first)
        before=view.verticalScrollBar().value()
        event=QWheelEvent(QPointF(10,10),QPointF(10,10),QPoint(0,0),QPoint(0,-120),Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.NoScrollPhase,False)
        QApplication.sendEvent(view.viewport(),event);QTest.qWait(150)
        self.assertGreater(view.verticalScrollBar().value(),before)


if __name__=='__main__':unittest.main()
