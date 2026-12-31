"""Real loopback HTTP/production assets/restart smoke with an injected fake model.

This is Windows/local M0 evidence, NOT Linux, private-network or mobile acceptance.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from universal_agent.interfaces.api import server

_ROOT = Path(__file__).resolve().parents[2]
_CHILD = r"""
import sys
from pathlib import Path
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.server import run_backend
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode
sys.path.insert(0, sys.argv[2])
from fakes.fake_llm import FakeLlm, text_stream

original = Runtime.create.__func__
async def fake_create(cls, settings, **kwargs):
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("persistent fixture reply")]), name="fake",
                      make_default=ModelSelection(provider="fake", model="m"))
    kwargs["llm"] = registry
    return await original(cls, settings, **kwargs)
Runtime.create = classmethod(fake_create)
root = Path(sys.argv[1])
data = root / "state"
settings = Settings(workspace=root, env_file=root / ".env", data_dir=data,
                    skills_dir=data / "skills", memory_file=data / "memory.jsonl",
                    permission=PermissionMode.READONLY, task_driver=False,
                    heartbeat_enabled=False, proactive_enabled=False,
                    ui_dir=Path(sys.argv[3]))
raise SystemExit(run_backend(settings, port=0))
"""


def _launch(tmp_path: Path, log):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_ROOT / "src") + os.pathsep + str(_ROOT / "tests")
    return subprocess.Popen(
        [
            sys.executable,
            "-X",
            "utf8",
            "-u",
            "-c",
            _CHILD,
            str(tmp_path),
            str(_ROOT / "tests"),
            str(_ROOT / "frontend/dist"),
        ],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _ready(proc, data: Path, client: httpx.Client) -> tuple[str, str]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"fixture backend exited before readiness ({proc.returncode})")
        info = server.read_control(data)
        if info is not None:
            url = f"http://127.0.0.1:{info['port']}"
            try:
                if client.get(url + "/healthz").status_code == 200:
                    return url, info["token"]
            except httpx.TransportError:
                pass
        time.sleep(0.05)
    raise AssertionError("fixture backend readiness timed out")


def _stop(proc, client: httpx.Client, url: str, token: str) -> None:
    if proc.poll() is None:
        try:
            result = client.post(url + "/control/stop", headers={"x-ua-control-token": token})
            assert result.status_code == 200
            proc.wait(timeout=12)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def test_real_headless_http_ui_single_writer_and_restart(tmp_path: Path):
    assert (_ROOT / "frontend/dist/index.html").is_file(), "build frontend before M0 smoke"
    data = tmp_path / "state"
    log_path = tmp_path / "backend-fixture.log"
    with log_path.open("ab") as log, httpx.Client(timeout=10, trust_env=False) as client:
        proc = _launch(tmp_path, log)
        url, token = "", ""
        try:
            url, token = _ready(proc, data, client)
            # Public navigation must load the real dist, not grant admin rights.
            home = client.get(url + "/")
            assert home.status_code == 200
            assert home.content == (_ROOT / "frontend/dist/index.html").read_bytes()
            assert "set-cookie" not in home.headers
            assert "no-store" in home.headers["cache-control"]
            for asset in (_ROOT / "frontend/dist/assets").glob("*.js"):
                asset_result = client.get(url + "/assets/" + asset.name)
                assert asset_result.status_code == 200
                assert (
                    hashlib.sha256(asset_result.content).digest()
                    == hashlib.sha256(asset.read_bytes()).digest()
                )
                break
            else:
                raise AssertionError("built JavaScript asset is missing")
            paired = client.get(url + "/api/admin/session", headers={"x-ua-control-token": token})
            assert paired.status_code == 200
            created = client.post(
                url + "/sessions", json={"title": "headless restart fixture", "personal": True}
            )
            assert created.status_code == 200
            session_id = created.json()["session_id"]
            sent = client.post(
                url + f"/sessions/{session_id}/messages", json={"text": "fixture question"}
            )
            assert sent.status_code == 200
            assert "persistent fixture reply" in sent.text
            before = client.get(url + f"/sessions/{session_id}")
            assert before.status_code == 200
            assert "fixture question" in before.text
            # A second true backend process reuses this instance, never takes ownership.
            control_hash = hashlib.sha256(server.control_file(data).read_bytes()).hexdigest()
            second = _launch(tmp_path, log)
            try:
                assert second.wait(timeout=20) == 0
            finally:
                if second.poll() is None:
                    second.kill()
                    second.wait(timeout=5)
            assert (
                hashlib.sha256(server.control_file(data).read_bytes()).hexdigest() == control_hash
            )
            assert client.get(url + "/healthz").status_code == 200
        finally:
            _stop(proc, client, url, token)
        assert proc.returncode == 0
        assert not server.control_file(data).exists()
        assert not server.port_file(data).exists()
        # Restart the same isolated data root, without replaying the model request.
        client.cookies.clear()
        restarted = _launch(tmp_path, log)
        next_url, next_token = "", ""
        try:
            next_url, next_token = _ready(restarted, data, client)
            assert (
                client.get(
                    next_url + "/api/admin/session", headers={"x-ua-control-token": next_token}
                ).status_code
                == 200
            )
            restored = client.get(next_url + f"/sessions/{session_id}")
            assert restored.status_code == 200
            assert restored.json() == before.json()
            assert restored.text.count("persistent fixture reply") == before.text.count(
                "persistent fixture reply"
            )
        finally:
            _stop(restarted, client, next_url, next_token)
        assert restarted.returncode == 0
