"""启动 Universal Agent 的 HTTP API + 前端。

用法：
    .venv/Scripts/python.exe scripts/serve_api.py [--port 8000]

安全模型是"仅本机使用"：uvicorn 只绑 127.0.0.1，不对外网监听。
环境变量：
    UA_HOME_WORLD=mqtt   启用 Home World（Virtual Home 页面的数据来源）
    UA_MQTT_HOST/PORT    broker 地址（默认 127.0.0.1:1883）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    if args.host != "127.0.0.1":
        raise SystemExit("出于安全约束，本脚本只允许绑定 127.0.0.1")

    os.environ.setdefault("UA_HOME_WORLD", "mqtt")

    import uvicorn

    from universal_agent.interfaces.api.app import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
