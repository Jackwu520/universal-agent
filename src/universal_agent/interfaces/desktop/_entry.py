"""PyInstaller 的打包入口：需要一个真实的脚本文件，`-m 模块` 不行。

它只做一件事——把 `universal_agent.interfaces.desktop.desktop.main()` 调起来。
不直接拿 `desktop.py` 当入口，是因为 PyInstaller 对"被当脚本执行的包内模块"
分析不准（`__package__` 为空、相对导入与包路径解析都可能出偏差）；这里在源码态
补一次 `src/` 到 `sys.path`，打包态由 PyInstaller 把依赖一起收进产物。
"""

from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from universal_agent.interfaces.desktop.desktop import main

if __name__ == "__main__":
    sys.exit(main())
