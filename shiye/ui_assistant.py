from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QPlainTextEdit, QPushButton,
                               QSplitter, QTextBrowser, QVBoxLayout, QWidget)

from .ui_common import confirm, describe_changes, error, preview


class AssistantDialog(QDialog):
    def __init__(self, main):
        super().__init__(main)
        self.main = main
        self.pending = False
        self.plan = []
        self.history = []
        self.scope_ids = None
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
        self.notes = QListWidget()
        self.snapshot = main.store.list(summary=True)
        current = main.current.get("id") if main.current else None
        for note in self.snapshot:
            item = QListWidgetItem(note["title"])
            item.setData(Qt.ItemDataRole.UserRole, note["id"])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if note["id"] == current else Qt.CheckState.Unchecked)
            self.notes.addItem(item)
        sl.addWidget(self.notes, 1)
        all_button = QPushButton("选择全部 / 清空")
        all_button.clicked.connect(self.toggle_all)
        sl.addWidget(all_button)
        split.addWidget(scope)
        chat = QWidget()
        cl = QVBoxLayout(chat)
        self.output = QTextBrowser()
        self.output.setPlainText("你好，我可以帮你查找、归类和总结笔记。\n\n先勾选允许我使用的笔记，再输入要求，例如：\n• 把这些笔记按项目分类\n• 找出关于合同的记录\n• 合并总结这几条，生成一条新笔记\n\n发起请求时，所选笔记会发送到你配置的 API 服务。")
        cl.addWidget(self.output, 1)
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText("你想如何整理这些笔记？")
        self.input.setMaximumHeight(110)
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

    def toggle_all(self):
        select = any(self.notes.item(i).checkState() != Qt.CheckState.Checked for i in range(self.notes.count()))
        for i in range(self.notes.count()):
            self.notes.item(i).setCheckState(Qt.CheckState.Checked if select else Qt.CheckState.Unchecked)

    def ask(self):
        message = self.input.toPlainText().strip()
        if not message:
            return
        ids = {self.notes.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.notes.count()) if self.notes.item(i).checkState() == Qt.CheckState.Checked}
        notes = [self.main.store.get(note_id) for note_id in ids]
        notes = [n for n in notes if n and not n["deleted"]]
        if not notes:
            return error(self, "请先选择本次允许助手使用的笔记。")
        try:
            client = self.main.ai_client()
        except Exception as exc:
            return error(self, exc)
        if ids != self.scope_ids:
            self.history = []
            self.scope_ids = ids
            self.output.setPlainText("已按本次选择开始新的对话。")
        self.pending = True
        self.plan = []
        self.apply_button.setEnabled(False)
        self.send.setEnabled(False)
        self.notes.setEnabled(False)
        self.status.setText("正在阅读所选笔记并生成答复…")
        self.output.append("\n你：")
        self.output.insertPlainText(message + "\n")
        self.input.clear()
        def done(result):
            self.finish()
            self.plan = result["changes"]
            self.output.append("\n助手：")
            self.output.insertPlainText(result["reply"] + "\n")
            self.history.extend([{"role": "user", "content": message}, {"role": "assistant", "content": result["reply"]}])
            self.apply_button.setEnabled(bool(self.plan))
            self.status.setText(f"生成 {len(self.plan)} 个待确认操作，尚未写入" if self.plan else "答复完成，没有修改笔记")
        def failed(message):
            self.finish()
            self.status.setText("请求失败，可重试")
            error(self, message)
        # Conversation is only textual context. Note scope is re-evaluated each turn.
        self.main.jobs.submit(lambda: client.organize(message, notes, self.history), done, failed)

    def finish(self):
        self.pending = False
        self.send.setEnabled(True)
        self.notes.setEnabled(True)

    def apply(self):
        if self.plan and preview(self, "确认 AI 整理方案", describe_changes(self.plan, self.main.store)):
            try:
                self.main.store.apply(self.plan)
                self.plan = []
                self.apply_button.setEnabled(False)
                self.main.reload()
                self.main.load_current()
                self.status.setText("已应用方案；原内容保留在历史版本和备份中")
            except Exception as exc:
                error(self, exc)

    def reject(self):
        if not self.pending:
            super().reject()

    def closeEvent(self, event):
        if self.pending:
            event.ignore()
        else:
            super().closeEvent(event)
