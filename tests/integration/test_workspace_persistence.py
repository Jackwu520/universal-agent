"""工作区选择跨重启持久化。

2026-12-22 桌面版真实故障：用户在 UI 里把工作区切到项目目录，之后后端重启
（修 bug 的正常重启），工作区静默回落到配置默认——会话绑着旧工作区，每条
消息都被 WORKSPACE_MISMATCH 拒掉，附件上传成功、turn 却一次都起不来，用户
看到的是"输入图片和问题没反应"。

这里的断言钉住两件事：切换要落盘、重启（重建 Runtime）要恢复。恢复的所有
失败路径都必须静默降级，绝不能反过来让启动挂掉。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)


@pytest.fixture
def _workspaces(tmp_path: Path) -> tuple[Path, Path]:
    """A 是配置默认工作区，B 在白名单里——与 UI"能切过去"的形态一致。"""
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    return a.resolve(), b.resolve()


def _settings(a: Path, b: Path) -> Settings:
    data = a / ".ua"
    return Settings(
        workspace=a,
        workspaces=(b,),
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
    )


async def _runtime(a: Path, b: Path) -> Runtime:
    registry = LlmRegistry()
    registry.register(
        FakeLlm([]), name="fake", make_default=ModelSelection(provider="fake", model="m")
    )
    return await Runtime.create(_settings(a, b), llm=registry)


async def test_switch_persists_and_restart_restores(
    _workspaces: tuple[Path, Path],
) -> None:
    """切到 B 落盘；重建 Runtime（等价重启）后自动回到 B，而不是回落默认。"""
    a, b = _workspaces
    first = await _runtime(a, b)
    try:
        first.switch_workspace(b)
        assert first.settings.workspace == b
    finally:
        await first.close()

    state = json.loads((a / ".ua" / "workspace.json").read_text(encoding="utf-8"))
    assert Path(state["workspace"]) == b

    # 重建 = "重启"：新 Runtime 从磁盘恢复上次选择。
    second = await _runtime(a, b)
    try:
        assert second.settings.workspace == b
        assert second.execution.workspace.root == b
    finally:
        await second.close()


async def test_restart_without_state_file_falls_back(
    _workspaces: tuple[Path, Path],
) -> None:
    """没有持久化文件（多数场景与全部既有环境）：启动零行为，用配置默认。"""
    a, b = _workspaces
    runtime = await _runtime(a, b)
    try:
        assert runtime.settings.workspace == a
        assert not (a / ".ua" / "workspace.json").exists()
    finally:
        await runtime.close()


async def test_stale_state_file_never_blocks_startup(
    _workspaces: tuple[Path, Path], tmp_path: Path
) -> None:
    """状态文件指向白名单外/不存在的目录：静默跳过，绝不让启动失败。"""
    a, b = _workspaces
    state = a / ".ua" / "workspace.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"workspace": str(tmp_path / "gone")}), encoding="utf-8")
    runtime = await _runtime(a, b)
    try:
        assert runtime.settings.workspace == a
    finally:
        await runtime.close()

    # 损坏的 JSON 同样静默跳过。
    state.write_text("not json at all", encoding="utf-8")
    broken = await _runtime(a, b)
    try:
        assert broken.settings.workspace == a
    finally:
        await broken.close()
