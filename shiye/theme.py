"""Light and dark native widget themes; Markdown formats live in editor.py."""
from PySide6.QtGui import QColor, QPalette


def normalize_theme(name) -> str:
    """Keep settings and standalone widgets on a safe, light default."""
    return "dark" if isinstance(name, str) and name.strip().lower() == "dark" else "light"


_DARK_STYLE = """
QWidget { background:#0d1117; color:#e6edf3; font-family:'Microsoft YaHei UI','Segoe UI'; font-size:13px; }
QMainWindow, QDialog { background:#0d1117; }
QFrame#sidebar { background:#090d12; border-right:1px solid #202a37; }
QFrame#sidebar QWidget { background:transparent; }
QLabel#brand { font-size:22px; font-weight:700; color:#91dfc8; }
QLabel#brandSub, QLabel#section { color:#8998aa; font-size:10px; }
QLabel#heading { font-size:21px; font-weight:700; color:#e6edf3; }
QLabel#muted { color:#9baabc; font-size:12px; }
QLabel#syncStatus { color:#b5d3ca; font-size:11px; }
QPushButton { background:#18212d; border:1px solid #2b3849; border-radius:6px; padding:6px 10px; color:#dce6ef; }
QPushButton:hover { background:#233243; border-color:#496578; }
QPushButton:pressed { background:#2c4050; }
QPushButton:disabled { color:#67788b; background:#121a24; border-color:#233041; }
QPushButton#primary { background:#25856c; border-color:#32987f; color:#ffffff; font-weight:600; }
QPushButton#primary:hover { background:#2c987b; }
QPushButton#primary:disabled { background:#26443d; border-color:#35564c; color:#90aba1; }
QPushButton#nav { text-align:center; border:1px solid transparent; background:transparent; color:#aab9cb; padding:7px 3px; }
QPushButton#nav:hover { background:#17232f; color:#e6edf3; }
QPushButton#nav:checked { background:#17392f; border-color:#2e6150; color:#a4ead1; }
QPushButton#danger { color:#f1a7a8; }
QPushButton#compact { padding:4px 8px; }
QLineEdit, QPlainTextEdit, QTextBrowser, QComboBox, QSpinBox { background:#141c27; color:#e6edf3; border:1px solid #2a3748; border-radius:6px; padding:7px; selection-background-color:#2c5d50; selection-color:#ffffff; }
QLineEdit:focus, QPlainTextEdit:focus, QTextBrowser:focus { border-color:#56a88f; }
QLineEdit#title { font-size:21px; font-weight:600; padding:8px 11px; background:#111a24; }
QComboBox QAbstractItemView { background:#172331; color:#e6edf3; selection-background-color:#285346; }
QListWidget { background:#0d1117; border:none; outline:none; }
QListWidget::item { background:#141d28; padding:14px 13px; margin:0px 4px 8px 0px; border:1px solid #273547; border-radius:8px; }
QListWidget::item:selected { background:#1d3b33; color:#e1f4eb; border-color:#4b9a7f; }
QListWidget::item:hover { border-color:#50677a; }
QSplitter::handle { background:#263443; width:1px; }
QTabWidget::pane { border:none; }
QTabBar::tab { background:#151f2c; color:#a8b6c7; padding:7px 14px; border-bottom:2px solid transparent; }
QTabBar::tab:selected { color:#9fe4cc; background:#1a2834; border-bottom-color:#5fc5a2; }
QStatusBar { background:#0a0f15; color:#a0afbf; border-top:1px solid #202c3a; }
QProgressBar { border:1px solid #35485c; border-radius:3px; background:#152231; color:#e6edf3; text-align:center; min-height:13px; }
QProgressBar::chunk { background:#348f74; border-radius:2px; }
QScrollBar:vertical { width:9px; background:#0e1620; }
QScrollBar::handle:vertical { background:#405368; min-height:32px; border-radius:4px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar:horizontal { height:9px; background:#0e1620; }
QScrollBar::handle:horizontal { background:#405368; min-width:32px; border-radius:4px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; }
QToolTip { background:#243343; color:#eef4fa; border:1px solid #4d687b; padding:6px; }
QCheckBox, QGroupBox { color:#dce6ef; }
QTableWidget { background:#121c27; color:#e6edf3; gridline-color:#2c3e51; border:1px solid #2a394a; }
QTableCornerButton::section { background:#1b2b39; border:none; }
QHeaderView::section { background:#1b2b39; color:#b9d6cc; border:none; padding:8px; }
QMenu { background:#16212e; border:1px solid #35485c; }
QMenu::item:selected { background:#285346; }
QToolBar#topbar { background:#101720; border:0; border-bottom:1px solid #202a37; spacing:6px; padding:6px 10px; }
QToolBar#topbar::separator { background:#2b3849; width:1px; margin:5px 4px; }
QToolBar#topbar QToolButton { background:transparent; color:#aab9cb; border:1px solid transparent; border-radius:5px; padding:6px; }
QToolBar#topbar QToolButton:hover { background:#233243; color:#e6edf3; border-color:#496578; }
QToolBar#topbar QToolButton:pressed { background:#17392f; }
QWidget#topbar { background:#101720; border-bottom:1px solid #202a37; }
QWidget#topbar QLabel { background:transparent; border:none; }
QWidget#topbar QPushButton#nav { padding:6px 13px; }
"""

