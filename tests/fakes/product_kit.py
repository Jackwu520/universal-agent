"""产品层测试的共享装配（原 `e2e/test_product.py` 的 `ScriptedApprover` 等）。

`integration/test_subagent.py` 与 `e2e/test_profiles.py` 都要用这几个助手。
留在 `e2e/test_product.py` 里，单独跑 integration 桶就会 `ModuleNotFoundError`
（此前靠 pytest 先收集 e2e 再收集 integration 才碰巧可用）。
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import FakeLlm
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import (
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


def settings_for(tmp_path: Path, *, permission: PermissionMode = PermissionMode.ASK) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
    )


async def runtime_for(
    tmp_path: Path, script: list[object], *, permission: PermissionMode = PermissionMode.ASK
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings_for(tmp_path, permission=permission), llm=registry)
    return runtime, fake
