"""Startup account/PIN gate. No Store or note-body access is allowed here."""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QRegularExpression, QUrl
from PySide6.QtGui import QDesktopServices, QRegularExpressionValidator
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout)

from .config import Settings
from .network import Transport, normalize_proxy
from .sync import GitHub
from .ui_common import Jobs


def pin_edit():
    edit = QLineEdit()
    edit.setEchoMode(QLineEdit.EchoMode.Password)
    edit.setMaxLength(6)
    edit.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]{0,6}"), edit))
    edit.setPlaceholderText("6 位数字，允许以 0 开头")
    return edit


class UnlockDialog(QDialog):
    def __init__(self, manager, records, parent=None):
        super().__init__(parent)
        self.manager = manager
        self.record = None
        self.setWindowTitle("拾页 · 选择已有账号")
        self.resize(420, 230)
        layout = QFormLayout(self)
        self.accounts = QComboBox()
        for record in records:
            self.accounts.addItem(f"{record.get('username') or record['login']} · {manager.account_label(record)}", record)
        self.pin = pin_edit()
        self.message = QLabel("未验证前不会加载笔记、正文或预览。")
        self.message.setWordWrap(True)
        layout.addRow("账号", self.accounts)
        layout.addRow("二次验证密码", self.pin)
        layout.addRow(self.message)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("验证并打开")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("返回")
        self.buttons.accepted.connect(self.unlock)
        self.buttons.rejected.connect(self.reject)
        layout.addRow(self.buttons)
        current = manager.active()
        if current is not None:
            for index, record in enumerate(records):
                if record['login'] == current['login']:
                    self.accounts.setCurrentIndex(index)
                    break
        self.accounts.currentIndexChanged.connect(self.update_account)
        self.update_account()
        self.failures = 0
        self.blocked_until = 0.0

    def update_account(self):
        record = self.accounts.currentData()
        lock = self.manager.load_local_lock(record)
        protected = bool(lock and lock.get('pin'))
        self.pin.setEnabled(protected)
        self.pin.clear()
        self.message.setText("请输入该账号的 6 位数字密码，验证前不会加载笔记。" if protected else "该账号未设二次密码，选择后可直接进入。")

    def unlock(self):
        if time.monotonic() < self.blocked_until:
            self.message.setText("尝试过于频繁，请等待数秒后再试。")
            return
        record = self.accounts.currentData()
        try:
            lock = self.manager.load_local_lock(record)
            if lock is not None and not lock.get('pin'):
                self.record = record
                self.accept()
                return
            if not self.manager.verify(record, self.pin.text()):
                self.failures += 1
                if self.failures >= 5:
                    self.blocked_until = time.monotonic() + 5
                self.message.setText("密码不正确；笔记尚未加载。")
                self.pin.clear()
                return
            self.record = record
            self.accept()
        except (ValueError, OSError) as exc:
            self.message.setText(str(exc))


class LockedRemoteDialog(QDialog):
    """Remote document is already validated; this dialog never opens notes."""
    def __init__(self, document, parent=None):
        super().__init__(parent)
        self.setWindowTitle("验证账号二次密码")
        form = QFormLayout(self)
        form.addRow(QLabel(document['username'] + ' · ' + document['github_login']))
        self.pin = pin_edit()
        self.message = QLabel("")
        form.addRow("二次验证密码", self.pin)
        form.addRow(self.message)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(lambda: self.verify(document))
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def verify(self, document):
        import hmac
        if hmac.compare_digest(self.pin.text(), document['pin']):
            self.accept()
        else:
            self.message.setText("密码不正确，尚未读取笔记。")
            self.pin.clear()


class NetworkWaitDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.pending = True

    def reject(self):
        if not self.pending:
            super().reject()

    def closeEvent(self, event):
        if self.pending:
            event.ignore()
        else:
            super().closeEvent(event)


