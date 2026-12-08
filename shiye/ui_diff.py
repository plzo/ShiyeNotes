"""Editable, version-bound AI change review. No Markdown or external resources."""
from __future__ import annotations

from array import array
from bisect import bisect_right
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from types import MappingProxyType

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import (QColor, QKeySequence, QShortcut, QTextCharFormat,
                           QTextCursor, QTextDocument, QTextFormat)
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QHBoxLayout,
                               QLabel, QPlainTextDocumentLayout, QPlainTextEdit,
                               QPushButton, QSplitter, QTextEdit, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .store import validate_note
from .ui_common import error

FIELDS = (("title", "标题"), ("body", "正文"), ("category", "分类"), ("tags", "标签"))
PAGE_CHARS = 6000  # Legacy, lossless source_pages utility; the review UI never pages.
PAGE_LINES = 100
DIFF_CHARS = 24000
DIFF_LINE_PAIRS = 40000


def check_expected(changes, store):
    """Validate the operation envelope without ever upgrading its expected version."""
    if not isinstance(changes, (list, tuple)) or not 1 <= len(changes) <= 100:
        raise ValueError("一次整理必须包含 1 至 100 个操作。")
    originals, seen = [], set()
    for change in changes:
        if not isinstance(change, Mapping):
            raise ValueError("整理方案必须是有效的笔记操作。")
        action = change.get("action")
        allowed = {"action", "title", "body", "category", "tags"}
        if action == "update":
            allowed.update(("id", "expected"))
        elif action != "create":
            raise ValueError("整理只允许新建或更新笔记，不允许删除。")
        if set(change) - allowed:
            raise ValueError("整理方案包含不允许的字段；不能更改文件夹或删除笔记。")
        if action == "create":
            if "title" not in change or "body" not in change:
                raise ValueError("新建笔记必须包含标题和正文。")
            originals.append(None)
        else:
            note_id, expected = change.get("id"), change.get("expected")
            if (not isinstance(note_id, str) or not note_id or len(note_id) > 100 or note_id in seen
                    or not isinstance(expected, str) or not expected):
                raise ValueError("方案包含无效或重复的笔记操作，或缺少原始版本。")
            seen.add(note_id)
            old = store.get(note_id)
            if not old or old["deleted"] or old["updated_at"] != expected:
                raise ValueError("整理方案已过期，未应用任何修改。请重新生成。")
            originals.append(old)
    return originals


def source_pages(text):
    """Legacy lossless slicing utility, deliberately not used by ChangesDialog."""
    pages, start = [], 0
    while start < len(text):
        end = min(start + PAGE_CHARS, len(text))
        position = start
        for _ in range(PAGE_LINES):
            newline = text.find("\n", position, end)
            if newline < 0:
                break
            position = newline + 1
        else:
            end = position
        if end < len(text) and end > start and text[end - 1:end + 1] == "\r\n":
            end -= 1
        pages.append((start, end))
        start = end
    return pages or [(0, 0)]


def _edges(before, after):
    """Linear common prefix/suffix; chunk comparisons avoid per-character long scans."""
    limit, prefix = min(len(before), len(after)), 0
    while prefix + 1024 <= limit and before[prefix:prefix + 1024] == after[prefix:prefix + 1024]:
        prefix += 1024
    while prefix < limit and before[prefix] == after[prefix]:
        prefix += 1
    suffix, limit = 0, limit - prefix
    while suffix + 1024 <= limit and before[len(before) - suffix - 1024:len(before) - suffix] == after[len(after) - suffix - 1024:len(after) - suffix]:
        suffix += 1024
    while suffix < limit and before[len(before) - suffix - 1] == after[len(after) - suffix - 1]:
        suffix += 1
    return prefix, suffix


@dataclass(frozen=True)
class ChangeHunk:
    before_start: int
    before_end: int
    after_start: int
    after_end: int
    coarse: bool = False


def change_hunks(before, after):
    """Python/raw offsets. SequenceMatcher is only allowed inside all three budgets."""
    if before == after:
        return []

    def fallback():
        prefix, suffix = _edges(before, after)
        return [ChangeHunk(prefix, len(before) - suffix, prefix, len(after) - suffix, True)]

    if len(before) + len(after) > DIFF_CHARS:
        return fallback()
    left, right = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if len(left) > 400 or len(right) > 400 or len(left) * len(right) > DIFF_LINE_PAIRS:
        return fallback()
    left_offsets, right_offsets = [0], [0]
    for line in left:
        left_offsets.append(left_offsets[-1] + len(line))
    for line in right:
        right_offsets.append(right_offsets[-1] + len(line))
    return [ChangeHunk(left_offsets[a], left_offsets[b], right_offsets[c], right_offsets[d])
            for kind, a, b, c, d in SequenceMatcher(None, left, right, autojunk=True).get_opcodes()
            if kind != "equal"]


