"""Tool Runtime 测试：校验、权限、执行、超时、取消、并行闸门。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from universal_agent.bootstrap.application import build_default_tools
from universal_agent.kernel.cancel import (
    CancelCause,
    Cancelled,
    CancelToken,
)
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.execution import ToolExecution
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
    Rule,
)
from universal_agent.tool.definitions.shell import (
    _blocked_hint,
    _shell_syntax_note,
    _syntax_hint,
)
from universal_agent.tool.execution.base import ExecResult
from universal_agent.tool.execution.local import (
    LocalExecution,
    Workspace,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import (
    ToolNameError,
    ToolRegistry,
    sanitize_tool_name,
)
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)


class ScriptedApprover:
    def __init__(self, *outcomes: ApprovalOutcome) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return self._outcomes.pop(0)


def build(
    tmp_path: Path,
    *,
    mode: PermissionMode = PermissionMode.ALLOW,
    rules: tuple[Rule, ...] = (),
    approver: ScriptedApprover | None = None,
) -> tuple[ToolExecutor, LocalExecution]:
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    executor = ToolExecutor(
        registry,
        Policy(mode=mode, rules=rules),
        approver=approver,
        clock=SystemClock(),
    )
    return executor, execution


def call(name: str, **arguments: object) -> ToolCallBlock:
    return ToolCallBlock(id=f"c_{name}", name=name, arguments=dict(arguments))


def ctx(cancel: CancelToken | None = None) -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1, cancel=cancel)


async def test_unknown_tool(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    run = await executor.run(call("nope"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_NOT_FOUND
    assert run.outcome.is_error


async def test_invalid_arguments_are_reported_not_raised(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    run = await executor.run(call("read_file", wrong="x"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "path" in run.outcome.content


async def test_malformed_json_arguments(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    bad = ToolCallBlock(id="c1", name="read_file", arguments={}, arguments_error="Expecting value")
    run = await executor.run(bad, ctx())
    assert run.outcome.code == ErrorCode.TOOL_INVALID_ARGUMENTS


async def test_write_read_edit_roundtrip(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    assert (
        await executor.run(call("write_file", path="a/b.txt", content="hello\nworld"), ctx())
    ).outcome.is_error is False
    read = await executor.run(call("read_file", path="a/b.txt"), ctx())
    assert "1| hello" in read.outcome.content
    edit = await executor.run(
        call("edit_file", path="a/b.txt", old_string="world", new_string="agent"), ctx()
    )
    assert edit.outcome.is_error is False
    assert (tmp_path / "a" / "b.txt").read_text(encoding="utf-8") == "hello\nagent"


async def test_edit_requires_unique_match(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    (tmp_path / "d.txt").write_text("x x", encoding="utf-8")
    run = await executor.run(call("edit_file", path="d.txt", old_string="x", new_string="y"), ctx())
    assert run.outcome.is_error
    assert "matches 2 times" in run.outcome.content


async def test_path_escape_is_blocked(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    run = await executor.run(call("read_file", path="../../etc/passwd"), ctx())
    assert run.outcome.code == ErrorCode.EXEC_PATH_ESCAPE


async def test_readonly_mode_blocks_write(tmp_path: Path) -> None:
    executor, _ = build(tmp_path, mode=PermissionMode.READONLY)
    run = await executor.run(call("write_file", path="x.txt", content="1"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED
    assert not (tmp_path / "x.txt").exists()


async def test_approval_can_allow(tmp_path: Path) -> None:
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, mode=PermissionMode.ASK, approver=approver)
    run = await executor.run(call("write_file", path="x.txt", content="1"), ctx())
    assert run.outcome.is_error is False
    assert approver.requests[0].tool == "write_file"
    assert approver.requests[0].danger is DangerLevel.WRITE


async def test_approval_can_deny(tmp_path: Path) -> None:
    approver = ScriptedApprover(ApprovalOutcome(approved=False, note="不同意"))
    executor, _ = build(tmp_path, mode=PermissionMode.ASK, approver=approver)
    run = await executor.run(call("write_file", path="x.txt", content="1"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED
    assert "不同意" in run.outcome.content
    assert not (tmp_path / "x.txt").exists()


async def test_rule_overrides_mode(tmp_path: Path) -> None:
    rules = (Rule(tool="shell", decision=DecisionKind.DENY, note="不许跑命令"),)
    executor, _ = build(tmp_path, mode=PermissionMode.ALLOW, rules=rules)
    run = await executor.run(call("shell", command="echo hi"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED
    assert "不许跑命令" in run.outcome.content


async def test_shell_success_and_failure(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    ok = await executor.run(call("shell", command="echo hello"), ctx())
    assert "hello" in ok.outcome.content
    assert ok.outcome.is_error is False
    assert ok.outcome.value["status"] == "exited"
    bad = await executor.run(call("shell", command="exit 3"), ctx())
    assert bad.outcome.is_error is True
    assert "exit_code: 3" in bad.outcome.content


def test_syntax_hint_catches_bash_on_cmd() -> None:
    """拿真实复现出来的输出当夹具：`;` 当分隔符 → curl 把后一个词当 URL。

    这一层是描述之外的**确定性兜底**：不管模型有没有读描述，只要长成这个形状就会被纠回来。
    """
    if os.name != "nt":
        return
    result = ExecResult(
        exit_code=3,
        duration_ms=2487,
        stdout=(
            "curl: (3) URL rejected: Bad hostname\n"
            "http_code=302\n"
            "upstream connect failed: 不知道这样的主机。 (os error 11001)\n"
        ),
    )
    hint = _syntax_hint(result, "curl -sS https://www.bing.com 2>&1; echo `exit=$?`")
    assert hint, "分号跨方言的指纹必须被认出来"
    text = "\n".join(hint)
    assert "cmd.exe" in text and "%errorlevel%" in text


def test_syntax_hint_stays_quiet_when_not_our_case() -> None:
    """误报比漏报坏：会让模型去改一个本来没问题的写法。"""
    result = ExecResult(exit_code=3, duration_ms=100, stdout="URL rejected: Bad hostname")
    # 命令里没有 `;` / 反引号 → 不可能是这个原因
    assert _syntax_hint(result, "curl https://x") == []
    # 成功跑完 → 不提示
    assert _syntax_hint(ExecResult(exit_code=0, stdout="ok"), "a; b") == []
    # 失败但没有方言指纹 → 普通错误，交给模型自己判断
    assert _syntax_hint(ExecResult(exit_code=1, stderr="File not found"), "a; b") == []


def test_shell_description_warns_about_cmd_syntax() -> None:
    """工具描述必须点明"这里是 cmd，不是 bash"。

    实测教训：模型按 bash 习惯写 `curl URL; echo `exit=$?``，cmd 把 `;` 当参数分隔，
    curl 于是把 `echo` 当成第二个 URL 去解析，输出八行噪音、退出码 3。两次失败都被
    误读成"网络有问题"。描述里不说清 shell 是谁，模型就只能靠猜。
    """
    note = _shell_syntax_note()
    if os.name == "nt":
        assert "cmd.exe" in note
        assert "不要用 ;" in note
        assert "%errorlevel%" in note
    else:
        assert "/bin/sh" in note


def test_blocked_hint_flags_silent_fast_failure() -> None:
    """打包后的桌面进程被上层沙箱拒绝创建子进程时，形如"40ms、退出码 5、零输出"。

    这种失败与命令内容无关，模型却最容易把它当成普通失败然后反复换写法。这里锁住
    判据：三者同时成立才提示，且提示必须明确"不要再重试"。
    """
    hint = _blocked_hint(ExecResult(exit_code=5, duration_ms=41))
    assert hint, "静默的瞬时失败必须被识别出来"
    text = "\n".join(hint)
    assert "子进程没有被允许启动" in text
    assert "不要再换写法重试" in text


def test_blocked_hint_needs_all_three_signals() -> None:
    """任何一个信号缺失都不能下这个结论——错判会让模型不再排查真正的错误。"""
    # 有输出：那是程序自己说的话，一定读得到。
    assert _blocked_hint(ExecResult(exit_code=1, duration_ms=20, stderr="boom")) == []
    # 慢：跑了几秒才失败，是真的跑过了。
    assert _blocked_hint(ExecResult(exit_code=1, duration_ms=4_000)) == []
    # 成功。
    assert _blocked_hint(ExecResult(exit_code=0, duration_ms=20)) == []
    # 超时被杀：退出码是我们自己写的 -1，与"被环境拒绝"不是一回事。
    assert _blocked_hint(ExecResult(exit_code=-1, timed_out=True, duration_ms=20)) == []


async def test_shell_timeout_promotes_to_background(tmp_path: Path) -> None:
    """超时不再等于杀掉重跑：进程转入后台，还能回头读输出。"""
    executor, _ = build(tmp_path)
    slow = 'python -c "import time; time.sleep(30)"'
    run = await executor.run(call("shell", command=slow, timeout_s=1), ctx())
    # 没结束不是错误，是一次"还在进行"的状态。
    assert run.outcome.is_error is False
    assert run.outcome.value["status"] == "running"
    assert run.duration_ms < 5_000
    job_id = run.outcome.value["job_id"]

    # 再读一次：进程仍在跑，游标可用。
    again = await executor.run(call("shell_output", job_id=job_id), ctx())
    assert again.outcome.is_error is False
    assert again.outcome.value["status"] == "running"

    # 收尾必须真的把进程杀掉，否则测试进程退出后它还活着。
    killed = await executor.run(call("shell_kill", job_id=job_id), ctx())
    assert killed.outcome.is_error is False
    assert killed.outcome.value["was_running"] is True
    assert killed.outcome.value["status"] == "exited"


async def test_shell_output_keeps_incremental_cursor(tmp_path: Path) -> None:
    """分批产出的输出：按 offset 续读不重复、不丢。"""
    executor, _ = build(tmp_path)
    # 先睡再写，保证第一次 shell 返回时 stdout 是空的。
    script = (
        'python -c "import time,sys; time.sleep(1.5); '
        "print('first'); sys.stdout.flush(); "
        "time.sleep(1.5); print('second')\""
    )
    run = await executor.run(call("shell", command=script, timeout_s=0), ctx())
    job_id = run.outcome.value["job_id"]
    assert run.outcome.value["status"] == "running"

    await asyncio.sleep(2.0)
    first = await executor.run(call("shell_output", job_id=job_id), ctx())
    assert "first" in first.outcome.content
    assert "second" not in first.outcome.content
    cursor = first.outcome.value["next_stdout_offset"]

    await asyncio.sleep(1.5)
    second = await executor.run(call("shell_output", job_id=job_id, stdout_offset=cursor), ctx())
    # 续读只拿到新增，不重复 already-read 的部分。
    assert "second" in second.outcome.content
    assert "first" not in second.outcome.content
    assert second.outcome.value["status"] == "exited"
    await executor.run(call("shell_kill", job_id=job_id), ctx())


async def test_shell_output_unknown_job(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    run = await executor.run(call("shell_output", job_id="sh_ffffffff"), ctx())
    assert run.outcome.is_error is True
    assert run.outcome.code == ErrorCode.TOOL_NOT_FOUND


async def test_background_slots_are_bounded(tmp_path: Path) -> None:
    """槽位满时明确报错并杀掉新命令，而不是留一个读不到输出、还在烧 CPU 的进程。"""
    executor, _ = build(tmp_path)
    slow = 'python -c "import time; time.sleep(30)"'
    job_ids = [
        (await executor.run(call("shell", command=slow, timeout_s=0), ctx())).outcome.value[
            "job_id"
        ]
        for _ in range(8)
    ]
    overflow = await executor.run(call("shell", command=slow, timeout_s=0), ctx())
    assert overflow.outcome.code == ErrorCode.TOOL_BLOCKED
    for job_id in job_ids:
        await executor.run(call("shell_kill", job_id=job_id), ctx())


async def test_shell_cancel(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    token = CancelToken()
    loop = asyncio.get_running_loop()
    loop.call_later(0.3, lambda: token.cancel(CancelCause.USER))
    try:
        await executor.run(
            call("shell", command='python -c "import time; time.sleep(10)"', timeout_s=30),
            ctx(token),
        )
    except Cancelled as exc:
        assert exc.cause is CancelCause.USER
    else:  # pragma: no cover - 没被取消就是 bug
        raise AssertionError("shell was not cancelled")


@pytest.mark.parametrize("approved", [False, True])
async def test_stop_in_ask_preserves_decision_and_does_not_admit_following_tools(
    approved: bool,
) -> None:
    token = CancelToken()
    trace, decisions, admissions = [], [], []

    class Args(BaseModel):
        pass

    class Stop:
        async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
            assert request.tool == "ask"
            token.cancel(CancelCause.USER)
            return ApprovalOutcome(approved=approved)

    async def decided(_request, outcome):
        decisions.append(outcome.approved)

    async def admit(_decision, name, _args, _danger, recheck):
        assert recheck() is None
        admissions.append(name)
        return None

    def tool(name: str) -> ToolDefinition:
        async def handler(_ctx, _args):
            trace.append(name)
            return ToolOutcome(content=name)

        return ToolDefinition(name=name, description=name, args_model=Args, handler=handler)

    registry = ToolRegistry()
    registry.extend([tool(name) for name in ("first", "ask", "last")])
    policy = Policy(mode=PermissionMode.ALLOW, rules=(Rule(tool="ask", decision=DecisionKind.ASK),))
    executor = ToolExecutor(
        registry, policy, approver=Stop(), on_decided=decided, admission_finalizer=admit
    )
    runs = await executor.run_batch([call("first"), call("ask"), call("last")], ctx(token))
    assert trace == admissions == ["first"] and decisions == [approved]
    assert [r.execution for r in runs] == [
        ToolExecution.EXECUTED,
        ToolExecution.NOT_EXECUTED,
        ToolExecution.NOT_EXECUTED,
    ]
    assert runs[0].outcome.content == "first" and all(r.outcome.is_error for r in runs[1:])


@pytest.mark.parametrize("in_handler", [False, True])
async def test_batch_stop_keeps_admission_and_execution_distinct(in_handler: bool) -> None:
    token = CancelToken()
    entered, release = asyncio.Event(), asyncio.Event()
    handlers, admissions = [], []

    class Args(BaseModel):
        pass

    async def finalizer(_decision, name, _args, _danger, recheck):
        if not in_handler:
            entered.set()
            await release.wait()
        if recheck() is None:
            admissions.append(name)
        return None

    async def handler(_ctx, _args):
        handlers.append("started")
        entered.set()
        await asyncio.Event().wait()
        return ToolOutcome(content="unexpected")

    registry = ToolRegistry()
    registry.extend(
        [
            ToolDefinition(name=name, description=name, args_model=Args, handler=handler)
            for name in ("one", "two")
        ]
    )
    executor = ToolExecutor(
        registry, Policy(mode=PermissionMode.ALLOW), admission_finalizer=finalizer
    )
    batch = asyncio.create_task(executor.run_batch([call("one"), call("two")], ctx(token)))
    await asyncio.wait_for(entered.wait(), 2)
    token.cancel(CancelCause.USER)
    release.set()
    first, second = await asyncio.wait_for(batch, 2)
    assert len(handlers) == len(admissions) == int(in_handler)
    assert first.execution is (ToolExecution.PARTIAL if in_handler else ToolExecution.NOT_EXECUTED)
    assert second.execution is ToolExecution.NOT_EXECUTED and second.outcome.is_error


async def test_tool_exception_becomes_result(tmp_path: Path) -> None:
    class Args(BaseModel):
        pass

    async def boom(context: ToolContext, args: Args) -> ToolOutcome:
        raise RuntimeError("kaboom")

    registry = ToolRegistry()
    registry.register(ToolDefinition(name="boom", description="x", args_model=Args, handler=boom))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW))
    run = await executor.run(call("boom"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_FAILED
    assert "kaboom" in run.outcome.content


async def test_parallel_only_when_all_safe(tmp_path: Path) -> None:
    trace: list[str] = []

    class Args(BaseModel):
        pass

    def make(name: str, *, safe: bool) -> ToolDefinition:
        async def handler(context: ToolContext, args: Args) -> ToolOutcome:
            trace.append(f"start:{name}")
            await asyncio.sleep(0.05)
            trace.append(f"end:{name}")
            return ToolOutcome(content=name)

        return ToolDefinition(
            name=name, description="x", args_model=Args, handler=handler, concurrency_safe=safe
        )

    registry = ToolRegistry()
    registry.register(make("slow_a", safe=True))
    registry.register(make("slow_b", safe=True))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW))

    runs = await executor.run_batch([call("slow_a"), call("slow_b")], ctx())
    assert [r.outcome.content for r in runs] == ["slow_a", "slow_b"]
    # 并行：两个都 starт 之后才有 end。
    assert trace[:2] == ["start:slow_a", "start:slow_b"]

    trace.clear()
    runs = await executor.run_batch([call("slow_a"), call("slow_a")], ctx())
    assert len(runs) == 2  # 同名两次仍然各自执行


async def test_unsafe_tools_run_sequentially(tmp_path: Path) -> None:
    trace: list[str] = []

    class Args(BaseModel):
        pass

    async def handler(context: ToolContext, args: Args) -> ToolOutcome:
        trace.append("start")
        await asyncio.sleep(0.01)
        trace.append("end")
        return ToolOutcome(content="x")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(name="unsafe", description="x", args_model=Args, handler=handler)
    )
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW))
    await executor.run_batch([call("unsafe"), call("unsafe")], ctx())
    assert trace == ["start", "end", "start", "end"]


def test_tool_name_sanitization() -> None:
    assert sanitize_tool_name("fs.read_file") == "fs_read_file"
    assert sanitize_tool_name("读取 文件") == "tool"
    assert sanitize_tool_name("ok_name-1") == "ok_name-1"


def test_duplicate_registration_rejected() -> None:
    from pydantic import BaseModel

    class Args(BaseModel):
        pass

    async def handler(context: ToolContext, args: Args) -> ToolOutcome:
        return ToolOutcome(content="")

    registry = ToolRegistry()
    registry.register(ToolDefinition(name="dup", description="x", args_model=Args, handler=handler))
    try:
        registry.register(
            ToolDefinition(name="dup", description="y", args_model=Args, handler=handler)
        )
    except ToolNameError:
        pass
    else:  # pragma: no cover
        raise AssertionError("duplicate tool was accepted")


def test_schema_drops_class_docstring() -> None:
    """类 docstring 是维护者文档，不该占用请求里的 token。"""

    class Args(BaseModel):
        """为什么要这么设计：这里讲的全是给维护者看的理由。"""

        path: str = Field(description="要读的路径")

    async def handler(context: ToolContext, args: Args) -> ToolOutcome:
        return ToolOutcome(content="")

    schema = ToolDefinition(
        name="doc_test", description="读一个文件", args_model=Args, handler=handler
    ).schema()

    assert "description" not in schema.parameters
    # 字段级的说明必须保留：那才是模型判断"这个参数该填什么"的依据。
    assert schema.parameters["properties"]["path"]["description"] == "要读的路径"


def test_schema_keeps_external_parameters_verbatim() -> None:
    """MCP / Connector 自带 schema 是服务端契约，不做裁剪。"""

    class Args(BaseModel):
        pass

    async def handler(context: ToolContext, args: Args) -> ToolOutcome:
        return ToolOutcome(content="")

    external = {"type": "object", "description": "服务端自己的说明", "properties": {}}
    schema = ToolDefinition(
        name="mcp_test", description="x", args_model=Args, handler=handler, parameters=external
    ).schema()

    # 内容逐字相等（pydantic 建模型时会复制一份，不能用 `is`）
    assert schema.parameters == external


def test_builtin_tool_schemas_carry_no_root_description(tmp_path: Path) -> None:
    """回归：真实装配出来的每一个工具都不该带根 description。"""
    registry = ToolRegistry()
    registry.extend(build_default_tools(LocalExecution(workspace=Workspace(tmp_path)), jobs=None))
    offenders = [s.name for s in registry.schemas() if "description" in s.parameters]
    assert offenders == []
