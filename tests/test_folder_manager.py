"""Folder lifecycle, grouped assistant scopes and safe UI deletion choices."""
from pathlib import Path
import tempfile,unittest
from unittest.mock import patch
from PySide6.QtCore import QCoreApplication,QEvent,QPoint,Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication,QInputDialog,QMessageBox
from shiye.config import Settings
from shiye.store import Store,StaleNoteError
from shiye.ui_main import MainWindow
from shiye.ui_assistant import AssistantDialog
from shiye.ui_folders import FolderManagerDialog
from shiye.ui_note_tree import ID_ROLE
from shiye.reconcile import reconcile_snapshots
ROOT=Path(__file__).resolve().parents[1]


class FolderManagerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        self.root=Path(self.temp.name);self.store=Store(self.root);self.w=MainWindow(self.store,Settings(self.root))
        self.w.show();self.windows=[]
    def tearDown(self):
        for d in self.windows:d.close();d.deleteLater()
        self.w.dirty=False;self.w.close();self.w.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        from tests.fs_helpers import cleanup_temporary
        cleanup_temporary(self.temp)
    def seed(self):
        folder=self.store.create_folder('项目')
        a=self.store.save('全部条目','摘要在这里')
        b=self.store.save('文件夹条目','文件夹中的摘要')
        c=self.store.save('归档条目','归档摘要')
        self.store.move_notes([b['id']],folder_id=folder['id']);self.store.move_notes([c['id']],archived=True)
        return folder,a,b,c
    def test_rename_rejects_duplicate_and_stale_name_keeps_folder_id(self):
        folder,*_=self.seed();self.store.create_folder('Other')
        self.store.rename_folder(folder['id'],'项目新名称',expected_name='项目')
        self.assertEqual(self.store.folders()[1]['id'],folder['id'])
        with self.assertRaises(ValueError):self.store.rename_folder(folder['id'],'other')
        with self.assertRaises(StaleNoteError):self.store.rename_folder(folder['id'],'另一个',expected_name='项目')
    def test_delete_folder_release_retains_history_images_and_trash(self):
        folder,a,b,c=self.seed();self.store.save_version(b['id'])
        before=self.store.get(b['id'])
        result=self.store.delete_folder(folder['id'],expected_name='项目',expected_notes={b['id']:before['updated_at']})
        self.assertEqual(result['released'],1);self.assertEqual(self.store.location(b['id'])['folder_id'],'')
        self.assertTrue(self.store.get(b['id']));self.assertEqual(len(self.store.history(b['id'])),1)
        self.assertEqual(len(self.store.list()),2)
    def test_delete_folder_with_notes_only_trashes_and_backs_up(self):
        folder,a,b,c=self.seed();self.store.save_version(b['id'])
        result=self.store.delete_folder(folder['id'],trash_notes=True)
        self.assertEqual(self.store.get(b['id'])['deleted'],1)
        self.assertEqual(len(self.store.history(b['id'])),1);self.assertTrue(result['backup'].is_file())
        self.assertFalse(self.store.folders())
    def test_delete_folder_membership_or_backup_failure_is_atomic(self):
        folder,a,b,c=self.seed();expected={b['id']:self.store.get(b['id'])['updated_at']}
        self.store.move_notes([a['id']],folder_id=folder['id'])
        with self.assertRaises(StaleNoteError):self.store.delete_folder(folder['id'],expected_notes=expected)
        with patch.object(self.store,'backup',side_effect=OSError('disk full')):
            with self.assertRaises(OSError):self.store.delete_folder(folder['id'],trash_notes=True)
        self.assertEqual(len(self.store.list(folder_id=folder['id'])),2)
    def test_assistant_group_tree_collapses_and_switches_summary_without_scope_leak(self):
        folder,a,b,c=self.seed();self.w.current=self.store.get(b['id'])
        d=AssistantDialog(self.w);self.windows.append(d);d.show()
        self.assertEqual(d.notes.topLevelItemCount(),3)
        self.assertEqual(d.selected_ids(),{b['id']})
        group=d.notes.topLevelItem(2);self.assertIn('项目',group.text(0));group.setExpanded(False)
        d.scope_display.setCurrentIndex(1)
        self.assertIn('文件夹中的摘要',d.notes.note_item(b['id']).text(0));self.assertFalse(group.isExpanded())
        d.notes.topLevelItem(1).setCheckState(0,Qt.CheckState.Checked)
        self.assertEqual(d.selected_ids(),{b['id'],c['id']})
        self.assertTrue(all('body' in note and len(note['body'])<=400 for note in d.snapshot))
    def test_folder_window_create_rename_and_cancel_delete(self):
        d=FolderManagerDialog(self.w);self.windows.append(d);d.show()
        with patch.object(QInputDialog,'getText',return_value=('资料',True)):d.create_folder()
        identity=d.folder_id;self.assertIsNotNone(identity)
        with patch.object(QInputDialog,'getText',return_value=('重命名资料',True)):d.rename_folder()
        self.assertEqual(self.store.folders()[0]['name'],'重命名资料')
        with patch.object(QMessageBox,'exec',return_value=0):d.delete_folder()
        self.assertEqual(self.store.folders()[0]['id'],identity)
    def test_icon_grid_double_click_browses_only_confirm_selects_folder(self):
        folder,a,b,c=self.seed()
        d=FolderManagerDialog(self.w);self.windows.append(d);d.show();QTest.qWait(30)
        self.assertEqual(d.folders.viewMode(),d.folders.ViewMode.IconMode)
        self.assertFalse(d.confirm_button.isEnabled())
        item=d.folders.item(0)
        d.folders.setCurrentItem(item)
        self.assertTrue(d.confirm_button.isEnabled())
        self.assertIsNone(d.opened_folder)
        self.assertIsNone(self.w.location_folder)
        QTest.mouseClick(d.folders.viewport(),Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier,d.folders.visualItemRect(item).center())
        QTest.mouseDClick(d.folders.viewport(),Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier,d.folders.visualItemRect(item).center())
        QTest.qWait(25)
        self.assertIs(d.pages.currentWidget(),d.notes)
        self.assertEqual(d.notes.count(),1)
        self.w.set_location(folder_id=folder['id'])
        self.assertEqual(d.notes.item(0).text(),self.w.list_widget.item(0).text())
        self.assertEqual(d.notes.item(0).sizeHint(),self.w.list_widget.item(0).sizeHint())
        self.assertEqual(d.result(),0)
        self.assertTrue(d.folders.isHidden())
        d.confirm_button.click()
        self.assertEqual(d.opened_folder,folder['id'])
        self.assertEqual(d.result(),d.DialogCode.Accepted)

    def test_folder_commands_are_context_only_and_grid_selection_confirm_works(self):
        folder,*_=self.seed()
        d=FolderManagerDialog(self.w);self.windows.append(d);d.show();QTest.qWait(20)
        self.assertFalse(hasattr(d,'create_button'))
        self.assertFalse(hasattr(d,'rename_button'))
        self.assertFalse(hasattr(d,'delete_button'))
        self.assertFalse(hasattr(d,'open_button'))
        item=d.folders.item(0)
        menu=d.folder_menu(d.folders.visualItemRect(item).center())
        self.assertEqual({a.text() for a in menu.actions() if not a.isSeparator()},
                         {'新建文件夹…','打开','重命名…','删除文件夹…'})
        menu.close()
        empty=d.folder_menu(QPoint(d.folders.viewport().width()-5,d.folders.viewport().height()-5))
        self.assertEqual([a.text() for a in empty.actions()],['新建文件夹…'])
        empty.close()
        self.assertFalse(d.confirm_button.isEnabled())
        d.folders.setCurrentItem(item);d.confirm_button.click()
        self.assertEqual(d.opened_folder,folder['id'])

    def test_folder_cancel_does_not_switch_main_view(self):
        folder,*_=self.seed()
        with patch.object(FolderManagerDialog,'exec',return_value=FolderManagerDialog.DialogCode.Rejected):
            self.w.open_folder_manager()
        self.assertIsNone(self.w.location_folder)
        def select(dialog):
            dialog.folders.setCurrentRow(0)
            dialog.accept()
            return dialog.result()
        with patch.object(FolderManagerDialog,'exec',select):
            self.w.open_folder_manager()
        self.assertEqual(self.w.location_folder,folder['id'])

    def test_grid_context_delete_retains_both_release_and_trash_choices(self):
        import time
        for trash_notes in (False, True):
            with self.subTest(trash_notes=trash_notes):
                folder=self.store.create_folder('待删除'+str(trash_notes))
                note=self.store.save('待处理笔记','仍应保留正文')
                self.store.move_notes([note['id']],folder_id=folder['id'])
                d=FolderManagerDialog(self.w);self.windows.append(d);d.show()
                item=next(d.folders.item(i) for i in range(d.folders.count())
                          if d.folders.item(i).data(Qt.ItemDataRole.UserRole)==folder['id'])
                d.folders.setCurrentItem(item)
                def choose(box):
                    text='文件夹和笔记一起删除' if trash_notes else '仅删文件夹，保留笔记'
                    next(button for button in box.buttons() if button.text()==text).click()
                    return 0
                with patch.object(QMessageBox,'exec',choose):
                    menu=d.folder_menu(d.folders.visualItemRect(item).center())
                    next(action for action in menu.actions() if action.text()=='删除文件夹…').trigger()
                    menu.close()
                    deadline=time.monotonic()+4
                    while d.pending and time.monotonic()<deadline:QTest.qWait(10)
                self.assertFalse(d.pending)
                self.assertNotIn(folder['id'],{f['id'] for f in self.store.folders()})
                self.assertEqual(self.store.get(note['id'])['deleted'],int(trash_notes))
                self.assertEqual(self.store.get(note['id'])['body'],'仍应保留正文')
                d.close()

    def test_pin_and_unpin_never_ask_but_delete_still_confirms(self):
        note=self.store.save('置顶','内容');self.w.reload();self.w.select_all_visible()
        with patch('shiye.ui_main.confirm',side_effect=AssertionError('pin must not confirm')):
            self.w.bulk_notes('pin');self.w.bulk_notes('unpin')
        with patch('shiye.ui_main.confirm',return_value=False) as confirm:
            self.w.bulk_notes('trash');confirm.assert_called_once()
        self.assertFalse(self.store.get(note['id'])['deleted'])
    def test_search_scope_inbox_folder_archive_global_and_clear_query(self):
        folder,a,b,c=self.seed()
        self.w.reload()
        self.w.query.setText('摘要')
        self.w.keyword_refresh()
        self.assertEqual(set(self.w.visible_notes),{a['id']})
        for scope,identities in [('archive',{c['id']}),('folder:'+folder['id'],{b['id']}),('global',{a['id'],b['id'],c['id']})]:
            self.w.search_scope.setCurrentIndex(self.w.search_scope.findData(scope))
            self.assertEqual(set(self.w.visible_notes),identities)
        self.w.query.clear();self.w.keyword_refresh()
        self.assertEqual(set(self.w.visible_notes),{a['id']})
        self.w.set_location(folder_id=folder['id'])
        self.assertEqual(self.w.search_scope.currentData(),'folder:'+folder['id'])
        self.w.query.setText('摘要');self.w.keyword_refresh()
        self.assertEqual(set(self.w.visible_notes),{b['id']})

    def test_sync_folder_rename_and_other_edit_keep_new_name(self):
        folder,a,b,c=self.seed();base=self.store.snapshot()
        localroot=self.root/'local-rename';remoteroot=self.root/'remote-rename'
        localroot.mkdir();remoteroot.mkdir();(localroot/'notes.db').write_bytes(base);(remoteroot/'notes.db').write_bytes(base)
        local=Store(localroot);remote=Store(remoteroot)
        remote.rename_folder(folder['id'],'远端新名称');local.save('另一条改变',a['body'],note_id=a['id'])
        merged=reconcile_snapshots(base,local.snapshot(),remote.snapshot(),self.root/'rename-merge')
        resultroot=self.root/'renamed-result';resultroot.mkdir();(resultroot/'notes.db').write_bytes(merged['data'])
        self.assertEqual(Store(resultroot).folders()[0]['name'],'远端新名称')

    def test_sync_folder_delete_not_resurrected_when_other_device_edits_elsewhere(self):
        folder,a,b,c=self.seed();base=self.store.snapshot();localroot=self.root/'local';remoteroot=self.root/'remote'
        localroot.mkdir();remoteroot.mkdir();(localroot/'notes.db').write_bytes(base);(remoteroot/'notes.db').write_bytes(base)
        local=Store(localroot);remote=Store(remoteroot)
        local.delete_folder(folder['id']);remote.save('远端其他修改',a['body'],note_id=a['id'])
        merged=reconcile_snapshots(base,local.snapshot(),remote.snapshot(),self.root/'merge')
        resultroot=self.root/'result';resultroot.mkdir();(resultroot/'notes.db').write_bytes(merged['data']);result=Store(resultroot)
        self.assertFalse(result.folders());self.assertEqual(result.location(b['id'])['folder_id'],'')
        self.assertEqual(result.get(a['id'])['title'],'远端其他修改')
