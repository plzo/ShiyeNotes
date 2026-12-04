from __future__ import annotations

import json
import threading
import weakref

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QMessageBox, QPlainTextEdit, QVBoxLayout


class _Task(QRunnable):
    def __init__(self, owner, number, function):
        super().__init__()
        self.owner, self.number, self.function = owner, number, function

    def run(self):
        try:
            result = self.function()
        except Exception as exc:
            self.owner.completed.emit(self.number, None, str(exc) or type(exc).__name__)
        else:
            self.owner.completed.emit(self.number, result, None)


class Jobs(QObject):
    completed = Signal(int, object, object)
    sync_progress = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(3)
        self.counter = 0
        self.callbacks = {}
        self.detached = set()
        self.completed.connect(self._receive)

    def submit(self, function, success, failure):
        self.counter += 1
        self.callbacks[self.counter] = (success, failure)
        self.pool.start(_Task(self, self.counter, function))

    def submit_sync(self, function, success, failure):
        """Network sync never keeps the process alive; local commits remain atomic."""
        self.counter += 1
        number = self.counter
        self.callbacks[number] = (success, failure)
        self.detached.add(number)
        owner = weakref.ref(self)
        def run():
            try:
                result, message = function(), None
            except Exception as exc:
                result, message = None, str(exc) or type(exc).__name__
            target = owner()
            if target is not None:
                try:
                    target.completed.emit(number, result, message)
                except RuntimeError:
                    pass  # The window and its Qt signals have already been destroyed.
        threading.Thread(target=run, name=f"ShiyeSync-{number}", daemon=True).start()

    def abandon_sync(self):
        # Remove UI-bound callbacks before letting the main window close.
        for number in tuple(self.detached):
            self.callbacks.pop(number, None)
        self.detached.clear()

    @property
    def has_foreground_work(self):
        return any(number not in self.detached for number in self.callbacks)

    @Slot(int, object, object)
    def _receive(self, number, result, error):
        callbacks = self.callbacks.pop(number, None)
        self.detached.discard(number)
        if callbacks:
            if error:
                callbacks[1](error)
            else:
                try:
                    callbacks[0](result)
                except Exception as exc:
                    # The success callback may already have restored UI state; do not
                    # invoke its failure cleanup a second time.
                    QMessageBox.warning(self.parent(), "拾页", str(exc) or type(exc).__name__)

    @property
    def busy(self):
        return bool(self.callbacks)


def error(parent, text):
    QMessageBox.warning(parent, "拾页", str(text))


def confirm(parent, title, text):
    return QMessageBox.question(parent, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes


def preview(parent, title, text, apply_label="确认应用"):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(720, 560)
    layout = QVBoxLayout(dialog)
    label = QLabel("请检查完整内容。确认后写入本地数据库，并保留修改前的备份。")
    label.setWordWrap(True)
    layout.addWidget(label)
    content = QPlainTextEdit()
    content.setPlainText(text)
    content.setReadOnly(True)
    layout.addWidget(content)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText(apply_label)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    return dialog.exec() == QDialog.DialogCode.Accepted


def preview_changes(parent, changes, store):
    """Review detached edits; mutate the caller's plan only after valid acceptance."""
    from copy import deepcopy
    from .ui_diff import ChangesDialog
    dialog = ChangesDialog(parent, changes, store)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    try:
        reviewed = dialog.reviewed_changes()
    except Exception as exc:
        error(parent, exc)
        return False
    changes[:] = deepcopy(reviewed)
    return True


def describe_changes(changes, store):
    blocks = []
    for index, change in enumerate(changes, 1):
        old = store.get(change.get("id")) if change.get("id") else None
        title = old["title"] if old else change.get("title", "新笔记")
        blocks.append(f"{index}. {'更新' if old else '新建'} · {title}")
        for field, name in (("title", "标题"), ("category", "分类"), ("tags", "标签"), ("body", "正文")):
            if field in change:
                value = change[field]
                if isinstance(value, list):
                    value = "、".join(value)
                if old:
                    before = "、".join(old[field]) if isinstance(old[field], list) else old[field]
                    blocks.append(f"【原{name}】\n{before}")
                blocks.append(f"【新{name}】\n{value}")
        blocks.append("─" * 48)
    return "\n\n".join(blocks)
