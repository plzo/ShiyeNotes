"""Folder-grouped, summary-only note scope selection; never loads note bodies."""
from __future__ import annotations

import re

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QAbstractItemView, QTreeWidget, QTreeWidgetItem

ID_ROLE = Qt.ItemDataRole.UserRole
NOTE_ROLE = int(Qt.ItemDataRole.UserRole) + 1
GROUP_ROLE = int(Qt.ItemDataRole.UserRole) + 2


class GroupedNotesTree(QTreeWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setRootIsDecorated(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.display_mode = 'titles'
        self.note_items = []

    def set_notes(self, store, notes, *, checked_ids=(), checkable=True):
        with QSignalBlocker(self):
            self.clear()
            self.note_items = []
            groups = [('', '全部笔记'), ('archive', '归档')]
            groups += [(folder['id'], folder['name']) for folder in store.folders()]
            locations = store.locations()
            parents = {}
            for identity, name in groups:
                item = QTreeWidgetItem(self, [name])
                item.setData(0, GROUP_ROLE, identity)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
                if checkable:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate)
                    item.setCheckState(0, Qt.CheckState.Unchecked)
                item.setExpanded(True)
                parents[identity] = item
            for note in notes:
                if note.get('deleted'):
                    continue
                location = locations.get(note['id'], {})
                group = 'archive' if location.get('archived') else location.get('folder_id', '')
                item = QTreeWidgetItem(parents.get(group, parents['']))
                item.setData(0, ID_ROLE, note['id'])
                item.setData(0, NOTE_ROLE, dict(note))
                if checkable:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(0, Qt.CheckState.Checked if note['id'] in checked_ids else Qt.CheckState.Unchecked)
                self.note_items.append(item)
            for identity, parent in parents.items():
                parent.setText(0, parent.text(0) + f' ({parent.childCount()})')
            self.set_display_mode(self.display_mode)

    def set_display_mode(self, mode):
        self.display_mode = 'summary' if mode == 'summary' else 'titles'
        with QSignalBlocker(self):
            for item in self.note_items:
                note = item.data(0, NOTE_ROLE)
                title = ' '.join(note['title'].split())
                summary = re.sub(r'!\[[^\]]*\]\(shiye-image:[a-f0-9]{64}\)', '[图片]', note.get('body', ''))
                summary = ' '.join(summary.split())[:100] or '（无正文）'
                item.setText(0, title if self.display_mode == 'titles' else title + '\n' + summary)
                item.setToolTip(0, title + '\n' + summary)
        self.setUniformRowHeights(self.display_mode == 'titles')

    def checked_ids(self):
        return {item.data(0, ID_ROLE) for item in self.note_items
                if item.checkState(0) == Qt.CheckState.Checked}

    def set_all_checked(self, checked):
        with QSignalBlocker(self):
            for item in self.note_items:
                item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)

    def note_item(self, identity):
        return next((item for item in self.note_items if item.data(0, ID_ROLE) == identity), None)

    # Leaf-only convenience retained for existing scope consumers/tests. Group
    # rows never masquerade as note IDs or enter the model's allowed scope.
    def count(self):
        return len(self.note_items)

    def item(self, index):
        return self.note_items[index]
