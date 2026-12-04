# -*- mode: python ; coding: utf-8 -*-
"""NetOps Toolkit 单文件打包配置（PyInstaller）。

用法::

    pyinstaller packaging/netops.spec --distpath dist --workpath build

产物：``dist/netops``（单文件可执行）。监控引擎是独立进程，另行打包
``packaging/netmon.spec``，两者互不依赖。

打包要点：

1. **排除未使用的 Qt 模块**——PyQt6 全量约 244 MB，而本工具只用到
   QtWidgets / QtGui / QtCore。排除列表写死在 ``excludes`` 里，缺一个
   未用模块就意味着单文件多背几十 MB。
2. **数据文件必须显式声明**——Jinja2 模板、QSS、迁移 SQL 都不在
   ``packages`` 自动收集范围内（wheel 会收，PyInstaller 不会），漏一个
   就表现为「运行到某功能白屏 / 迁移不执行」。
3. **禁用控制台窗口**：GUI 应用，macOS 上必须是 windowed 模式。
4. **单文件模式首次启动慢**：解压到临时目录约 1-2 秒，属正常现象。
"""

import os

block_cipher = None

#: 项目根目录。
#:
#: 不能依赖 ``os.getcwd()``：PyInstaller 执行 spec 前会 chdir 到 workpath
#: （即 build/），此时 cwd 已经不是项目根。可靠来源只有两个——
#: 环境变量 ``NETOPS_SPEC_ROOT``（构建脚本显式注入），或 ``SPEC`` 自身路径
#: （PyInstaller 会保证它是 abspath）。两者都拿不到就fail-fast，
#: 而不是把路径拼错后让 Analysis 报一个看不懂的 not found。
_candidates = [
    os.environ.get("NETOPS_SPEC_ROOT", ""),
    os.path.dirname(os.path.dirname(os.path.abspath(SPEC))),
    os.path.abspath(os.path.join(os.getcwd(), "packaging", "..")),
]
PROJECT_ROOT = next(
    (item for item in _candidates if item and os.path.isdir(os.path.join(item, "src", "netops"))),
    "",
)
if not PROJECT_ROOT:
    raise SystemExit(
        "定位不到源码树。请设置 NETOPS_SPEC_ROOT=<项目根目录> 后在项目根执行打包。"
    )

#: PyQt6 中本工具用不到的模块，全部排除以控制体积。
QT_EXCLUDES = [
    "QtWebEngine",
    "QtWebEngineCore",
    "QtWebEngineWidgets",
    "QtWebChannel",
    "QtWebSockets",
    "Qt3DCore",
    "Qt3DRender",
    "Qt3DInput",
    "Qt3DLogic",
    "Qt3DAnimation",
    "Qt3DExtras",
    "QtQuick",
    "QtQuick3D",
    "QtQml",
    "QtMultimedia",
    "QtMultimediaWidgets",
    "QtAudio",
    "QtDataVisualization",
    "QtCharts",
    "QtBluetooth",
    "QtNfc",
    "QtPositioning",
    "QtSerialPort",
    "QtSerialBus",
    "QtSql",
    "QtTest",
    "QtDesigner",
    "QtHelp",
    "QtOpenGL",
    "QtPdf",
    "QtPdfWidgets",
    "QtRemoteObjects",
    "QtScxml",
    "QtSensors",
    "QtStateMachine",
    "QtTextToSpeech",
    "QtUnixSignals",
    "QtXml Patterns",
    "QtGamepad",
    "QtLocation",
]

#: 打包进可执行的数据文件（源路径, 包内目录）。
#:
#: ``importlib.resources`` 依赖目录作为**包**存在，所以这里必须包含
#: 每个资源目录的 ``__init__.py``（它们在源码树里确实存在，缺了就报
#: ``No module named 'netops.ui.resources'``）。
DATAS = [
    (os.path.join(PROJECT_ROOT, "src/netops/resources"), "netops/resources"),
    (os.path.join(PROJECT_ROOT, "src/netops/ui/resources"), "netops/ui/resources"),
    (os.path.join(PROJECT_ROOT, "src/netops/core/migrations"), "netops/core/migrations"),
]

#: 容易被漏掉的隐式依赖（PyInstaller 的静态分析找不到它们）。
HIDDEN_IMPORTS = [
    "netops.core.contracts",
    "netops.core.config",
    "netops.core.monitor_db",
    "netops.core.state_machine",
    "netops.core.alert_router",
    "netops.core.scheduler",
    "netops.core.templates",
    "netops.core.secrets",
    "netops.platform_.os_layer",
    "netops.probes.icmp",
    "netops.probes.tcp",
    "netops.notifiers.pushplus",
    "netops.services.devices",
    "netops.services.ping",
    "netops.services.portscan",
    "netops.services.ipscan",
    "netops.services.traceroute",
    "netops.services.h3c_ap",
    "netops.services.scripts",
    "netops.services.warranty",
    "netops.ui.theme",
    "netops.ui.tray",
    # 注册表靠 pkgutil 动态 import，静态扫描看不到
    "netops.tools",
    "netops.tools.diagnostics",
    "netops.tools.calculators",
    "netops.tools.converters",
    "netops.tools.monitor",
    "netops.tools.h3c",
    "netops.tools.settings",
]

a = Analysis(
    [os.path.join(PROJECT_ROOT, "src", "netops", "__main__.py")],
    pathex=[os.path.join(PROJECT_ROOT, "src")],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 只打包本机架构；跨平台打包需在目标平台执行。
    excludes=QT_EXCLUDES + ["tkinter", "unittest", "pydoc", "doctest"],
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
    name="netops",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,  # GUI 应用：不出控制台窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,  # None = 本机架构（macOS Intel）
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)

#: macOS 上额外产出一个 ``NetOps Toolkit.app`` bundle：双击可入 Dock、
#: 有独立图标，才能像正常 macOS 应用那样分发。裸可执行体积小但体验差
#: （无 Dock 图标、Finder 里显示为 Unix 可执行文件），两者都会生成。
app = BUNDLE(
    exe,
    name="NetOps Toolkit.app",
    icon=os.path.join(PROJECT_ROOT, "packaging", "netops.icns"),
    bundle_identifier="com.netops.toolkit",
    info_plist={
        # 高分屏必须：否则 Qt 界面在 Retina 上发虚。
        "NSHighResolutionCapable": True,
        # 关闭窗口时不终止应用（托盘常驻监控）——与托盘行为配套。
        "NSSupportsAutomaticTermination": False,
        "CFBundleShortVersionString": "0.3.0",
        "CFBundleName": "NetOps Toolkit",
        # 深色菜单栏/窗口适配（当前强制浅色，但声明支持避免系统怪异行为）。
        "NSRequiresAquaSystemAppearance": False,
        "NSPrincipalClass": "NSApplication",
    },
)