def diff_ranges(before, after):
    hunks = change_hunks(before, after)
    return ([(h.before_start, h.before_end) for h in hunks if h.before_start != h.before_end],
            [(h.after_start, h.after_end) for h in hunks if h.after_start != h.after_end],
            any(h.coarse for h in hunks))


def field_text(note, name):
    value = note.get(name, [] if name == "tags" else "")
    return "\n".join(value) if isinstance(value, (list, tuple)) else str(value)


@dataclass
class FieldComparison:
    """Compatibility data utility; no hidden parallel/paged UI is constructed."""
    before: str
    after: str
    left_pages: list
    right_pages: list
    removed: list
    added: list
    coarse: bool

    @classmethod
    def build(cls, before, after):
        removed, added, coarse = diff_ranges(before, after)
        return cls(before, after, source_pages(before), source_pages(after), removed, added, coarse)

    @property
    def page_count(self):
        return max(len(self.left_pages), len(self.right_pages))


class OffsetMap:
    """Lossless raw Python boundaries <-> Qt UTF-16 (including CRLF and emoji)."""
    def __init__(self, raw):
        positions, position, previous = array("I", [0]), 0, ""
        for character in raw:
            if not (character == "\n" and previous == "\r"):
                position += 2 if ord(character) > 0xffff else 1
            positions.append(position)
            previous = character
        self.positions = positions

    def qt(self, raw_offset):
        return self.positions[raw_offset]

    def raw(self, qt_offset):
        return max(0, bisect_right(self.positions, qt_offset) - 1)


def _freeze(note):
    return MappingProxyType({key: tuple(value) if isinstance(value, list) else value
                             for key, value in deepcopy(note).items()})


def _same_values(left, right):
    def normalized(note):
        return (note["title"].strip(), note["body"], note["category"].strip() or "未分类",
                tuple(dict.fromkeys(tag.strip() for tag in note["tags"] if tag.strip())))
    return normalized(left) == normalized(right)


@dataclass
class _FieldDraft:
    before: str
    current: str
    document: QTextDocument
    display: str
    offsets: OffsetMap
    hunks: list = field(default_factory=list)
    manual: list = field(default_factory=list)  # UTF-16 ranges; zero-length deletion anchors.
    dirty: bool = False
    programmatic: bool = False
    cursor: object = None
    scroll: tuple = (0, 0)
    hunk_index: int = 0

    def changed(self, position, removed, added):
        """Only small positional metadata per keystroke, never a full text copy/diff."""
        end, delta = position + removed, added - removed
        spans = []
        for start, stop in self.manual:
            start = start if start < position else (start + delta if start >= end else position)
            stop = stop if stop < position else (stop + delta if stop >= end else position + added)
            spans.append((max(0, start), max(start, stop)))
        if not self.programmatic:
            spans.append((position, position + added))
        merged = []
        for start, stop in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(stop, merged[-1][1]))
            else:
                merged.append((start, stop))
        # Bound typing work even after unusually many disjoint hand edits.
        self.manual = merged if len(merged) <= 400 else [(merged[0][0], merged[-1][1])]
        self.dirty = True

    def protected(self, hunk):
        start, end = self.offsets.qt(hunk.after_start), self.offsets.qt(hunk.after_end)
        return any((a <= start <= b if start == end else
                    start <= a <= end if a == b else a < end and b > start)
                   for a, b in self.manual)


