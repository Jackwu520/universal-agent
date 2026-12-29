"""桌面端自动更新的轻量定向测试（不联网）。"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from universal_agent.interfaces.desktop import updater


@pytest.mark.parametrize(
    ("remote", "local", "expected"),
    [
        ("0.1.0.dev2", "0.1.0.dev1", True),
        ("0.1.0", "0.1.0.dev9", True),
        ("0.1.0.post1", "0.1.0", True),
        ("0.1.0.dev1", "0.1.0.dev1", False),
        ("0.0.9", "0.1.0.dev1", False),
    ],
)
def test_is_newer(remote: str, local: str, expected: bool) -> None:
    assert updater.is_newer(remote, local) is expected


def test_setup_download_url_from_releases_latest() -> None:
    manifest = {"version": "0.1.0.dev2", "setup": "UniversalAgent-0.1.0.dev2-win64-Setup.exe"}
    url = updater.setup_download_url(
        manifest,
        "https://github.com/Jackwu520/universal-agent/releases/latest/download/latest.json",
    )
    assert url == (
        "https://github.com/Jackwu520/universal-agent/releases/latest/download/"
        "UniversalAgent-0.1.0.dev2-win64-Setup.exe"
    )


def test_status_uses_cache_and_survives_network_failure(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    cache = home / "data" / "update-check.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(
        json.dumps(
            {
                "current": "0.1.0.dev1",
                "checked_at": time.time(),
                "latest": "0.1.0.dev2",
                "available": True,
                "notes": "新功能",
                "error": None,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(updater, "local_version", lambda *_: "0.1.0.dev1")
    monkeypatch.setattr(
        updater, "fetch_manifest", lambda **_: (_ for _ in ()).throw(OSError("offline"))
    )
    view = updater.status(home)
    assert view["available"] is True
    assert view["latest"] == "0.1.0.dev2"
    # 缓存未过期时不该触碰网络


def test_download_setup_checks_sha256(tmp_path: Path, monkeypatch) -> None:
    payload = b"fake-setup-binary"
    expected = hashlib.sha256(payload).hexdigest()

    class _Resp:
        def __init__(self) -> None:
            self.done = False

        def read(self, _size: int = -1) -> bytes:
            if self.done:
                return b""
            self.done = True
            return payload

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda *_a, **_k: _Resp())
    manifest = {
        "version": "0.1.0.dev2",
        "setup": "UniversalAgent-0.1.0.dev2-win64-Setup.exe",
        "sha256": expected,
        "download_url": "https://example.invalid/setup.exe",
    }
    dest = updater.download_setup(manifest, tmp_path)
    assert dest.read_bytes() == payload

    manifest["sha256"] = "0" * 64
    with pytest.raises(OSError, match="SHA-256"):
        updater.download_setup(manifest, tmp_path)
    assert not dest.exists()


def test_download_setup_falls_back_to_mirror(tmp_path: Path, monkeypatch) -> None:
    payload = b"mirror-binary"

    class _Resp:
        def __init__(self) -> None:
            self.done = False

        def read(self, _size: int = -1) -> bytes:
            if self.done:
                return b""
            self.done = True
            return payload

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    def fake_urlopen(req, *_a, **_k):
        if "primary.invalid" in req.full_url:
            raise OSError("primary down")
        return _Resp()

    monkeypatch.setattr(updater.urllib.request, "urlopen", fake_urlopen)
    manifest = {
        "version": "0.1.0.dev2",
        "setup": "UniversalAgent-0.1.0.dev2-win64-Setup.exe",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "download_url": "https://primary.invalid/setup.exe",
        "mirrors": ["https://mirror.example.cn/setup.exe"],
    }
    dest = updater.download_setup(manifest, tmp_path)
    assert dest.read_bytes() == payload
