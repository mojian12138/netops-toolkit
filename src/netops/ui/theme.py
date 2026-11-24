"""主题加载与字体装配。"""

from __future__ import annotations

from importlib import resources

from PyQt6.QtGui import QColor, QFont, QFontDatabase, QPalette
from PyQt6.QtWidgets import QApplication

from netops.platform_.os_layer import display_font_family

__all__ = ["STYLES_PACKAGE", "light_palette", "load_stylesheet", "mono_font_family", "apply_theme"]

STYLES_PACKAGE = "netops.ui.resources.styles"
_STYLE_FILE = "light.qss"

# QSS 里引用不存在的字体会让 Qt 扫描整个字体表，这里只挑选本机真正装了等宽字体。
_MONO_CANDIDATES = ("Menlo", "Monaco", "SF Mono", "Cascadia Mono", "Consolas", "DejaVu Sans Mono")


def mono_font_family() -> str:
    available = set(QFontDatabase.families())
    for family in _MONO_CANDIDATES:
        if family in available:
            return family
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()


def load_stylesheet(name: str = _STYLE_FILE) -> str:
    return resources.files(STYLES_PACKAGE).joinpath(name).read_text(encoding="utf-8")


#: 与 ``light.qss`` 同一套浅色调色板。显式设置 QPalette 是为了兜底：QSS 没覆盖到的
# 原生控件（下拉弹出层、列表、复选框指示器、滚动槽…）不再继承 macOS 深色系统
# 调色板，保证「软件全部都是浅色系」。
def light_palette() -> QPalette:
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#f6f8fb"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#0f172a"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#f8fafc"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#0f172a"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#0f172a"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#0f172a"))
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#dc2626"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#ccfbf1"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#0f172a"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#94a3b8"))
    palette.setColor(QPalette.ColorRole.Link, QColor("#0f766e"))
    disabled = QColor("#94a3b8")
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, QColor("#f8fafc"))
    return palette


def apply_theme(app: QApplication) -> None:
    font = QFont(display_font_family())
    font.setPointSizeF(13.0)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    app.setFont(font)
    app.setPalette(light_palette())
    app.setStyleSheet(load_stylesheet().replace("@MONO_FONT@", mono_font_family()))
