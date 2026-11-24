"""系统托盘：常驻入口与引擎状态速览。

托盘不是监控引擎的宿主——引擎是独立进程 ``netops.netmon``，托盘只做两件事：
把主窗口收起来时提供「随时唤回」的入口，以及一眼看到引擎是否在跑。

离屏 / 无托盘环境（CI、冒烟测试）下 ``QSystemTrayIcon.isSystemTrayAvailable()``
返回 ``False``，此时 ``build_tray`` 返回一个「空托盘」对象：菜单动作照常可用，
只是没有系统图标，避免在无 GUI 环境下刷 Qt 警告。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QMenu, QSystemTrayIcon

from netops.ui.icons import app_icon

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查用
    from PyQt6.QtWidgets import QMainWindow

__all__ = ["MonitorTray", "build_tray"]

_log = logging.getLogger(__name__)


class MonitorTray:
    """托盘图标 + 菜单。无托盘环境下退化为「只有动作、没有图标」。"""

    def __init__(self, window: QMainWindow, *, parent=None) -> None:  # noqa: ANN001
        self._window = window
        self.tray: QSystemTrayIcon | None = None
        self.menu = QMenu(window)

        self.show_action = QAction("显示主窗口", self.menu)
        self.show_action.triggered.connect(self.show_window)
        self.menu.addAction(self.show_action)

        self.status_action = QAction("监控引擎状态：读取中…", self.menu)
        self.status_action.setEnabled(False)
        self.menu.addAction(self.status_action)

        self.menu.addSeparator()
        self.quit_action = QAction("退出应用", self.menu)
        self.quit_action.triggered.connect(self.quit)
        self.menu.addAction(self.quit_action)

        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(app_icon(), window)
            self.tray.setToolTip("NetOps Toolkit")
            self.tray.setContextMenu(self.menu)
            self.tray.activated.connect(self._on_activated)
            self.tray.show()
        else:
            _log.debug("当前环境没有系统托盘，仅保留菜单动作")

    # -- 动作 ---------------------------------------------------------------
    def show_window(self) -> None:
        """把主窗口唤到前台。"""
        self._window.showNormal()
        self._window.raise_()
        self._window.activateWindow()

    def quit(self) -> None:
        """退出应用（托盘图标先隐藏，避免残留图标）。"""
        from PyQt6.QtWidgets import QApplication

        if self.tray is not None:
            self.tray.hide()
        QApplication.quit()

    def update_engine_status(self, text: str) -> None:
        """更新菜单里的引擎状态文案。"""
        self.status_action.setText(f"监控引擎状态：{text}")

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        """单击 / 双击托盘图标唤回主窗口。"""
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_window()

    def shutdown(self) -> None:
        """隐藏并释放托盘图标。"""
        if self.tray is not None:
            self.tray.hide()
            self.tray.setContextMenu(None)
            self.tray = None


def build_tray(window: QMainWindow) -> MonitorTray:
    """给主窗口装配托盘。"""
    return MonitorTray(window)
