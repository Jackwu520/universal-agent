"""真实 provider 冒烟（`pytest -m live`，默认不进 CI）。

它存在的理由不是覆盖率，而是验证**只有真实网关才会暴露**的三件事：
黏性 session header、usage 口径、SSE 分帧。Mock 测试永远测不到这些。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from universal_agent.agent.intelligence.contracts.fold import fold_chunks
from universal_agent.agent.intelligence.contracts.types import user_text
from universal_agent.agent.intelligence.routing.registry import LlmRegistry
from universal_agent.agent.intelligence.routing.retry import RetryPolicy, stream_with_retry
from universal_agent.agent.kernel.types.clock import SystemClock

pytestmark = pytest.mark.live


def load_env() -> dict[str, str]:
    env = dict(os.environ)
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.exists():
        pytest.skip(".env not found")
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env.setdefault(key.strip(), value.strip())
    return env


async def test_real_provider_streams_and_reports_usage() -> None:
    env = load_env()
    registry = LlmRegistry.from_env(env)
    spec = registry.prepare()
    request = registry.build_request(
        spec,
        [user_text("只回复两个字：收到")],
        session_id="s_live_smoke",
    )
    adapter = registry.adapter_for(spec.provider)

    chunks = [
        chunk
        async for chunk in stream_with_retry(
            lambda: adapter.stream(request),
            RetryPolicy(max_attempts=1),
        )
    ]
    folded = fold_chunks(chunks)

    assert folded.message.text.strip() != ""
    assert folded.usage is not None
    assert folded.usage.input_tokens > 0

    await registry.aclose()
    assert SystemClock().now().tzinfo is not None
