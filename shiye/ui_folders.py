"""Single-level folder browser. Deleting a folder never permanently purges notes."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QInputDialog,
                               QLabel, QListWidget, QListWidgetItem, QMessageBox,
                               QPushButton, QSplitter, QVBoxLayout, QWidget)

from .ui_common import error


class FolderManagerDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.store = main.store
        self.folder_id = None
        self.pending = False
        self.opened_folder = None
        self.folders_snapshot = {}
        self.setWindowTitle('文件夹 · 拾页')
        self.resize(860, 590)
        root = QVBoxLayout(self)
        actions = QHBoxLayout()
        self.create_button = QPushButton('新建文件夹')
        self.rename_button = QPushButton('重命名')
        self.delete_button = QPushButton('删除文件夹')
        self.open_button = QPushButton('打开文件夹')
        for button in (self.create_button, self.rename_button, self.delete_button, self.open_button):
            button.setAutoDefault(False)
            actions.addWidget(button)
        actions.addStretch()
        root.addLayout(actions)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.folders = QListWidget()
        self.folders.setMinimumWidth(200)
        self.folders.currentItemChanged.connect(self.show_folder)
        splitter.addWidget(self.folders)
        content = QWidget()
        layout = QVBoxLayout(content)
        self.details = QLabel('选择文件夹查看内容')
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.details)
        self.notes = QListWidget()
        self.notes.setWordWrap(False)
        layout.addWidget(self.notes, 1)
        splitter.addWidget(content)
        splitter.setSizes([240, 580])
        root.addWidget(splitter, 1)
        hint = QLabel('删除文件夹时可将笔记释放到全部笔记，或将活动笔记一起移入回收站。\n不永久删除正文、图片或历史；已有回收站笔记保持在回收站。')
        hint.setWordWrap(True)
        root.addWidget(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self.create_button.clicked.connect(self.create_folder)
        self.rename_button.clicked.connect(self.rename_folder)
        self.delete_button.clicked.connect(self.delete_folder)
        self.open_button.clicked.connect(self.open_folder)
        self.folders.itemDoubleClicked.connect(self.open_folder)
        self.refresh()

    def refresh(self, selected=None):
        selected = selected or self.folder_id
        self.folders.clear()
        self.folders_snapshot = {folder['id']: folder for folder in self.store.folders()}
        for folder in self.folders_snapshot.values():
            item = QListWidgetItem('📁  ' + folder['name'])
            item.setData(Qt.ItemDataRole.UserRole, folder['id'])
            self.folders.addItem(item)
            if folder['id'] == selected:
                self.folders.setCurrentItem(item)
        if self.folders.currentRow() < 0 and self.folders.count():
            self.folders.setCurrentRow(0)
        self.show_folder()

    def show_folder(self, *_):
        item = self.folders.currentItem()
        self.folder_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        for button in (self.rename_button, self.delete_button, self.open_button):
            button.setEnabled(self.folder_id is not None)
        self.notes.clear()
        if self.folder_id is None:
            self.details.setText('还没有文件夹，可点击“新建文件夹”。')
            return
        folder = self.folders_snapshot[self.folder_id]
        notes = self.store.list(folder_id=self.folder_id, summary=True)
        self.details.setText(folder['name'] + f' · {len(notes)} 条活动笔记')
        for note in notes:
            item = QListWidgetItem(note['title'] + '\n' + ' '.join(note['body'].split())[:90])
            item.setData(Qt.ItemDataRole.UserRole, note['id'])
            item.setToolTip(note['title'] + '\n' + note['body'])
            self.notes.addItem(item)

    def create_folder(self):
        name, accepted = QInputDialog.getText(self, '新建文件夹', '文件夹名称')
        if not accepted:
            return
        try:
            folder = self.store.create_folder(name)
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
        # Capture membership and mtime BEFORE displaying the destructive choice.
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

    def reject(self):
        if not self.pending:
            super().reject()

    def closeEvent(self, event):
        if self.pending:
            event.ignore()
        else:
            super().closeEvent(event)

    def open_folder(self, *_):
        if self.folder_id:
            self.opened_folder = self.folder_id
            self.accept()
