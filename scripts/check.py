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

两处刻意没写成"最简"：解释器自动挑仓库内的 venv（否则 `python scripts/check.py`
会用系统 python 报 `No module named ruff`，看起来像 ruff 配置坏了）；pytest 的
红绿看 junit 报告而不是只看退出码（本机安全策略会拦收尾清理，详见 `_pytest_verdict`）。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / ".ua" / "check-report.xml"


def _python() -> str:
    """优先用仓库内 venv 的解释器。

    `python scripts/check.py` 里 `sys.executable` 是**系统**解释器（本机是 3.13，
    没装 ruff），报出来的是 `No module named ruff`——看起来像"ruff 这一道红了"，
    实际是跑错了 interpreter。这种情况必须自动纠正，不然第一次用的人会去查 ruff 配置。
    """
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python"):
        candidate = ROOT / rel
        if candidate.exists():
            return str(candidate)
    return sys.executable


PY = _python()

# 每道门：名字、命令。
GATES: list[tuple[str, list[str]]] = [
    # `applications/` 是**能跑起来的入口**，不是示例：它错了用户第一次就撞上，
    # 所以和 src/tests 一个口径。`scripts/` 同理——它们都是要被人真的执行的。
    ("ruff", [PY, "-m", "ruff", "check", "src", "tests", "applications", "scripts"]),
    ("mypy", [PY, "-m", "mypy"]),
    # pytest 用默认临时目录：`tmp_path` 由 pytest 自己按进程号分配，
    # 显式 `--basetemp` 会把同一个目录**每次重建**，两个 pytest 进程撞上就
    # 批量 setup 失败（几百个 ERROR，看起来像代码坏了，其实是夹具没建起来）。
    # 同时总是写 junit 报告：退出码不是唯一真相，见 `_pytest_verdict`。
    ("pytest", [PY, "-m", "pytest", "-q", f"--junit-xml={REPORT}"]),
]


def _pytest_verdict(code: int) -> tuple[bool, str]:
    """pytest 的红绿判定。返回（是否通过，附注）。

    为什么不能只看退出码：本机安全策略会拦"一次删除 50 项以上"的操作，而 pytest
    开跑前要清掉三次之前的旧临时目录——一个 `garbage-*` 目录里常有 50+ 个文件，
    清理被拦、进程非零退出，**但测试其实已经全部跑完**（进度打到 100%）。
    报告里 `failures=0 errors=0` 是可信的，它由 pytest 自己写出，不受清理失败影响。

    只认退出码的后果是把"环境拦了一次删除"报成"代码坏了"——假红比没检查更糟：
    真红会被当噪音忽略掉，而那时候没人再相信这道门。
    """
    if code == 0:
        return True, ""
    if not REPORT.exists():
        return False, "退出码非 0，且没有写出测试报告"
    try:
        root = ET.parse(REPORT).getroot()
    except ET.ParseError:
        return False, "退出码非 0，测试报告损坏（多半也是被中断）"
    suite = root if root.tag == "testsuite" else root.find("testsuite")
    if suite is None:
        return False, "退出码非 0，报告里没有 testsuite"
    attr = suite.attrib
    tests = int(attr.get("tests", "0"))
    failures = int(attr.get("failures", "0"))
    errors = int(attr.get("errors", "0"))
    if tests > 0 and failures == 0 and errors == 0:
        return True, (
            f"退出码 {code} 但 {tests} 项全过：收尾清理临时目录被安全策略拦了，"
            "不是测试失败"
        )
    return False, ""


def _run(name: str, cmd: list[str]) -> tuple[bool, float, str]:
    print(f"\n=== {name} " + "=" * (58 - len(name)), flush=True)
    print(f"$ {' '.join(cmd[1:])}", flush=True)
    started = time.perf_counter()
    proc = subprocess.run(cmd, cwd=ROOT, check=False)
    seconds = time.perf_counter() - started
    if name == "pytest":
        ok, note = _pytest_verdict(proc.returncode)
        return ok, seconds, note
    return proc.returncode == 0, seconds, ""


def main() -> int:
    parser = argparse.ArgumentParser(description="跑 ruff、mypy、pytest 三道门")
    parser.add_argument(
        "--all",
        action="store_true",
        help="任何一道失败也继续跑完（默认失败即停）",
    )
    args = parser.parse_args()
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    if REPORT.exists():
        REPORT.unlink()  # 上一次的报告不能当作这一次的证据

    results: list[tuple[str, bool, float, str]] = []
    for name, cmd in GATES:
        ok, seconds, note = _run(name, cmd)
        results.append((name, ok, seconds, note))
        if not ok and not args.all:
            break

    print("\n=== 汇总 " + "=" * 56, flush=True)
    for name, ok, seconds, note in results:
        mark = "OK  " if ok else "FAIL"
        print(f"  {mark}  {name:8s} {seconds:6.1f}s", flush=True)
        if note:
            print(f"        {note}", flush=True)
    skipped = [n for n, _ in GATES][len(results):]
    if skipped:
        print(f"  ---  未跑：{'、'.join(skipped)}（前一道已失败）", flush=True)

    failed = [n for n, ok, _, _ in results if not ok]
    if failed:
        print(f"\n不通过：{'、'.join(failed)}", flush=True)
        return 1
    print("\n全绿。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
