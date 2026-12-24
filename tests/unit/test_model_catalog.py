"""多模型档案（models.json）与多档案 registry 的单元测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from universal_agent.kernel.errors import ConfigError
from universal_agent.model.catalog import (
    MODELS_FILE,
    ModelCatalog,
    ModelProfile,
    new_model_id,
)
from universal_agent.model.registry import (
    LlmRegistry,
    probe_profile,
)

ENV = {
    "UA_LLM_BASE_URL": "https://gateway.test/v1",
    "UA_LLM_API_KEY": "sk-secret-key-1234567890",
    "UA_LLM_MODEL": "deepseek-v4.1-flash",
    "UA_LLM_PROVIDER": "opencode-go",
    "UA_LLM_MAX_TOKENS": "4096",
    "UA_LLM_CONTEXT_WINDOW": "128k",
    "UA_LLM_MAX_OUTPUT_TOKENS": "8192",
}


def _profile(pid: str, *, name: str, base_url: str, model: str, **extra: object) -> ModelProfile:
    return ModelProfile(
        id=pid,
        name=name,
        base_url=base_url,
        model=model,
        api_key="sk-key-" + pid,
        **extra,  # type: ignore[arg-type]
    )


def test_from_env_migrates_single_default_profile() -> None:
    catalog = ModelCatalog.from_env(ENV)
    assert len(catalog.models) == 1
    profile = catalog.models[0]
    assert profile.id == "default"
    assert catalog.default_id == "default"
    assert profile.provider == "opencode-go"
    assert profile.max_tokens == 4096
    assert profile.context_window == 128_000
    assert profile.max_output_tokens == 8192
    assert catalog.aux_profile() is None


def test_from_env_without_required_values_is_empty() -> None:
    assert ModelCatalog.from_env({}).models == []
    assert ModelCatalog.from_env({"UA_LLM_MODEL": "m"}).models == []


def test_public_projection_never_leaks_api_key() -> None:
    catalog = ModelCatalog.from_env(ENV)
    dumped = json.dumps(catalog.public(), ensure_ascii=False)
    assert "sk-secret-key-1234567890" not in dumped
    body = catalog.public()
    assert body["models"][0]["api_key_set"] is True
    assert body["models"][0]["api_key_masked"] == "sk-secre…"
    assert body["models"][0]["is_default"] is True
    assert body["default_id"] == "default"


def test_catalog_save_and_load_roundtrip(tmp_path: Path) -> None:
    catalog = ModelCatalog.from_env(ENV)
    path = tmp_path / MODELS_FILE
    catalog.save(path)
    assert path.exists()
    loaded = ModelCatalog.load(path)
    assert loaded is not None
    assert loaded.model_dump() == catalog.model_dump()
    # 落盘内容是完整密钥（服务端重建适配器需要），但请求响应只走 public()。
    assert "sk-secret-key-1234567890" in path.read_text(encoding="utf-8")


def test_catalog_load_missing_returns_none_and_corrupt_raises(tmp_path: Path) -> None:
    path = tmp_path / MODELS_FILE
    assert ModelCatalog.load(path) is None
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        ModelCatalog.load(path)
    path.write_text(
        json.dumps({"models": [{"id": "x", "name": "n", "model": "m"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="field error"):
        ModelCatalog.load(path)


def test_from_catalog_registers_every_profile_with_default_and_aux() -> None:
    a = _profile("m_a", name="A", base_url="https://a.test/v1", model="model-a")
    b = _profile(
        "m_b",
        name="B",
        base_url="http://127.0.0.1:11434/v1",
        model="model-b",
        context_window=32768,
        max_output_tokens=4096,
    )
    catalog = ModelCatalog(default_id="m_b", aux_id="m_a", models=[a, b])
    registry = LlmRegistry.from_catalog(catalog)

    default = registry.default_selection
    assert default.provider == "m_b"
    assert default.model == "model-b"
    assert default.capability is not None
    assert default.capability.context_window == 32768
    assert default.capability.source == "explicit"
    assert registry.provider_is_local("m_b") is True
    assert registry.provider_is_local("m_a") is False

    aux = registry.aux_selection
    assert aux.provider == "m_a"
    assert aux.model == "model-a"
    assert registry.selection_for_profile("m_a") is not None
    assert registry.selection_for_profile("missing") is None

    # 每个档案都能 prepare 出各自协议/模型的调用代，互不覆盖。
    spec_a = registry.prepare(registry.selection_for_profile("m_a"))
    assert spec_a.provider == "m_a"
    assert spec_a.params["max_tokens"] == 2048


def test_from_catalog_rejects_empty_catalog() -> None:
    with pytest.raises(ConfigError, match="no models"):
        LlmRegistry.from_catalog(ModelCatalog())


def test_new_model_id_shape() -> None:
    first, second = new_model_id(), new_model_id()
    assert first.startswith("m_") and len(first) == 10
    assert first != second


def _sse_body(text: str) -> bytes:
    events = [
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"' + text + '"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    return "".join(events).encode("utf-8")


def test_probe_profile_reports_success_and_masks_errors() -> None:
    profile = _profile("m_a", name="A", base_url="https://a.test/v1", model="model-a")

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"].startswith("Bearer sk-key-")
        return httpx.Response(
            200, content=_sse_body("pong"), headers={"content-type": "text/event-stream"}
        )

    async def run_ok() -> dict[str, object]:
        return await probe_profile(profile, transport=httpx.MockTransport(ok_handler))

    result = asyncio.run(run_ok())
    assert result["ok"] is True
    assert result["model"] == "model-a"
    assert "pong" in str(result["reply"])

    def boom_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key sk-key-m_a"}})

    async def run_err() -> dict[str, object]:
        return await probe_profile(profile, transport=httpx.MockTransport(boom_handler))

    failed = asyncio.run(run_err())
    assert failed["ok"] is False
    assert profile.api_key not in str(failed["error"])
    assert "error" in failed
