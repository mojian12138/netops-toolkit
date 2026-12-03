# -*- mode: python ; coding: utf-8 -*-
"""监控引擎单文件打包配置（PyInstaller）。

产物：``dist/netmon``（单文件可执行）。引擎**不 import 任何 PyQt**，
所以这份 spec 不需要任何 Qt 排除项，体积远小于 GUI 版。

注意：引擎是常驻进程，单文件模式首次启动有 1-2 秒解压开销，
launchd 拉起时属正常现象。
"""

import os

block_cipher = None

_candidates = [
    os.environ.get("NETOPS_SPEC_ROOT", ""),
    os.path.dirname(os.path.dirname(os.path.abspath(SPEC))),
]
PROJECT_ROOT = next(
    (item for item in _candidates if item and os.path.isdir(os.path.join(item, "src", "netops"))),
    "",
)
if not PROJECT_ROOT:
    raise SystemExit("定位不到源码树。请设置 NETOPS_SPEC_ROOT=<项目根目录>。")

#: 引擎只依赖 core / probes / notifiers / services，不碰 UI。
DATAS = [
    (os.path.join(PROJECT_ROOT, "src/netops/core/migrations"), "netops/core/migrations"),
]

HIDDEN_IMPORTS = [
    "netops.core.contracts",
    "netops.core.config",
    "netops.core.monitor_db",
    "netops.core.state_machine",
    "netops.core.alert_router",
    "netops.core.scheduler",
    "netops.core.secrets",
    "netops.platform_.os_layer",
    "netops.probes.icmp",
    "netops.probes.tcp",
    "netops.notifiers.pushplus",
    "netops.services.devices",
    "netops.services.warranty",
]

a = Analysis(
    [os.path.join(PROJECT_ROOT, "src/netops/netmon/__main__.py")],
    pathex=[os.path.join(PROJECT_ROOT, "src")],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PyQt6", "PyQt6.QtCore", "PyQt6.QtGui", "PyQt6.QtWidgets", "tkinter"],
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="netmon",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=True,  # 引擎是 CLI：保留控制台输出（--status / --once 都要看）
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)