_LIGHT_STYLE = """
QWidget { background:#f6f7fa; color:#253247; font-family:'Microsoft YaHei UI','Segoe UI'; font-size:13px; }
QMainWindow, QDialog { background:#f6f7fa; }
QFrame#sidebar { background:#eef2f5; border-right:1px solid #dce2e8; }
QFrame#sidebar QWidget { background:transparent; }
QLabel#brand { font-size:22px; font-weight:700; color:#287c68; }
QLabel#brandSub, QLabel#section { color:#748296; font-size:10px; }
QLabel#heading { font-size:21px; font-weight:700; color:#253247; }
QLabel#muted { color:#6b788b; font-size:12px; }
QLabel#syncStatus { color:#507a6e; font-size:11px; }
QPushButton { background:#ffffff; border:1px solid #dce2e8; border-radius:6px; padding:6px 10px; color:#344459; }
QPushButton:hover { background:#edf5f2; border-color:#a4c4b9; }
QPushButton:pressed { background:#e0eee8; }
QPushButton:disabled { color:#94a0af; background:#f0f2f5; border-color:#e0e5eb; }
QPushButton#primary { background:#287c68; border-color:#287c68; color:#ffffff; font-weight:600; }
QPushButton#primary:hover { background:#226c5b; }
QPushButton#primary:disabled { background:#dcebe5; border-color:#cfdfd7; color:#77968a; }
QPushButton#nav { text-align:center; border:1px solid transparent; background:transparent; color:#627185; padding:7px 3px; }
QPushButton#nav:hover { background:#e9f0ed; color:#253247; }
QPushButton#nav:checked { background:#e2efe9; border-color:#bdd8cb; color:#226c5b; }
QPushButton#danger { color:#b14d57; }
QPushButton#compact { padding:4px 8px; }
QLineEdit, QPlainTextEdit, QTextBrowser, QComboBox, QSpinBox { background:#ffffff; color:#253247; border:1px solid #dce2e8; border-radius:6px; padding:7px; selection-background-color:#cce5dc; selection-color:#193f35; }
QLineEdit:focus, QPlainTextEdit:focus, QTextBrowser:focus { border-color:#72a995; }
QLineEdit#title { font-size:21px; font-weight:600; padding:8px 11px; background:#ffffff; }
QComboBox QAbstractItemView { background:#ffffff; color:#253247; selection-background-color:#e2efe9; selection-color:#226c5b; }
QListWidget { background:#f6f7fa; border:none; outline:none; }
QListWidget::item { background:#ffffff; padding:14px 13px; margin:0px 4px 8px 0px; border:1px solid #dce2e8; border-radius:8px; }
QListWidget::item:selected { background:#e8f2ed; color:#234d40; border-color:#87b39f; }
QListWidget::item:hover { border-color:#a9bdb5; }
QSplitter::handle { background:#dce2e8; width:1px; }
QTabWidget::pane { border:none; }
QTabBar::tab { background:#edf0f4; color:#69778a; padding:7px 14px; border-bottom:2px solid transparent; }
QTabBar::tab:selected { color:#287c68; background:#ffffff; border-bottom-color:#47977c; }
QStatusBar { background:#eef2f5; color:#69778a; border-top:1px solid #dce2e8; }
QProgressBar { border:1px solid #cfdbd5; border-radius:3px; background:#eef4f1; color:#253247; text-align:center; min-height:13px; }
QProgressBar::chunk { background:#47977c; border-radius:2px; }
QScrollBar:vertical { width:9px; background:#f0f2f5; }
QScrollBar::handle:vertical { background:#bac6d0; min-height:32px; border-radius:4px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar:horizontal { height:9px; background:#f0f2f5; }
QScrollBar::handle:horizontal { background:#bac6d0; min-width:32px; border-radius:4px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; }
QToolTip { background:#ffffff; color:#253247; border:1px solid #c7d3cd; padding:6px; }
QCheckBox, QGroupBox { color:#344459; }
QTableWidget { background:#ffffff; color:#253247; gridline-color:#dce2e8; border:1px solid #dce2e8; }
QTableCornerButton::section { background:#eaf2ee; border:none; }
QHeaderView::section { background:#eaf2ee; color:#376655; border:none; padding:8px; }
QMenu { background:#ffffff; border:1px solid #dce2e8; }
QMenu::item:selected { background:#e2efe9; }
QToolBar#topbar { background:#ffffff; border:0; border-bottom:1px solid #dce2e8; spacing:6px; padding:6px 10px; }
QToolBar#topbar::separator { background:#dce2e8; width:1px; margin:5px 4px; }
QToolBar#topbar QToolButton { background:transparent; color:#627185; border:1px solid transparent; border-radius:5px; padding:6px; }
QToolBar#topbar QToolButton:hover { background:#e9f0ed; color:#253247; border-color:#a4c4b9; }
QToolBar#topbar QToolButton:pressed { background:#e2efe9; }
QWidget#topbar { background:#ffffff; border-bottom:1px solid #dce2e8; }
QWidget#topbar QLabel { background:transparent; border:none; }
QWidget#topbar QPushButton#nav { padding:6px 13px; }
"""


