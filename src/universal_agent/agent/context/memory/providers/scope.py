"""记忆的作用域：一条记忆属于谁、谁能看见它。

四类作用域，一次比一次窄：

- `global`           用户级记忆。长期语义上跨工作区，本阶段只有读语义（没有写入路径）。
- `workspace`        属于当前工作区。文件本身就是工作区边界，所以 token 里**不带路径**。
- `device:<id>`      绑在这台机器上。
- `profile:<name>`   绑在某个 Agent profile 上。

`workspace` 不嵌路径是刻意的：路径会泄露本机目录结构、工作区改名即失效、而且一旦
写进 JSONL 就必须迁移。代价是把 `UA_MEMORY_FILE` 指到工作区外面（多个工作区共享
一个文件）时，`workspace` 记录会互相可见——那是用户显式选择了共享，不是这里的 bug。

`visible` 是**每次访问都重算**的 property，不是构造时算好的快照：`MemoryScope` 的
`profile` 会在每个 turn 被覆盖（同一个 Agent 可以在两轮之间换 profile），缓存集合
会让"这一轮换了身份，下一轮还在用旧身份的记忆"变成静默的越权。
"""

from __future__ import annotations

from dataclasses import dataclass

GLOBAL_SCOPE = "global"
WORKSPACE_SCOPE = "workspace"
DEVICE_PREFIX = "device:"
PROFILE_PREFIX = "profile:"

_PREFIXED = (DEVICE_PREFIX, PROFILE_PREFIX)


def normalize_scope(raw: str) -> str:
    """把写入侧给的 scope 收窄成合法 token。

    只在**写**入口调用。读侧不校验：手工改出来的未知 scope 值要能原样留在记录上
    （丢一条记忆比多一个看不懂的 scope 严重得多），它自然不会出现在任何 `visible`
    集合里，也就永远不会被注入或检索到。
    """
    value = (raw or "").strip()
    if value in (GLOBAL_SCOPE, WORKSPACE_SCOPE):
        return value
    for prefix in _PREFIXED:
        if value.startswith(prefix):
            key = value[len(prefix) :].strip()
            if not key:
                raise ValueError(f"memory scope {raw!r} is missing its identifier")
            if any(char.isspace() for char in key):
                raise ValueError(f"memory scope {raw!r} must not contain whitespace")
            return prefix + key
    raise ValueError(f"unknown memory scope: {raw!r}")


@dataclass(slots=True)
class MemoryScope:
    """当前这一轮"我是谁"。

    刻意**可变**：`MemorySource` 在 Agent 构造期就固化了，而 `rebind_agent()` 只换
    executor/services、不换 sources。想让注入侧和工具侧在同一个 turn 里看到同一个
    profile，唯一可行的形状是"传引用、改内容"——传值的话 source 手里那个永远是
    第一轮的。

    安全性依据：一个 session 同时只跑一个 turn（`_resident` 的锁），所以覆写不会与
    同 session 的另一轮交错。若将来引入并发 turn 或独立 profile 的子代理，这里要
    换成 `ContextVar`。
    """

    device: str = "local"
    profile: str = "default"

    def __post_init__(self) -> None:
        self.device = self.device.strip() or "local"
        self.profile = self.profile.strip() or "default"

    @property
    def device_scope(self) -> str:
        return f"{DEVICE_PREFIX}{self.device}"

    @property
    def profile_scope(self) -> str:
        return f"{PROFILE_PREFIX}{self.profile}"

    @property
    def visible(self) -> frozenset[str]:
        """这一轮能读到的全部 scope。

        每次访问重算（见模块文档）：`profile` 是每轮覆写的，缓存一次就等于把身份
        钉死在第一轮。
        """
        return frozenset({GLOBAL_SCOPE, WORKSPACE_SCOPE, self.device_scope, self.profile_scope})
