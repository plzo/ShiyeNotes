# -*- mode: python ; coding: utf-8 -*-
"""Shared onedir definition; run through either of the two root build scripts."""
from pathlib import Path

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

ROOT = Path(SPECPATH).resolve().parent
ICON = ROOT / "local-only" / "build" / "icons" / "shiye.ico"

# Keep Core/Gui/Widgets/Network/Svg. Do not ship unrelated Qt toolkits (especially
# WebEngine/Quick/3D); the app uses a native Widgets UI, not a browser runtime.
EXCLUDED_QT_MODULES = (
    "Qt3DAnimation", "Qt3DCore", "Qt3DExtras", "Qt3DInput", "Qt3DLogic", "Qt3DRender",
    "QtBluetooth", "QtCharts", "QtCoap", "QtConcurrent", "QtDataVisualization",
    "QtDBus", "QtDesigner", "QtGraphs", "QtGraphsWidgets", "QtHelp", "QtHttpServer",
    "QtLocation", "QtMqtt", "QtMultimedia", "QtMultimediaWidgets", "QtNetworkAuth",
    "QtNfc", "QtOpcUa", "QtOpenGL", "QtOpenGLWidgets", "QtPdf", "QtPdfWidgets",
    "QtPositioning", "QtPrintSupport", "QtQml", "QtQuick", "QtQuick3D", "QtQuickControls2",
    "QtQuickTest", "QtQuickWidgets", "QtRemoteObjects", "QtScxml", "QtSensors",
    "QtSerialBus", "QtSerialPort", "QtSpatialAudio", "QtSql", "QtStateMachine",
    "QtTest", "QtTextToSpeech", "QtUiTools", "QtVirtualKeyboard", "QtWebChannel",
    "QtWebEngineCore", "QtWebEngineQuick", "QtWebEngineWidgets", "QtWebSockets",
    "QtWebView", "QtXml",
)

VERSION = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=(1, 12, 0, 0), prodvers=(1, 12, 0, 0),
        mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0),
    ),
    kids=[
        StringFileInfo([
            StringTable("080404B0", [
                StringStruct("CompanyName", "拾页"),
                StringStruct("FileDescription", "拾页 · AI Notes"),
                StringStruct("FileVersion", "1.12.0"),
                StringStruct("InternalName", "ShiyeNotes"),
                StringStruct("OriginalFilename", "ShiyeNotes.exe"),
                StringStruct("ProductName", "拾页 · AI Notes"),
                StringStruct("ProductVersion", "1.12.0"),
            ]),
        ]),
        VarFileInfo([VarStruct("Translation", [0x0804, 1200])]),
    ],
)

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[(str(ROOT / "assets"), "assets"), (str(ICON), "assets"),
           (str(ROOT / "licenses"), "licenses"),
           (str(ROOT / "README.md"), "."), (str(ROOT / "CHANGELOG.md"), "."), (str(ROOT / "THIRD-PARTY-NOTICES.md"), ".")],
    hiddenimports=["PySide6.QtSvg"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[f"PySide6.{module}" for module in EXCLUDED_QT_MODULES]
             + ["PyQt5", "PyQt6", "PySide2", "tkinter", "unittest"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ShiyeNotes",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ICON),
    version=VERSION,
    contents_directory="_internal",
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="ShiyeNotes")
