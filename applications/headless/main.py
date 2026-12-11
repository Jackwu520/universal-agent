"""无头批处理：跑完一个任务就退出。

    python applications/headless/main.py "把 docs/ 下的 markdown 汇总成一份摘要"

与 `personal` 的差别全部来自 `profiles/headless.yaml`：
默认 `readonly`（没有人在旁边按"允许"）、不装任何世界、step 上限更低。
需要写文件时显式给 `--permission ask` 或 `--yes`——**不要**在 profile 里放开，
否则这个方案就退化成"无人看管的写权限"。
"""

from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve()

sys.path.insert(0, str(_HERE.parents[2] / "src"))
sys.path.insert(0, str(_HERE.parents[1]))

from runtime_profile import apply_profile  # noqa: E402

apply_profile("headless")

from universal_agent.interfaces.cli.cli import app  # noqa: E402

USAGE = 'python applications/headless/main.py "<一次性任务>"'


def main() -> None:
    if len(sys.argv) == 1:
        print(USAGE)
        raise SystemExit(2)
    sys.argv.insert(1, "run")
    app()


if __name__ == "__main__":
    main()
