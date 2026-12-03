"""应用入口：装配 QApplication、主题、主窗口。"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from PyQt6.QtWidgets import QApplication

from netops.core.context import APP_VERSION
from netops.core.contracts import REGISTRY
from netops.ui.icons import app_icon
from netops.ui.main_window import WINDOW_TITLE, MainWindow
from netops.ui.theme import apply_theme

__all__ = ["main"]


def _application(argv: Sequence[str]) -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    app = QApplication(list(argv))
    app.setApplicationName(WINDOW_TITLE)
    app.setApplicationDisplayName(WINDOW_TITLE)
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName("NetOps")
    app.setWindowIcon(app_icon())
    return app


def _load_plugins() -> None:
    REGISTRY.discover("netops.tools")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv if argv is None else argv)
    app = _application(args)
    apply_theme(app)
    _load_plugins()

    window = MainWindow()
    window.show()

    # Ctrl+C 是在 Qt 的定时器回调里冒成 KeyboardInterrupt 的，包不住 app.exec()；
    # 用 signal 处理才能干净退出（否则 traceback 会糊到用户脸上）。
    _install_sigint_handler(app, window)
    return app.exec()


def _install_sigint_handler(app: QApplication, window: MainWindow) -> None:
    """把 SIGINT 转成 ``QApplication.quit()``，而不是让 traceback 冒出来。"""
    import signal

    def handle(*_args: object) -> None:
        window.close()
        app.quit()

    previous = signal.signal(signal.SIGINT, handle)
    # 定时器跑起来后 Python 才有机会运行信号处理器；Qt 的 C++ 事件循环
    # 会阻塞信号投递，所以再挂一个零间隔定时器主动让出执行权。
    from PyQt6.QtCore import QTimer

    ticker = QTimer(app)
    ticker.setInterval(200)
    ticker.timeout.connect(lambda: None)
    ticker.start()
    app.aboutToQuit.connect(lambda: signal.signal(signal.SIGINT, previous))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
