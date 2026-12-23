#!/usr/bin/env bash
# Universal Agent 快捷启动脚本（Git Bash / macOS / Linux）
# 用法：./start.sh [模式] [参数...]
# 不带参数 = 启动桌面端。模式与 start.bat 完全一致。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

if [ -x "$ROOT/.venv/Scripts/python.exe" ]; then
  PY="$ROOT/.venv/Scripts/python.exe"
  PYW="$ROOT/.venv/Scripts/pythonw.exe"
elif [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
  PYW=""
else
  PY="${PYTHON:-python3}"
  PYW=""
fi
export PYTHONPATH="$ROOT/src:$ROOT${PYTHONPATH:+:$PYTHONPATH}"

MODE="${1:-desktop}"
if [ "$#" -gt 0 ]; then shift; fi

usage() {
  cat <<'EOF'
Universal Agent 快捷启动

  ./start.sh                 启动桌面端（等同于 ./start.sh desktop）
  ./start.sh web             开发联调：后端 :8000 + 前端 Vite :5173
  ./start.sh api [参数]      独立后端，默认 --port 8000
  ./start.sh chat            交互式对话（personal 配置，同 personal）
  ./start.sh personal        个人助理（profiles/personal.yaml）
  ./start.sh local           本机开发（profiles/local.yaml）
  ./start.sh headless "任务" 无头一次性任务（默认只读）
  ./start.sh build           构建前端 frontend/dist
  ./start.sh status          查看后端运行状态
  ./start.sh stop            停止后端

示例：
  ./start.sh desktop --debug
  ./start.sh api --port 9000
  ./start.sh headless "把 docs 下的 markdown 汇总成一份摘要"
  ./start.sh chat --help
EOF
}

ensure_dist() {
  [ -f "$ROOT/frontend/dist/index.html" ] && return 0
  echo "[提示] 未找到 frontend/dist，正在构建前端..."
  if ! command -v npm >/dev/null 2>&1; then
    echo "[错误] 未找到 npm，无法构建前端。" >&2
    return 1
  fi
  npm --prefix "$ROOT/frontend" run build
  [ -f "$ROOT/frontend/dist/index.html" ]
}

case "$MODE" in
  help|-h|--help)
    usage
    ;;
  desktop)
    ensure_dist
    echo "[启动] 桌面端 Universal Agent ..."
    if [ -n "$PYW" ] && [ "$#" -eq 0 ]; then
      "$PYW" -m universal_agent.interfaces.desktop.desktop >/dev/null 2>&1 &
      echo "[完成] 已拉起桌面端。停止后端：./start.sh stop"
    else
      exec "$PY" -m universal_agent.interfaces.desktop.desktop "$@"
    fi
    ;;
  web)
    if ! command -v npm >/dev/null 2>&1; then
      echo "[错误] 未找到 npm，请先安装 Node.js。" >&2
      exit 1
    fi
    echo "[启动] 后端 http://127.0.0.1:8000"
    "$PY" -m universal_agent.interfaces.api.server --port 8000 &
    BACKEND_PID=$!
    sleep 2
    echo "[启动] 前端开发服务器 http://localhost:5173"
    echo "[完成] 浏览器打开 http://localhost:5173；Ctrl+C 停止前端，后端 PID=$BACKEND_PID"
    trap 'kill "$BACKEND_PID" 2>/dev/null || true' EXIT
    npm --prefix "$ROOT/frontend" run dev
    ;;
  api)
    if [ "$#" -eq 0 ]; then set -- --port 8000; fi
    echo "[启动] 后端 API ..."
    exec "$PY" -m universal_agent.interfaces.api.server "$@"
    ;;
  chat|personal)
    exec "$PY" "$ROOT/applications/personal/main.py" "$@"
    ;;
  local)
    exec "$PY" "$ROOT/applications/local/main.py" "$@"
    ;;
  headless)
    if [ "$#" -eq 0 ]; then
      echo '[用法] ./start.sh headless "把 docs 下的 markdown 汇总成一份摘要"' >&2
      exit 2
    fi
    exec "$PY" "$ROOT/applications/headless/main.py" "$@"
    ;;
  build)
    if ! command -v npm >/dev/null 2>&1; then
      echo "[错误] 未找到 npm，请先安装 Node.js。" >&2
      exit 1
    fi
    exec npm --prefix "$ROOT/frontend" run build
    ;;
  stop)
    exec "$PY" -m universal_agent.interfaces.desktop.desktop --stop "$@"
    ;;
  status)
    exec "$PY" -m universal_agent.interfaces.desktop.desktop --status "$@"
    ;;
  *)
    echo "[错误] 未知模式: $MODE" >&2
    echo "可用模式: desktop | web | api | chat | personal | local | headless | build | status | stop | help" >&2
    exit 1
    ;;
esac
