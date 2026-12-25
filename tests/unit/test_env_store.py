"""env 存储单测：`security/env_store.py::EnvVarStore`。

覆盖：登记/列表/写值/覆盖/删除、名称与描述与值校验、重名冲突、公开视图永不
含值、持久化与重载、损坏文件报错、POSIX 文件权限 0600、时钟注入。
"""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.env_store import (
    ENV_STORE_FILE_NAME,
    MAX_DESCRIPTION_CHARS,
    MAX_NAME_CHARS,
    MAX_VALUE_CHARS,
    EnvVarError,
    EnvVarExists,
    EnvVarInvalid,
    EnvVarNotFound,
    EnvVarStore,
)


def _store(tmp_path: Path) -> EnvVarStore:
    return EnvVarStore(tmp_path, clock=FrozenClock(datetime(2026, 12, 25, 10, 0, tzinfo=UTC)))


def test_create_list_public_and_persistence(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.list_public() == []
    assert store.path == tmp_path / ENV_STORE_FILE_NAME

    created = store.create("OPENAI_API_KEY", "调用 OpenAI 兼容接口的密钥")
    assert created["name"] == "OPENAI_API_KEY"
    assert created["description"] == "调用 OpenAI 兼容接口的密钥"
    assert created["has_value"] is False
    assert created["created_at"] == "2026-12-25T10:00:00+00:00"
    assert "value" not in created

    store.create("_lower_2", "小写与数字也允许")
    listed = store.list_public()
    assert [item["name"] for item in listed] == ["OPENAI_API_KEY", "_lower_2"]
    for item in listed:
        assert "value" not in item

    # 重新加载同一份文件：记录仍在，且仍看不到值字段。
    reloaded = EnvVarStore(tmp_path)
    assert [item["name"] for item in reloaded.list_public()] == ["OPENAI_API_KEY", "_lower_2"]


def test_set_value_and_get_value_without_echo(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create("SMTP_PASSWORD", "邮箱密码")

    updated = store.set_value("SMTP_PASSWORD", "s3cr3t-value")
    assert updated["has_value"] is True
    assert "value" not in updated
    assert "s3cr3t-value" not in str(updated)
    public = store.list_public()[0]
    assert public["has_value"] is True
    assert "value" not in public

    # 值只在内部 get_value 可读，且写入文件后可重载。
    assert store.get_value("SMTP_PASSWORD") == "s3cr3t-value"
    assert EnvVarStore(tmp_path).get_value("SMTP_PASSWORD") == "s3cr3t-value"
    assert store.get_value("NO_SUCH_VAR") is None

    # 再次覆盖会保留 created_at、刷新 updated_at。
    store2 = EnvVarStore(tmp_path, clock=FrozenClock(datetime(2026, 12, 26, 8, 30, tzinfo=UTC)))
    replaced = store2.set_value("SMTP_PASSWORD", "new-secret-2")
    assert replaced["has_value"] is True
    assert replaced["created_at"] == "2026-12-25T10:00:00+00:00"
    assert replaced["updated_at"] == "2026-12-26T08:30:00+00:00"
    assert store2.get_value("SMTP_PASSWORD") == "new-secret-2"
    assert "new-secret-2" not in str(replaced)


def test_create_rejects_invalid_and_duplicate(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for bad_name in ("", "   ", "1ABC", "A-B", "A B", "a.b", "中文名", "A" * (MAX_NAME_CHARS + 1)):
        with pytest.raises(EnvVarInvalid) as excinfo:
            store.create(bad_name, "desc")
        assert excinfo.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    for bad_desc in ("", "   ", "x" * (MAX_DESCRIPTION_CHARS + 1)):
        with pytest.raises(EnvVarInvalid):
            store.create("VALID_NAME", bad_desc)

    store.create("VALID_NAME", "ok")
    with pytest.raises(EnvVarExists) as dup:
        store.create("VALID_NAME", "again")
    assert dup.value.code is ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "已存在" in dup.value.message
    # 重名失败不覆盖原记录
    assert store.list_public()[0]["description"] == "ok"


def test_set_value_validation_and_missing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(EnvVarNotFound) as missing:
        store.set_value("NOT_CREATED", "v")
    assert missing.value.code is ErrorCode.TOOL_NOT_FOUND

    store.create("NAME", "desc")
    for bad_value in ("", "x" * (MAX_VALUE_CHARS + 1)):
        with pytest.raises(EnvVarInvalid):
            store.set_value("NAME", bad_value)
    with pytest.raises(EnvVarInvalid):
        store.set_value("BAD-NAME", "v")
    # 失败不写入
    assert store.list_public()[0]["has_value"] is False


def test_delete_removes_record_and_value(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create("A_VAR", "a")
    store.create("B_VAR", "b")
    store.set_value("A_VAR", "secret")

    assert store.delete("A_VAR") is True
    assert store.get_value("A_VAR") is None
    assert [item["name"] for item in store.list_public()] == ["B_VAR"]
    assert store.delete("A_VAR") is False
    assert store.delete("MISSING") is False
    # 重载后也不残留
    assert [item["name"] for item in EnvVarStore(tmp_path).list_public()] == ["B_VAR"]
    with pytest.raises(EnvVarInvalid):
        store.delete("bad name")


@pytest.mark.skipif(os.name != "posix", reason="文件权限 0600 仅在 POSIX 上可验证")
def test_store_file_permissions_are_private(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create("KEY_A", "desc")
    mode = stat.S_IMODE(store.path.stat().st_mode)
    assert mode == 0o600

    store.set_value("KEY_A", "secret")
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    # 原子替换后不应留下临时文件
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_corrupted_store_file_surfaces_error(tmp_path: Path) -> None:
    path = tmp_path / ENV_STORE_FILE_NAME
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(EnvVarError) as excinfo:
        EnvVarStore(tmp_path)
    assert "损坏" in excinfo.value.message

    path.write_text('{"version": 1, "variables": []}', encoding="utf-8")
    with pytest.raises(EnvVarError):
        EnvVarStore(tmp_path)

    path.write_text(
        '{"version": 1, "variables": {"bad name": {"description": "d", "value": ""}}}',
        encoding="utf-8",
    )
    with pytest.raises(EnvVarError):
        EnvVarStore(tmp_path)

    path.write_text(
        '{"version": 1, "variables": {"OK": {"description": 1, "value": ""}}}',
        encoding="utf-8",
    )
    with pytest.raises(EnvVarError):
        EnvVarStore(tmp_path)