class TokenDialog(QDialog):
    def __init__(self, proxy="", parent=None, manager=None):
        super().__init__(parent)
        self.manager = manager
        self.setWindowTitle("拾页 · 选择使用方式")
        self.resize(540, 280)
        form = QFormLayout(self)
        info = QLabel("旧账号和本地笔记会完整保留。新 Token 验证后，只打开对应账号的数据目录。")
        info.setWordWrap(True)
        form.addRow(info)
        help_text = QLabel("首次使用或换电脑：在 GitHub 官方页面创建有私有仓库读写权限的 Token。已有用户请用原账号；会先恢复用户名和密码状态，不会另建版本仓库。Token 只保存在本机。")
        help_text.setWordWrap(True)
        form.addRow(help_text)
        self.local_button = QPushButton("仅本地使用（无需 GitHub Token）")
        self.local_button.setVisible(manager is not None)
        self.local_button.clicked.connect(self.use_local)
        form.addRow(self.local_button)
        local_hint = QLabel("本地账号的笔记只存在本机，不做远端同步；可在设置中修改用户名并启用 6 位数字 PIN。以后可主动配置 Token 启用同步。")
        local_hint.setWordWrap(True)
        form.addRow(local_hint)
        if manager is not None:
            previous = manager.unassigned_offline_root()
            if previous is not None:
                retained = QLabel("发现旧版未绑定笔记，将原样保留，不会自动混入新账号。可打开下方旧目录，进入后用“恢复备份”选择其中 notes.db 来读取。")
                retained.setWordWrap(True)
                form.addRow(retained)
                open_old = QPushButton("打开保留的旧版笔记目录")
                open_old.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(previous))))
                form.addRow(open_old)
        link = QPushButton("打开 GitHub 登录 / 获取 Token")
        link.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://github.com/login?return_to=%2Fsettings%2Ftokens%2Fnew")))
        form.addRow(link)
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.proxy = QLineEdit(proxy)
        self.proxy.setPlaceholderText("留空自动检测；例如 http://127.0.0.1:7897")
        form.addRow("GitHub Token", self.token)
        form.addRow("HTTP 代理", self.proxy)
        self.message = QLabel("")
        form.addRow(self.message)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("验证 Token")
        self.buttons.accepted.connect(self.check)
        self.buttons.rejected.connect(self.reject)
        form.addRow(self.buttons)
        self.jobs = Jobs(self)
        self.result_value = None
        self.pending = False

    def use_local(self):
        """Signal a choice only; cancelling the dialog never creates a profile."""
        if not self.pending and self.manager is not None:
            self.result_value = {"kind": "local"}
            self.accept()

    def check(self):
        from .accounts import fetch_remote_lock
        try:
            client = GitHub(self.token.text().strip(), Transport(normalize_proxy(self.proxy.text())))
        except ValueError as exc:
            self.message.setText(str(exc))
            return
        self.pending = True
        self.token.setEnabled(False)
        self.proxy.setEnabled(False)
        self.buttons.setEnabled(False)
        self.local_button.setEnabled(False)
        self.message.setText("正在验证 GitHub 账号和私有仓库…")
        def connect():
            identity = client.call('GET', '/user')
            preferred = None
            if self.manager is not None:
                existing = self.manager.get_select(identity['login'])
                if existing is not None:
                    preferred = Settings(self.manager.profile_root(existing)).get('repo')
            value = client.login(preferred_repo=preferred)
            lock, sha = fetch_remote_lock(client, value['repo'], value['login'])
            return {**value, 'lock': lock, 'lock_sha': sha, 'client': client}
        def done(value):
            self.pending = False
            self.result_value = value
            self.accept()
        def failed(message):
            self.pending = False
            self.token.setEnabled(True)
            self.proxy.setEnabled(True)
            self.buttons.setEnabled(True)
            self.local_button.setEnabled(True)
            self.message.setText(str(message))
        self.jobs.submit(connect, done, failed)

    def reject(self):
        if not self.pending:
            super().reject()

    def closeEvent(self, event):
        event.ignore() if self.pending else super().closeEvent(event)


