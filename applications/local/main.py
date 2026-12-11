"""本机开发：只跑本机工具（文件 / shell / 记忆），不接任何外部世界。

    python applications/local/main.py

`profiles/local.yaml` 里 `UA_PERMISSION=allow` 是刻意的：这个方案的定位就是
"在自己机器上改自己的代码"，每次写文件都弹审批只会训练用户去点「始终允许」。
要收紧就改 profile，不要在这里写特例。
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve()

sys.path.insert(0, str(_HERE.parents[2] / "src"))
sys.path.insert(0, str(_HERE.parents[1]))

from runtime_profile import apply_profile  # noqa: E402

apply_profile("local")

from universal_agent.interfaces.cli.cli import app  # noqa: E402


def main() -> None:
    if len(sys.argv) == 1:
        sys.argv.append("chat")
    app()


if __name__ == "__main__":
    main()
