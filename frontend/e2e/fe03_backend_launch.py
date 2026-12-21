"""FE-03 隔离后端启动器：以指定隔离工作区 + 指定源码目录启动一个真实的 main 后端。

只做三件事：把 --src 放到 sys.path 最前、设置 UA_UI_DIR、按隔离工作区调用
`Settings.load(workspace=ws)` 后交给 uvicorn。**不修改后端源码、不读取用户正式
配置中的数据目录**（数据目录默认落在 ws/.ua 下）。

例：
    python frontend/e2e/fe03_backend_launch.py --ws frontend/e2e/out/fe03-run1/e2e01/ws \
        --port 57821 --ui-dir frontend/dist
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import uvicorn


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", default="E:/industry-agent/src")
    parser.add_argument("--ws", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--ui-dir", required=True)
    args = parser.parse_args()

    src = str(Path(args.src).resolve())
    # 强制优先加载被指定的（隔离/被测）后端源码，避免 .pth 里其他工作区抢先。
    if src in sys.path:
        sys.path.remove(src)
    sys.path.insert(0, src)

    ws = Path(args.ws).resolve()
    os.environ["UA_UI_DIR"] = str(Path(args.ui_dir).resolve())
    os.environ["UA_WORKSPACES"] = str(ws)

    from universal_agent.platform.configuration.config import Settings

    from universal_agent.interfaces.api.app import create_app

    settings = Settings.load(workspace=ws)
    print(
        f"[fe03-backend] src={src} ws={ws} port={args.port} "
        f"permission={settings.permission} driver={settings.task_driver} "
        f"data_dir={settings.data_dir}",
        flush=True,
    )
    uvicorn.run(create_app(settings), host="127.0.0.1", port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