def _configure_unlocked(manager, record, document, entered_pin):
    manager.install_verified_lock(record, document, verified_pin=entered_pin)
    manager.set_active(record['login'])
    return record


def prepare_legacy_lock(manager, record, parent=None):
    """Check the remote lock using saved authorization before legacy PIN setup."""
    from .accounts import fetch_remote_lock
    settings = Settings(manager.profile_root(record))
    dialog = NetworkWaitDialog(parent)
    dialog.setWindowTitle("检查旧账号二次验证")
    dialog.resize(420, 160)
    layout = QVBoxLayout(dialog)
    status = QLabel("正在检查原私有仓库中的账号密码；尚未读取笔记。")
    status.setWordWrap(True)
    layout.addWidget(status)
    close = QPushButton("返回")
    close.setEnabled(False)
    close.clicked.connect(dialog.reject)
    layout.addWidget(close)
    jobs = Jobs(dialog)
    result = {}
    client = GitHub(settings.secret('github_token'), Transport(settings.get('github_proxy', '')))
    def check():
        repo = settings.get('repo')
        client.verify_repo(repo)
        return fetch_remote_lock(client, repo, record['login'])
    def done(value):
        dialog.pending = False
        result['lock'], result['sha'] = value
        dialog.accept()
    def failed(message):
        dialog.pending = False
        status.setText(str(message) + "\n未跳过密码验证。请检查原账号网络/Token后重试。")
        close.setEnabled(True)
    jobs.submit(check, done, failed)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    remote = result.get('lock')
    if remote and not remote.get('pin'):
        manager.install_verified_lock(record, remote, verified_pin='')
        from .accounts import remember_verified_remote
        remember_verified_remote(settings.root, settings.get('repo'), remote, result['sha'])
        return True
    if remote:
        pin_dialog = LockedRemoteDialog(remote, parent)
        if pin_dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        manager.install_verified_lock(record, remote, verified_pin=pin_dialog.pin.text())
        from .accounts import remember_verified_remote
        remember_verified_remote(settings.root, settings.get('repo'), remote, result['sha'])
        return True
    manager.set_local_lock(record, record.get('username') or '用户1', '')
    return True


def register_verified_account(manager, value, username="", parent=None, document=None, verified_pin=None):
    """Offer adoption of an old offline database only after remote PIN validation."""
    if not manager.list_accounts() and (manager.root / 'notes.db').is_file():
        old = Settings(manager.root)
        if not old.get('repo') and not old.get('github_login'):
            if QMessageBox.question(parent, "发现旧版离线笔记", "发现尚未绑定 GitHub 账号的旧笔记。是否将它保留原位并绑定到本次已验证账号？\n选择否会创建新的独立账号目录，旧库仍保留。", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes) == QMessageBox.StandardButton.Yes:
                old.set_secret('github_token', value['token'])
                old.update(github_login=value['login'], repo=value['repo'])
                return manager.register(value['login'], username=username, legacy=True)
    if document is not None:
        return manager.register_verified_remote(document, verified_pin)
    return manager.register(value['login'], username=username)


