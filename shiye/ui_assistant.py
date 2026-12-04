from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
                               QPlainTextEdit, QPushButton,
                               QSplitter, QTextBrowser, QVBoxLayout, QWidget)

from .ui_common import error, preview_changes
from .ui_note_tree import GroupedNotesTree


class ChatInput(QPlainTextEdit):
    submitted = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._preedit = False
        self._ime_commit = False
        self._ime_commit_timer = QTimer(self)
        self._ime_commit_timer.setSingleShot(True)
        self._ime_commit_timer.timeout.connect(self._clear_ime_commit)

    def inputMethodEvent(self, event):
        self._preedit = bool(event.preeditString())
        # Native IMEs may deliver commit before their confirming Return. Keep a
        # short guard until that key is released, even across Qt event turns.
        if event.commitString():
            self._ime_commit = True
            self._ime_commit_timer.start(120)
        super().inputMethodEvent(event)

    def _clear_ime_commit(self):
        self._ime_commit = False
        self._ime_commit_timer.stop()

    def keyReleaseEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not self._preedit:
            self._clear_ime_commit()
        super().keyReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self._preedit or self._ime_commit:
                event.accept()
                return
            if not event.modifiers() & (Qt.KeyboardModifier.ShiftModifier |
                                        Qt.KeyboardModifier.ControlModifier |
                                        Qt.KeyboardModifier.AltModifier |
                                        Qt.KeyboardModifier.MetaModifier):
                if not event.isAutoRepeat():
                    self.submitted.emit()
                event.accept()
                return
        super().keyPressEvent(event)


class AssistantDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.pending = False
        self.plan = []
        self.history = []
        self.scope_ids = None
        self.scope_revision = 0
        self.setWindowTitle("笔记助手 · 拾页")
        self.resize(1040, 720)
        root = QVBoxLayout(self)
        intro = QLabel("只使用你选中的本地笔记 · 不访问其他文件 · 整理需确认 · 合并保留原文")
        intro.setObjectName("muted")
        root.addWidget(intro)
        split = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(split, 1)
        scope = QWidget()
        sl = QVBoxLayout(scope)
        sl.addWidget(QLabel("本次可访问的笔记"))
        self.scope_display = QComboBox()
        self.scope_display.addItem("仅标题", "titles")
        self.scope_display.addItem("显示摘要", "summary")
        sl.addWidget(self.scope_display)
        self.notes = GroupedNotesTree()
        self.snapshot = main.store.list(summary=True, all_locations=True)
        current = main.current.get("id") if main.current else None
        self.notes.set_notes(main.store, self.snapshot, checked_ids={current} if current else set())
        self.scope_display.currentIndexChanged.connect(
            lambda: self.notes.set_display_mode(self.scope_display.currentData()))
        sl.addWidget(self.notes, 1)
        self.all_button = QPushButton("选择全部 / 清空")
        self.all_button.clicked.connect(self.toggle_all)
        sl.addWidget(self.all_button)
        split.addWidget(scope)
        chat = QWidget()
        cl = QVBoxLayout(chat)
        self.output = QTextBrowser()
        self.output.setOpenLinks(False)
        self.output.setOpenExternalLinks(False)
        self.output.setPlainText("你好，我可以帮你查找、归类和总结笔记。\n\n先勾选允许我使用的笔记，再输入要求，例如：\n• 把这些笔记按项目分类\n• 找出关于合同的记录\n• 合并总结这几条，生成一条新笔记\n\n发起请求时，所选笔记会发送到你配置的 API 服务。")
        cl.addWidget(self.output, 1)
        self.input = ChatInput()
        self.input.setPlaceholderText("你想如何整理这些笔记？Enter 发送，Shift+Enter 换行")
        self.input.setMaximumHeight(110)
        self.input.submitted.connect(self.ask)
        cl.addWidget(self.input)
        row = QHBoxLayout()
        self.status = QLabel("等待你的指令")
        self.send = QPushButton("发送给助手")
        self.send.setObjectName("primary")
        self.send.clicked.connect(self.ask)
        row.addWidget(self.status, 1)
        row.addWidget(self.send)
        cl.addLayout(row)
        self.apply_button = QPushButton("预览并确认整理方案")
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self.apply)
        cl.addWidget(self.apply_button)
        split.addWidget(chat)
        split.setSizes([280, 700])
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.scope_ids = self.selected_ids()
        self.notes.itemChanged.connect(self.scope_changed)

    def selected_ids(self):
        return self.notes.checked_ids()

    def scope_changed(self, *_):
        ids = self.selected_ids()
        if ids != self.scope_ids:
            self.history = []
            self.plan = []
            self.scope_ids = ids
            self.scope_revision += 1
            self.apply_button.setEnabled(False)
            self.output.setPlainText("已按本次选择开始新的对话。")
            self.status.setText("笔记范围已改变，先前对话及方案已清空")

    def toggle_all(self):
        if self.pending:
            return
        select = len(self.notes.checked_ids()) < self.notes.count()
        self.notes.set_all_checked(select)
        self.scope_changed()

    def append_message(self, role, text):
        # Never combine QTextBrowser.append (HTML autodetection) with the current
        # selection cursor. Explicitly append plain text at the document end.
        cursor = QTextCursor(self.output.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(f"\n\n{role}：\n{text}\n")
        self.output.setTextCursor(cursor)
        self.output.ensureCursorVisible()

    def ask(self):
        if self.pending:
            return
        message = self.input.toPlainText()
        if not message.strip():
            return
        self.scope_changed()
        ids = frozenset(self.selected_ids())
        scope_revision = self.scope_revision
        notes = [self.main.store.get(note['id']) for note in self.snapshot if note['id'] in ids]
        notes = [n for n in notes if n and not n["deleted"]]
        if not notes:
            return error(self, "请先选择本次允许助手使用的笔记。")
        self.pending = True
        self.plan = []
        self.apply_button.setEnabled(False)
        self.send.setEnabled(False)
        self.notes.setEnabled(False)
        self.all_button.setEnabled(False)
        self.status.setText("正在阅读所选笔记并生成答复…")
        conversation = deepcopy(self.history)
        self.history.append({"role": "user", "content": message})
        self.append_message("你", message)
        self.input.clear()
        versions = {note["id"]: note["updated_at"] for note in notes}

        def failed(reason):
            self.finish()
            if scope_revision != self.scope_revision or ids != frozenset(self.selected_ids()):
                return
            self.append_message("请求失败", str(reason))
            self.status.setText("请求失败，问题已保留，可重试")

        def done(result):
            if scope_revision != self.scope_revision or ids != frozenset(self.selected_ids()):
                self.finish()
                return
            try:
                reply, changes = result["reply"], result["changes"]
                if not isinstance(reply, str) or not isinstance(changes, list) or len(changes) > 100:
                    raise ValueError("整理方案格式有误。")
                for change in changes:
                    if (not isinstance(change, dict) or change.get("action") not in ("create", "update") or
                            (change["action"] == "update" and
                             (change.get("id") not in versions or
                              change.get("expected") != versions[change["id"]]))):
                        raise ValueError("模型方案包含无权访问的笔记、过期版本或不允许的操作。")
                self.plan = deepcopy(changes)
                self.append_message("助手", reply)
                self.history.append({"role": "assistant", "content": reply})
            except Exception as exc:
                failed(exc)
                return
            self.finish()
            self.apply_button.setEnabled(bool(self.plan))
            self.status.setText(f"生成 {len(self.plan)} 个待确认操作，尚未写入" if self.plan else "答复完成，没有修改笔记")

        try:
            client = self.main.ai_client()
            # Worker inputs are detached Python values, never mutable UI history
            # or Qt selection state. The client receives complete selected notes.
            self.main.jobs.submit(lambda: client.organize(message, notes, conversation), done, failed)
        except Exception as exc:
            failed(exc)

    def finish(self):
        self.pending = False
        self.send.setEnabled(True)
        self.notes.setEnabled(True)
        self.all_button.setEnabled(True)

    def apply(self):
        if self.pending or not self.plan:
            return
        # guard may save/reload the main selection. Do not overwrite a draft or
        # silently replace the expected versions captured by the generated plan.
        if not self.main.guard(auto_ai=False):
            return
        changes = deepcopy(self.plan)
        try:
            if not preview_changes(self, changes, self.main.store):
                return
            if not changes:
                self.plan = []
                self.apply_button.setEnabled(False)
                self.status.setText("所有修改均已撤销，没有写入笔记。")
                return
            self.pending = True
            self.send.setEnabled(False)
            self.notes.setEnabled(False)
            self.all_button.setEnabled(False)
            self.apply_button.setEnabled(False)
            self.status.setText("正在写入已确认方案并备份…")

            def done(_):
                self.finish()
                self.plan = []
                # A background sync may refresh the list, but never discard an
                # unsaved editor draft in response to this asynchronous commit.
                self.main.reload()
                if not self.main.dirty:
                    self.main.load_current()
                self.status.setText("已应用方案并保留修改前备份；如需保留版本，请手动“保存版本”")

            def failed(reason):
                self.finish()
                self.apply_button.setEnabled(bool(self.plan))
                self.status.setText("方案未应用，请检查错误或重新生成")
                error(self, reason)

            # Store.apply checks the original expected values inside its write
            # transaction, including changes arriving while preview was open.
            store = self.main.store
            self.main.jobs.submit(lambda: store.apply(changes), done, failed)
        except Exception as exc:
            self.finish()
            self.apply_button.setEnabled(bool(self.plan))
            error(self, exc)

    def reject(self):
        if not self.pending:
            super().reject()

    def closeEvent(self, event):
        if self.pending:
            event.ignore()
        else:
            super().closeEvent(event)
