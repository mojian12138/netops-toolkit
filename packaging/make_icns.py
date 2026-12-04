"""把 app_icon() 画出的品牌图标导出为 macOS .icns。

用法::

    .venv/bin/python packaging/make_icns.py

产物：``packaging/netops.icns``，供 PyInstaller 的 ``BUNDLE(icon=...)`` 使用。

为什么需要这个脚本：图标目前是 :func:`netops.ui.icons.app_icon` 用 QPainter
现画的（无静态图片资源），而 macOS 的 bundle 图标必须是 icns 文件。
把「设计 → 导出」固化成脚本，改设计后重跑一次即可，不必手工截图转格式。

icns 需要的尺寸（``iconutil -t icns`` 约定）：16/32/128/256/512 及其 @2x。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: icns 要求的尺寸组合：(像素尺寸, 是否 2x)。iconutil 按目录名里的 @2x 识别高清档。
SIZES: tuple[tuple[int, bool], ...] = (
    (16, False),
    (16, True),
    (32, False),
    (32, True),
    (128, False),
    (128, True),
    (256, False),
    (256, True),
    (512, False),
    (512, True),
)


def render_png(size: int, target: Path) -> None:
    """用 QPainter 渲染一档位图。必须在 QApplication 之后调用。"""
    from PyQt6.QtCore import QRectF, Qt
    from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPixmap

    # 与 icons.app_icon() 保持同一套绘制参数；这里不复用它，是因为它内部的
    # ``p.scale(size / 22)`` 是按单档设计的，直接拿来渲染 512 也可以，
    # 但显式写出来更清楚地表达「这是唯一设计源」。
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(size / 22.0, size / 22.0)

    painter.setPen(QColor("#0E3A4F"))
    path = QPainterPath()
    path.moveTo(11, 2.6)
    path.lineTo(19, 11)
    path.lineTo(11, 19.4)
    path.lineTo(3, 11)
    path.closeSubpath()
    painter.setBrush(QColor("#0F766E"))
    painter.drawPath(path)

    painter.setBrush(QColor("#FFFFFF"))
    # PyQt6 的 drawEllipse 重载不接受裸 float，必须显式成 QRectF。
    painter.drawEllipse(QRectF(11 - 2.4, 11 - 2.4, 4.8, 4.8))
    painter.end()

    pm.save(str(target), "PNG")


def build_iconset(workdir: Path) -> Path:
    """生成 .iconset 目录（iconutil 的输入）。"""
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)

    iconset = workdir / "netops.iconset"
    iconset.mkdir(parents=True, exist_ok=True)
    for size, is_2x in SIZES:
        render_png(
            size * (2 if is_2x else 1), iconset / f"icon_{size}x{size}{'@2x' if is_2x else ''}.png"
        )
    del app  # 显式表示生命周期：导出脚本用完即退，不需要事件循环
    return iconset


def main() -> int:
    output = PROJECT_ROOT / "packaging" / "netops.icns"
    with tempfile.TemporaryDirectory(prefix="netops-icns-") as tmp:
        iconset = build_iconset(Path(tmp))
        result = subprocess.run(
            ["iconutil", "--convert", "icns", "--output", str(output), str(iconset)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            print(f"iconutil 失败：{result.stderr.strip()}")
            return 1
    print(f"已生成：{output}（{output.stat().st_size / 1024:.0f} KB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
