from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QFont, QIcon, QKeySequence
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                               QListWidgetItem, QMainWindow, QMenu, QMessageBox,
                               QPlainTextEdit, QProgressBar, QPushButton, QSplitter, QVBoxLayout, QWidget)

from . import APP_NAME
from .ai import AI
from .config import Settings
from .editor import NoteEditor
from .note_list import NoteList
from .store import Store
from .sync import Sync
from .ui_common import Jobs, confirm, describe_changes, error, preview

from .theme import normalize_theme, palette_for, style_for


def button(text, callback, name=""):
    value = QPushButton(text)
    value.clicked.connect(callback)
    if name:
        value.setObjectName(name)
    value.setCursor(Qt.CursorShape.PointingHandCursor)
    return value


def short_date(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%m月%d日 %H:%M")
    except (ValueError, TypeError):
        return str(value)


class MainWindow(QMainWindow):
    note_saved = Signal(object)

    def __init__(self, store: Store, settings: Settings):
        super().__init__()
        self.store, self.settings = store, settings
        self.jobs = Jobs(self)
        self.jobs.sync_progress.connect(self.show_sync_progress)
        self.settings_sync_pending = False
        self.settings_login_pending = False
        self.sync_service = Sync(store, settings)
        self.current = None
        self.saving_note = False
        self.dirty = False
        self.loading = False
        self.trash = False
        self.location_folder = None
        self.location_archived = False
        self.sync_busy = False
        self.maintenance_busy = False
        self.sync_paused = False
        self.closing = False
        self.startup_sync_pending = bool(settings.get("repo"))
        self.search_generation = 0
        self.semantic = None
        self.visible_notes = {}
        self.setWindowTitle(APP_NAME)
        self.resize(1380, 880)
        self.setMinimumSize(1080, 680)
        self.theme_name = normalize_theme(settings.get("theme", "light"))
        self.setPalette(palette_for(self.theme_name))
        self.setStyleSheet(style_for(self.theme_name))
        self._list_width = 355
        self.usage_job_pending = False
        self.build_ui()
        self.reload()
        self.new_note()
        self.timer = QTimer(self)
        self.timer.timeout.connect(lambda: self.start_sync(automatic=True))
        self.configure_timer()
        if self.settings.warning:
            self.statusBar().showMessage(self.settings.warning, 30000)
        if self.settings.get("repo"):
            QTimer.singleShot(1200, self.startup_sync)

    def build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        row = QHBoxLayout(central)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.sidebar = QFrame()
        self.sidebar.setObjectName("sidebar")
        self.sidebar.setFixedWidth(200)
        side = QVBoxLayout(self.sidebar)
        side.setContentsMargins(22, 30, 22, 18)
        side.setSpacing(13)
        brand = QLabel("拾 页")
        brand.setObjectName("brand")
        side.addWidget(brand)
        subtitle = QLabel("A LITTLE SPACE FOR IDEAS")
        subtitle.setObjectName("brandSub")
        subtitle.setWordWrap(True)
        side.addWidget(subtitle)
        side.addSpacing(30)
        self.new_button = button("＋  写一条笔记", self.new_note, "primary")
        self.new_button.setToolTip("新建笔记 · Ctrl+N")
        side.addWidget(self.new_button)
        side.addSpacing(20)
        section = QLabel("我的空间")
        section.setObjectName("section")
        side.addWidget(section)
        self.all_button = button("▤   全部笔记", lambda: self.set_trash(False), "nav")
        self.all_button.setCheckable(True)
        self.all_button.setChecked(True)
        self.trash_button = button("↶   回收站", lambda: self.set_trash(True), "nav")
        self.trash_button.setCheckable(True)
        side.addWidget(self.all_button)
        side.addWidget(self.trash_button)
        self.archive_button = button("▣   归档", lambda: self.set_location(archived=True), "nav")
        self.archive_button.setCheckable(True)
        side.addWidget(self.archive_button)
        folder_row = QHBoxLayout()
        self.folder_picker = QComboBox()
        self.folder_picker.setToolTip("选择文件夹查看其中笔记；右键笔记可移入或移出。")
        self.folder_picker.addItem("文件夹…", None)
        self.folder_picker.currentIndexChanged.connect(self.select_folder)
        folder_row.addWidget(self.folder_picker, 1)
        self.folder_button = button("文件夹", self.open_folder_manager, "compact")
        self.folder_button.setToolTip("打开文件夹管理：创建、重命名、删除及查看内容")
        folder_row.addWidget(self.folder_button)
        side.addLayout(folder_row)
        side.addSpacing(8)
        self.assistant_button = button("✧   AI 笔记助手", self.open_assistant, "nav")
        side.addWidget(self.assistant_button)
        side.addStretch()
        note = QLabel("灵感先记下，\n慢慢整理成自己的知识。")
        note.setObjectName("section")
        note.setWordWrap(True)
        side.addWidget(note)
        side.addSpacing(12)
        self.sync_status = QLabel("本地优先 · 离线可用")
        self.sync_status.setObjectName("syncStatus")
        self.sync_status.setWordWrap(True)
        side.addWidget(self.sync_status)
        self.sync_button = button("↻   立即同步", self.start_sync, "nav")
        self.storage_button = button("存储用量", self.open_storage_usage, "nav")
        self.storage_button.setStyleSheet("padding:6px 12px;")
        self.settings_button = button("⚙   设置", self.open_settings, "nav")
        side.addWidget(self.sync_button)
        side.addWidget(self.storage_button)
        side.addWidget(self.settings_button)
        row.addWidget(self.sidebar)
        workspace = QWidget()
        work = QVBoxLayout(workspace)
        work.setContentsMargins(28, 25, 28, 18)
        work.setSpacing(18)
        self.header_panel = QWidget()
        header = QHBoxLayout(self.header_panel)
        header.setContentsMargins(0, 0, 0, 0)
        self.heading = QLabel("我的笔记")
        self.heading.setObjectName("heading")
        header.addWidget(self.heading)
        self.list_toggle = button("收起列表", self.toggle_note_list, "compact")
        self.list_toggle.setToolTip("切换笔记列表显示 · Ctrl+\\")
        header.addWidget(self.list_toggle)
        header.addStretch()
        self.backup_button = button("导出备份", self.export_backup)
        self.restore_button = button("恢复备份", self.import_backup)
        header.addWidget(self.backup_button)
        header.addWidget(self.restore_button)
        work.addWidget(self.header_panel)
        search_row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("搜索标题、正文或标签，或描述你记得的内容…")
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(self.schedule_search)
        self.query.returnPressed.connect(self.search)
        self.search_mode = QComboBox()
        self.search_mode.addItems(["关键词", "语义搜索", "合并结果"])
        self.search_mode.currentIndexChanged.connect(self.search_mode_changed)
        self.search_scope = QComboBox()
        self.search_scope.setObjectName("searchScope")
        self.search_scope.setToolTip("搜索范围：全部笔记、归档、文件夹或全局；不含回收站。")
        self.search_scope.setMaximumWidth(165)
        self.search_scope.addItem("全部笔记", "inbox")
        self.search_scope.addItem("归档", "archive")
        self.search_scope.addItem("全局搜索", "global")
        self.search_scope.currentIndexChanged.connect(self.search_scope_changed)
        self.search_button = button("搜索", self.search, "primary")
        search_row.addWidget(self.query, 1)
        search_row.addWidget(self.search_scope)
        search_row.addWidget(self.search_mode)
        search_row.addWidget(self.search_button)
        self.debounce = QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(220)
        self.debounce.timeout.connect(self.keyword_refresh)
        split = QSplitter(Qt.Orientation.Horizontal)
        self.workspace_split = split
        work.addWidget(split, 1)
        left = QWidget()
        self.notes_panel = left
        left.setMinimumWidth(325)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 18, 0)
        ll.setSpacing(8)
        filters = QHBoxLayout()
        self.category_filter = QComboBox()
        self.category_filter.addItem("全部分类", "")
        self.category_filter.currentIndexChanged.connect(self.filter_changed)
        self.time_filter = QComboBox()
        self.time_filter.addItem("全部时间", 0)
        self.time_filter.addItem("最近 7 天", 7)
        self.time_filter.addItem("最近 30 天", 30)
        self.time_filter.currentIndexChanged.connect(self.filter_changed)
        filters.addWidget(self.category_filter, 1)
        filters.addWidget(self.time_filter)
        ll.addLayout(filters)
        self.sort_ascending = self.settings.get("list_sort", "desc") == "asc"
        self.sort_button = button("", self.toggle_sort, "compact")
        self.sort_button.setFixedWidth(62)
        self.update_sort_button()
        self.list_view_mode = QComboBox()
        self.list_view_mode.addItem("显示摘要", "summary")
        self.list_view_mode.addItem("仅标题", "titles")
        self.list_view_mode.setCurrentIndex(1 if self.settings.get("list_view_mode", "summary") == "titles" else 0)
        self.list_view_mode.currentIndexChanged.connect(self.list_view_changed)
        self.select_all_checkbox = QCheckBox("全选")
        self.select_all_checkbox.setToolTip("仅选择当前筛选结果；取消勾选清除选择。支持 Ctrl+A。")
        self.select_all_checkbox.clicked.connect(self.toggle_select_all)
        self.count = QLabel("0 条笔记")
        self.count.setObjectName("muted")
        list_preferences = QHBoxLayout()
        list_preferences.setSpacing(7)
        list_preferences.addWidget(self.select_all_checkbox)
        list_preferences.addWidget(self.count, 1)
        list_preferences.addWidget(self.sort_button)
        list_preferences.addWidget(self.list_view_mode)
        ll.addLayout(list_preferences)
        self.list_widget = NoteList()
        self.list_widget.setObjectName("notesList")
        self.list_widget.setWordWrap(False)
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        delete_selection = QAction(self.list_widget)
        delete_selection.setShortcut(QKeySequence("Delete"))
        delete_selection.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        delete_selection.triggered.connect(lambda: self.bulk_notes("purge" if self.trash else "trash"))
        self.list_widget.addAction(delete_selection)
        self.list_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_widget.customContextMenuRequested.connect(self.open_note_menu)
        self.list_widget.setToolTip("Ctrl 多选 · Shift 连选 · Ctrl+A 全选 · Delete 删除；右键管理所选笔记。")
        self.list_widget.currentItemChanged.connect(self.selection_changed)
        self.list_widget.itemSelectionChanged.connect(self.update_selection_controls)
        ll.addWidget(self.list_widget, 1)
        self.empty_label = QLabel("还没有笔记\n点「写一条笔记」，留住第一个想法。")
        self.empty_label.setObjectName("muted")
        self.empty_label.setWordWrap(True)
        ll.addWidget(self.empty_label)
        split.addWidget(left)
        editor = QWidget()
        self.editor_panel = editor
        self.editor_layout = QVBoxLayout(editor)
        self.editor_layout.setContentsMargins(22, 0, 0, 0)
        self.editor_layout.setSpacing(14)
        self.search_panel = QWidget()
        self.search_panel.setLayout(search_row)
        search_row.setContentsMargins(0, 0, 0, 0)
        self.query.setPlaceholderText("搜索标题、正文、标签…")
        self.editor_layout.addWidget(self.search_panel)
        self.editor_meta = QLabel("")
        self.editor_meta.setObjectName("muted")
        self.title = QLineEdit()
        self.title.setObjectName("title")
        self.title.setPlaceholderText("给这个想法起个标题")
        self.title.setMaxLength(200)
        self.editor_layout.addWidget(self.title)
        metadata = QHBoxLayout()
        self.category = QLineEdit()
        self.category.setPlaceholderText("分类 · 未分类")
        self.category.setMaximumWidth(180)
        self.category.setMaxLength(80)
        self.tags = QLineEdit()
        self.tags.setPlaceholderText("标签，用逗号分隔")
        metadata.addWidget(self.category)
        metadata.addWidget(self.tags, 1)
        self.editor_layout.addLayout(metadata)
        self.body = NoteEditor(self.store)
        self.body.set_theme(self.theme_name)
        self.body.setObjectName("body")
        self.body.setPlaceholderText("从这里开始。\n\n一段记录，一个念头，或一份值得留下的文字。\n所有内容先存本地，没有网络也可以安心记录。")
        self.body.setTabStopDistance(32)
        self.fullscreen_button = button("⛶", self.open_fullscreen_editor, "compact")
        self.fullscreen_button.setToolTip("最大化文本编辑 · 保留边框与复制粘贴")
        self.fullscreen_button.setAccessibleName("全屏编辑文本")
        self.fullscreen_button.setCheckable(True)
        editor_tools = QWidget()
        tools_layout = QHBoxLayout(editor_tools)
        tools_layout.setContentsMargins(0, 0, 0, 0)
        tools_layout.setSpacing(5)
        tools_layout.addWidget(self.fullscreen_button)
        tools_layout.addWidget(self.body.split_button)
        self.pdf_button = button("导出 PDF", self.export_pdf, "compact")
        tools_layout.addWidget(self.pdf_button)
        self.body.tabs.setCornerWidget(None, Qt.Corner.TopRightCorner)
        self.body.split_button.setParent(editor_tools)
        self.body.split_button.show()
        self.body.layout().insertWidget(0, editor_tools, 0, Qt.AlignmentFlag.AlignRight)
        self.editor_layout.addWidget(self.body, 1)
        self.word_count = QLabel("0 字 · 尚未保存")
        self.word_count.setObjectName("muted")
        statistics = QHBoxLayout()
        statistics.addWidget(self.word_count)
        statistics.addStretch()
        statistics.addWidget(self.editor_meta)
        self.editor_layout.addLayout(statistics)
        actions = QHBoxLayout()
        self.save_button = button("提交", self.submit_note, "primary")
        self.save_button.setToolTip("保存并切换到新笔记；按设置生成 AI 标题、分类与标签。Ctrl+S 仅保存当前内容。")
        self.classify_button = button("✧ 分类建议", self.classify_note)
        self.history_button = button("历史版本", self.show_history)
        self.save_version_button = button("保存版本", self.save_manual_version)
        for item in (self.save_button, self.save_version_button, self.history_button, self.classify_button):
            actions.addWidget(item)
        actions.addStretch()
        self.editor_layout.addLayout(actions)
        split.addWidget(editor)
        split.setSizes([355, 725])
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        row.addWidget(workspace, 1)
        for field in (self.title, self.category, self.tags):
            field.textChanged.connect(self.mark_dirty)
        self.body.textChanged.connect(self.mark_dirty)
        for keys, function in (("Ctrl+S", self.save_note), ("Ctrl+N", self.new_note), ("Ctrl+F", self.query.setFocus), ("Ctrl+\\", self.toggle_note_list), ("Esc", self.exit_focus_mode)):
            action = QAction(self)
            action.setShortcut(QKeySequence(keys))
            action.triggered.connect(function)
            self.addAction(action)
        self.sync_progress = QProgressBar()
        self.sync_progress.setRange(0, 100)
        self.sync_progress.setValue(0)
        self.sync_progress.setFixedWidth(180)
        self.sync_progress.setVisible(False)
        self.progress_label = QLabel("")
        self.progress_label.setObjectName("muted")
        self.statusBar().addPermanentWidget(self.progress_label)
        self.statusBar().addPermanentWidget(self.sync_progress)
        self.statusBar().showMessage("就绪 · 笔记保存在本机，AI 和同步按需联网")
        self.refresh_usage_label()
        self.usage_timer = QTimer(self)
        self.usage_timer.setInterval(30_000)
        self.usage_timer.timeout.connect(self.refresh_usage_label)
        self.usage_timer.start()

    def open_fullscreen_editor(self):
        active = bool(getattr(self, '_focus_mode', False))
        if not active:
            self._focus_state = {
                'maximized': self.isMaximized(), 'geometry': self.saveGeometry(),
                'sidebar': self.sidebar.isVisible(), 'notes': self.notes_panel.isVisible(),
                'header': self.header_panel.isVisible(),
            }
            self._focus_hidden = [self.sidebar, self.notes_panel, self.header_panel,
                                  self.search_panel, self.title, self.category, self.tags]
            for widget in self._focus_hidden:
                widget.hide()
            self.editor_layout.setContentsMargins(0, 0, 0, 0)
            self.fullscreen_button.setChecked(True)
            self.fullscreen_button.setText("⤢")
            self.fullscreen_button.setToolTip("退出专注全屏 · Esc")
            self.showMaximized()
        else:
            for widget in self._focus_hidden:
                widget.show()
            state = self._focus_state
            self.sidebar.setVisible(state['sidebar'])
            self.notes_panel.setVisible(state['notes'])
            self.header_panel.setVisible(state['header'])
            self.editor_layout.setContentsMargins(22 if state['notes'] else 0, 0, 0, 0)
            self.fullscreen_button.setChecked(False)
            self.fullscreen_button.setText("⛶")
            self.fullscreen_button.setToolTip("专注全屏编辑 · Esc 返回")
            if not state['maximized']:
                self.showNormal()
                self.restoreGeometry(state['geometry'])
        self._focus_mode = not active
        # This is the very same NoteEditor, including preview pages and undo stack.
        if self.body.tabs.currentIndex() == 0:
            self.body.source.setFocus()

    def export_pdf(self):
        if self.saving_note or self.maintenance_busy:
            return
        title = self.title.text().strip() or '拾页笔记'
        filename = ''.join(character for character in title if character not in '<>:"/\\|?*')[:80] or '拾页笔记'
        path, _ = QFileDialog.getSaveFileName(self, "导出整篇预览为 PDF", filename + '.pdf', "PDF 文档 (*.pdf)")
        if not path:
            return
        if not path.lower().endswith('.pdf'):
            path += '.pdf'
        if Path(path).resolve() == self.store.path.resolve():
            return error(self, '不能覆盖笔记数据库。')
        theme_name, accepted = QInputDialog.getItem(self, "PDF 导出配色", "选择导出主题（白色背景）", ['经典黑色', '浅色绿色主题'], 0, False)
        if not accepted:
            return
        pdf_theme = 'black' if theme_name == '经典黑色' else 'green'
        from .pdf_export import export_note_pdf
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self.statusBar().showMessage('正在排版整篇预览并导出 PDF；长文可能需要一些时间…')
        try:
            export_note_pdf(Path(path), self.body.toPlainText(), self.body.image, title=title, theme=pdf_theme)
            self.statusBar().showMessage('PDF 已导出，包含整篇正文而非当前预览页。', 10000)
        except Exception as exc:
            error(self, exc)
        finally:
            QApplication.restoreOverrideCursor()

    def exit_focus_mode(self):
        if getattr(self, '_focus_mode', False):
            self.open_fullscreen_editor()

    def submit_note(self):
        return self.save_note(auto_ai=True, new_blank=True)

    def save_manual_version(self):
        return self.save_note(save_version=True)

    def apply_theme(self, name):
        name = normalize_theme(name)
        if name == self.theme_name:
            return
        self.theme_name = name
        app = QApplication.instance()
        if app is not None:
            app.setPalette(palette_for(name))
            app.setStyleSheet(style_for(name))
        self.setPalette(palette_for(name))
        self.setStyleSheet(style_for(name))
        self.body.set_theme(name)
        for dialog in self.findChildren(QDialog):
            dialog.setPalette(palette_for(name))

    def toggle_note_list(self):
        visible = self.notes_panel.isVisible()
        if visible:
            self._list_width = max(325, self.workspace_split.sizes()[0])
        self.notes_panel.setVisible(not visible)
        self.list_toggle.setText("展开列表" if visible else "收起列表")
        self.editor_layout.setContentsMargins(0 if visible else 22, 0, 0, 0)
        if not visible:
            self.workspace_split.setSizes([self._list_width, max(500, self.workspace_split.width() - self._list_width)])
        self.body.source.setFocus()

    def refresh_usage_label(self):
        from .storage_usage import format_bytes
        try:
            size = self.store.path.stat().st_size
            self.storage_button.setText("存储 " + format_bytes(size))
            self.storage_button.setToolTip("笔记库文件：" + format_bytes(size) + "；点击查看图片、历史、备份、缓存明细")
        except OSError:
            self.storage_button.setText("存储用量")

    def open_storage_usage(self):
        from .storage_usage import collect_usage, format_bytes
        from .store import MAX_DATABASE_BYTES
        from PySide6.QtWidgets import QTableWidget, QTableWidgetItem, QHeaderView
        dialog = QDialog(self)
        dialog.setWindowTitle("存储用量 · 拾页")
        dialog.resize(620, 570)
        layout = QVBoxLayout(dialog)
        intro = QLabel("本地入库不设 45 MiB 总上限；当前分块同步快照上限 512 MiB。\n单篇含图片限 32 MiB，正文最多 50 万字符，单图 8 MiB。")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        table = QTableWidget(0, 2)
        table.verticalHeader().setVisible(False)
        table.setHorizontalHeaderLabels(["项目", "当前占用 / 数量"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(table, 1)
        hint = QLabel("正在后台统计。数据库大小含空闲页；正文、历史、图片是逻辑载荷，不可与物理文件大小直接相加。")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        layout.addWidget(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        alive = [True]
        def ready(values):
            if not alive[0]:
                return
            rows = [("笔记库文件", format_bytes(values["database_bytes"])),
                    ("活动笔记 / 回收站", f"{values['active_notes']} / {values['trash_notes']} 条"),
                    ("历史版本", f"{values['history_versions']} 个"),
                    ("笔记文字载荷", format_bytes(values["text_bytes"])),
                    ("图片载荷", format_bytes(values["image_bytes"]) + f" · {values['image_count']} 张"),
                    ("历史文字载荷", format_bytes(values["history_bytes"])),
                    ("本机备份", format_bytes(values["backups_bytes"])),
                    ("可重建缓存", format_bytes(values["cache_bytes"])),
                    ("同步基线等辅助文件", format_bytes(values["auxiliary_bytes"])),
                    ("数据目录实际文件合计", format_bytes(values["data_directory_bytes"])),
                    ("所在磁盘可用", format_bytes(values["free_disk_bytes"]))]
            table.setRowCount(len(rows))
            for row, (name, value) in enumerate(rows):
                table.setItem(row, 0, QTableWidgetItem(name))
                table.setItem(row, 1, QTableWidgetItem(value))
            hint.setText("同步保护阈值：" + format_bytes(MAX_DATABASE_BYTES) + "；不是 GitHub 仓库配额。已有备份和 Git 历史不会自动清理。")
        self.jobs.submit(lambda: collect_usage(self.store), ready, lambda message: hint.setText(str(message)) if alive[0] else None)
        dialog.exec()
        alive[0] = False

    def mark_dirty(self):
        if self.loading:
            return
        self.dirty = True
        self.sync_service.protected_ids = frozenset({self.current["id"]}) if self.current else frozenset()
        self.word_count.setText(f"{self.body.source.document().characterCount() - 1:,} 字 · 有未保存修改")

    def guard(self, auto_ai=False):
        if self.saving_note or self.maintenance_busy:
            self.statusBar().showMessage("本地保存或维护尚未完成，请稍候；当前草稿不会丢失。", 5000)
            return False
        if not self.dirty:
            return True
        answer = QMessageBox.question(self, "未保存的笔记", "是否先保存当前修改？", QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Save)
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Save:
            requested = self.save_note(auto_ai=auto_ai, new_blank=False)
            return bool(requested) and not self.saving_note
        self.dirty = False
        return True

    def new_note(self):
        if not self.guard():
            return
        self.current = None
        self.trash = False
        self.location_folder = None
        self.location_archived = False
        self.archive_button.setChecked(False)
        self._follow_location_search_scope()
        self.all_button.setChecked(True)
        self.trash_button.setChecked(False)
        self.heading.setText("我的笔记")
        self.load_current()
        with QSignalBlocker(self.list_widget):
            self.list_widget.clearSelection()
        self.title.setFocus()
        self.reload(preserve_selection=False)

    def load_current(self):
        if self.current:
            self.current = self.store.get(self.current["id"])
        self.loading = True
        note = self.current or {}
        self.title.setText(note.get("title", ""))
        self._auto_title_pending = False
        self.body.setPlainText(note.get("body", ""))
        self.category.setText(note.get("category", ""))
        self.tags.setText(", ".join(note.get("tags", [])))
        self.editor_meta.setText(f"创建 {short_date(note['created_at'])}  ·  修改 {short_date(note['updated_at'])}" if note else "新笔记 · 先记下来，再慢慢整理")
        readonly = bool(note.get("deleted"))
        for field in (self.title, self.body, self.category, self.tags):
            field.setReadOnly(readonly)
        self.save_button.setEnabled(not readonly)
        self.classify_button.setEnabled(not readonly)
        self.history_button.setEnabled(bool(note))
        self.save_version_button.setEnabled(not readonly)
        self.dirty = False
        self.sync_service.protected_ids = frozenset()
        self.loading = False
        self.word_count.setText(f"{self.body.source.document().characterCount() - 1:,} 字 · {'已保存到本地' if note else '尚未保存'}")

    def after_local_save(self, saved, version_saved=False):
        self.editor_meta.setText(f"创建 {short_date(saved['created_at'])}  ·  修改 {short_date(saved['updated_at'])}")
        self.history_button.setEnabled(True)
        self.word_count.setText(f"{self.body.source.document().characterCount() - 1:,} 字 · 已保存到本地")
        self.statusBar().showMessage("当前内容已保存到本机。" + (" 已手动保存版本。" if version_saved else ""), 7000)

    def save_note(self, checked=False, auto_ai=False, new_blank=False, *, save_version=False):
        if self.saving_note or self.maintenance_busy:
            return False
        if self.current and self.current["deleted"]:
            return False
        if not self.title.text().strip():
            self._auto_title_pending = True
        elif self.current is None or self.title.text() != self.current.get('title'):
            self._auto_title_pending = False
        # Long documents are committed off the GUI thread. The editor stays intact
        # until SQLite confirms success, so failures cannot lose the user's draft.
        if self.body.source.document().characterCount() > 20_000:
            title, body, category = self.title.text(), self.body.toPlainText(), self.category.text()
            tags = [v.strip().lstrip("#") for v in self.tags.text().replace("，", ",").split(",") if v.strip()]
            from .store import validate_note
            try:
                validate_note(title, body, category, tags)
            except ValueError as exc:
                error(self, exc)
                return False
            previous = dict(self.current) if self.current else None
            images = self.body.images_for_save()
            needs_title = bool(getattr(self, '_auto_title_pending', False))
            self.saving_note = True
            self.save_button.setEnabled(False)
            self.save_version_button.setEnabled(False)
            self.body.setReadOnly(True)
            self.title.setReadOnly(True)
            self.category.setReadOnly(True)
            self.tags.setReadOnly(True)
            self.statusBar().showMessage("正在本地保存长文，内容完整保留…")
            store = self.store
            def commit():
                note = store.save(title, body, category, tags, previous["id"] if previous else None,
                                  previous["updated_at"] if previous else None, images=images)
                if save_version:
                    store.save_version(note['id'], expected=note['updated_at'])
                return note
            def unlock():
                self.saving_note = False
                self.save_button.setEnabled(True)
                self.save_version_button.setEnabled(True)
                for field in (self.body, self.title, self.category, self.tags):
                    field.setReadOnly(False)
            def saved(note):
                unlock()
                self.current = note
                self.dirty = False
                if new_blank:
                    self.current = None
                    self.new_note()
                else:
                    self.reload()
                    self.after_local_save(note, save_version)
                self.statusBar().showMessage("已提交，正在新笔记中继续记录。" if new_blank else "已保存当前内容。" + (" 已手动保存版本。" if save_version else ""), 7000)
                self.note_saved.emit(note)
                if auto_ai and self.settings.get("ai_consent") and self.settings.get("base_url") and self.settings.get("model") and self.settings.secret("api_key"):
                    classify = bool(self.settings.get("auto_classify"))
                    if needs_title or classify:
                        self.request_classification(note, automatic=True, generate_title=needs_title, classify=classify)
            def failed(message):
                unlock()
                error(self, "长文保存失败，原草稿仍在编辑器中。\n" + str(message))
            self.jobs.submit(commit, saved, failed)
            return True
        try:
            needs_title = bool(getattr(self, '_auto_title_pending', False))
            tags = [value.strip().lstrip("#") for value in self.tags.text().replace("，", ",").split(",") if value.strip()]
            previous = self.current
            previous_id = previous["id"] if previous else None
            previous_version = previous["updated_at"] if previous else None
            saved = self.store.save(self.title.text(), self.body.toPlainText(), self.category.text(), tags,
                                    previous_id, previous_version,
                                    images=self.body.images_for_save())
            if save_version:
                self.store.save_version(saved['id'], expected=saved['updated_at'])
            changed = previous is None or saved["updated_at"] != previous_version
            self.current = saved
            self.dirty = False
            self.semantic = None
            self.search_generation += 1
            if new_blank:
                # Do not load/render the just-saved body only to discard it immediately.
                self.current = None
                self.new_note()
            else:
                self.reload()
                self.after_local_save(saved, save_version)
            if new_blank:
                self.statusBar().showMessage("已提交，已切换到新笔记。", 7000)
            if changed and self.settings.get("repo"):
                self.sync_status.setText("本地有更新 · 等待同步")
            if auto_ai and (changed or new_blank) and self.settings.get("ai_consent") and self.settings.get("base_url") and self.settings.get("model") and self.settings.secret("api_key"):
                classify = bool(self.settings.get("auto_classify"))
                if needs_title or classify:
                    self.request_classification(saved, automatic=True, generate_title=needs_title, classify=classify)
            return True
        except Exception as exc:
            error(self, exc)
            return False

    def update_sort_button(self):
        self.sort_button.setText("时间 ↑" if self.sort_ascending else "时间 ↓")
        self.sort_button.setToolTip("按修改时间从早到晚；点击反向排序" if self.sort_ascending else "按修改时间从晚到早；点击反向排序")
        self.sort_button.setAccessibleName("修改时间从早到晚" if self.sort_ascending else "修改时间从晚到早")

    def toggle_sort(self):
        self.sort_ascending = not self.sort_ascending
        self.settings.update(list_sort="asc" if self.sort_ascending else "desc")
        self.update_sort_button()
        self.reload()

    def list_view_changed(self):
        self.settings.update(list_view_mode=self.list_view_mode.currentData())
        self.reload()

    def reload(self, preserve_selection=True):
        selected_ids = self.selected_note_ids() if preserve_selection else []
        scroll_value = self.list_widget.verticalScrollBar().value()
        top = self.list_widget.itemAt(2, 2)
        top_id = top.data(Qt.ItemDataRole.UserRole) if top is not None else None
        top_offset = self.list_widget.visualItemRect(top).top() if top is not None else 0
        self.list_widget._wheel.stop()
        selected_category = self.category_filter.currentData() or ""
        categories = self.store.categories(trash=self.trash)
        with QSignalBlocker(self.category_filter):
            self.category_filter.clear()
            self.category_filter.addItem("全部分类", "")
            for name in categories:
                self.category_filter.addItem(name, name)
            index = self.category_filter.findData(selected_category)
            self.category_filter.setCurrentIndex(max(index, 0))
        query = self.query.text().strip()
        notes = self.store.list("" if self.semantic is not None else query, self.category_filter.currentData() or "", self.time_filter.currentData() or 0, self.trash, summary=True,
                                **self.search_location_options())
        self.refresh_folders()
        if self.sort_ascending:
            notes.sort(key=lambda note: (not bool(note.get('pinned')), note['updated_at']))
        if self.semantic is not None:
            notes = [n for n in notes if n["id"] in self.semantic]
            notes.sort(key=lambda n: (n.get("pinned", 0), self.semantic[n["id"]].get("score", 0)), reverse=True)
        self.visible_notes = {note["id"]: note for note in notes}
        with QSignalBlocker(self.list_widget):
            self.list_widget.clear()
            from PySide6.QtCore import QSize
            for number, note in enumerate(notes, 1):
                summary_body = re.sub(r"!\[[^\]]*\]\(shiye-image:[a-f0-9]{64}\)", "[图片]", note["body"])
                summary = " ".join(summary_body.split())[:65] or "（无正文）"
                prefix = "↑ " if note.get("pinned") else ""
                title_line = f"{number:02d}. {prefix}{' '.join(note['title'].split())}"
                text = title_line if self.list_view_mode.currentData() == 'titles' else f"{title_line}\n{summary}\n{note['category']} · {short_date(note['updated_at'])}"
                item = QListWidgetItem(text)
                tooltip = note['title'] + "\n修改：" + short_date(note['updated_at']) + "\n" + summary
                if self.semantic and note['id'] in self.semantic:
                    tooltip += "\n" + str(self.semantic[note['id']].get('reason', ''))
                item.setToolTip(tooltip)
                item.setSizeHint(QSize(0, 36 if self.list_view_mode.currentData() == 'titles' else 82))
                item.setData(Qt.ItemDataRole.UserRole, note["id"])
                self.list_widget.addItem(item)
                if note["id"] in selected_ids:
                    item.setSelected(True)
                if self.current and self.current["id"] == note["id"]:
                    self.list_widget.setCurrentItem(item, QItemSelectionModel.SelectionFlag.NoUpdate)
        if preserve_selection and top_id is not None:
            anchor = next((self.list_widget.item(index) for index in range(self.list_widget.count())
                           if self.list_widget.item(index).data(Qt.ItemDataRole.UserRole) == top_id), None)
            if anchor is not None:
                self.list_widget.scrollToItem(anchor, QAbstractItemView.ScrollHint.PositionAtTop)
                self.list_widget.verticalScrollBar().setValue(self.list_widget.verticalScrollBar().value() - top_offset)
            else:
                self.list_widget.verticalScrollBar().setValue(scroll_value)
        self.heading.setText("搜索 · " + self.search_scope.currentText() if query and not self.trash else
                             "回收站" if self.trash else "归档" if self.location_archived else
                             next((folder['name'] for folder in self.store.folders() if folder['id'] == self.location_folder), "我的笔记"))
        self.count.setText(f"{len(notes)} 条{'已删除' if self.trash else ''}笔记" + (" · 语义结果" if self.semantic is not None else ""))
        self.empty_label.setVisible(not notes)
        self.empty_label.setText("没有匹配的笔记\n试试其他关键词、分类或时间范围。" if query else "这里还没有笔记\n点「写一条笔记」，留住第一个想法。")
        self.update_selection_controls()
        self.refresh_usage_label()

    def selected_note_ids(self):
        return [item.data(Qt.ItemDataRole.UserRole) for item in self.list_widget.selectedItems()]

    def update_selection_controls(self):
        selected = len(self.selected_note_ids())
        total = self.list_widget.count()
        with QSignalBlocker(self.select_all_checkbox):
            self.select_all_checkbox.setChecked(total > 0 and selected == total)
        self.select_all_checkbox.setEnabled(total > 0)
        self.count.setText(f"{total} 条" + (f" · 选{selected}" if selected else ""))

    def toggle_select_all(self, checked):
        if checked:
            self.select_all_visible()
        else:
            self.clear_note_selection()

    def open_note_menu(self, point):
        item = self.list_widget.itemAt(point)
        if item is None:
            return
        # Do not change currentItem: it may run guard() and rebuild/destroy items.
        # A right click inside a multiselection operates on the whole selection;
        # outside it selects only that row, without loading/discarding the draft.
        if not item.isSelected():
            with QSignalBlocker(self.list_widget):
                self.list_widget.clearSelection()
                item.setSelected(True)
            self.update_selection_controls()
        ids = self.selected_note_ids()
        notes = [self.visible_notes[note_id] for note_id in ids if note_id in self.visible_notes]
        expected = {note["id"]: note["updated_at"] for note in notes}
        menu = QMenu(self.list_widget)
        menu.setObjectName("noteContextMenu")
        for label, operation, enabled in (
            ("置顶", "pin", any(not note.get("pinned") for note in notes)),
            ("取消置顶", "unpin", any(note.get("pinned") for note in notes)),
            ("恢复" if self.trash else "删除（移入回收站）", "restore" if self.trash else "trash", True),
        ):
            action = menu.addAction(label)
            action.setEnabled(enabled)
            action.triggered.connect(lambda checked=False, op=operation: self.bulk_notes(op, ids, expected_versions=expected))
        menu.addSeparator()
        if not self.trash:
            locations = self.store.locations()
            if self.location_archived or self.location_folder or any(identity in locations for identity in ids):
                move_out = menu.addAction("移回全部笔记")
                move_out.triggered.connect(lambda: self.move_selection(ids, expected))
            if not self.location_archived:
                archive = menu.addAction("归档")
                archive.triggered.connect(lambda: self.move_selection(ids, expected, archived=True))
            folders = menu.addMenu("移入文件夹")
            for folder in self.store.folders():
                action = folders.addAction(folder['name'])
                action.triggered.connect(lambda checked=False, folder_id=folder['id']: self.move_selection(ids, expected, folder_id=folder_id))
            create = folders.addAction("新建文件夹…")
            create.triggered.connect(lambda: self.create_folder(ids, expected))
        if self.trash:
            action = menu.addAction("彻底删除…")
            action.triggered.connect(lambda: self.bulk_notes("purge", ids, expected_versions=expected))
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.popup(self.list_widget.viewport().mapToGlobal(point))
        return menu

    def select_all_visible(self):
        self.list_widget.selectAll()
        self.list_widget.setFocus()

    def clear_note_selection(self):
        self.list_widget.clearSelection()

    def bulk_notes(self, action, note_ids=None, *, expected_versions=None):
        ids = list(note_ids or self.selected_note_ids())
        if not ids:
            return
        expected = dict(expected_versions) if expected_versions is not None else {
            note_id: self.visible_notes[note_id]["updated_at"] for note_id in ids if note_id in self.visible_notes}
        if expected_versions is None and self.current and self.current["id"] in ids:
            expected[self.current["id"]] = self.current["updated_at"]
        # Persist/discard the editor before forming the final version-bound batch.
        current_id = self.current["id"] if self.current else None
        was_dirty = self.dirty
        if not self.guard():
            return
        if was_dirty and current_id in expected:
            refreshed = self.store.get(current_id)
            if refreshed:
                expected[current_id] = refreshed["updated_at"]
        labels = {"trash": "移入回收站", "restore": "恢复笔记", "purge": "彻底删除", "pin": "置顶", "unpin": "取消置顶"}
        title = labels[action]
        if action == "purge":
            explanation = (f"将彻底删除选中的 {len(ids)} 条回收站笔记、其全部历史版本，以及不再被其他笔记或历史引用的图片。\n\n"
                           "删除后不能在回收站恢复；操作前会保存一份本机备份。已有备份、其他设备和 GitHub 提交历史中的副本不会被抹除，同步后才会更新云端当前库。\n\n确认彻底删除？")
        else:
            explanation = f"将对选中的 {len(ids)} 条笔记执行“{title}”。是否继续？"
        if action not in ('pin', 'unpin') and not confirm(self, title, explanation):
            return
        try:
            result = self.store.bulk(ids, action, expected=expected)
            if self.current and self.current["id"] in ids and action in ("trash", "restore", "purge"):
                self.current = None
                self.load_current()
            elif self.current and self.current["id"] in ids and not self.dirty:
                self.load_current()
            self.semantic = None
            self.search_generation += 1
            self.reload()
            message = f"已对 {result['count']} 条笔记执行{title}。"
            if result.get("backup"):
                message += " 删除前备份已保存在数据目录 backups 中。"
            self.statusBar().showMessage(message, 12000)
        except Exception as exc:
            error(self, exc)

    def purge_current(self):
        if self.current and self.current["deleted"]:
            self.bulk_notes("purge", [self.current["id"]])

    def selection_changed(self, item, previous):
        if item is None:
            return
        # Saving in guard() rebuilds the QListWidget and destroys its old items.
        note_id = item.data(Qt.ItemDataRole.UserRole)
        previous_id = previous.data(Qt.ItemDataRole.UserRole) if previous else None
        selected_ids = self.selected_note_ids()
        if not self.guard():
            with QSignalBlocker(self.list_widget):
                for index in range(self.list_widget.count()):
                    candidate = self.list_widget.item(index)
                    if candidate.data(Qt.ItemDataRole.UserRole) == previous_id:
                        self.list_widget.setCurrentItem(candidate, QItemSelectionModel.SelectionFlag.NoUpdate)
                        break
            return
        self.current = self.store.get(note_id)
        with QSignalBlocker(self.list_widget):
            for index in range(self.list_widget.count()):
                candidate = self.list_widget.item(index)
                if candidate.data(Qt.ItemDataRole.UserRole) in selected_ids:
                    candidate.setSelected(True)
                if candidate.data(Qt.ItemDataRole.UserRole) == note_id:
                    self.list_widget.setCurrentItem(candidate, QItemSelectionModel.SelectionFlag.NoUpdate)
        self.load_current()
        self.update_selection_controls()

    def open_folder_manager(self):
        if not self.guard(auto_ai=False):
            return
        from .ui_folders import FolderManagerDialog
        dialog = FolderManagerDialog(self)
        dialog.exec()
        folders = {folder['id']: folder for folder in self.store.folders()}
        if dialog.opened_folder in folders:
            self.set_location(folder_id=dialog.opened_folder)
        elif self.location_folder and self.location_folder not in folders:
            self.set_location()
        else:
            if self.current:
                latest = self.store.get(self.current['id'])
                if latest and latest['updated_at'] != self.current['updated_at'] and not self.dirty:
                    self.current = latest
                    self.load_current()
            if self.location_folder in folders:
                self.heading.setText(folders[self.location_folder]['name'])
            self.reload()

    def refresh_folders(self):
        with QSignalBlocker(self.folder_picker):
            self.folder_picker.clear()
            self.folder_picker.addItem("文件夹…", None)
            for folder in self.store.folders():
                self.folder_picker.addItem(folder['name'], folder['id'])
            self.folder_picker.setCurrentIndex(max(0, self.folder_picker.findData(self.location_folder)))
        with QSignalBlocker(self.search_scope):
            scope = self.search_scope.currentData()
            self.search_scope.clear()
            self.search_scope.addItem("全部笔记", "inbox")
            self.search_scope.addItem("归档", "archive")
            self.search_scope.addItem("全局搜索", "global")
            for folder in self.store.folders():
                self.search_scope.addItem("文件夹：" + folder['name'], "folder:" + folder['id'])
            self.search_scope.setCurrentIndex(max(0, self.search_scope.findData(scope)))

    def search_location_options(self):
        if not self.query.text().strip():
            return {'folder_id': self.location_folder, 'archived': self.location_archived}
        scope = self.search_scope.currentData() or 'inbox'
        if scope == 'global':
            return {'all_locations': True}
        if scope == 'archive':
            return {'archived': True}
        if scope.startswith('folder:'):
            return {'folder_id': scope.split(':', 1)[1]}
        return {}

    def search_scope_changed(self):
        self.search_generation += 1
        self.semantic = None
        self.reload()

    def _follow_location_search_scope(self):
        scope = 'archive' if self.location_archived else 'folder:' + self.location_folder if self.location_folder else 'inbox'
        with QSignalBlocker(self.search_scope):
            index = self.search_scope.findData(scope)
            if index >= 0:
                self.search_scope.setCurrentIndex(index)
        self.search_scope.setEnabled(not self.trash)

    def select_folder(self):
        folder_id = self.folder_picker.currentData()
        if folder_id:
            self.set_location(folder_id=folder_id)

    def create_folder(self, note_ids=None, expected=None):
        name, accepted = QInputDialog.getText(self, "新建文件夹", "文件夹名称")
        if not accepted:
            return
        try:
            folder = self.store.create_folder(name)
            self.refresh_folders()
            if isinstance(note_ids, list):
                self.move_selection(note_ids, expected, folder_id=folder['id'])
            else:
                self.set_location(folder_id=folder['id'])
        except Exception as exc:
            error(self, exc)

    def set_location(self, folder_id=None, archived=False):
        if not self.guard():
            self.refresh_folders()
            return
        self.trash = False
        self.location_folder = folder_id
        self.location_archived = archived
        self.refresh_folders()
        self._follow_location_search_scope()
        self.current = None
        self.semantic = None
        self.all_button.setChecked(not folder_id and not archived)
        self.trash_button.setChecked(False)
        self.archive_button.setChecked(archived)
        folder = next((f for f in self.store.folders() if f['id'] == folder_id), None)
        self.heading.setText(folder['name'] if folder else "归档" if archived else "我的笔记")
        self.load_current()
        self.reload(preserve_selection=False)

    def move_selection(self, ids, expected, *, folder_id='', archived=False):
        current_id = self.current['id'] if self.current else None
        was_dirty = self.dirty
        if not self.guard():
            return
        try:
            versions = dict(expected or {})
            if was_dirty and current_id in ids:
                versions[current_id] = self.store.get(current_id)['updated_at']
            self.store.move_notes(ids, folder_id=folder_id, archived=archived, expected=versions)
            self.current = None
            self.load_current()
            self.reload(preserve_selection=False)
            self.statusBar().showMessage("已移动笔记；可在对应文件夹、归档或全部笔记中查看。", 7000)
        except Exception as exc:
            error(self, exc)

    def set_trash(self, value):
        if not self.guard():
            return
        self.trash, self.current, self.semantic = value, None, None
        self.location_folder = None
        self.location_archived = False
        self.archive_button.setChecked(False)
        self._follow_location_search_scope()
        self.all_button.setChecked(not value)
        self.trash_button.setChecked(value)
        self.heading.setText("回收站" if value else "我的笔记")
        self.load_current()
        self.reload(preserve_selection=False)

    def schedule_search(self):
        self.search_generation += 1
        if self.search_mode.currentIndex() == 0 or not self.query.text():
            self.debounce.start()
        elif self.semantic is not None:
            self.statusBar().showMessage("搜索内容已改变，点击「搜索」更新语义结果。", 6000)

    def keyword_refresh(self):
        self.semantic = None
        self.reload()

    def filter_changed(self):
        self.search_generation += 1
        self.semantic = None
        self.reload()

    def search_mode_changed(self):
        self.search_generation += 1
        self.semantic = None
        self.reload()

    def search(self):
        self.debounce.stop()
        query = self.query.text().strip()
        mode = self.search_mode.currentIndex()
        if not query or mode == 0:
            self.keyword_refresh()
            return
        try:
            if self.trash:
                raise ValueError("回收站仅支持关键词搜索，恢复笔记后可使用语义搜索。")
            client = self.ai_client()
            notes = self.store.list(category=self.category_filter.currentData() or "", days=self.time_filter.currentData() or 0,
                                    **self.search_location_options())
            if not notes:
                return error(self, "当前筛选范围内没有笔记。")
            if not confirm(self, "语义搜索", f"将把当前范围内 {len(notes)} 条笔记的完整内容分批发送到你配置的 API，由模型判断相关性。可能产生多次调用费用。是否继续？"):
                return
            self.search_generation += 1
            generation = self.search_generation
            self.search_button.setEnabled(False)
            self.statusBar().showMessage("正在进行语义搜索，可继续浏览与编辑…")
            def done(matches):
                self.search_button.setEnabled(True)
                if generation != self.search_generation:
                    return self.statusBar().showMessage("筛选条件已改变，旧的语义结果未显示，请重新搜索。", 8000)
                if mode == 2:
                    for note in self.store.list(query, self.category_filter.currentData() or "", self.time_filter.currentData() or 0,
                                                **self.search_location_options()):
                        matches.setdefault(note["id"], {"score": 0.35, "reason": "关键词匹配"})
                self.semantic = matches
                self.reload()
                self.statusBar().showMessage("语义搜索完成。", 5000)
            def failed(message):
                self.search_button.setEnabled(True)
                self.statusBar().showMessage("语义搜索失败，可重试。", 8000)
                error(self, message)
            self.jobs.submit(lambda: client.search(query, notes), done, failed)
        except Exception as exc:
            error(self, exc)

    def ai_client(self):
        if not self.settings.get("ai_consent"):
            raise ValueError("请先在设置中配置大模型，并允许将笔记发送给该服务。")
        return AI(self.settings.get("base_url"), self.settings.secret("api_key"), self.settings.get("model"))

    def classify_note(self):
        needs_title = not self.title.text().strip()
        if not self.guard(auto_ai=False):
            return
        if not self.current or self.current["deleted"]:
            return error(self, "请先打开一条已保存笔记。")
        self.request_classification(dict(self.current), automatic=False, generate_title=needs_title)

    def request_classification(self, note, automatic=False, generate_title=False, classify=True):
        try:
            client = self.ai_client()
            self.classify_button.setEnabled(False)
            operation_label = "标题与分类" if generate_title and classify else "标题" if generate_title else "分类"
            self.statusBar().showMessage(f"正在生成「{note['title']}」的{operation_label}，不影响继续记录…")
            needs_confirm = not automatic or self.settings.get("classify_confirm", True)
            def failure(message):
                self.classify_button.setEnabled(not bool(self.current and self.current["deleted"]))
                self.statusBar().showMessage(f"「{note['title']}」{operation_label}未完成：{message}；正文已保存，保留现有标题，可打开笔记重试。", 20000)
                if not automatic:
                    error(self, message)
            def done(result):
                self.classify_button.setEnabled(not bool(self.current and self.current["deleted"]))
                latest = self.store.get(note["id"])
                if not latest or latest["deleted"] or latest["updated_at"] != note["updated_at"]:
                    return failure("笔记已变化，旧建议未应用")
                # Never replace a later unsaved draft while an earlier classification finishes.
                if self.current and self.current["id"] == note["id"] and self.dirty:
                    return failure("该笔记有新的未保存编辑，旧建议未应用")
                # Model output is restricted to the purpose of this request, never arbitrary fields.
                allowed = ({"title"} if generate_title else set()) | ({"category", "tags"} if classify else set())
                values = {key: value for key, value in result.items() if key in allowed}
                # Auto-title is allowed by leaving title empty; classification keeps its own
                # confirmation policy. A cancelled category preview must not prevent naming.
                if needs_confirm and classify:
                    proposed = {"action": "update", "id": note["id"], "expected": note["updated_at"], **values}
                    if not preview(self, "确认分类建议 · " + note["title"], describe_changes([proposed], self.store)):
                        values = {key: value for key, value in values.items() if key == "title"}
                if not values:
                    return
                change = {"action": "update", "id": note["id"], "expected": note["updated_at"], **values}
                try:
                    self.store.apply([change])
                    self.reload()
                    if self.current and self.current["id"] == note["id"] and not self.dirty:
                        self.load_current()
                    self.statusBar().showMessage(f"「{note['title']}」{operation_label}已更新；当前草稿未受影响。", 7000)
                except Exception as exc:
                    failure(str(exc))
            operation = (lambda: client.enrich(note, generate_title=True, classify=classify)) if generate_title else (lambda: client.classify(note))
            self.jobs.submit(operation, done, failure)
        except Exception as exc:
            if automatic:
                self.statusBar().showMessage(f"正文已保存，分类失败：{exc}；可打开笔记重试。", 15000)
            else:
                error(self, exc)

    def toggle_pin(self):
        if not self.current or self.current["deleted"]:
            return
        self.bulk_notes("unpin" if self.current.get("pinned") else "pin", [self.current['id']])

    def delete_note(self):
        if not self.current or not self.guard():
            return
        restore = bool(self.current["deleted"])
        if not confirm(self, "恢复笔记" if restore else "移到回收站", "确认恢复这条笔记？" if restore else "笔记会移入回收站，不会永久删除。确认继续？"):
            return
        try:
            self.store.delete(self.current["id"], restore=restore)
            self.current = None
            self.load_current()
            self.reload()
        except Exception as exc:
            error(self, exc)

    def history_records(self, note_id):
        note = self.store.get(note_id)
        if not note:
            return []
        records = self.store.history(note_id)
        current = {"note_id": note_id, "version": self.store.version(note_id), "saved_at": note["updated_at"],
                   "snapshot": json.dumps(note, ensure_ascii=False), "current": True}
        return [current, *records]

    def show_history(self):
        if not self.current or not self.guard():
            return
        note_id = self.current["id"]
        records = self.history_records(note_id)
        dialog = QDialog(self)
        dialog.setWindowTitle("历史版本 · " + self.current["title"])
        dialog.resize(800, 600)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("显示当前工作稿与手动保存的版本。普通保存不新增版本；恢复前请按需点击“保存版本”保留当前内容。"))
        versions = QComboBox()
        for item in records:
            label = f"第 {item['version']} 版" + ("（当前）" if item.get("current") else "")
            versions.addItem(label + " · " + short_date(item["saved_at"]), item)
        layout.addWidget(versions)
        content = QPlainTextEdit()
        content.setReadOnly(True)
        layout.addWidget(content, 1)
        restore = QPushButton("恢复选中版本")
        def show():
            item = versions.currentData()
            content.setPlainText(json.dumps(json.loads(item["snapshot"]), ensure_ascii=False, indent=2) if item else "暂无版本。")
            restore.setEnabled(bool(item) and not item.get("current") and not self.current["deleted"])
        versions.currentIndexChanged.connect(show)
        show()
        def apply():
            item = versions.currentData()
            if item and not item.get("current") and confirm(dialog, "恢复历史", "用选中版本替换当前工作稿？如需保留当前内容，请先取消并点击“保存版本”。"):
                try:
                    old = json.loads(item["snapshot"])
                    self.current = self.store.save(old["title"], old["body"], old["category"], old["tags"], note_id, self.current["updated_at"])
                    self.load_current()
                    self.reload()
                    dialog.accept()
                except Exception as exc:
                    error(dialog, exc)
        restore.clicked.connect(apply)
        layout.addWidget(restore)
        dialog.exec()

    def open_assistant(self):
        if not self.guard():
            return
        from .ui_assistant import AssistantDialog
        AssistantDialog(self).exec()

    def switch_account(self):
        if self.sync_busy or self.jobs.busy:
            error(self, "仍有后台操作，请完成后再切换账号，避免两个会话同时写入。")
            return
        if not self.guard(auto_ai=False):
            return
        self.switch_account_requested = True
        if not self.close():
            self.switch_account_requested = False

    def show_sync_progress(self, event):
        if self.closing or not self.sync_busy:
            return
        stage = str(event.get("stage", "后台同步"))
        completed, total = event.get("completed", 0), event.get("total", 0)
        self.sync_progress.setVisible(True)
        if total > 0:
            self.sync_progress.setRange(0, 100)
            self.sync_progress.setValue(min(100, round(completed * 100 / total)))
            self.progress_label.setText(f"{stage} · {completed / 1024:.0f}/{total / 1024:.0f} KiB")
        else:
            self.sync_progress.setRange(0, 0)
            self.progress_label.setText(stage)

    def clear_local_cache(self):
        self._maintenance(False)

    def reset_account_from_cloud(self):
        self._maintenance(True)

    def _maintenance(self, restore_cloud):
        if self.sync_busy or self.jobs.busy or not self.guard(auto_ai=False):
            return
        if self.jobs.busy or self.saving_note:
            return
        from .maintenance import clear_rebuildable_cache, restore_account_from_cloud
        active_timers = [timer for timer in (self.timer, self.usage_timer) if timer.isActive()]
        for timer in active_timers:
            timer.stop()
        self.startup_sync_pending = False
        self.maintenance_busy = True
        self.centralWidget().setEnabled(False)
        self.statusBar().showMessage("正在从远端恢复当前账号…" if restore_cloud else "正在清理可重建缓存…")
        def done(result):
            self.maintenance_busy = False
            self.centralWidget().setEnabled(True)
            if restore_cloud:
                self.current = None
                self.dirty = False
                self.settings_sync_pending = False
                self.settings_login_pending = False
                self.skip_history_migration_on_restart = True
                self.switch_account_requested = True
                self.close()
            else:
                for timer in active_timers:
                    timer.start()
                self.statusBar().showMessage(f"已清理 {result['files']} 个缓存文件；笔记、账号和备份均保留。", 10000)
        def failed(message):
            if str(message).startswith("维护回滚未完成"):
                self.sync_paused = True
                self.settings_sync_pending = False
                self.settings_login_pending = False
                self.statusBar().showMessage("恢复未完成，请保留目录并退出后处理，当前已停止编辑与同步。")
                error(self, message)
                return
            self.maintenance_busy = False
            self.centralWidget().setEnabled(True)
            for timer in active_timers:
                timer.start()
            error(self, message)
        operation = (lambda: restore_account_from_cloud(self.store, self.settings)) if restore_cloud else (
            lambda: clear_rebuildable_cache(self.store.root))
        self.jobs.submit(operation, done, failed)

    def open_settings(self):
        from .ui_settings import SettingsDialog
        SettingsDialog(self).exec()
        self.configure_timer()
        if self.settings_sync_pending:
            if self.settings.get("repo") or self.settings_login_pending:
                self.statusBar().showMessage("设置已保存到本机，将在后台同步。", 7000)
                QTimer.singleShot(0, self.flush_settings_sync)
            else:
                self.settings_sync_pending = False
                self.statusBar().showMessage("设置已保存到本机；本地账号不进行远程同步。", 7000)
        if self.settings.get("repo"):
            self.sync_status.setText("本地已保存" + (" · 后台检查中" if self.sync_busy else " · 云端按需同步"))
        else:
            self.sync_status.setText("仅本地保存 · 未连接 GitHub" if getattr(self, "account_record", {}).get("kind") == "local" else "本地优先 · 离线可用")

    def flush_settings_sync(self):
        if self.closing or not self.settings_sync_pending:
            return
        if self.sync_busy or QApplication.activeModalWidget() is not None:
            QTimer.singleShot(500, self.flush_settings_sync)
            return
        self.settings_sync_pending = False
        if not self.settings.get("repo") and not self.settings_login_pending:
            return
        if self.settings_login_pending:
            self.settings_login_pending = False
            self.sync_busy = True
            self.sync_progress.setVisible(True)
            self.sync_progress.setRange(0, 0)
            self.progress_label.setText("检查 GitHub 授权")
            token = self.settings.secret("github_token")
            from .network import Transport
            from .sync import GitHub
            client = GitHub(token, Transport(self.settings.get("github_proxy", "")))
            settings = self.settings
            def login():
                value = client.login(preferred_repo=settings.get("repo"))
                if self.closing:
                    return value
                settings.update(github_login=value["login"], repo=value["repo"])
                return value
            def done(value):
                if self.closing:
                    return
                self.sync_busy = False
                self.start_sync(automatic=True, check_remote=True)
            def failed(message):
                if self.closing:
                    return
                self.sync_busy = False
                self.sync_progress.hide()
                self.progress_label.setText("")
                self.sync_status.setText("设置已本地保存 · GitHub 授权失败")
                self.statusBar().showMessage(str(message), 15000)
            self.jobs.submit_sync(login, done, failed)
            return
        self.start_sync(automatic=True, check_remote=True)

    def configure_timer(self):
        minutes = int(self.settings.get("sync_minutes", 5))
        self.timer.start(minutes * 60_000) if minutes > 0 else self.timer.stop()

    def startup_sync(self):
        if self.closing or not self.startup_sync_pending:
            return
        if self.start_sync(automatic=True, check_remote=True):
            self.startup_sync_pending = False
        elif not self.closing and self.settings.get("repo"):
            # Defer startup checking while a draft/modal/AI task is active; this is
            # only a local eligibility check, not periodic remote polling.
            QTimer.singleShot(1200, self.startup_sync)

    def start_sync(self, checked=False, automatic=False, resolution=None, check_remote=False):
        # Do not start background replacement while a modal preview/settings editor is open.
        if self.closing or self.maintenance_busy or self.sync_busy or QApplication.activeModalWidget() is not None:
            return False
        if automatic and (self.sync_paused or not self.settings.get("repo")):
            return False
        if automatic and not check_remote and not self.sync_service.has_pending_changes():
            return False
        if not self.settings.get("repo"):
            if not automatic:
                if getattr(self, "account_record", {}).get("kind") == "local":
                    self.open_settings()
                else:
                    error(self, "请先在设置中授权登录 GitHub。")
            return False
        self.sync_service.reset_cancel()
        self.sync_service.protected_ids = frozenset({self.current["id"]}) if self.current and self.dirty else frozenset()
        self.sync_service.progress_callback = self.jobs.sync_progress.emit
        self.sync_busy = True
        self.sync_progress.setRange(0, 0)
        self.sync_progress.setVisible(True)
        self.progress_label.setText("检查版本")
        self.sync_button.setText("↻   后台同步")
        self.sync_button.setToolTip("同步在后台运行，仍可编辑、保存、搜索和管理笔记；可直接关闭。")
        def finish():
            if self.closing:
                return
            self.sync_busy = False
            self.sync_progress.setVisible(False)
            self.progress_label.setText("")
            self.sync_button.setText("↻   立即同步")
            self.sync_button.setToolTip("")
        def done(result):
            if self.closing:
                return
            finish()
            self.sync_status.setText(result["message"])
            self.statusBar().showMessage(result["message"], 12000)
            if result["status"] == "conflict":
                self.sync_paused = True
                if automatic:
                    return  # No repeated unattended popups.
                box = QMessageBox(self)
                box.setWindowTitle("同步冲突 · 数据尚未覆盖")
                box.setText(result["message"])
                box.setInformativeText("保留本地：先备份远端文件，再上传本地。\n保留远端：先备份本地，再下载远端。\n取消后自动同步暂停，直到下一次手动同步成功。")
                local = box.addButton("保留本地", QMessageBox.ButtonRole.AcceptRole)
                remote = box.addButton("保留远端", QMessageBox.ButtonRole.DestructiveRole)
                cancel = box.addButton("暂不处理", QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(cancel)
                box.exec()
                choice = "local" if box.clickedButton() == local else "remote" if box.clickedButton() == remote else None
                if choice:
                    self.start_sync(resolution={**result, "choice": choice})
                return
            if result["status"] == "success":
                self.sync_paused = False
                self.configure_timer()
                if getattr(self, "account_manager", None) is not None:
                    self.account_manager.refresh_public_alias(self.account_record)
                self.semantic = None
                self.search_generation += 1
                if result.get("notes_changed"):
                    self.reload()
                    if not self.dirty:
                        self.load_current()
                if result.get("local_changes_pending"):
                    self.sync_status.setText("本地新修改已保留 · 稍后继续同步")
                    QTimer.singleShot(2500, lambda: self.start_sync(automatic=True))
                elif automatic and not result.get("notes_changed") and not result.get("config_conflict") and result.get("config_status") != "error" and result.get("account_lock_status") != "error":
                    self.sync_status.setText("本地已保存 · 云端已是最新")
                if result.get("config_conflict"):
                    self.sync_status.setText("笔记已同步 · AI 配置冲突，请在设置中选择上传或恢复")
                    if not automatic:
                        error(self, "笔记已同步，但 AI 配置在两端均有变化。请到设置 → 大模型 API 明确选择上传本机或恢复云端。")
        def failed(message):
            if self.closing:
                return
            finish()
            self.sync_status.setText("同步失败 · " + str(message))
            self.statusBar().showMessage(str(message), 15000)
            if not automatic:
                error(self, message)
        service = self.sync_service
        self.jobs.submit_sync(lambda: service.run(resolution, background=resolution is None), done, failed)
        return True

    def export_backup(self):
        if not self.guard():
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出完整笔记备份", f"拾页备份-{datetime.now():%Y%m%d}.db", "SQLite 数据库 (*.db)")
        if path:
            try:
                if Path(path).resolve() == self.store.path.resolve():
                    raise ValueError("请另选路径，不能覆盖正在使用的数据库。")
                self.statusBar().showMessage("正在后台导出数据库备份…")
                self.jobs.submit(lambda: self.store.export_database(Path(path)),
                                 lambda value: self.statusBar().showMessage("备份已导出（不含 API 密钥和 GitHub Token）。", 10000),
                                 lambda message: error(self, message))
            except Exception as exc:
                error(self, exc)

    def import_backup(self):
        if self.sync_busy or self.jobs.busy or not self.guard():
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择拾页数据库备份", "", "SQLite 数据库 (*.db)")
        if not path:
            return
        if not confirm(self, "恢复整库备份", "恢复将替换当前全部笔记、回收站和历史版本。当前数据库会先自动备份。恢复后暂停自动同步，请手动同步并检查冲突，避免覆盖其他设备。继续？"):
            return
        try:
            source = Path(path)
            self.store.validate_database(source)
            self.store.replace(source.read_bytes(), "before-restore")
            self.current = None
            self.semantic = None
            self.sync_paused = True
            self.search_generation += 1
            self.load_current()
            self.reload()
            self.sync_status.setText("已恢复备份 · 自动同步暂停，请手动同步")
        except Exception as exc:
            error(self, exc)

    def closeEvent(self, event):
        foreground = getattr(self.jobs, "has_foreground_work", self.jobs.busy and not self.sync_busy)
        if self.sync_busy and not foreground:
            if not self.guard(auto_ai=False):
                event.ignore()
                return
            # Network workers are daemon threads. Do not wait for a socket timeout,
            # query settings/store locks, or show a blocking warning on this path.
            self.closing = True
            self.startup_sync_pending = False
            self.timer.stop()
            self.body.render_timer.stop()
            self.usage_timer.stop()
            self.sync_service.cancel()
            self.jobs.abandon_sync()
            event.accept()
        elif self.jobs.busy:
            error(self, "仍有 AI 或其他后台操作正在进行，请完成后再退出。")
            event.ignore()
        elif self.guard():
            if self.jobs.busy:
                self.statusBar().showMessage("笔记已保存，正在完成后台分类；完成后请再次关闭。", 15000)
                event.ignore()
            else:
                self.closing = True
                self.startup_sync_pending = False
                self.timer.stop()
                self.body.render_timer.stop()
                self.usage_timer.stop()
                event.accept()
        else:
            event.ignore()
