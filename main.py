from __future__ import annotations

import os
import sys
from pathlib import Path


def main():
    # Keep Qt from inheriting developer-machine plugin locations after packaging.
    if getattr(sys, "frozen", False):
        os.environ.pop("QT_PLUGIN_PATH", None)
        os.environ.pop("QT_QPA_PLATFORM_PLUGIN_PATH", None)
    from PySide6.QtCore import QLockFile
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QMessageBox
    from shiye import APP_NAME
    from shiye.config import Settings, data_directory
    from shiye.store import Store
    from shiye.ui_main import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("ShiyeNotes")
    app.setStyle("Fusion")
    from shiye.theme import style_for, palette_for
    app.setPalette(palette_for("light"))
    app.setStyleSheet(style_for("light"))
    resource_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    app.setWindowIcon(QIcon(str(resource_root / "assets" / "shiye.svg")))
    try:
        root = data_directory()
        instance_lock = QLockFile(str(root / "app.lock"))
        instance_lock.setStaleLockTime(0)
        if not instance_lock.tryLock(100):
            QMessageBox.information(None, APP_NAME, "这个数据目录已经由另一个拾页窗口打开。请回到已有窗口继续使用。")
            return 0
        from shiye.accounts import AccountManager
        from shiye.ui_login import select_session
        manager = AccountManager(root)
        skip_history_migration = False
        while True:
            app.setQuitOnLastWindowClosed(False)
            # Only account metadata and the PIN dialog exist before verification.
            # Never construct Store/MainWindow or schedule note sync on this path.
            record = select_session(manager)
            if record is None:
                instance_lock.unlock()
                return 0
            profile = manager.profile_root(record)
            settings = Settings(profile)
            app.setPalette(palette_for(settings.get("theme", "light")))
            app.setStyleSheet(style_for(settings.get("theme", "light")))
            store = Store(profile, migrate_history=not skip_history_migration)
            skip_history_migration = False
            window = MainWindow(store, settings)
            window.account_manager = manager
            window.account_record = record
            document = manager.load_local_lock(record)
            window.setWindowTitle(APP_NAME + " · " + (document or {}).get('username', record['login']) + " · " + manager.account_label(record))
            if record.get('kind') == 'local':
                window.sync_button.setText("↻   启用同步")
                window.sync_button.setToolTip("当前仅本地使用；在设置中绑定 GitHub Token，可保留笔记并启用同步。")
                window.sync_status.setText("仅本地保存 · 未连接 GitHub")
            window.switch_account_requested = False
            window.show()
            app.setQuitOnLastWindowClosed(True)
            code = app.exec()
            switch_requested = window.switch_account_requested
            skip_history_migration = bool(getattr(window, 'skip_history_migration_on_restart', False))
            # Destroy widgets while QApplication and its event dispatcher still
            # exist; native accessibility clients may retain window providers.
            # Leaving dialogs/editors to Python shutdown races Qt finalization.
            window.deleteLater()
            from PySide6.QtCore import QCoreApplication, QEvent
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            del window
            if not switch_requested:
                instance_lock.unlock()
                return code
    except Exception as exc:
        QMessageBox.critical(None, APP_NAME, "软件启动失败，未删除任何笔记。\n\n" + str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
