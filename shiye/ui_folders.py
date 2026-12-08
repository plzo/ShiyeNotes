"""Icon-grid folder browser. Browse locally; only Confirm switches the main view."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox,
                               QHBoxLayout, QInputDialog, QLabel, QListWidget,
                               QListWidgetItem, QMenu, QMessageBox, QPushButton,
                               QStackedWidget, QStyle, QVBoxLayout)

from .note_list import NoteList, note_list_item
from .ui_common import error


class FolderManagerDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.store = main.store
        self.folder_id = None
        self.browsed_folder = None
        self.pending = False
        self.opened_folder = None
        self.folders_snapshot = {}
        self.setWindowTitle('文件夹 · 拾页')
        self.resize(860, 590)
        root = QVBoxLayout(self)
        navigation = QHBoxLayout()
        self.back_button = QPushButton('← 文件夹')
        self.back_button.setAutoDefault(False)
        self.back_button.clicked.connect(self.show_grid)
        navigation.addWidget(self.back_button)
        self.details = QLabel('文件夹')
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        navigation.addWidget(self.details, 1)
        self.display_mode = QComboBox()
        self.display_mode.addItem('显示摘要', 'summary')
        self.display_mode.addItem('仅标题', 'titles')
        self.display_mode.setCurrentIndex(1 if main.settings.get('list_view_mode', 'summary') == 'titles' else 0)
        self.display_mode.currentIndexChanged.connect(self.refresh_notes)
        navigation.addWidget(self.display_mode)
        root.addLayout(navigation)
        self.pages = QStackedWidget()
        self.folders = QListWidget()
        self.folders.setObjectName('folderGrid')
        self.folders.setViewMode(QListWidget.ViewMode.IconMode)
        self.folders.setMovement(QListWidget.Movement.Static)
        self.folders.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.folders.setFlow(QListWidget.Flow.LeftToRight)
        self.folders.setWrapping(True)
        self.folders.setWordWrap(True)
        self.folders.setIconSize(QSize(56, 56))
        self.folders.setGridSize(QSize(144, 116))
        self.folders.setSpacing(8)
        self.folders.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.folders.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.folders.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.folders.customContextMenuRequested.connect(self.folder_menu)
        self.folders.currentItemChanged.connect(self.select_folder)
        self.folders.itemSelectionChanged.connect(lambda: self.select_folder(self.folders.currentItem()))
        self.folders.itemDoubleClicked.connect(self.open_folder)
        self.pages.addWidget(self.folders)
        self.notes = NoteList()
        self.notes.setObjectName('notesList')
        self.notes.setWordWrap(False)
        self.notes.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.notes.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.notes.customContextMenuRequested.connect(self.content_menu)
        self.pages.addWidget(self.notes)
        root.addWidget(self.pages, 1)
        self.hint = QLabel('双击文件夹浏览笔记；右键空白处新建，右键文件夹重命名或删除。选中后点击“确定”切换主界面。')
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Close)
        self.confirm_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.confirm_button.setText('确定')
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.setDefault(False)
        self.buttons.button(QDialogButtonBox.StandardButton.Close).setText('关闭')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self.refresh(getattr(main, 'location_folder', None))
        self.show_grid()
        if not getattr(main, 'location_folder', None):
            self.folders.clearSelection()
            self.folders.setCurrentItem(None)
            self.select_folder(None)

    def refresh(self, selected=None):
        selected = selected or self.folder_id
        self.folders.clear()
        self.folders_snapshot = {folder['id']: folder for folder in self.store.folders()}
        icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        for folder in self.folders_snapshot.values():
            item = QListWidgetItem(icon, folder['name'])
            item.setData(Qt.ItemDataRole.UserRole, folder['id'])
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            item.setToolTip(folder['name'])
            self.folders.addItem(item)
            if folder['id'] == selected:
                self.folders.setCurrentItem(item)
        if self.browsed_folder not in self.folders_snapshot:
            self.browsed_folder = None
        if self.browsed_folder:
            self.pages.setCurrentWidget(self.notes)
            self.folder_id = self.browsed_folder
            self.refresh_notes()
        else:
            self.show_grid()
        self.confirm_button.setEnabled(self.folder_id in self.folders_snapshot)

    def select_folder(self, item=None, previous=None):
        if self.pages.currentWidget() is self.folders:
            self.folder_id = item.data(Qt.ItemDataRole.UserRole) if item is not None and item.isSelected() else None
            self.confirm_button.setEnabled(self.folder_id in self.folders_snapshot)

    def show_grid(self):
        self.browsed_folder = None
        self.pages.setCurrentWidget(self.folders)
        self.notes._wheel.stop()
        self.back_button.hide()
        self.display_mode.hide()
        self.details.setText(f'文件夹 · {len(self.folders_snapshot)} 个')
        self.select_folder(self.folders.currentItem())

    def open_folder(self, item=None):
        identity = item.data(Qt.ItemDataRole.UserRole) if isinstance(item, QListWidgetItem) else self.folder_id
        if identity not in self.folders_snapshot:
            return
        self.folder_id = self.browsed_folder = identity
        self.pages.setCurrentWidget(self.notes)
        self.back_button.show()
        self.display_mode.show()
        self.refresh_notes()
        self.confirm_button.setEnabled(True)

    def refresh_notes(self, *_):
        if self.browsed_folder not in self.folders_snapshot:
            return
        self.notes._wheel.stop()
        self.notes.clear()
        notes = self.store.list(folder_id=self.browsed_folder, summary=True)
        if self.main.settings.get('list_sort', 'desc') == 'asc':
            notes.sort(key=lambda note: (not bool(note.get('pinned')), note['updated_at']))
        for number, note in enumerate(notes, 1):
            self.notes.addItem(note_list_item(note, number, titles_only=self.display_mode.currentData() == 'titles'))
        self.details.setText(self.folders_snapshot[self.browsed_folder]['name'] + f' · {len(notes)} 条笔记')

    def folder_menu(self, point):
        if self.pending:
            return
        item = self.folders.itemAt(point)
        if item is not None:
            self.folders.setCurrentItem(item)
        else:
            self.folders.clearSelection()
            self.folders.setCurrentItem(None)
            self.folder_id = None
            self.confirm_button.setEnabled(False)
        menu = QMenu(self)
        menu.setObjectName('folderContextMenu')
        menu.addAction('新建文件夹…', self.create_folder)
        if item is not None:
            menu.addSeparator()
            menu.addAction('打开', self.open_folder)
            menu.addAction('重命名…', self.rename_folder)
            menu.addAction('删除文件夹…', self.delete_folder)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.popup(self.folders.viewport().mapToGlobal(point))
        return menu

    def content_menu(self, point):
        if self.pending:
            return
        menu = QMenu(self)
        menu.addAction('返回文件夹', self.show_grid)
        menu.addSeparator()
        menu.addAction('重命名当前文件夹…', self.rename_folder)
        menu.addAction('删除当前文件夹…', self.delete_folder)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.popup(self.notes.viewport().mapToGlobal(point))
        return menu

    def create_folder(self):
        name, accepted = QInputDialog.getText(self, '新建文件夹', '文件夹名称')
        if not accepted:
            return
        try:
            folder = self.store.create_folder(name)
            self.browsed_folder = None
            self.refresh(folder['id'])
        except Exception as exc:
            error(self, exc)

    def rename_folder(self):
        folder = self.folders_snapshot.get(self.folder_id)
        if folder is None:
            return
        name, accepted = QInputDialog.getText(self, '重命名文件夹', '新名称', text=folder['name'])
        if not accepted:
            return
        try:
            self.store.rename_folder(folder['id'], name, expected_name=folder['name'])
            self.refresh(folder['id'])
        except Exception as exc:
            error(self, exc)

    def delete_folder(self):
        folder = self.folders_snapshot.get(self.folder_id)
        if folder is None:
            return
        locations = self.store.locations()
        members = [note for note in self.store.list(all_locations=True, summary=True)
                   + self.store.list(trash=True, summary=True)
                   if locations.get(note['id'], {}).get('folder_id') == folder['id']]
        expected = {note['id']: note['updated_at'] for note in members}
        box = QMessageBox(self)
        box.setWindowTitle('删除文件夹')
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f'删除“{folder["name"]}”？其中有 {sum(not note["deleted"] for note in members)} 条活动笔记。')
        box.setInformativeText('仅删除文件夹：活动笔记移回全部笔记。\n同时删除笔记：活动笔记移入回收站，删除前备份。\n已有回收站笔记不恢复，不永久删除任何笔记。')
        release = box.addButton('仅删文件夹，保留笔记', QMessageBox.ButtonRole.AcceptRole)
        trash = box.addButton('文件夹和笔记一起删除', QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton('取消', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        chosen = box.clickedButton()
        if chosen not in (release, trash):
            return
        trash_with_notes = chosen == trash
        self.pending = True
        self.setEnabled(False)
        def complete(result=None, failure=None):
            self.pending = False
            self.setEnabled(True)
            if failure:
                error(self, failure)
            else:
                self.folder_id = None
            self.refresh()
        try:
            self.main.jobs.submit(
                lambda: self.store.delete_folder(folder['id'], trash_notes=trash_with_notes,
                                                 expected_name=folder['name'], expected_notes=expected),
                complete, lambda message: complete(failure=message))
        except Exception as exc:
            complete(failure=str(exc))

    def accept(self):
        if self.pending:
            return
        folder_id = self.folder_id if self.browsed_folder else (
            self.folders.currentItem().data(Qt.ItemDataRole.UserRole)
            if self.folders.currentItem() is not None and self.folders.currentItem().isSelected() else None)
        if folder_id not in {folder['id'] for folder in self.store.folders()}:
            self.refresh()
            return
        self.opened_folder = folder_id
        super().accept()

    def reject(self):
        if not self.pending:
            super().reject()

    def closeEvent(self, event):
        if self.pending:
            event.ignore()
        else:
            super().closeEvent(event)
