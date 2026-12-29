"""权威验收条件的核验器（FIX-R1）：直接读取实际环境，与可信条件比较。

设计约束（写在这里防止以后有人"顺手"改坏）：

- **期望值只能来自权威验收条件**（用户/API 直接设定的 `GoalAcceptance`，或经审批写入的
  `command_exit_zero`），绝不拿模型自己的写入参数、模型声明或工具回显当作期望结果；
- **直接读实际环境**：文件是否存在、内容是否完全匹配、是否包含必要文本，全部由
  本核验器读盘判断，不信任模型转述；
- **命令型条件默认禁止执行（fail-closed）**：`command_exit_zero` 只在调用方显式传
  `allow_commands=True`（即条件来自权威目标验收 `Goal.acceptance`：用户/API 设定，
  或模型经审批写入）时才会执行；task brief、计划步骤证据等模型可提议的入口一律
  `allow_commands=False`，返回未通过且不跑任何命令。模型不能绕过审批设定权威验收条件，
  也就无法注入命令；
- **命令执行边界**：工作目录必须是解析后仍位于工作区内的现有目录；用系统 shell
  执行并只看退出码，标准输入关闭、输出写入临时文件（只读尾部用于报告，避免管道阻塞与
  无界内存占用）；超时默认 120 秒、上限由条件校验限制在 600 秒；超时后终止**整棵进程树**
  （POSIX 进程组 / Windows `taskkill /T`），否则孙进程仍持有输出句柄会让核验被拖住；
- **命令沙箱跟随开关**：默认（`shell_sandbox` 为 `off` / `subagent`）核验器命令维持
  本机 shell 执行；只有 `always` 才经 `tool/execution/sandbox.py` 的受限令牌 runner
  执行（Windows）。非 Windows、打包运行时、不安全工作区在创建任何进程前 fail-closed
  判未通过；runner 以 126 退出且 stderr 带 `SANDBOX_SETUP_FAILED` 同样判未通过
  （命令未执行，不降级为裸跑）；
- **路径限制在工作区内**：相对路径解析后必须仍位于会话工作区根目录下（防目录穿越）；
- **不硬编码**：不针对任何测试文件名或固定内容做特判，条件全部由入参驱动。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, assert_never

from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    GoalAcceptance,
)
from universal_agent.task.scope import normalize_rel
from universal_agent.tool.execution import sandbox as _sandbox

_REASON_MAX = 480
_EVIDENCE_LIMIT = 20
_EVIDENCE_ITEM_MAX = 200
_DEFAULT_COMMAND_TIMEOUT_S = 120
_COMMAND_LABEL_MAX = 80
_OUTPUT_TAIL_MAX = 200
# 输出落临时文件后，每条流最多回读这么多字节用于失败原因（只要尾部）。
_OUTPUT_TAIL_BYTES = 8_192
# 超时后等待整棵进程树退出的上限；超过就放弃等待并强杀直接子进程。
_TERMINATE_WAIT_S = 5

# 证据新旧程度：默认 unknown，只有调用方给出可核对的基线时才推导，不伪造。
FRESHNESS_CREATED_THIS_ROUND = "created_this_round"
FRESHNESS_UPDATED_THIS_ROUND = "updated_this_round"
FRESHNESS_PREEXISTING = "preexisting"
FRESHNESS_UNKNOWN = "unknown"

# 本轮执行证据（来自 service.execution_evidence_for 的投影值）。FIX-02：
# 只有 write 档位成功写入产生的 created/updated 能支撑"本轮生成"的交付语义；
# `executed` 只证明命令执行过（shell 成功退出不证明交付产物已生成），
# unknown/空一律不足以解除基线相同的怀疑。
_FRESH_EXECUTION_STATES = frozenset({"created", "updated"})


@dataclass(frozen=True, slots=True)
class AcceptanceOutcome:
    """一次验收条件核验的结论。"""

    passed: bool
    reason: str
    evidence: tuple[str, ...] = ()
    freshness: str = FRESHNESS_UNKNOWN


def shell_sandbox_of(runtime: Any) -> str:
    """从运行时读取 `shell_sandbox`（`off` / `subagent` / `always`）；缺失按 `off`。"""
    settings = getattr(runtime, "settings", None)
    value = getattr(settings, "shell_sandbox", "off")
    return value if isinstance(value, str) else "off"


def _sandbox_enabled(shell_sandbox: str) -> bool:
    """核验器命令是否进沙箱：只有显式 `off` / `subagent` 不进；`always` 与未知值都进。

    未知值按开启处理是 fail-closed：不能把不明开关当裸跑。
    """
    return shell_sandbox not in ("off", "subagent")


def _label(condition: AcceptanceCondition) -> str:
    if condition.kind is AcceptanceKind.COMMAND_EXIT_ZERO:
        command = " ".join((condition.command or "").split())[:_COMMAND_LABEL_MAX]
        return f"acceptance:command_exit_zero:{command}"[:_EVIDENCE_ITEM_MAX]
    return f"acceptance:{condition.kind.value}:{condition.path}"[:_EVIDENCE_ITEM_MAX]


def resolve_within(root: Path, raw_path: str) -> Path | None:
    """把验收条件里的路径解析到工作区内；越界（含绝对路径逃逸）返回 None。"""
    try:
        candidate = (root / raw_path).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate


# 兼容别名：旧调用方 / 测试可能仍按私有名引用。
_resolve_within = resolve_within


def _read_tail(handle: IO[bytes]) -> bytes:
    """从临时输出文件尾部读取有限字节，内存占用与命令输出总量无关。"""
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - _OUTPUT_TAIL_BYTES))
    return handle.read()


def _output_tail(stdout: bytes, stderr: bytes) -> str:
    """命令输出尾部（≤200 字符，压成一行）：只作失败原因，不进任何权威判定。"""
    parts: list[str] = []
    for raw in (stdout, stderr):
        if not raw:
            continue
        text = " ".join(raw.decode("utf-8", errors="replace").split())
        if text:
            parts.append(text)
    if not parts:
        return ""
    return " ".join(parts)[-_OUTPUT_TAIL_MAX:]


def _terminate_tree(proc: subprocess.Popen[bytes]) -> None:
    """超时后终止整棵进程树。

    只杀 shell 不够：命令派生的子/孙进程会继承输出句柄并继续运行，核验会一直等到
    它们退出（旧实现实测被 sleep(30) 的孙进程拖满 30 秒）。POSIX 按进程组杀，
    Windows 用 `taskkill /F /T` 按父子关系整树杀；之后等直接子进程落定。
    """
    if proc.poll() is not None:
        return
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=_TERMINATE_WAIT_S,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    else:
        killpg = getattr(os, "killpg", None)
        getpgid = getattr(os, "getpgid", None)
        killed = False
        if killpg is not None and getpgid is not None:
            try:
                killpg(getpgid(proc.pid), 9)
                killed = True
            except OSError:
                killed = False
        if not killed:
            with contextlib.suppress(OSError):
                proc.kill()
    try:
        proc.wait(timeout=_TERMINATE_WAIT_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()


def _spawn_command(
    command: str, cwd: Path, out_file: IO[bytes], err_file: IO[bytes]
) -> subprocess.Popen[bytes]:
    """启动验收命令（系统 shell）。POSIX 建新进程组，Windows 建新进程组便于整树终止。"""
    if os.name == "nt":
        return subprocess.Popen(
            command,
            shell=True,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=out_file,
            stderr=err_file,
            creationflags=(
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            ),
        )
    return subprocess.Popen(
        command,
        shell=True,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=out_file,
        stderr=err_file,
        start_new_session=True,
    )


def _check_command(
    root: Path, condition: AcceptanceCondition, label: str, *, shell_sandbox: str = "off"
) -> tuple[str | None, str]:
    """检查 `command_exit_zero`：cwd 必须在工作区内，退出码必须为 0。

    `shell_sandbox == "always"` 时改经受限令牌 runner 执行（fail-closed：非 Windows /
    打包运行时 / 不安全工作区在启动前拒绝，命令不执行）；默认不沙箱。
    """
    cwd = resolve_within(root, condition.path or ".")
    if cwd is None:
        return f"验收条件工作目录超出工作区：{condition.path}", label
    if not cwd.is_dir():
        return f"验收命令的工作目录不存在：{condition.path}", label
    command = (condition.command or "").strip()
    if not command:
        return "command_exit_zero 缺少可执行的 command", label
    timeout_s = condition.timeout_s or _DEFAULT_COMMAND_TIMEOUT_S
    use_sandbox = _sandbox_enabled(shell_sandbox)
    try:
        # 输出落临时文件而不是 PIPE：既不关心输出总量（内存有界），也不存在
        # 管道写满阻塞；失败原因只回读尾部字节。
        with (
            tempfile.TemporaryFile() as out_file,
            tempfile.TemporaryFile() as err_file,
        ):
            if use_sandbox:
                try:
                    _sandbox.preflight_sandbox(root)
                    sandbox_cmdline = _sandbox.shell_cmdline(command)
                    proc = _sandbox.popen_sandboxed(
                        sandbox_cmdline, cwd, root, stdout=out_file, stderr=err_file
                    )
                except _sandbox.SandboxSetupError as exc:
                    return (
                        f"验收命令未在沙箱中执行（stage={exc.stage}）：{exc.message}",
                        label,
                    )
            else:
                proc = _spawn_command(command, cwd, out_file, err_file)
            try:
                returncode = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                _terminate_tree(proc)
                return f"验收命令执行超时（{timeout_s} 秒）", label
            if returncode == 0:
                return None, label
            raw_err = _read_tail(err_file)
            tail = _output_tail(_read_tail(out_file), raw_err)
            if (
                use_sandbox
                and returncode == _sandbox.SETUP_FAILED_EXIT_CODE
                and (_sandbox.SETUP_FAILED_MARKER.encode("utf-8") in raw_err)
            ):
                detail = f"：{tail}" if tail else ""
                return f"验收命令沙箱初始化失败（命令未执行）{detail}", label
    except OSError as exc:
        return f"验收命令无法执行（{type(exc).__name__}）", label
    detail = f"：{tail}" if tail else ""
    return f"验收命令退出码 {returncode}（期望 0）{detail}", label


def _check_one(
    root: Path,
    condition: AcceptanceCondition,
    *,
    allow_commands: bool,
    shell_sandbox: str = "off",
) -> tuple[str | None, str]:
    """检查一条条件：返回 (问题描述或 None, 证据标签)。"""
    label = _label(condition)
    if condition.kind is AcceptanceKind.COMMAND_EXIT_ZERO:
        if not allow_commands:
            return (
                "命令类验收条件只允许来自用户设定的权威目标验收（由用户/API 直接设定，"
                "或模型经审批写入的 command_exit_zero），当前入口禁止执行"
            ), label
        return _check_command(root, condition, label, shell_sandbox=shell_sandbox)
    target = resolve_within(root, condition.path)
    if target is None:
        return f"验收条件路径超出工作区：{condition.path}", label
    if condition.kind is AcceptanceKind.FILE_EXISTS:
        if target.is_file():
            return None, label
        return f"文件不存在：{condition.path}", label
    if not target.is_file():
        return f"文件不存在：{condition.path}", label
    try:
        actual = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"读取文件 {condition.path} 失败（{type(exc).__name__}）", label
    expected = condition.value or ""
    if condition.kind is AcceptanceKind.FILE_EQUALS:
        if actual == expected:
            return None, label
        return f"文件 {condition.path} 的内容与验收条件不一致", label
    if condition.kind is AcceptanceKind.FILE_CONTAINS:
        if expected in actual:
            return None, label
        return f"文件 {condition.path} 未包含验收条件要求的内容", label
    assert_never(condition.kind)


def _baseline_key(raw_path: str) -> str:
    """把条件里的相对路径规范成基线键（统一走 `task.scope.normalize_rel`）。"""
    return normalize_rel(raw_path)


def file_sha256_or_none(target: Path) -> str | None:
    """读取当前内容指纹；不可读返回 None（不伪造"已变化"的证据）。"""
    try:
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def _freshness_one(
    root: Path,
    condition: AcceptanceCondition,
    baseline: Mapping[str, str | None] | None,
) -> str:
    """按基线判断单个条件指向的文件相对基线的新旧程度。

    基线值为 `None` 表示基线时该路径不存在；非 `None` 是当时的 sha256。
    当前指纹与基线相同 → preexisting（内容未变）；不同 → updated_this_round；
    基线不存在但现在有文件 → created_this_round。不可读/越界/无基线键 → unknown。
    命令型条件不涉及文件新鲜度，一律返回 unknown。
    """
    if condition.kind is AcceptanceKind.COMMAND_EXIT_ZERO:
        return FRESHNESS_UNKNOWN
    if baseline is None:
        return FRESHNESS_UNKNOWN
    key = _baseline_key(condition.path)
    if key not in baseline:
        return FRESHNESS_UNKNOWN
    target = resolve_within(root, condition.path)
    if target is None or not target.is_file():
        return FRESHNESS_UNKNOWN
    base = baseline[key]
    current = file_sha256_or_none(target)
    if current is None:
        return FRESHNESS_UNKNOWN
    if base is None:
        return FRESHNESS_CREATED_THIS_ROUND
    if current != base:
        return FRESHNESS_UPDATED_THIS_ROUND
    return FRESHNESS_PREEXISTING


def _aggregate_freshness(values: Sequence[str]) -> str:
    """保守聚合：只要有一条指向未变化/未知文件，就不能声称"本轮生成"。"""
    if not values:
        return FRESHNESS_UNKNOWN
    if any(value == FRESHNESS_PREEXISTING for value in values):
        return FRESHNESS_PREEXISTING
    if any(value == FRESHNESS_UNKNOWN for value in values):
        return FRESHNESS_UNKNOWN
    if any(value == FRESHNESS_CREATED_THIS_ROUND for value in values):
        return FRESHNESS_CREATED_THIS_ROUND
    if all(value == FRESHNESS_UPDATED_THIS_ROUND for value in values):
        return FRESHNESS_UPDATED_THIS_ROUND
    return FRESHNESS_UNKNOWN


def evaluate_acceptance(
    acceptance: GoalAcceptance | None,
    *,
    workspace: Path | None,
    baseline_snapshot: Mapping[str, str | None] | None = None,
    require_fresh: bool = False,
    execution_evidence: Mapping[str, str] | None = None,
    allow_commands: bool = False,
    shell_sandbox: str = "off",
) -> AcceptanceOutcome:
    """逐条核验权威验收条件。

    - 没有权威条件 / 条件为空 → 不能自动判断，明确返回"等待人工确认"；
    - 缺少工作区路径 → 无法读取实际环境，按未通过处理（不能伪造 verified）；
    - 全部条件满足 → passed；任一不满足 → 汇总问题并返回未通过原因；
    - `allow_commands` 默认 False（fail-closed）：`command_exit_zero` 只有在调用方
      确认条件来自权威目标验收（`Goal.acceptance`：用户/API 设定，或经审批写入的
      `command_exit_zero`）时才传 True；否则不执行命令并判该项未通过（见模块 docstring
      的安全边界）；
    - `shell_sandbox` 默认 `off`：只有 `always`（或未知配置值）时验收命令经受限令牌
      沙箱执行，非 Windows / 沙箱初始化失败一律 fail-closed 判未通过，命令不执行；
    - 命令型条件不涉及文件新鲜度：freshness 恒为 unknown，`require_fresh` 的
      "与基线相同且无本轮证据"检查只针对文件型条件；
    - `baseline_snapshot` 默认只影响 `freshness`（历史行为兼容）。仅当显式
      `require_fresh=True`（本轮交付语义）且该路径有基线时，freshness 才真正参与
      判定：内容指纹与基线一致（未变化）且没有本轮执行证据 → 判为未通过/待核验；
    - `execution_evidence` 是 `service.execution_evidence_for` 投影出的路径→状态，
      只接受确定性工具事件，不接受模型自报。
    """
    if acceptance is None or not acceptance.conditions:
        return AcceptanceOutcome(False, "目标没有可信、可自动判断的验收条件，等待人工确认")
    if workspace is None:
        return AcceptanceOutcome(False, "缺少工作区路径，无法读取实际环境核验验收条件")

    try:
        root = Path(workspace).resolve()
    except OSError as exc:
        return AcceptanceOutcome(False, f"工作区路径不可用（{type(exc).__name__}）")

    problems: list[str] = []
    labels: list[str] = []
    freshness: list[str] = []
    evidence_by_path = execution_evidence or {}
    for condition in acceptance.conditions[:_EVIDENCE_LIMIT]:
        problem, label = _check_one(
            root, condition, allow_commands=allow_commands, shell_sandbox=shell_sandbox
        )
        labels.append(label)
        key = _baseline_key(condition.path)
        fresh = _freshness_one(root, condition, baseline_snapshot)
        is_command = condition.kind is AcceptanceKind.COMMAND_EXIT_ZERO
        freshness.append(fresh)
        if problem is not None:
            problems.append(problem)
        # 本轮交付语义：内容与基线完全相同且没有可核对的本轮执行证据 → 待核验。
        # 没有基线 / 基线没有该路径 / require_fresh=False 时保持原有"只作信息"行为。
        # 命令型条件不涉及文件新鲜度，跳过本检查。
        if (
            not is_command
            and require_fresh
            and baseline_snapshot is not None
            and key in baseline_snapshot
            and fresh == FRESHNESS_PREEXISTING
            and evidence_by_path.get(key) not in _FRESH_EXECUTION_STATES
        ):
            problems.append(
                f"交付产物 {condition.path} 与基线内容一致且无本轮执行证据，不能判为本轮生成"
            )

    evidence = tuple(labels)
    outcome_freshness = _aggregate_freshness(freshness)
    if problems:
        reason = "验收条件未满足：" + "；".join(problems)
        return AcceptanceOutcome(False, reason[:_REASON_MAX], evidence, outcome_freshness)
    return AcceptanceOutcome(
        True,
        f"通过 {len(labels)} 项权威验收条件核验",
        evidence,
        outcome_freshness,
    )


__all__ = [
    "FRESHNESS_CREATED_THIS_ROUND",
    "FRESHNESS_PREEXISTING",
    "FRESHNESS_UNKNOWN",
    "FRESHNESS_UPDATED_THIS_ROUND",
    "AcceptanceOutcome",
    "evaluate_acceptance",
    "file_sha256_or_none",
    "resolve_within",
    "shell_sandbox_of",
]
