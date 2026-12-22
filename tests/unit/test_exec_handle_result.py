"""ExecHandle.result() 的收尾口径：exit 5 + 双流全空 = 进程没被创建，要说明白。

2026-12-22 桌面版真实故障：后端从受限环境拉起，spawn cmd.exe 被系统拒绝，
所有 shell 一律 exit_code 5、stdout/stderr 双空、50ms 返回。没有这层诊断时，
模型把它当成命令写错，反复换命令重试，用户只看到一串失败。
"""

from __future__ import annotations

import asyncio

from universal_agent.tool.execution.handles import ExecHandle


class _FakeProc:
    """只满足 ExecHandle 构造与 wait()：stdout/stderr 给 None 走"无输出"路径。"""

    def __init__(self, exit_code: int) -> None:
        self.pid = 4321
        self.stdout = None
        self.stderr = None
        self._exit_code = exit_code

    async def wait(self) -> int:
        return self._exit_code


async def _make(exit_code: int) -> ExecHandle:
    handle = ExecHandle("dir /b .ua && type hello.txt", ".", _FakeProc(exit_code))
    await asyncio.wait_for(handle._done.wait(), timeout=2)
    return handle


async def test_exit5_with_no_output_gets_spawn_denied_diagnosis() -> None:
    result = (await _make(5)).result()
    assert result.exit_code == 5
    assert "退出码 5" in result.stderr
    assert "没有" in result.stderr and "创建" in result.stderr
    assert "请勿重试" in result.stderr


async def test_exit0_with_no_output_is_not_touched() -> None:
    # 有些命令本来就无输出正常结束（cd、setvar…），不能误报。
    result = (await _make(0)).result()
    assert result.exit_code == 0
    assert result.stderr == ""


async def test_other_exit_codes_are_not_touched() -> None:
    # exit 1 之类是真实的命令失败（cmd 对不存在的命令就给 1），不属于这层诊断。
    result = (await _make(1)).result()
    assert result.exit_code == 1
    assert result.stderr == ""
