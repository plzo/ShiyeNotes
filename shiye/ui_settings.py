from __future__ import annotations

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QSpinBox, QTabWidget, QVBoxLayout, QWidget)

from .ai import AI
from .sync import GitHub
from .network import Transport, normalize_proxy
from .ui_common import confirm, error


class SettingsDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.main = parent
        self.settings = parent.settings
        self.account_manager = getattr(parent, "account_manager", None)
        self.account_record = getattr(parent, "account_record", None)
        self.local_account = bool(self.account_record and self.account_record.get("kind") == "local")
        self.pending = 0
        self.setWindowTitle("设置 · 拾页")
        self.resize(760, 700)
        self.config_conflict = None
        self.ai_initial = (self.settings.get("base_url"), self.settings.get("model"), self.settings.secret("api_key"), bool(self.settings.get("ai_consent")), bool(self.settings.get("auto_classify")), bool(self.settings.get("classify_confirm", True)))
        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        self.tabs = tabs
        layout.addWidget(tabs)
        ai_page = QWidget()
        form = QFormLayout(ai_page)
        form.setSpacing(16)
        help_text = QLabel("对接 OpenAI 兼容服务。只有你主动使用 AI 或启用保存时分类时，笔记内容才会发送到此服务。")
        help_text.setWordWrap(True)
        form.addRow(help_text)
        self.base = QLineEdit(self.settings.get("base_url"))
        self.base.setPlaceholderText("https://your-service.example/v1")
        self.key = QLineEdit(self.settings.secret("api_key"))
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.model = QComboBox()
        self.model.setEditable(True)
        self.model.addItem(self.settings.get("model", ""))
        form.addRow("Base URL", self.base)
        form.addRow("API Key", self.key)
        form.addRow("模型 ID", self.model)
        row = QHBoxLayout()
        self.models_button = QPushButton("拉取模型列表")
        self.test_button = QPushButton("测试连接")
        self.models_button.clicked.connect(self.fetch_models)
        self.test_button.clicked.connect(self.test_ai)
        row.addWidget(self.models_button)
        row.addWidget(self.test_button)
        form.addRow(row)
        self.consent = QCheckBox("允许将本应用笔记发送给我配置的大模型服务")
        self.consent.setChecked(bool(self.settings.get("ai_consent")))
        self.auto = QCheckBox("保存笔记后自动分类与打标签")
        self.auto.setChecked(bool(self.settings.get("auto_classify")))
        self.classify_confirm = QCheckBox("分类写入前需我确认（取消后自动应用，仅改分类和标签）")
        self.classify_confirm.setChecked(bool(self.settings.get("classify_confirm", True)))
        self.sync_ai = QCheckBox("通过 GitHub 私有仓库同步设置与 AI Key")
        self.sync_ai.setChecked(bool(self.settings.get("sync_ai_config", True)))
        form.addRow(self.consent)
        form.addRow(self.auto)
        form.addRow(self.classify_confirm)
        form.addRow(self.sync_ai)
        warning = QLabel("注意：启用配置同步后，API Key 会作为可读取配置进入你的 GitHub 私有仓库及提交历史；拥有仓库访问权限者可取得密钥。GitHub Token 永不上传。仅本机副本使用 Windows DPAPI 加密。")
        warning.setWordWrap(True)
        form.addRow(warning)
        config_actions = QHBoxLayout()
        self.config_pull = QPushButton("恢复云端 AI 配置")
        self.config_push = QPushButton("上传本机 AI 配置")
        self.config_pull.clicked.connect(lambda: self.transfer_config("remote"))
        self.config_push.clicked.connect(lambda: self.transfer_config("local"))
        config_actions.addWidget(self.config_pull)
        config_actions.addWidget(self.config_push)
        form.addRow(config_actions)
        self.ai_status = QLabel("同步模型、分类开关和同步间隔等可迁移设置；Token、代理、路径只留本机。保存设置后立即返回，云端后台同步。")
        self.ai_status.setWordWrap(True)
        form.addRow(self.ai_status)
        if self.local_account:
            self.sync_ai.setChecked(False)
            self.sync_ai.setEnabled(False)
            self.sync_ai.setText("仅本地账号：不向 GitHub 同步设置或 AI Key")
            self.config_pull.setEnabled(False)
            self.config_push.setEnabled(False)
            self.ai_status.setText("当前设置仅保存在本机；默认不调用 AI。主动配置并允许后，才可使用大模型服务。")
        tabs.addTab(ai_page, "大模型 API")
        github_page = QWidget()
        ghform = QFormLayout(github_page)
        ghform.setSpacing(16)
        info = QLabel("登录后始终复用原私有仓库 ai-notes，版本升级不另建仓库。笔记按 256 KiB 分块增量同步，图片和历史一并保存；启用时另存 AI 配置和 API Key，GitHub Token 不上传。")
        info.setWordWrap(True)
        ghform.addRow(info)
        self.token = QLineEdit(self.settings.secret("github_token"))
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("GitHub Personal Access Token")
        ghform.addRow("授权 Token", self.token)
        token_help = QLabel("账号密码只在 GitHub 官方浏览器页面输入；GitHub 不允许软件用账号密码直接登录。当前没有 OAuth Client ID，需在官方页面创建 Token 后粘贴到此处。推荐 classic Token 勾选 repo；fine-grained Token 需仓库创建及 Metadata、Contents 读写权限。登录立即生效。")
        token_help.setWordWrap(True)
        ghform.addRow(token_help)
        actions = QHBoxLayout()
        self.login_button = QPushButton("授权登录 / 创建私有仓库")
        self.login_button.clicked.connect(self.login)
        self.logout_button = QPushButton("退出登录")
        self.logout_button.clicked.connect(self.logout)
        link = QPushButton("浏览器登录 GitHub / 获取授权 Token")
        link.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://github.com/login?return_to=%2Fsettings%2Ftokens%2Fnew")))
        actions.addWidget(self.login_button)
        actions.addWidget(self.logout_button)
        ghform.addRow(actions)
        ghform.addRow(link)
        self.account = QLabel(self.account_text())
        self.account.setWordWrap(True)
        ghform.addRow(self.account)
        self.minutes = QSpinBox()
        self.minutes.setRange(0, 1440)
        self.minutes.setSuffix(" 分钟（0 为关闭自动同步）")
        self.minutes.setValue(int(self.settings.get("sync_minutes", 5)))
        ghform.addRow("本地变更检查间隔", self.minutes)
        sync_help = QLabel("后台同步不影响编辑和保存；本轮快照之后的改动留到下一轮。无本地变化不联网。启动和手动同步检查远端，未变化时快速结束；可随时关闭。")
        sync_help.setWordWrap(True)
        ghform.addRow(sync_help)
        tabs.addTab(github_page, "GitHub 同步")
        network_page = QWidget()
        network_form = QFormLayout(network_page)
        network_form.setSpacing(16)
        proxy_help = QLabel("浏览器能打开 github.com，不代表软件能连接 api.github.com。可使用系统 HTTP 代理，或填写代理软件显示的 HTTP/混合端口；SOCKS 和 PAC 不会自动转换。不会更改系统设置。")
        proxy_help.setWordWrap(True)
        network_form.addRow(proxy_help)
        self.proxy = QLineEdit(self.settings.get("github_proxy", ""))
        self.proxy.setPlaceholderText("留空使用系统/环境；例如 http://127.0.0.1:7890；direct 为直连")
        network_form.addRow("GitHub HTTP 代理", self.proxy)
        self.network_test = QPushButton("检测 GitHub API 连接（不使用 Token）")
        self.network_test.clicked.connect(self.test_github_network)
        network_form.addRow(self.network_test)
        self.network_status = QLabel("检测仅访问 GitHub 公共 API，不发送笔记或授权信息。")
        self.network_status.setWordWrap(True)
        network_form.addRow(self.network_status)
        tabs.addTab(network_page, "网络与代理")
        appearance_page = QWidget()
        appearance_form = QFormLayout(appearance_page)
        appearance_form.setSpacing(16)
        appearance_hint = QLabel("默认亮色主题；可切换为深色。保存后立即应用到界面及 Markdown，不会清空当前草稿。")
        appearance_hint.setWordWrap(True)
        appearance_form.addRow(appearance_hint)
        self.theme = QComboBox()
        self.theme.addItem("亮色（默认）", "light")
        self.theme.addItem("深色", "dark")
        from .theme import normalize_theme
        self.theme.setCurrentIndex(max(0, self.theme.findData(normalize_theme(self.settings.get("theme", "light")))))
        appearance_form.addRow("界面主题", self.theme)
        appearance_form.addRow(QLabel("主题保存在本机，重新打开仍沿用你的选择。"))
        tabs.addTab(appearance_page, "外观")
        security_page = QWidget()
        security_form = QFormLayout(security_page)
        security_form.setSpacing(14)
        lock_info = None
        if self.account_manager is not None and self.account_record is not None:
            lock_info = self.account_manager.load_local_lock(self.account_record)
        lock_hint = QLabel("当前为仅本地账号。用户名与 6 位数字 PIN 只保存在本机，下次打开须验证；不会上传或登录 GitHub。PIN 只是界面门槛，不加密笔记、备份或本地账户文件。" if self.local_account else "每个 GitHub 账号有独立用户名；默认用户N且不设密码，可直接进入。主动设置用户名与 6 位数字密码后，下次打开须验证。配置在私有仓库 account-lock.json 可读；这是界面门槛，不是笔记加密。")
        lock_hint.setWordWrap(True)
        security_form.addRow(lock_hint)
        self.account_username = QLineEdit((lock_info or {}).get("username", self.settings.get("github_login", "")))
        self.account_username.setMaxLength(80)
        from .ui_login import pin_edit
        self.old_pin = pin_edit()
        self.new_pin = pin_edit()
        self.repeat_pin = pin_edit()
        security_form.addRow("账号显示名", self.account_username)
        security_form.addRow("当前 6 位密码", self.old_pin)
        security_form.addRow("新 6 位密码", self.new_pin)
        security_form.addRow("重复新密码", self.repeat_pin)
        self.lock_status = QLabel("密码留空表示不修改；修改显示名或密码需验证当前密码。")
        self.lock_status.setWordWrap(True)
        security_form.addRow(self.lock_status)
        switch = QPushButton("切换账号 / 配置另一个 Token")
        switch.clicked.connect(self.switch_account)
        security_form.addRow(switch)
        if self.account_manager is None:
            self.account_username.setEnabled(False)
            for field in (self.old_pin, self.new_pin, self.repeat_pin):
                field.setEnabled(False)
        if self.account_manager is not None:
            # Authorization changes must go back through startup profile selection,
            # never point the currently open database at another account's repo.
            self.token.setReadOnly(True)
            self.login_button.setText("切换账号 / 配置其他 Token")
            self.logout_button.setText("返回账号选择")
        if self.local_account:
            info.setText("仅本地使用，尚未登录 GitHub；笔记、图片与历史都留在本机。可配置 Token 启用同步，验证后将保留原本地副本，再在独立 GitHub 账号目录继续使用。不会自动覆盖已有账号。")
            token_help.setText("配置 Token 启用同步会先验证 GitHub 身份与远端 PIN。原本地账号保留作离线副本；之后两份数据独立，不会自动互相合并。也可返回账号选择添加其他独立账号。")
            self.token.clear()
            self.login_button.setText("配置 Token 启用同步（保留笔记）")
            self.minutes.setValue(0)
            self.minutes.setEnabled(False)
            sync_help.setText("本地账号不执行远端同步。配置 Token 后，笔记、图片与历史可走正常的冲突检测同步，不会强制覆盖远端。")
        tabs.addTab(security_page, "账号与密码")
        data_page = QWidget()
        data_layout = QVBoxLayout(data_page)
        data_note = "当前为仅本地账号；笔记不会同步到远端。请定期导出备份。配置 Token 启用同步时保留此本地副本，GitHub 账号使用独立目录。" if self.local_account else "升级沿用原数据及仓库，不要删除 data。新设备需重新 GitHub 授权，可恢复已同步的 AI 设置。"
        location = QLabel("数据目录\n" + str(parent.store.root) + "\n\nnotes.db 包含笔记、图片和历史；cache 是可重新下载的分块缓存。" + data_note)
        location.setWordWrap(True)
        location.setTextInteractionFlags(location.textInteractionFlags() | Qt.TextInteractionFlag.TextSelectableByMouse)
        data_layout.addWidget(location)
        open_button = QPushButton("打开数据目录")
        open_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(parent.store.root))))
        data_layout.addWidget(open_button)
        if self.account_manager is not None:
            previous = self.account_manager.unassigned_offline_root()
            if previous is not None:
                retained = QLabel("另有旧版未绑定笔记原样保留在：\n" + str(previous) + "\n如需读取，请先导出当前账号备份，再用主界面“恢复备份”选择旧目录 notes.db；恢复会替换当前库，请核对确认。")
                retained.setWordWrap(True)
                data_layout.addWidget(retained)
                open_old = QPushButton("打开保留的旧版笔记目录")
                open_old.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(previous))))
                data_layout.addWidget(open_old)
        cache_group = QGroupBox("清理可重建缓存（不删除笔记）")
        cache_layout = QVBoxLayout(cache_group)
        cache_hint = QLabel("仅清理已识别的下载分块、远端检查缓存及过期同步临时文件；保留笔记、图片、历史、Token、设置、备份与共同同步基线。未知文件不会删除。")
        cache_hint.setWordWrap(True)
        cache_layout.addWidget(cache_hint)
        self.clear_cache_button = QPushButton("清理本地可重建缓存")
        self.clear_cache_button.clicked.connect(self.clear_local_cache)
        cache_layout.addWidget(self.clear_cache_button)
        data_layout.addWidget(cache_group)
        restore_group = QGroupBox("从云端重建当前账号（会替换本机笔记）")
        restore_layout = QVBoxLayout(restore_group)
        restore_hint = QLabel("保留登录、账号 PIN、设置与 AI Key；清除当前账号笔记与旧同步状态，再从原私有仓库恢复笔记、图片和历史。未同步的内容不会进入恢复后的笔记库，操作前强制完整备份。其他账号、现有备份和手动导出不受影响。不是安全擦除，也不是恢复全部出厂设置。")
        restore_hint.setWordWrap(True)
        restore_layout.addWidget(restore_hint)
        self.cloud_restore_button = QPushButton("保留登录，清除当前账号笔记与同步状态并从云端恢复…")
        self.cloud_restore_button.clicked.connect(self.reset_account_from_cloud)
        restore_layout.addWidget(self.cloud_restore_button)
        self.maintenance_status = QLabel("仅本地账号没有远端副本，不能执行云端恢复；请使用导出备份。" if self.local_account else "云端没有快照、仓库非私有、网络或备份失败时，不会重置本机数据。恢复后会重新进入当前账号。")
        self.maintenance_status.setWordWrap(True)
        restore_layout.addWidget(self.maintenance_status)
        self.cloud_restore_button.setEnabled(not self.local_account and bool(self.settings.get("repo")) and bool(self.settings.secret("github_token")))
        data_layout.addWidget(restore_group)
        data_layout.addStretch()
        data_scroll = QScrollArea()
        data_scroll.setWidgetResizable(True)
        data_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        data_scroll.setWidget(data_page)
        tabs.addTab(data_scroll, "数据与隐私")
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存设置")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("关闭")
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def account_text(self):
        if self.local_account:
            return "仅本地账号 · 未登录 GitHub\n笔记与账号 PIN 只保存在本机，不执行远端同步。"
        return ("当前账号：" + self.settings.get("github_login") + "\n私有仓库：" + self.settings.get("repo")) if self.settings.get("repo") else "尚未登录 GitHub；本地功能不受影响。"

    def run_job(self, function, success, status):
        self.pending += 1
        self.tabs.setEnabled(False)
        self.ai_status.setText(status)
        for button in (self.models_button, self.test_button, self.login_button, self.logout_button, self.config_pull, self.config_push, self.network_test):
            button.setEnabled(False)
        self.buttons.setEnabled(False)
        def done(value=None, failure=None):
            self.pending -= 1
            self.tabs.setEnabled(True)
            for button in (self.models_button, self.test_button, self.login_button, self.logout_button, self.config_pull, self.config_push, self.network_test):
                button.setEnabled(True)
            self.buttons.setEnabled(True)
            if self.local_account:
                self.config_pull.setEnabled(False)
                self.config_push.setEnabled(False)
            if failure:
                self.ai_status.setText(str(failure))
                error(self, failure)
            else:
                success(value)
        self.main.jobs.submit(function, lambda value: done(value), lambda message: done(failure=message))

    def client(self):
        return AI(self.base.text(), self.key.text(), self.model.currentText())

    def fetch_models(self):
        try:
            client = self.client()
            def received(models):
                current = self.model.currentText()
                self.model.clear()
                self.model.addItems(models)
                if current in models:
                    self.model.setCurrentText(current)
                self.ai_status.setText(f"已获取 {len(models)} 个模型。")
            self.run_job(client.models, received, "正在获取模型列表…")
        except Exception as exc:
            error(self, exc)

    def test_ai(self):
        try:
            client = self.client()
            self.run_job(client.test, self.ai_status.setText, "正在测试连接（不发送笔记）…")
        except Exception as exc:
            error(self, exc)

    def test_github_network(self):
        try:
            client = Transport(self.proxy.text())
            description = client.describe_proxy()
            self.network_status.setText("正在检测 api.github.com…")
            def done(result):
                mode = description.get("mode", "auto")
                endpoint = f"{description.get('hostname')}:{description.get('port')}" if description.get("hostname") else "未发现 HTTPS 代理" if mode == "auto" else "直连"
                self.network_status.setText(f"方式：{mode} · {endpoint}\n" + str(result.get("message", result)))
            self.run_job(client.test_connection, done, "正在检测 GitHub API 与当前代理…")
        except Exception as exc:
            self.network_status.setText(str(exc))
            error(self, exc)

    def login(self):
        if self.local_account:
            return self.bind_local_account()
        if self.account_manager is not None:
            return self.switch_account()
        if self.main.sync_busy:
            return error(self, "同步正在进行，请稍后再更换账号。")
        token = self.token.text().strip()
        if not confirm(self, "连接 GitHub", "将使用此 Token 连接 GitHub，并创建或复用你账号下的私有仓库 ai-notes。是否继续？本次操作不会上传笔记。"):
            return
        try:
            proxy = normalize_proxy(self.proxy.text())
            self.settings.update(github_proxy=proxy)
            client = GitHub(token, Transport(proxy))
            preferred_repo = self.settings.get("repo")
            def connect():
                result = client.login(preferred_repo=preferred_repo)
                self.settings.set_secret("github_token", token)
                self.settings.update(github_login=result["login"], repo=result["repo"])
                try:
                    result["config_result"] = self.main.sync_service.sync_config()
                except Exception as exc:
                    result["config_error"] = str(exc)
                return result
            def received(result):
                self.account.setText(self.account_text())
                self.main.sync_paused = False
                self.refresh_ai_fields()
                self.ai_status.setText("GitHub 授权成功；将继续使用原仓库。关闭设置后同步笔记。")
                if result.get("config_result"):
                    self.show_config_result(result["config_result"])
                elif result.get("config_error"):
                    self.ai_status.setText("已登录；AI 配置恢复失败，可重试：" + result["config_error"])
            self.run_job(connect, received, "正在授权、复用私有仓库并检查云端配置…")
        except Exception as exc:
            error(self, exc)

    def logout(self):
        if self.account_manager is not None:
            return self.switch_account()
        if self.main.sync_busy:
            return error(self, "同步正在进行，请稍后退出登录。")
        if confirm(self, "退出登录", "仅移除本机 Token，不删除本地笔记或 GitHub 仓库。继续？"):
            try:
                self.settings.set_secret("github_token", "")
                self.settings.update(github_login="", repo="")
                self.token.clear()
                self.account.setText(self.account_text())
            except Exception as exc:
                error(self, exc)

    def save_ai_fields(self):
        base = self.base.text().strip()
        if base:
            from .network import normalize_base
            base = normalize_base(base)
        current = (base, self.model.currentText().strip(), self.key.text().strip(), self.consent.isChecked(), self.auto.isChecked(), self.classify_confirm.isChecked())
        rebind = self.settings.get("local_config_repo") not in ("", self.settings.get("repo"))
        if rebind and self.settings.get("repo") and not confirm(self, "跨账号使用 AI 配置", "这些 AI 设置来自另一 GitHub 仓库。保存后将绑定当前账号，并可能把原 API Key 上传到当前私有仓库。确定共用此密钥？"):
            raise ValueError("已取消跨账号配置绑定。可先选择恢复当前账号的云端配置。")
        self.settings.set_secret("api_key", current[2])
        self.settings.update(base_url=current[0], model=current[1], ai_consent=current[3], auto_classify=current[4], classify_confirm=current[5], sync_ai_config=self.sync_ai.isChecked())
        if current != self.ai_initial or self.settings.get("local_config_repo") not in ("", self.settings.get("repo")):
            self.settings.mark_ai_config_changed()
        self.ai_initial = current

    def refresh_ai_fields(self):
        self.base.setText(self.settings.get("base_url"))
        self.model.setCurrentText(self.settings.get("model"))
        self.key.setText(self.settings.secret("api_key"))
        self.consent.setChecked(bool(self.settings.get("ai_consent")))
        self.auto.setChecked(bool(self.settings.get("auto_classify")))
        self.classify_confirm.setChecked(bool(self.settings.get("classify_confirm", True)))
        self.ai_initial = (self.base.text(), self.model.currentText(), self.key.text(), self.consent.isChecked(), self.auto.isChecked(), self.classify_confirm.isChecked())

    def show_config_result(self, result):
        self.config_conflict = result.get("config_conflict") or (result if result.get("status") == "conflict" else None)
        self.refresh_ai_fields()
        self.ai_status.setText(result.get("message", "AI 配置同步完成。"))
        if self.config_conflict:
            self.ai_status.setText(self.ai_status.text() + "\n请选择“上传本机”或“恢复云端”；不会静默覆盖。")

    def transfer_config(self, choice):
        if self.local_account:
            return error(self, "仅本地账号不执行云端配置同步，请先配置 Token 启用同步。")
        if self.main.sync_busy or self.main.jobs.busy:
            return error(self, "请等待当前后台操作完成。")
        if self.main.sync_busy:
            return error(self, "笔记正在后台同步，先保留本机设置；同步完成后再上传或恢复云端配置。")
        if not self.settings.get("repo"):
            return error(self, "请先登录 GitHub。")
        message = "将本机已保存的 AI 配置与 API Key 上传到原私有仓库。密钥可被仓库访问者读取，并进入提交历史。" if choice == "local" else "将从原私有仓库读取 AI 配置与 API Key，替换本机 AI 设置；笔记不受影响。"
        if not confirm(self, "AI 配置同步", message + "\n继续？"):
            return
        try:
            if choice == "local":
                self.save_ai_fields()
                self.settings.mark_ai_config_changed()
            service = self.main.sync_service
            def transfer():
                prepared = service.prepare_config()
                versions = prepared.get("config_conflict")
                if not versions:
                    return prepared
                # The user's explicit button chooses the direction; bind it to the
                # freshly inspected config and let the CAS reject further changes.
                return service.resolve_config(choice, versions)
            self.run_job(transfer, self.show_config_result, "正在检查云端 AI 配置…")
        except Exception as exc:
            error(self, exc)

    def bind_local_account(self):
        """Verify first, copy only after consent, then destroy/reselect the session."""
        if self.pending or self.main.sync_busy or self.main.jobs.busy:
            return error(self, "请等待当前保存、AI 或同步操作完成后，再启用同步。")
        if not self.main.guard(auto_ai=False):
            return
        if self.main.jobs.busy or getattr(self.main, "saving_note", False):
            return error(self, "请等待笔记保存完成，再启用同步。")
        from .ui_login import LockedRemoteDialog, TokenDialog, UnlockDialog
        try:
            record = self.account_manager.get_select(self.account_record['login'])
            old_pin = None
            if self.account_manager.requires_pin(record):
                unlock = UnlockDialog(self.account_manager, [record], self)
                if unlock.exec() != QDialog.DialogCode.Accepted:
                    return
                old_pin = unlock.pin.text()
            token = TokenDialog(self.proxy.text(), parent=self, manager=self.account_manager)
            token.setWindowTitle("配置 GitHub Token · 保留本地笔记并启用同步")
            token.local_button.hide()
            token.local_button.setEnabled(False)
            if token.exec() != QDialog.DialogCode.Accepted:
                return
            value = token.result_value
            if not value or value.get('kind') == 'local':
                return
            value = {**value, 'token': token.token.text().strip(), 'proxy': normalize_proxy(token.proxy.text())}
            if self.account_manager.get_select(value['login']) is not None:
                return error(self, "本机已有此 GitHub 账号，不能自动合并或覆盖。请返回账号选择，或先导出本地备份再在该账号中恢复。")
            remote = value.get('lock')
            remote_pin = ''
            if remote and remote.get('pin'):
                verify = LockedRemoteDialog(remote, self)
                if verify.exec() != QDialog.DialogCode.Accepted:
                    return
                remote_pin = verify.pin.text()
            message = ("将本地笔记、图片、历史及已保存的设置完整复制到此 GitHub 账号的独立目录。"
                       "原本地账号保留作离线副本，此后两份数据独立，请在 GitHub 账号中继续编辑。\n"
                       "已保存的 AI Key 也会复制；启用配置同步后可读且进入私有仓库历史。未保存的设置改动不会复制。\n"
                       "远端已有笔记将走正常冲突检测，不会强制覆盖。")
            if remote:
                message += "\n用户名与 PIN 以刚验证的远端账户为准；原本地副本仍保留原 PIN。"
            else:
                message += "\nGitHub 账号沿用当前本地用户名与 PIN，并可读地存入私有仓库 account-lock.json。"
            if not confirm(self, "保留笔记并启用 GitHub 同步", message + "\n继续？"):
                return
            if self.main.jobs.busy or self.main.sync_busy:
                return error(self, "后台操作尚未完成，请稍后再试。")
            timers = [timer for timer in (getattr(self.main, 'timer', None),
                                           getattr(self.main, 'usage_timer', None))
                      if timer is not None and timer.isActive()]
            for timer in timers:
                timer.stop()
            self.main.startup_sync_pending = False
            self.pending += 1
            self.setEnabled(False)
            self.main.setEnabled(False)
            self.ai_status.setText("正在后台复制笔记并准备独立 GitHub 账号，请稍候…")

            def completed(result=None, failure=None):
                self.pending -= 1
                self.main.setEnabled(True)
                self.setEnabled(True)
                if failure:
                    for timer in timers:
                        timer.start()
                    return error(self, failure)
                self.reject()
                self.main.switch_account()

            self.main.jobs.submit(
                lambda: self.account_manager.bind_local_verified(record, value, remote_pin, old_pin=old_pin),
                completed, lambda message: completed(failure=message))
        except Exception as exc:
            error(self, exc)

    def _maintenance_available(self):
        if (self.pending or self.main.sync_busy or self.main.jobs.busy
                or getattr(self.main, "saving_note", False)):
            error(self, "请等待当前保存、AI 和同步操作全部完成后，再执行数据维护。")
            return False
        return True

    def clear_local_cache(self):
        if not self._maintenance_available():
            return
        if not confirm(self, "清理可重建缓存", "只清理可重新下载的缓存和已识别的过期临时文件。不会删除笔记、授权、设置、备份或共同同步基线。继续？"):
            return
        if not self._maintenance_available():
            return
        callback = getattr(self.main, "clear_local_cache", None)
        if not callable(callback):
            return error(self, "当前窗口不支持缓存维护，请重新打开软件后再试。")
        self.reject()  # Unsaved settings are not part of maintenance.
        callback()

    def confirm_cloud_restore(self):
        """First consent: an unchecked acknowledgement gates a non-default action."""
        dialog = QDialog(self)
        dialog.setWindowTitle("从云端恢复 · 核对数据范围")
        dialog.resize(600, 340)
        layout = QVBoxLayout(dialog)
        text = QLabel("仅操作当前账号：" + str(self.settings.get("repo")) + "\n\n"
                      "将以云端快照替换当前账号的全部笔记、图片和历史，并重建同步状态。"
                      "未同步到云端的本机内容不会自动合并，只能从操作前备份找回。\n"
                      "保留登录、PIN、设置、AI Key、其他账号、所有现有备份和手动导出。"
                      "备份失败或云端下载/验证失败不会重置。不是安全擦除。")
        text.setWordWrap(True)
        layout.addWidget(text)
        acknowledge = QCheckBox("我已确认云端是需要恢复的最新副本，\n并了解未同步内容只保留在备份中")
        acknowledge.setObjectName("cloudRestoreAcknowledgement")
        layout.addWidget(acknowledge)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        proceed = buttons.button(QDialogButtonBox.StandardButton.Ok)
        proceed.setText("继续核对")
        proceed.setEnabled(False)
        proceed.setAutoDefault(False)
        proceed.setDefault(False)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setText("取消")
        cancel.setDefault(True)
        acknowledge.toggled.connect(proceed.setEnabled)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.DialogCode.Accepted and acknowledge.isChecked()

    def reset_account_from_cloud(self):
        if self.local_account or not self.settings.get("repo") or not self.settings.secret("github_token"):
            return error(self, "当前账号没有可用云端仓库，不能清除本机笔记后恢复。仅本地账号请先导出备份。")
        if not self._maintenance_available():
            return
        callback = getattr(self.main, "reset_account_from_cloud", None)
        if not callable(callback):
            return error(self, "当前窗口不支持云端恢复，请重新打开软件后再试。")
        if not self.confirm_cloud_restore():
            return
        if not confirm(self, "最后确认：替换当前账号的本机笔记", "下一步会先处理未保存草稿，校验并下载云端副本，再完整备份本机笔记；只有全部成功才替换。\n未同步内容不会合并到恢复后的笔记库。设置页面尚未保存的修改不会应用。\n确定保留登录并从云端恢复？"):
            return
        if not self._maintenance_available():
            return
        self.reject()
        callback()

    def switch_account(self):
        if self.pending:
            return
        self.reject()
        self.main.switch_account()

    def save_lock_fields(self):
        if self.account_manager is None or self.account_record is None:
            return
        old = self.account_manager.load_local_lock(self.account_record)
        name = self.account_username.text().strip()
        changed = bool(self.new_pin.text() or self.repeat_pin.text() or name != (old or {}).get("username", ""))
        if not changed:
            return
        import re
        pin = self.new_pin.text()
        if pin:
            if not re.fullmatch(r"[0-9]{6}", pin) or pin != self.repeat_pin.text():
                raise ValueError("新密码必须为 6 位数字，且两次输入相同。")
        elif old and old.get('pin'):
            pin = old['pin']
        elif not self.local_account:
            if name != (old or {}).get('username'):
                raise ValueError("首次修改默认用户名时，请同时设置并确认 6 位密码；不设置密码可继续使用默认用户名。")
            return
        self.account_manager.set_local_lock(self.account_record, name, pin, old_pin=self.old_pin.text() if old else None)
        from . import APP_NAME
        label = self.account_manager.account_label(self.account_record)
        self.main.setWindowTitle(APP_NAME + " · " + name + " · " + label)
        self.main.account_record = self.account_manager.get_select(self.account_record['login'])
        self.main.settings_sync_pending = not self.local_account

    def save(self):
        try:
            self.save_lock_fields()
            token = self.token.text().strip()
            self.save_ai_fields()
            proxy = normalize_proxy(self.proxy.text())
            self.settings.update(sync_minutes=self.minutes.value(), github_proxy=proxy, theme=self.theme.currentData())
            self.main.apply_theme(self.theme.currentData())
            if not self.local_account and token and (not self.settings.get("repo") or token != self.settings.secret("github_token")):
                self.settings.set_secret("github_token", token)
                self.main.settings_login_pending = True
            if self.sync_ai.isChecked() and (self.settings.get("repo") or token):
                if not self.settings.get("ai_config_sha"):
                    self.settings.mark_ai_config_changed()
                self.main.settings_sync_pending = True
            self.accept()
        except Exception as exc:
            error(self, exc)

    def saved_config(self, result):
        self.show_config_result(result)
        if not self.config_conflict and result.get("status") == "success":
            self.accept()

    def reject(self):
        if not self.pending:
            super().reject()

    def closeEvent(self, event):
        if self.pending:
            event.ignore()
        else:
            super().closeEvent(event)