def select_session(manager, parent=None):
    """Return an unlocked profile record, or None. Caller creates Store only after this."""
    while True:
        records = manager.list_accounts()
        if records:
            question = QMessageBox(parent)
            question.setWindowTitle("拾页 · 选择登录方式")
            question.setText("是否登录已有账号？")
            question.setInformativeText("登录已有账号：本地账号和 GitHub 账号均可选；仅设置过密码的账号需要验证。\n添加账号：可仅本地使用，或配置其他 GitHub Token；原数据保留。")
            yes = question.addButton("登录已有账号", QMessageBox.ButtonRole.YesRole)
            no = question.addButton("添加账号 / 仅本地使用", QMessageBox.ButtonRole.NoRole)
            cancel = question.addButton("退出", QMessageBox.ButtonRole.RejectRole)
            question.setDefaultButton(yes)
            question.exec()
            clicked = question.clickedButton()
            if clicked == cancel or clicked is None:
                return None
            if clicked == yes:
                # Old profiles without a lock must complete setup before opening notes.
                usable = [r for r in records if manager.load_local_lock(r) is not None]
                if len(usable) != len(records):
                    choose = QDialog(parent)
                    choose.setWindowTitle("选择已有账号")
                    layout = QFormLayout(choose)
                    picker = QComboBox()
                    for record in records:
                        picker.addItem(f"{record.get('username') or record['login']} · {manager.account_label(record)}", record)
                    layout.addRow(picker)
                    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
                    buttons.accepted.connect(choose.accept)
                    buttons.rejected.connect(choose.reject)
                    layout.addRow(buttons)
                    if choose.exec() != QDialog.DialogCode.Accepted:
                        continue
                    record = picker.currentData()
                    lock = manager.load_local_lock(record)
                    if lock is None:
                        if not prepare_legacy_lock(manager, record, parent):
                            continue
                        manager.set_active(record['login'])
                        return record
                    usable = [record]
                unlock = UnlockDialog(manager, usable, parent)
                if unlock.exec() == QDialog.DialogCode.Accepted:
                    manager.set_active(unlock.record['login'])
                    return unlock.record
                continue
        token = TokenDialog(parent=parent, manager=manager)
        if records:
            current = manager.active()
            if current is not None:
                token.proxy.setText(Settings(manager.profile_root(current)).get('github_proxy', ''))
        if token.exec() != QDialog.DialogCode.Accepted:
            if not records:
                return None
            token.result_value = None
            token.token.clear()
            continue
        value = token.result_value
        if value.get('kind') == 'local':
            record = manager.register_local()
            if manager.requires_pin(record):
                unlock = UnlockDialog(manager, [record], parent)
                if unlock.exec() != QDialog.DialogCode.Accepted:
                    continue
            manager.set_active(record['login'])
            return record
        value['token'] = token.token.text().strip()
        record = manager.get_select(value['login'])
        lock = value['lock']
        if lock is not None and not lock.get('pin'):
            if record is not None and manager.requires_pin(record):
                unlock = UnlockDialog(manager, [record], parent)
                if unlock.exec() != QDialog.DialogCode.Accepted:
                    continue
            record = register_verified_account(manager, value, username=lock['username'], parent=parent)
            manager.install_verified_lock(record, lock, verified_pin='')
        elif lock is not None:
            # Verify the cloud PIN before storing Token or opening that account's DB.
            dialog = LockedRemoteDialog(lock, parent)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                continue
            # No default empty-PIN record becomes visible even if the process stops
            # between remote verification and publishing account metadata.
            record = register_verified_account(manager, value, username=lock['username'], parent=parent,
                                               document=lock, verified_pin=dialog.pin.text())
            _configure_unlocked(manager, record, lock, dialog.pin.text())
        else:
            record = register_verified_account(manager, value, parent=parent)
            existing = manager.load_local_lock(record)
            if existing is not None and existing.get('pin'):
                unlock = UnlockDialog(manager, [record], parent)
                if unlock.exec() != QDialog.DialogCode.Accepted:
                    continue
            elif existing is None:
                manager.set_local_lock(record, record.get('username') or '用户1', '')
        root = manager.profile_root(record)
        if lock is not None and value.get('lock_sha'):
            from .accounts import remember_verified_remote
            remember_verified_remote(root, value['repo'], lock, value['lock_sha'])
        settings = Settings(root)
        settings.set_secret('github_token', token.token.text().strip())
        settings.update(github_login=value['login'], repo=value['repo'], github_proxy=normalize_proxy(token.proxy.text()))
        manager.set_active(record['login'])
        return record
