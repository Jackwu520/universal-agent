"""共享文件落盘原语：跨域 store 的原子写入统一实现。

CLEAN-02 收敛：event/heartbeat/notification/proactive/scheduler 五个 store
原先各自维护一份语义相同的 `_atomic_write_text`（临时文件 + `os.replace` +
Windows 占用重试），现统一到 kernel 汇点。tmp 名带 pid + 线程 id，取各版本中
最强的并发安全形态；单线程下无额外成本。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path


def atomic_write_text(path: Path, text: str) -> None:
    """临时文件 + `os.replace` 原子落盘；Windows 上目标被短暂占用时有界重试。

    目标目录不存在则先创建。重试 10 次（每次间隔递增 10ms）避免杀毒/索引/
    外部读取方的瞬时读写竞争被误判为持久化失败；重试耗尽后写失败照常抛出。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.01 * (attempt + 1))
