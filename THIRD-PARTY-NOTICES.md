# 第三方组件

拾页的 Windows 程序包含以下开源运行时组件；版权归各自权利人所有。

| 组件 | 版本 | 许可证与来源 |
| --- | --- | --- |
| Python / CPython | 构建时 Python 版本，当前 3.12.0 | PSF 及所列历史许可证，见 `licenses/PYTHON-LICENSE.txt`；https://www.python.org/ |
| PySide6 / Shiboken6 / Qt | 6.8.3 | 使用 LGPL v3 开源许可；见 `licenses/LGPL-3.0-only.txt` 与其包含的 `GPL-3.0-only.txt`。https://code.qt.io/cgit/pyside/pyside-setup.git/tag/?h=v6.8.3 和 https://code.qt.io/cgit/qt/qtbase.git/tag/?h=v6.8.3 |
| SQLite | CPython 所带版本 | 公有领域：https://sqlite.org/copyright.html |
| PyInstaller bootloader | 6.17.0 | GPL v2-or-later with bootloader exception，允许按应用自己的条款分发生成程序：https://pyinstaller.org/en/stable/license.html |
| Inno Setup（安装程序） | 6.7.4 | Inno Setup License：https://github.com/jrsoftware/issrc/blob/is-6_7_4/license.txt |
| Inno Setup 简体中文翻译 | Inno Setup 6.7.4 来源版本 | 保留 `packaging/ChineseSimplified.isl` 文件头及原作者署名；来源：https://github.com/jrsoftware/issrc/blob/is-6_7_4/Files/Languages/Unofficial/ChineseSimplified.isl |

PySide6 和 Qt 以可替换的动态链接库形式随程序放在 `_internal` 目录，不包含对这些库的本地修改。你可以按照 LGPL 的权利替换兼容版本，并为调试对这些库的修改而进行必要的逆向工程。对应版本源码可从上述上游获取；重新分发时应继续遵守 LGPL，包括对库源码可获得性的要求。构建不使用 Qt WebEngine 等无关模块。

图标由本项目原创。Pillow 仅用于构建图标，不随主程序运行时分发。
