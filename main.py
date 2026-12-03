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
        settings = Settings(root)
        app.setPalette(palette_for(settings.get("theme", "light")))
        app.setStyleSheet(style_for(settings.get("theme", "light")))
        store = Store(root)
        window = MainWindow(store, settings)
        window.show()
        code = app.exec()
        instance_lock.unlock()
        return code
    except Exception as exc:
        QMessageBox.critical(None, APP_NAME, "软件启动失败，未删除任何笔记。\n\n" + str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
