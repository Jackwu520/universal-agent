"""Kernel：无业务语义的底座。

依赖方向：本包**不得** import 项目内其他任何包（包内部互引不算）。
它是整个依赖图的汇点，任何一条反向依赖都视为设计错误，
`tests/test_layering.py::test_kernel_depends_on_nothing` 会拦。

    types/       原语：Clock / CancelToken / ID，以及跨模块数据契约 Goal / Todo
    events/      类型化内存事件总线
    exceptions/  统一错误族（带 code，可序列化）
    contracts/   Protocol 形状的接口契约
"""

from __future__ import annotations

__all__ = ["contracts", "events", "exceptions", "types"]
