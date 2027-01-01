"""Single-owner credentials share the existing grant store and clock, not approval tokens."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from universal_agent.kernel.clock import FrozenClock
from universal_agent.security.service import AuthorizationService


async def test_devices_are_private_expiring_revocable_and_durable(tmp_path: Path) -> None:
    path = tmp_path / "authorization.json"
    clock = FrozenClock()
    auth = AuthorizationService(path, clock)
    desktop, first = await auth.pair_device("电脑")
    phone, second = await auth.pair_device("手机", issuer=desktop.id)
    assert first != second
    assert first not in path.read_text(encoding="utf8")
    assert second not in path.read_text(encoding="utf8")
    assert desktop.credential_digest not in str(auth.owner_devices())
    assert phone.credential_digest not in str(auth.snapshot())
    assert auth.resolve_device(first) == desktop
    assert auth.resolve_device(second) == phone
    assert auth.resolve_device("") is None
    assert await auth.revoke_device(phone.id, actor=desktop.id)
    assert auth.resolve_device(second) is None
    with pytest.raises(PermissionError):
        await auth.pair_device("不可使用已撤销设备的配对码", issuer=phone.id)
    restarted = AuthorizationService(path, clock)
    assert restarted.owner_id == auth.owner_id
    assert restarted.resolve_device(second) is None
    assert restarted.resolve_device(first) == desktop
    clock.advance(30 * 86400)
    assert restarted.resolve_device(first) is None
    assert AuthorizationService(path, clock).resolve_device(first) is None


async def test_failed_sync_does_not_publish_revocation_or_allow_more_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "authorization.json"
    service = AuthorizationService(path)
    primary, first = await service.pair_device("设备一")
    other, second = await service.pair_device("设备二")
    before = path.read_bytes()

    def fail(_fd: int) -> None:
        raise OSError("fixture sync failure")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="fixture sync failure"):
        await service.revoke_device(other.id, actor=primary.id)
    assert path.read_bytes() == before
    assert await asyncio.to_thread(lambda: list(tmp_path.glob("*.tmp.*"))) == []
    assert service.resolve_device(first) is None
    assert service.resolve_device(second) is None
    with pytest.raises(OSError):
        await service.pair_device("不能在未知状态下重新开放")


@pytest.mark.parametrize(
    "contents", ["{", "[]", '{"access":null}', json.dumps({"access": {"version": 99}})]
)
def test_unknown_access_format_never_silently_resets_owner(tmp_path: Path, contents: str) -> None:
    path = tmp_path / "authorization.json"
    path.write_text(contents, encoding="utf8")
    with pytest.raises(RuntimeError, match="授权数据不可读"):
        AuthorizationService(path)
    assert path.read_text(encoding="utf8") == contents
