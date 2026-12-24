"""多模型配置 HTTP API：迁移、增删改、默认/辅助选择、会话绑定。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.catalog import MODELS_FILE, ModelCatalog
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")
ENV_TEXT = (
    "UA_LLM_BASE_URL=https://gateway.test/v1\n"
    "UA_LLM_API_KEY=sk-migrated-secret-123456\n"
    "UA_LLM_MODEL=deepseek-v4.1-flash\n"
    "UA_LLM_PROVIDER=opencode-go\n"
    "UA_LLM_CONTEXT_WINDOW=64000\n"
)


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
    )


async def _runtime(settings: Settings) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("hi")]), name="fake", make_default=SELECTION)
    return await Runtime.create(settings, llm=registry)


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = _settings(tmp_path)
    (tmp_path / ".env").write_text(ENV_TEXT, encoding="utf-8")
    runtime = asyncio.run(_runtime(settings))
    app = create_app(settings, runtime=runtime)
    client = TestClient(app, client=("127.0.0.1", 50000))
    client.headers.update({"x-ua-control-token": app.state.admin_token})  # type: ignore[attr-defined]
    with client:
        yield client


def test_list_models_migrates_env_once_and_masks_key(client: TestClient, tmp_path: Path) -> None:
    body = client.get("/models").json()
    assert body["default_id"] == "default"
    assert body["aux_id"] is None
    assert len(body["models"]) == 1
    profile = body["models"][0]
    assert profile["name"] == "默认模型"
    assert profile["model"] == "deepseek-v4.1-flash"
    assert profile["provider"] == "opencode-go"
    assert profile["api_key_masked"].startswith("sk-migra")
    assert profile["is_default"] is True
    assert "sk-migrated-secret-123456" not in json.dumps(body, ensure_ascii=False)

    # 迁移落盘：models.json 存在，且之后不再重复迁移（删掉条目后不会被 .env 复活）。
    catalog_file = tmp_path / ".ua" / MODELS_FILE
    assert catalog_file.exists()
    saved = ModelCatalog.load(catalog_file)
    assert saved is not None and saved.models[0].api_key == "sk-migrated-secret-123456"


def test_create_edit_delete_model_and_secret_policy(client: TestClient) -> None:
    client.get("/models")  # 触发迁移，已有 default 一条
    created = client.post(
        "/models",
        json={
            "name": "本地 qwen",
            "provider": "openai_compat",
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen3.5:9b",
            "api_key": "sk-local-secret",
            "context_window": 32768,
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["default_id"] == "default"  # 新增不抢默认
    assert len(body["models"]) == 2
    local = next(item for item in body["models"] if item["name"] == "本地 qwen")
    assert local["is_default"] is False
    assert local["context_window"] == 32768
    assert local["api_key_masked"] == "sk-local…"
    assert "sk-local-secret" not in json.dumps(body, ensure_ascii=False)

    # 改显示名/模型名，api_key 留空 = 不改密钥（掩码不能被写回去）。
    patched = client.patch(
        f"/models/{local['id']}",
        json={"name": "本地 Qwen", "model": "qwen3.5:8b", "api_key": ""},
    )
    assert patched.status_code == 200, patched.text
    local2 = next(item for item in patched.json()["models"] if item["id"] == local["id"])
    assert local2["name"] == "本地 Qwen"
    assert local2["model"] == "qwen3.5:8b"
    assert local2["api_key_set"] is True

    # 默认模型不能直接删（409）；切默认后可以删。
    blocked = client.delete("/models/default")
    assert blocked.status_code == 409
    switched = client.put("/models/preferences", json={"default_id": local["id"]})
    assert switched.status_code == 200
    assert switched.json()["default_id"] == local["id"]
    deleted = client.delete("/models/default")
    assert deleted.status_code == 200
    assert [item["id"] for item in deleted.json()["models"]] == [local["id"]]

    # 最后一条不能删。
    assert client.delete(f"/models/{local['id']}").status_code == 400
    assert client.patch("/models/missing", json={"name": "x"}).status_code == 404
    assert client.get("/models").json()["models"][0]["name"] == "本地 Qwen"


def test_preferences_aux_and_unknown_ids(client: TestClient) -> None:
    client.get("/models")
    second = client.post(
        "/models",
        json={"name": "备用", "base_url": "https://b.test/v1", "model": "b", "api_key": "k2"},
    ).json()
    aux_id = next(item["id"] for item in second["models"] if item["name"] == "备用")

    set_aux = client.put("/models/preferences", json={"aux_id": aux_id})
    assert set_aux.status_code == 200
    assert set_aux.json()["aux_id"] == aux_id
    assert set_aux.json()["default_id"] == "default"

    clear = client.put("/models/preferences", json={"aux_id": None})
    assert clear.status_code == 200
    assert clear.json()["aux_id"] is None

    assert client.put("/models/preferences", json={"default_id": "nope"}).status_code == 404
    assert client.put("/models/preferences", json={"aux_id": "nope"}).status_code == 404


def test_session_model_binding_roundtrip(client: TestClient) -> None:
    created = client.post(
        "/models", json={"name": "备用", "base_url": "https://b.test/v1", "model": "b"}
    ).json()
    model_id = next(item["id"] for item in created["models"] if item["name"] == "备用")

    # 新建会话时可直接带上 model_id：第一轮起就绑定该档案；未知 id 拒绝。
    new_session = client.post("/sessions", json={"title": "选模型", "model_id": model_id})
    assert new_session.status_code == 200, new_session.text
    assert new_session.json()["model_id"] == model_id
    session_id = new_session.json()["session_id"]
    assert client.post("/sessions", json={"title": "坏模型", "model_id": "nope"}).status_code == 404

    bound = client.patch(f"/sessions/{session_id}/model", json={"model_id": model_id})
    assert bound.status_code == 200, bound.text
    assert bound.json()["model_id"] == model_id

    listing = client.get("/sessions").json()
    assert (
        next(item for item in listing if item["session_id"] == session_id)["model_id"] == model_id
    )

    # 回到默认模型
    reset = client.patch(f"/sessions/{session_id}/model", json={"model_id": None})
    assert reset.status_code == 200
    assert reset.json()["model_id"] is None

    assert (
        client.patch(f"/sessions/{session_id}/model", json={"model_id": "nope"}).status_code == 404
    )
    assert client.patch("/sessions/missing/model", json={"model_id": None}).status_code == 404


def test_test_model_endpoint_validates_and_reports_unreachable(client: TestClient) -> None:
    client.get("/models")
    assert client.post("/models/nope/test").status_code == 404

    # 指向必然拒绝连接的本地端口：只断言结构化结果，不依赖外网。
    created = client.post(
        "/models",
        json={"name": "打不通", "base_url": "http://127.0.0.1:9/v1", "model": "x", "timeout": 2},
    ).json()
    model_id = next(item["id"] for item in created["models"] if item["name"] == "打不通")
    result = client.post(f"/models/{model_id}/test")
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["ok"] is False
    assert body["model"] == "x"
    assert body["error"]


def test_legacy_settings_patch_updates_default_profile_when_catalog_exists(
    client: TestClient, tmp_path: Path
) -> None:
    client.get("/models")  # 迁移出 models.json
    patched = client.patch(
        "/settings", json={"model": "new-default-model", "api_key": "sk-new-key-999"}
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["model"] == "new-default-model"
    assert "sk-new-key-999" not in json.dumps(body, ensure_ascii=False)
    assert body["api_key_masked"].startswith("sk-new-k")

    catalog = ModelCatalog.load(tmp_path / ".ua" / MODELS_FILE)
    assert catalog is not None and catalog.models[0].model == "new-default-model"
    assert catalog.models[0].api_key == "sk-new-key-999"
