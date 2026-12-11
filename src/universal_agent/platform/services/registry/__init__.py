"""服务容器：按类型登记实例，按 scope 解析。

**当前只有测试在用**：生产装配走 `platform/bootstrap` 的一次性静态装配，
`Runtime.__init__` 直接收具体实例，不经过容器。容器留着是因为它是插件化
（`platform/plugins`）的前置：插件要拿到"我依赖的那个服务"，必须先有人登记。

`tests/test_kernel_container.py` 覆盖它；生产代码 0 引用。
"""

from __future__ import annotations
