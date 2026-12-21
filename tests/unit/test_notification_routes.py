"""通知业务路由契约：URL 集合与固定/动态路径顺序。"""

from __future__ import annotations

from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.notification.routes import register_notification_routes


class _DummyApi:
    def __init__(self) -> None:
        self.router: object | None = None

    def include_router(self, router: object) -> None:
        self.router = router


def test_notification_routes_keep_paths_and_fixed_before_dynamic() -> None:
    """九条通知路由路径不变；固定 /notifications/config 必须在动态 /{note_id} 之前。"""
    api = _DummyApi()
    deps = ApiDeps(
        state=None,
        get_runtime=lambda: None,
        resident=None,  # type: ignore[arg-type]
        open_session=None,  # type: ignore[arg-type]
    )
    register_notification_routes(api, deps, [])
    router = api.router
    assert router is not None
    paths = [getattr(route, "path", "") for route in router.routes]  # type: ignore[attr-defined]
    expected = {
        "/notifications",
        "/notifications/stream",
        "/notifications/config",
        "/notifications/tick",
        "/notifications/channels/{name}/toggle",
        "/notifications/{note_id}/feedback",
        "/notifications/{note_id}/resend",
        "/notifications/{note_id}",
    }
    assert set(paths) == expected
    assert paths.index("/notifications/config") < paths.index("/notifications/{note_id}")
