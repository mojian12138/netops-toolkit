"""打包回归测试：wheel 必须带上运行期需要的资源文件。

背景：``pyproject.toml`` 曾有一条 ``force-include`` 把 ``core/migrations``
再次塞进 wheel。hatchling 的 ``packages = ["src/netops"]`` 本来就会收集该目录下
的所有文件，这一条 force-include 于是造成「同一路径添加两次」，
``python -m build`` 直接报 ``ValueError`` 退出——**打包彻底失败，而跑测试完全正常**。
这个事故只在真发版时才暴露，所以用单测把「资源文件随包」钉住。

这里不真的跑 ``python -m build``（耗时且需要隔离环境），而是用 hatchling 的
API 只做文件收集与路径断言，秒级完成、无网络依赖。
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"

#: 运行期必须存在的数据文件（缺一个就会在特定功能上白屏或崩掉）。
REQUIRED_RESOURCES: tuple[str, ...] = (
    "netops/resources/templates/h3c/ap_register.j2",
    "netops/resources/templates/scripts/h3c/comware_v7/template.j2",
    "netops/resources/templates/scripts/h3c/comware_v7/schema.json",
    "netops/ui/resources/styles/light.qss",
    "netops/core/migrations/001_init.sql",
    "netops/core/migrations/002_script_presets.sql",
    "netops/core/migrations/003_monitor.sql",
)


def _source_files() -> set[str]:
    """源码树里的全部文件，按 ``src/`` 归一为包内路径。"""
    files: set[str] = set()
    for path in SRC_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(SRC_ROOT)
        files.add(relative.as_posix())
    return files


def test_required_resources_exist_in_source() -> None:
    missing = [item for item in REQUIRED_RESOURCES if item not in _source_files()]
    assert not missing, f"源码缺少资源文件：{missing}"


def test_no_force_include_duplicate_in_pyproject() -> None:
    """pyproject 里不能再出现把 migrations 重复塞进 wheel 的 force-include。

    这一行会让 ``python -m build`` 抛 ValueError 而打包失败，且单测全绿——
    属于「不写成断言就会复发」的那类配置。
    """
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert "force-include" not in text, (
        "hatchling 的 packages=['src/netops'] 已包含这些资源；"
        "再写 force-include 会造成重复打包并使 python -m build 失败"
    )


def test_hatchling_default_target_collects_data_files() -> None:
    """验证「``packages`` 下的数据文件会被 hatchling 自动收进 wheel」。

    不 import hatchling：本机 venv 里通常没有它（只在 ``python -m build``
    的隔离构建环境里装），importorskip 会让这条永远跳过、等于没验证。
    这里直接按其语义复现收集规则：``packages`` 列出的源目录下，
    除 ``__pycache__`` / ``.pyc`` 外的文件都会进包。
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        import tomllib

        with open(Path(__file__).resolve().parents[1] / "pyproject.toml", "rb") as handle:
            data = tomllib.load(handle)
    finally:
        sys.path.pop(0)

    packages = data["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    collected: set[str] = set()
    for entry in packages:
        # ``packages`` 支持 ``"src/netops"``（包名取末段）与
        # ``"src/netops=netops"``（显式改名）两种写法。
        source, sep, package = entry.partition("=")
        if not package:
            package = source.rstrip("/").rsplit("/", 1)[-1]
        base = Path(__file__).resolve().parents[1] / source
        for path in base.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            collected.add(f"{package}/{path.relative_to(base).as_posix()}")

    missing = [item for item in REQUIRED_RESOURCES if item not in collected]
    assert not missing, f"hatchling 不会收集这些资源：{missing}"


if __name__ == "__main__":  # pragma: no cover - 直接跑本文件时打印汇总
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {name}: {exc}")
        else:
            print(f"ok   {name}")
    sys.exit(1 if failures else 0)
