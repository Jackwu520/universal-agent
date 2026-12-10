"""一条命令跑完三道门：ruff → mypy → pytest。

为什么要有这个脚本
------------------
`ruff`、`mypy strict`、`pytest` 各自都有配置，但没有任何东西强制"提交前全跑一遍"。
结果是：改一处 → 只跑相关模块的测试 → 看起来绿了 → 实际上 mypy 早就在另一个
文件上红了。等发现时已经堆了三天的改动，回滚成本比修它更高。

所以门要收在一处：`python scripts/check.py`。CI 跑的是同一个脚本
（见 .github/workflows/ci.yml），**本地绿 = 远程绿**，不出现第二套规则。

顺序不是随意的：ruff 最便宜（秒级），语法/导入错误在类型检查之前就暴露；
mypy 次之；pytest 最贵（本仓库约两分钟）放最后。默认任何一道失败就停，
不继续烧时间；加 `--all` 会跑完三道再汇总。

退出码：全绿 0，任何一道红 1。可以直接接进钩子。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 每道门：名字、命令。命令用当前解释器，保证跑的是项目 venv 里的版本。
GATES: list[tuple[str, list[str]]] = [
    ("ruff", [sys.executable, "-m", "ruff", "check", "src", "tests"]),
    ("mypy", [sys.executable, "-m", "mypy"]),
    # pytest 用默认临时目录：`tmp_path` 由 pytest 自己按进程号分配，
    # 显式 `--basetemp` 会把同一个目录**每次重建**，两个 pytest 进程撞上就
    # 批量 setup 失败（几百个 ERROR，看起来像代码坏了，其实是夹具没建起来）。
    ("pytest", [sys.executable, "-m", "pytest", "-q"]),
]


def _run(name: str, cmd: list[str]) -> tuple[bool, float]:
    print(f"\n=== {name} " + "=" * (58 - len(name)), flush=True)
    print(f"$ {' '.join(cmd[1:])}", flush=True)
    started = time.perf_counter()
    proc = subprocess.run(cmd, cwd=ROOT, check=False)
    return proc.returncode == 0, time.perf_counter() - started


def main() -> int:
    parser = argparse.ArgumentParser(description="跑 ruff、mypy、pytest 三道门")
    parser.add_argument(
        "--all",
        action="store_true",
        help="任何一道失败也继续跑完（默认失败即停）",
    )
    args = parser.parse_args()

    results: list[tuple[str, bool, float]] = []
    for name, cmd in GATES:
        ok, seconds = _run(name, cmd)
        results.append((name, ok, seconds))
        if not ok and not args.all:
            break

    print("\n=== 汇总 " + "=" * 56, flush=True)
    for name, ok, seconds in results:
        mark = "OK  " if ok else "FAIL"
        print(f"  {mark}  {name:8s} {seconds:6.1f}s", flush=True)
    skipped = [n for n, _ in GATES][len(results):]
    if skipped:
        print(f"  ---  未跑：{'、'.join(skipped)}（前一道已失败）", flush=True)

    failed = [n for n, ok, _ in results if not ok]
    if failed:
        print(f"\n不通过：{'、'.join(failed)}", flush=True)
        return 1
    print("\n全绿。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
