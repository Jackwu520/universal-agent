"""打包入口：PyInstaller 需要一个真实脚本文件，`-m 模块` 不行。

它只做一件事——把 `universal_agent.interfaces.desktop.desktop.main()` 调起来。
之所以单独一个文件而不是指到 `src/.../desktop.py`：那个文件里 `if __name__ == "__main__"`
之外的代码要靠包路径才能导入，而 PyInstaller 对"被当脚本执行的包内模块"分析不准。
"""

from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):  # 源码态跑这个脚本时补上 src
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from universal_agent.interfaces.desktop.desktop import main

if __name__ == "__main__":
    sys.exit(main())
