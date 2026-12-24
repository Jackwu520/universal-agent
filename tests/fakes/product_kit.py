"""产品层测试的共享装配（`ScriptedApprover` 等）。

`integration/test_subagent.py` 等测试需要用这几个助手；抽到 `fakes/` 共享，
各桶单独运行都能 import。
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    PermissionMode,
)

SELECTION = ModelSelection(provider="fake", model="m")


class ScriptedApprover:
    def __init__(self, approved: bool) -> None:
        self.approved = approved
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=self.approved, note="scripted")


def settings_for(
    tmp_path: Path,
    *,
    permission: PermissionMode = PermissionMode.ASK,
    shell_sandbox: str = "subagent",
) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
        shell_sandbox=shell_sandbox,
    )


async def runtime_for(
    tmp_path: Path,
    script: list[object],
    *,
    permission: PermissionMode = PermissionMode.ASK,
    shell_sandbox: str = "subagent",
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(
        settings_for(tmp_path, permission=permission, shell_sandbox=shell_sandbox), llm=registry
    )
    return runtime, fake
