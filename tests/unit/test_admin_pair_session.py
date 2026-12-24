"""桌面配对码回跳：默认把 companion=1 带进首页，双击桌面图标直接进角色模式。

R07 的两段式交接不变：`?pair=1` 只发一次性码，浏览器导航 `?code=...` 核销后
下发 HttpOnly 管理 cookie 并 302 回 `/`。区别只在 302 的目标地址是否附
`companion=1`——前端 `App.tsx` 以该参数为初值直接渲染人物舞台（CompanionView）。
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app

LOOPBACK = ("127.0.0.1", 50000)
TOKEN = "secret-token"


def _app(tmp_path: Path):
    data = tmp_path / ".ua"
    settings = Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        task_driver=False,
    )
    return create_app(settings, control_token=TOKEN)


def _pair_code(client: TestClient) -> str:
    resp = client.get("/api/admin/session?pair=1", headers={"X-UA-Control-Token": TOKEN})
    assert resp.status_code == 200
    return resp.json()["code"]


def test_pair_code_redirect_carries_companion_only_when_asked(tmp_path: Path) -> None:
    client = TestClient(_app(tmp_path), client=LOOPBACK)

    code = _pair_code(client)
    entered = client.get(
        f"/api/admin/session?code={code}&companion=1",
        follow_redirects=False,
    )
    assert entered.status_code == 302
    # 每次换票都带新的 ua_rev 绕开 `/` 旧缓存；companion=1 跟着回到首页。
    location = entered.headers["location"]
    assert location.startswith("/?ua_rev=")
    assert "&companion=1" in location
    assert "ua_admin=" in entered.headers.get("set-cookie", "")

    # 配对码仍然一次性：同一码第二次核销被拒。
    reused = client.get(
        f"/api/admin/session?code={code}&companion=1",
        follow_redirects=False,
    )
    assert reused.status_code == 403
    assert reused.json()["detail"]["code"] == "ADMIN_PAIR_INVALID"

    # 不带 companion（普通浏览器直连 / 桌面 --no-companion）时回跳地址保持原样。
    plain = client.get(
        f"/api/admin/session?code={_pair_code(client)}",
        follow_redirects=False,
    )
    assert plain.status_code == 302
    assert plain.headers["location"].startswith("/?ua_rev=")
    assert "companion" not in plain.headers["location"]
