"""个人助理：交互式对话。

等价于 `ua chat`，但配置来自 `profiles/personal.yaml`（家居用内存假设备、手机不装）。

    python applications/personal/main.py
    python applications/personal/main.py --permission allow

这个文件刻意很薄：**运行方案不是代码，是数据**。想改行为就改 profile，
不要在这里加 if——一旦这里开始分叉，`applications/` 就会变成第二套装配层。
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve()

# 从仓库直接跑（未 `pip install -e .`）时，把 `src/` 与 `applications/` 挂上。
sys.path.insert(0, str(_HERE.parents[2] / "src"))
sys.path.insert(0, str(_HERE.parents[1]))

from runtime_profile import apply_profile  # noqa: E402

apply_profile("personal")

from universal_agent.interfaces.cli.cli import app  # noqa: E402


def main() -> None:
    if len(sys.argv) == 1:
        sys.argv.append("chat")
    app()


if __name__ == "__main__":
    main()
