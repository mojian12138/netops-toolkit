"""系统托盘测试：离屏环境下退化为「只有动作、没有图标」，且不产生 Qt 警告。"""

from __future__ import annotations

import pytest
from PyQt6.QtCore import qInstallMessageHandler
from PyQt6.QtWidgets import QApplication, QMainWindow

from netops.ui.tray import MonitorTray, build_tray


@pytest.fixture(scope="module")
def app() -> QApplication:
    return QApplication.instance() or QApplication(["pytest"])


@pytest.fixture()
def window(app) -> QMainWindow:
    main = QMainWindow()
    yield main
    main.close()
    main.deleteLater()


def test_build_tray_returns_monitor_tray(app, window) -> None:
    tray = build_tray(window)
    assert isinstance(tray, MonitorTray)
    tray.shutdown()


def test_tray_menu_actions_exist(app, window) -> None:
    tray = build_tray(window)
    try:
        texts = [action.text() for action in tray.menu.actions() if action.text()]
        assert "显示主窗口" in texts
        assert "退出应用" in texts
        assert any("监控引擎状态" in text for text in texts)
    finally:
        tray.shutdown()


def test_tray_without_system_tray_has_no_icon(app, window) -> None:
    """离屏 / 无托盘环境：图标为空但菜单动作照常可用。"""
    tray = build_tray(window)
    try:
        if not QSystemTrayIcon_available():
            assert tray.tray is None
        assert tray.show_action.isEnabled()
        assert tray.quit_action.isEnabled()
    finally:
        tray.shutdown()


def QSystemTrayIcon_available() -> bool:
    from PyQt6.QtWidgets import QSystemTrayIcon

    return QSystemTrayIcon.isSystemTrayAvailable()


def test_tray_show_window_activates(app, window) -> None:
    tray = build_tray(window)
    try:
        window.hide()
        tray.show_window()
        assert window.isVisible()
    finally:
        tray.shutdown()


def test_tray_engine_status_text(app, window) -> None:
    tray = build_tray(window)
    try:
        tray.update_engine_status("运行中")
        assert tray.status_action.text() == "监控引擎状态：运行中"
    finally:
        tray.shutdown()


def test_tray_creates_no_qt_warnings(app, window) -> None:
    """冒烟测试对 Qt 警告零容忍：托盘装配不得产生警告。"""
    messages: list[str] = []
    qInstallMessageHandler(lambda _t, _c, message: messages.append(message))
    try:
        tray = build_tray(window)
        tray.update_engine_status("未运行")
        tray.shutdown()
    finally:
        qInstallMessageHandler(None)
    assert messages == [], f"Qt 回调中不应出现告警：{messages}"
