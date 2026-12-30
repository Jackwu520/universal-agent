"""worker 侧编排上报客户端：把收尾块 POST 到本机后端的 `internal` 上报通道。

独立可导入（不启动 Runtime、不抢写者锁）：`ua orchestration report` 与测试共用。

发现规则：
- 数据目录：显式参数 > 环境变量 `UA_DATA_DIR`（宿主派发给 worker 的子进程环境）>
  `Settings.load().data_dir`；
- 后端地址：显式 `base_url` > `<data_dir>/ui-port` 记录的端口（`http://127.0.0.1:<port>`）；
- 令牌：从同一数据目录的 `orchestration.db` 读取 `report_token()`（与后端共享同一值）。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from universal_agent.agenthub.orchestration_store import OrchestrationStore


def resolve_data_dir(explicit: str | Path | None = None) -> Path:
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    env = os.environ.get("UA_DATA_DIR", "").strip()
    if env:
        return Path(env)
    from universal_agent.config.settings import Settings

    return Settings.load().data_dir


def _backend_base_url(data_dir: Path) -> str:
    try:
        port = int((data_dir / "ui-port").read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as exc:
        raise RuntimeError("找不到运行中的本机后端（数据目录缺少 ui-port）") from exc
    if not 1024 < port < 65536:
        raise RuntimeError(f"本机后端端口无效：{port}")
    return f"http://127.0.0.1:{port}"


def post_orchestration_report(
    *,
    dispatch_id: str,
    outcome: str,
    summary: str = "",
    files: Sequence[str] = (),
    data_dir: str | Path | None = None,
    base_url: str | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """向本机后端上报一次派发的收尾块；返回后端响应（settled/dispatch/task）。

    网络/HTTP 错误统一抛 `RuntimeError`（带状态码与后端 detail 摘要），供 CLI 转成
    非零退出码；成功时返回解析后的 JSON。
    """
    directory = resolve_data_dir(data_dir)
    base = base_url or _backend_base_url(directory)
    url = f"{base.rstrip('/')}/internal/orchestration/dispatches/{dispatch_id.strip()}/report"
    store = OrchestrationStore(directory)
    try:
        token = store.report_token()
    finally:
        store.close()
    payload = {
        "outcome": outcome.strip(),
        "summary": summary,
        "files": [item.strip() for item in files if item.strip()],
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "content-type": "application/json",
            "x-ua-orch-token": token,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"上报失败（HTTP {exc.code}）：{detail[:300]}") from exc
    except OSError as exc:
        raise RuntimeError(f"无法连接本机后端：{exc}") from exc
    try:
        parsed = json.loads(body)
    except ValueError:
        return {"raw": body}
    return dict(parsed) if isinstance(parsed, dict) else {"raw": parsed}


__all__ = ["post_orchestration_report", "resolve_data_dir"]
