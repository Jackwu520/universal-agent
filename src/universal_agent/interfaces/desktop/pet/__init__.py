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

Live2D 立绘的绑定层（方案见 `E:/ua-extras/design/live2d-pet-binding.html`，四层解耦，
纯 Python、可假时钟单测，与渲染后端无关）：

- `live2d_catalog.py`：模型资产目录（8 动作 / 44 表情 = 13 情绪脸 + 31 挂件 / 247 参数），
  由模型 `manifest.json` 生成，不要手改。
- `signals.py`：L1 事件归一——会话事件、轨迹、审批/问答、鼠标互动 → `PetSignal`。
- `director.py`：L2/L3 导演——13 状态机 + 表演编排（优先级/最短保持/冷却/递进/三档性格），
  产出 `PerformancePatch`。
- `rig.py`：L4 参数仲裁——同一参数只让最高层写，管理一次性动作的起停与参数复位；
  动作与表情都是模型自带的 Add 参数开关，不做仲裁就会互相打架或道具卡在桌上。
- `live2d_ipc.py`：L5 共享内存协议——与 `live2d_helper.exe` 的 2240 字节控制块、
  双缓冲帧映射与进程管理（结构布局见 `live2d_helper/src/ipc.h`）。
- `live2d_stage.py`：L5 舞台——把导演补丁喂给 helper、把帧转成 PIL 图像，并接住
  右键菜单的手动表演；helper 起不来时 `app.py` 自动回退静态立绘（`--no-live2d` 可强制）。

Live2D 渲染后端是独立的 C++ 程序 `live2d_helper.exe`（Cubism SDK for Native + D3D11
离屏 420×460@60fps，`live2d_helper/` 源码，`bin/` 成品；重编跑 `live2d_helper/build.bat`，
默认从桌面找 `CubismSdkForNative-5-r.6`，可用 `CUBISM_SDK_DIR` 覆盖）。模型资产在
`interfaces/desktop/assets/live2d/c_0120/`（DS鲸鱼娘 c_0120，CC BY-NC-SA 4.0，署名见同目录
`AUTHORS.md`/`NOTICE.md`/`LICENSE`）。

为什么不用 WebView：本机 pywebview 的 WebView2 无法完成页面加载（探针验证），
而 Win32 分层窗口 + Pillow 无额外依赖，帧推送到桌面实测 ~26ms/帧。
Live2D 帧源同理不走「无头 Chromium 截图」：实测 334×334 单帧截图 33.5ms（只算截图，
还没算解码与推屏），叠到覆盖层上只剩十来帧，所以按方案走 C++ 离屏渲染助手。
"""
