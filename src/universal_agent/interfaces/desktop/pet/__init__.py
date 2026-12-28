"""桌面桌宠：独立的透明覆盖层进程，把真实桌面/浏览器自动化动作实时演出来。

模块分工（自下而上，互不反向依赖）：

- `scene.py`：纯状态机——把会话流事件与真实操作轨迹折叠成"画面上该有什么"
  （站位、行走目标、纸笔、高亮圈、气泡、进度、可点区域）。不碰像素与 Win32，
  因此能在非 Windows CI 上直接测。
- `render.py`：把场景画成一帧 RGBA（Pillow），并把可点区域写回场景。
- `win32.py`：Win32 分层透明窗口（`UpdateLayeredWindow` + 像素级命中穿透）、
  消息泵、`Alt+空格` 全局热键与原生输入条窗口。
- `client.py`：后端 HTTP/SSE 客户端（复用 `/sessions/...` 与 `/pet/trajectory`）。
- `app.py`：装配与主循环（`python -m universal_agent.interfaces.desktop.pet`）。

为什么不用 WebView：本机 pywebview 的 WebView2 无法完成页面加载（探针验证），
而 Win32 分层窗口 + Pillow 无额外依赖，帧推送到桌面实测 ~26ms/帧。
"""
