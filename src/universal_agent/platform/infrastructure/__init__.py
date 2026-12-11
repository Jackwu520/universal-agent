"""通用技术基础设施：一切副作用与观察都在这里落地。

依赖方向：只依赖 `kernel` / `intelligence` / `security`。
它不知道是哪个工具在调用——这正是所有副作用都必须经过它的原因。

    execution/      执行环境协议（本地 / 容器 / 远端）· 路径监狱 · 可取消子进程 · 输出截断
    configuration/  Settings.load()：env + .env + 默认值
    logging/        结构化 JSON 日志
    observability/  从事件流派生指标 · 工具调用摘要
    persistence/    数据持久化   —— 预留，当前由 context/session/store.py 承担
    database/       数据库       —— 预留
    cache/          缓存         —— 预留
    messaging/      消息总线     —— 预留，当前由 kernel/events 内存总线承担
    scheduler/      定时调度     —— 预留
"""