class ChangesDialog(QDialog):
    """One complete editable plaintext document per field; immutable originals/CAS."""
    def __init__(self, parent, changes, store):
        super().__init__(parent)
        plans = deepcopy(changes)
        originals = check_expected(plans, store)
        self.store = store
        self.changes = tuple(_freeze(change) for change in plans)
        self.originals = tuple(_freeze(note) if note else None for note in originals)
        self.after = []
        for change, old in zip(plans, originals):
            values = {"title": "", "body": "", "category": "未分类", "tags": [], **(old or {}), **change}
            validate_note(*(values[name] for name, _ in FIELDS))
            self.after.append(_freeze(values))
        self.after = tuple(self.after)
        self.drafts = {}
        self.excluded = set()
        self.operation_index = None
        self.active = None
        self._switching = False
        self._syncing_scroll = False
        self._refresh = QTimer(self)
        self._refresh.setSingleShot(True)
        self._refresh.setInterval(180)
        self._refresh.timeout.connect(self.refresh_diff)
        self.setWindowTitle("确认 AI 整理方案 · 编辑与审阅")
        self.resize(1100, 760)
        root = QVBoxLayout(self)
        label = QLabel("左侧为原文，右侧为可编辑修改稿；红色为删除或替换，绿色为新增，两侧滚动同步。\n"
                       "用上一处 / 下一处（Alt+↑ / Alt+↓）审阅并撤销单处 AI 修改；确认前不写入笔记。")
        label.setWordWrap(True)
        root.addWidget(label)
        split = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(split, 1)
        self.operations = QTreeWidget()
        self.operations.setHeaderHidden(True)
        self.operations.setMaximumWidth(300)
        self.operations.setMinimumWidth(190)
        self._items = {}
        self._populate_operations()
        split.addWidget(self.operations)
        content = QWidget()
        layout = QVBoxLayout(content)
        toolbar = QHBoxLayout()
        self.fields = QComboBox()
        toolbar.addWidget(self.fields, 1)
        self.restore = QPushButton("整篇恢复原文")
        self.restore.clicked.connect(self.restore_operation)
        toolbar.addWidget(self.restore)
        layout.addLayout(toolbar)
        navigation = QHBoxLayout()
        self.previous = QPushButton("↑ 上一处")
        self.next = QPushButton("↓ 下一处")
        self.undo_hunk = QPushButton("撤销此处 AI 修改")
        self.hunk_label = QLabel()
        self.hunk_label.setTextFormat(Qt.TextFormat.PlainText)
        for widget in (self.previous, self.next, self.undo_hunk, self.hunk_label):
            navigation.addWidget(widget)
        navigation.addStretch()
        layout.addLayout(navigation)
        self.mode = QLabel()
        self.mode.setTextFormat(Qt.TextFormat.PlainText)
        self.mode.setWordWrap(True)
        layout.addWidget(self.mode)
        panes = QSplitter(Qt.Orientation.Horizontal)
        before_pane = QWidget()
        before_layout = QVBoxLayout(before_pane)
        before_layout.setContentsMargins(0, 0, 0, 0)
        before_layout.addWidget(QLabel("原文 · 只读"))
        self.original_view = QPlainTextEdit()
        self.original_view.setObjectName("changeOriginalEditor")
        self.original_view.setReadOnly(True)
        self.original_view.setUndoRedoEnabled(False)
        self.original_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        before_layout.addWidget(self.original_view, 1)
        panes.addWidget(before_pane)
        after_pane = QWidget()
        after_layout = QVBoxLayout(after_pane)
        after_layout.setContentsMargins(0, 0, 0, 0)
        after_layout.addWidget(QLabel("修改稿 · 可编辑"))
        self.editor = QPlainTextEdit()
        self.editor.setObjectName("changeReviewEditor")
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        after_layout.addWidget(self.editor, 1)
        panes.addWidget(after_pane)
        panes.setSizes([420, 420])
        layout.addWidget(panes, 1)
        for source, target in ((self.original_view, self.editor), (self.editor, self.original_view)):
            source.verticalScrollBar().valueChanged.connect(
                lambda value, s=source, t=target: self.sync_scroll(s.verticalScrollBar(), t.verticalScrollBar(), value))
            source.horizontalScrollBar().valueChanged.connect(
                lambda value, s=source, t=target: self.sync_scroll(s.horizontalScrollBar(), t.horizontalScrollBar(), value))
        self.current_original_text = ''
        split.addWidget(content)
        split.setSizes([230, 850])
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确认应用审阅后的内容")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.operations.currentItemChanged.connect(self.select_operation)
        self.fields.currentIndexChanged.connect(self.select_field)
        self.previous.clicked.connect(lambda: self.navigate(-1))
        self.next.clicked.connect(lambda: self.navigate(1))
        self.undo_hunk.clicked.connect(self.revert_hunk)
        for sequence, step in (("Alt+Up", -1), ("Alt+Down", 1)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(lambda step=step: self.navigate(step))
        if self._items:
            self.operations.setCurrentItem(next(iter(self._items.values())))
        else:
            self.editor.setEnabled(False)
            self.restore.setEnabled(False)
            self.refresh_diff()

    def _populate_operations(self):
        folders = {folder["id"]: folder["name"] for folder in self.store.folders()}
        locations = self.store.locations()
        groups = {"": QTreeWidgetItem(self.operations, ["全部笔记"]),
                  "archive": QTreeWidgetItem(self.operations, ["归档"])}
        for identity, name in folders.items():
            groups[identity] = QTreeWidgetItem(self.operations, [name])
        for index, (change, old, after) in enumerate(zip(self.changes, self.originals, self.after)):
            if old and _same_values(old, after):
                continue
            location = locations.get(old["id"], {}) if old else {}
            group = "archive" if location.get("archived") else location.get("folder_id", "")
            if group not in groups:
                raise ValueError("笔记文件夹已失效，请刷新后重新生成整理方案。")
            title = " ".join((old["title"] if old else after["title"]).split()) or "未命名笔记"
            item = QTreeWidgetItem(groups[group], [("更新" if old else "新建") + " · " + title])
            item.setData(0, Qt.ItemDataRole.UserRole, index)
            self._items[index] = item
        for group in groups.values():
            group.setExpanded(True)

    def _remember_active(self):
        if self.active is not None:
            self._flush(self.active)
            self.active.cursor = QTextCursor(self.editor.textCursor())
            self.active.scroll = (self.editor.verticalScrollBar().value(), self.editor.horizontalScrollBar().value())

    def select_operation(self, item, previous=None):
        index = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if index is None:
            return
        self._remember_active()
        self.operation_index = index
        self.fields.blockSignals(True)
        self.fields.clear()
        changed = []
        for number, (name, label) in enumerate(FIELDS):
            differs = field_text(self.originals[index] or {}, name) != field_text(self.after[index], name)
            self.fields.addItem(label + (" · 已修改" if differs else " · 未修改"), name)
            if differs:
                changed.append(number)
        self.fields.setCurrentIndex(1 if 1 in changed else next(iter(changed), 0))
        self.fields.blockSignals(False)
        self.restore.setText("整篇恢复原文" if self.originals[index] else
                             "保留此新建笔记" if index in self.excluded else "排除此新建笔记")
        self.select_field()

    def _draft(self, index, name):
        key = index, name
        if key not in self.drafts:
            before, current = field_text(self.originals[index] or {}, name), field_text(self.after[index], name)
            document = QTextDocument(self)
            document.setDocumentLayout(QPlainTextDocumentLayout(document))
            document.setPlainText(current)
            document.setUndoRedoEnabled(True)
            draft = _FieldDraft(before, current, document, document.toPlainText(), OffsetMap(current),
                                change_hunks(before, current))
            document.contentsChange.connect(lambda position, removed, added, draft=draft:
                                             self._document_changed(draft, position, removed, added))
            self.drafts[key] = draft
        return self.drafts[key]

    def select_field(self, *_):
        if self.operation_index is None or self.fields.currentData() is None:
            return
        self._remember_active()
        self._refresh.stop()
        draft = self._draft(self.operation_index, self.fields.currentData())
        self.active = draft
        self._syncing_scroll = True
        try:
            self.original_view.setPlainText(draft.before)
            self.editor.setDocument(draft.document)
            if draft.cursor is not None:
                self.editor.setTextCursor(draft.cursor)
            else:
                self.editor.moveCursor(QTextCursor.MoveOperation.Start)
            self.editor.verticalScrollBar().setValue(draft.scroll[0])
            self.editor.horizontalScrollBar().setValue(draft.scroll[1])
        finally:
            self._syncing_scroll = False
        self.sync_scroll(self.editor.verticalScrollBar(), self.original_view.verticalScrollBar(), self.editor.verticalScrollBar().value())
        self.refresh_diff()

    def _document_changed(self, draft, position, removed, added):
        if not removed and not added:
            return
        draft.changed(position, removed, added)
        if draft is self.active:
            self.undo_hunk.setEnabled(False)
            self.mode.setText("正在更新修改位置；手动输入会完整保留。")
            self._refresh.start()

    def _flush(self, draft):
        if not draft.dirty:
            return
        display = draft.document.toPlainText()
        prefix, suffix = _edges(draft.display, display)
        qt_start = len(draft.display[:prefix].encode("utf-16-le")) // 2
        qt_end = len(draft.display[:len(draft.display) - suffix].encode("utf-16-le")) // 2
        start, end = draft.offsets.raw(qt_start), draft.offsets.raw(qt_end)
        # Preserve untouched raw CRLF/Unicode source, not Qt's normalized copy.
        draft.current = draft.current[:start] + display[prefix:len(display) - suffix] + draft.current[end:]
        draft.display = display
        draft.offsets = OffsetMap(draft.current)
        draft.hunks = change_hunks(draft.before, draft.current)
        draft.dirty = False
        draft.hunk_index = min(draft.hunk_index, max(0, len(draft.hunks) - 1))

    def refresh_diff(self):
        draft = self.active
        if draft is None:
            self.mode.setText("没有可应用的内容变更。")
            self.previous.setEnabled(False)
            self.next.setEnabled(False)
            self.undo_hunk.setEnabled(False)
            return
        self._flush(draft)
        self._highlight(draft)
        self.show_hunk()
        for number, (name, label) in enumerate(FIELDS):
            value = self._values(self.operation_index)[name]
            before = self.originals[self.operation_index] or {}
            changed = field_text({name: value}, name) != field_text(before, name)
            self.fields.setItemText(number, label + (" · 已修改" if changed else " · 未修改"))

    def _highlight(self, draft):
        dark = self.palette().base().color().lightness() < 128
        selections = []
        for hunk in draft.hunks:
            removed = hunk.after_start == hunk.after_end
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(draft.document)
            selection.cursor.setPosition(draft.offsets.qt(hunk.after_start))
            selection.cursor.setPosition(draft.offsets.qt(hunk.after_end), QTextCursor.MoveMode.KeepAnchor)
            selection.format = QTextCharFormat()
            selection.format.setBackground(QColor(("#5c2b32" if removed else "#203e33") if dark else
                                                   ("#fde7e9" if removed else "#e0f3e6")))
            selection.format.setForeground(QColor(("#ffd9df" if removed else "#c6f2d7") if dark else
                                                   ("#8a1c2c" if removed else "#155d34")))
            selection.format.setProperty(QTextFormat.Property.FullWidthSelection, removed)
            selections.append(selection)
        self.editor.setExtraSelections(selections)
        original_ranges = []
        offsets = OffsetMap(draft.before)
        for hunk in draft.hunks:
            if hunk.before_start == hunk.before_end:
                continue
            selection = QTextEdit.ExtraSelection()
            selection.cursor = QTextCursor(self.original_view.document())
            selection.cursor.setPosition(offsets.qt(hunk.before_start))
            selection.cursor.setPosition(offsets.qt(hunk.before_end), QTextCursor.MoveMode.KeepAnchor)
            selection.format.setBackground(QColor('#5c2b32' if dark else '#fde7e9'))
            selection.format.setForeground(QColor('#ffd9df' if dark else '#8a1c2c'))
            original_ranges.append(selection)
        self.original_view.setExtraSelections(original_ranges)

    def sync_scroll(self, source, target, value):
        if self._syncing_scroll or self._switching:
            return
        self._syncing_scroll = True
        try:
            target.setValue(round(value * target.maximum() / source.maximum()) if source.maximum() else 0)
        finally:
            self._syncing_scroll = False

    def show_hunk(self):
        draft = self.active
        hunks = draft.hunks
        self.previous.setEnabled(bool(hunks))
        self.next.setEnabled(bool(hunks))
        if not hunks:
            self.hunk_label.setText("无修改")
            self.mode.setText("此字段与原文一致。全文可继续编辑；其他字段的 AI 建议仍会保留。")
            self.current_original_text = ''
            self.undo_hunk.setEnabled(False)
            return
        hunk = hunks[draft.hunk_index]
        blocked = draft.protected(hunk)
        self.hunk_label.setText(f"第 {draft.hunk_index + 1} / {len(hunks)} 处" +
                                (" · 删除位置" if hunk.after_start == hunk.after_end else ""))
        self.mode.setText(("整体变更（超出精细对照预算，已定位共同前后文之间的变更）。" if hunk.coarse else
                           "按行对照；两侧全文均可阅读，不分页、不省略，滚动按比例同步。") +
                          (" 此处触及手动编辑，单处撤销已停用以免覆盖您的输入；可手动修改或整篇恢复原文。" if blocked else
                           " 可撤销当前修改处；左侧始终显示完整原文。") +
                          (" 此新建笔记已排除，不会应用。" if self.operation_index in self.excluded else ""))
        self.current_original_text = draft.before[hunk.before_start:hunk.before_end]
        self.undo_hunk.setEnabled(not blocked)

    def navigate(self, step):
        if self.active is None:
            return
        self.refresh_diff()
        draft = self.active
        if not draft.hunks:
            return
        draft.hunk_index = (draft.hunk_index + step) % len(draft.hunks)
        hunk = draft.hunks[draft.hunk_index]
        self._syncing_scroll = True
        try:
            cursor = QTextCursor(draft.document)
            cursor.setPosition(draft.offsets.qt(hunk.after_start))
            self.editor.setTextCursor(cursor)
            self.editor.ensureCursorVisible()
            original_cursor = QTextCursor(self.original_view.document())
            original_cursor.setPosition(OffsetMap(draft.before).qt(hunk.before_start))
            self.original_view.setTextCursor(original_cursor)
            self.original_view.ensureCursorVisible()
        finally:
            self._syncing_scroll = False
        self.show_hunk()

    def _replace(self, draft, start, end, replacement):
        self._flush(draft)
        cursor = QTextCursor(draft.document)
        cursor.setPosition(draft.offsets.qt(start))
        cursor.setPosition(draft.offsets.qt(end), QTextCursor.MoveMode.KeepAnchor)
        draft.programmatic = True
        try:
            cursor.beginEditBlock()
            cursor.insertText(replacement)
            cursor.endEditBlock()
        finally:
            draft.programmatic = False
        draft.current = draft.current[:start] + replacement + draft.current[end:]
        draft.display = draft.document.toPlainText()
        draft.offsets = OffsetMap(draft.current)
        draft.hunks = change_hunks(draft.before, draft.current)
        draft.hunk_index = min(draft.hunk_index, max(0, len(draft.hunks) - 1))
        draft.dirty = False

    def revert_hunk(self):
        self.refresh_diff()
        draft = self.active
        if draft is None or not draft.hunks:
            return
        hunk = draft.hunks[draft.hunk_index]
        if draft.protected(hunk):
            return
        self._replace(draft, hunk.after_start, hunk.after_end, draft.before[hunk.before_start:hunk.before_end])
        self._refresh.stop()
        self.refresh_diff()

    def restore_operation(self):
        index = self.operation_index
        if index is None:
            return
        if self.originals[index] is None:
            if index in self.excluded:
                self.excluded.remove(index)
            else:
                self.excluded.add(index)
            self.restore.setText("保留此新建笔记" if index in self.excluded else "排除此新建笔记")
            self._items[index].setText(0, ("已排除 · " if index in self.excluded else "新建 · ") +
                                       (" ".join(self.after[index]["title"].split()) or "未命名笔记"))
        else:
            for name, _ in FIELDS:
                draft = self._draft(index, name)
                self._flush(draft)
                if draft.current != draft.before:
                    self._replace(draft, 0, len(draft.current), draft.before)
                draft.manual.clear()
        self._refresh.stop()
        self.refresh_diff()

    def _values(self, index):
        values = {name: list(self.after[index][name]) if name == "tags" else self.after[index][name]
                  for name, _ in FIELDS}
        for name, _ in FIELDS:
            draft = self.drafts.get((index, name))
            if draft is not None:
                self._flush(draft)
                if draft.current != field_text(self.after[index], name):
                    values[name] = ([line for line in draft.current.split("\n") if line.strip()]
                                    if name == "tags" else draft.current)
        return values

    def reviewed_changes(self):
        """Freshly validate every original CAS and return an independent final plan."""
        check_expected(self.changes, self.store)
        result = []
        for index, (plan, original) in enumerate(zip(self.changes, self.originals)):
            if index in self.excluded:
                continue
            values = self._values(index)
            validate_note(*(values[name] for name, _ in FIELDS))
            if original is not None:
                if _same_values(original, values):
                    continue
                change = {"action": "update", "id": plan["id"], "expected": plan["expected"], **values}
            else:
                change = {"action": "create", **values}
            result.append(change)
        return deepcopy(result)

    def accept(self):
        try:
            self.reviewed_changes()
        except Exception as exc:
            error(self, exc)
            return
        super().accept()