_CLASSIC_SIDEBAR = """
QFrame#sidebar { background:#172a35; border-right:none; }
QFrame#sidebar QWidget { background:transparent; color:#e1ebed; }
QFrame#sidebar QLabel#brand { font-size:28px; font-weight:700; color:#ffffff; }
QFrame#sidebar QLabel#brandSub { color:#9cb4bb; font-size:11px; letter-spacing:2px; }
QFrame#sidebar QLabel#section { color:#8ba5ac; font-size:11px; }
QFrame#sidebar QLabel#syncStatus { color:#bdd7d3; font-size:12px; }
QFrame#sidebar QPushButton#nav { text-align:left; border:none; border-radius:7px; background:#172a35; color:#e1ebed; padding:12px 14px; }
QFrame#sidebar QPushButton#nav:hover { background:#2a4b54; }
QFrame#sidebar QPushButton#nav:checked { background:#315c5d; color:#ffffff; }
QFrame#sidebar QPushButton#primary { background:#172a35; color:#e1ebed; border:1px solid #287c68; padding:9px 12px; }
QFrame#sidebar QPushButton#primary:hover { background:#216c5a; }
QFrame#sidebar QPushButton#nav:pressed { background:#2a4b54; color:#ffffff; }
QLabel#heading { font-size:24px; font-weight:700; }
QLineEdit#title { font-size:23px; padding:12px; }
"""

_CLASSIC_LIGHT = """
QPushButton { border-radius:7px; padding:9px 14px; }
QPushButton#compact { padding:5px 9px; }
QListWidget::item { padding:16px 14px; margin:0px 4px 9px 0px; border-radius:9px; }
QListWidget#notesList::item { padding:6px 10px; margin:0px 3px 4px 0px; border-radius:6px; }
QListWidget#folderGrid::item { padding:8px; margin:2px; border-radius:7px; }
QTabBar::tab { padding:10px 18px; }
"""


def style_for(name) -> str:
    base = _DARK_STYLE if normalize_theme(name) == "dark" else _LIGHT_STYLE
    return base + _CLASSIC_LIGHT + _CLASSIC_SIDEBAR


def palette_for(name) -> QPalette:
    palette = QPalette()
    if normalize_theme(name) == "dark":
        values = {
            QPalette.ColorRole.Window: "#0d1117", QPalette.ColorRole.WindowText: "#e6edf3",
            QPalette.ColorRole.Base: "#141c27", QPalette.ColorRole.AlternateBase: "#1b2735",
            QPalette.ColorRole.Text: "#e6edf3", QPalette.ColorRole.Button: "#18212d",
            QPalette.ColorRole.ButtonText: "#e6edf3", QPalette.ColorRole.Highlight: "#2c5d50",
            QPalette.ColorRole.HighlightedText: "#ffffff", QPalette.ColorRole.ToolTipBase: "#243343",
            QPalette.ColorRole.ToolTipText: "#eef4fa", QPalette.ColorRole.Link: "#91dfc8",
            QPalette.ColorRole.LinkVisited: "#c7b9ed", QPalette.ColorRole.PlaceholderText: "#8294a9",
        }
        disabled = "#67788b"
    else:
        values = {
            QPalette.ColorRole.Window: "#f6f7fa", QPalette.ColorRole.WindowText: "#253247",
            QPalette.ColorRole.Base: "#ffffff", QPalette.ColorRole.AlternateBase: "#f0f4f2",
            QPalette.ColorRole.Text: "#253247", QPalette.ColorRole.Button: "#ffffff",
            QPalette.ColorRole.ButtonText: "#253247", QPalette.ColorRole.Highlight: "#cce5dc",
            QPalette.ColorRole.HighlightedText: "#193f35", QPalette.ColorRole.ToolTipBase: "#ffffff",
            QPalette.ColorRole.ToolTipText: "#253247", QPalette.ColorRole.Link: "#287c68",
            QPalette.ColorRole.LinkVisited: "#665789", QPalette.ColorRole.PlaceholderText: "#748296",
        }
        disabled = "#94a0af"
    for role, value in values.items():
        palette.setColor(role, QColor(value))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(disabled))
    return palette


def dark_palette() -> QPalette:
    """Compatibility for older entry points that explicitly request dark mode."""
    return palette_for("dark")


# Keep older imports explicitly dark; new callers should use style_for(settings).
STYLE = style_for("dark")
