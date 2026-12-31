"""Headless backend startup invariants; no real model or user data is used."""

from __future__ import annotations

from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI

from universal_agent.config.settings import Settings
from universal_agent.interfaces.api import server


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / "state"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        task_driver=False,
    )


@pytest.mark.parametrize("force_new", [False, True])
def test_fixed_port_never_silently_falls_back(tmp_path: Path, monkeypatch, capsys, force_new):
    settings = _settings(tmp_path)
    attempts: list[int] = []

    def occupied(host, port):
        attempts.append(port)
        raise OSError("isolated occupied-port fixture")

    monkeypatch.setattr(server, "bind_local", occupied)
    assert server.run_backend(settings, port=58123, force_new=force_new) == 1
    assert attempts == [58123]
    assert "58123" in capsys.readouterr().err
    assert not server.port_file(settings.data_dir).exists()
    assert not server.control_file(settings.data_dir).exists()
    # A failed bind must also release the OS writer lock.
    with server.exclusive_writer(settings.data_dir):
        pass


def test_busy_fixed_port_rejected_with_real_loopback_socket(tmp_path: Path):
    settings = _settings(tmp_path)
    sock = server.bind_local()
    try:
        assert server.run_backend(settings, port=sock.getsockname()[1]) == 1
        assert sock.fileno() >= 0
        assert not server.control_file(settings.data_dir).exists()
    finally:
        sock.close()


def test_auto_port_may_recover_from_hint_race(tmp_path: Path, monkeypatch):
    settings = _settings(tmp_path)
    bind = server.bind_local
    attempts: list[int] = []
    observed: list[int] = []

    def raced(host, port):
        attempts.append(port)
        if port == 58124:
            raise OSError("another process took the auto-discovered hint")
        return bind(host, port)

    def run(instance, *, sockets):
        # This verifies startup wiring only; it is not a live HTTP/lifespan test.
        actual = sockets[0].getsockname()[1]
        observed.append(actual)
        assert server.read_port(settings.data_dir) == actual
        info = server.read_control(settings.data_dir)
        assert info is not None and info["port"] == actual
        with pytest.raises(server.WriterBusyError):
            server.acquire_writer_lock(settings.data_dir)
        instance.started = True

    monkeypatch.setattr(server, "preferred_port", lambda *_: 58124)
    monkeypatch.setattr(server, "bind_local", raced)
    monkeypatch.setattr("universal_agent.interfaces.api.app.create_app", lambda *a, **k: FastAPI())
    monkeypatch.setattr(uvicorn.Server, "run", run)
    assert server.run_backend(settings, port=0) == 0
    assert attempts == [58124, 0]
    assert len(observed) == 1 and observed[0] > 0
    assert not server.port_file(settings.data_dir).exists()
    assert not server.control_file(settings.data_dir).exists()


def test_failed_lifespan_cleans_discovery_and_releases_writer(tmp_path: Path, monkeypatch):
    settings = _settings(tmp_path)

    def failed(instance, *, sockets):
        assert server.read_control(settings.data_dir) is not None
        raise SystemExit(3)

    monkeypatch.setattr("universal_agent.interfaces.api.app.create_app", lambda *a, **k: FastAPI())
    monkeypatch.setattr(uvicorn.Server, "run", failed)
    assert server.run_backend(settings) == 1
    assert not server.port_file(settings.data_dir).exists()
    assert not server.control_file(settings.data_dir).exists()
    with server.exclusive_writer(settings.data_dir):
        pass


def test_second_writer_cannot_replace_control_files(tmp_path: Path, monkeypatch):
    settings = _settings(tmp_path)
    settings.data_dir.mkdir()
    marker = b"existing owner state, must not be touched"
    server.control_file(settings.data_dir).write_bytes(marker)
    monkeypatch.setattr(server, "probe_backend", lambda *a, **k: server.BackendProbe("unreachable"))
    with server.exclusive_writer(settings.data_dir):
        assert server.run_backend(settings, force_new=True) == 1
        assert server.control_file(settings.data_dir).read_bytes() == marker
    with server.exclusive_writer(settings.data_dir):
        pass
