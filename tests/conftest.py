"""pytest 配置：离屏后端 + 隔离数据目录。

- 离屏后端：CI / 无显示器环境也能跑 GUI 冒烟测试；
- 数据目录重定向到临时目录：测试永远不碰真实用户数据
  （``~/Library/Application Support/NetOpsToolkit``），
  迁移、数据库写入都在沙箱内完成。
"""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("NETOPS_DATA_DIR", tempfile.mkdtemp(prefix="netops-tests-"))
