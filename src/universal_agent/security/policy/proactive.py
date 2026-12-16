"""主动认知决策引擎的显式授权登记表（安全层，确定性、可撤销）。

**为什么单独放在 security**：Proactive Engine 产生 `EXECUTE` 候选决策时，唯一能证明
"这件事用户事先授权过"的依据是触发规则/调度配置里携带的 `authorization_ref`——它
不能由事件载荷、查询结果或模型输出提供。授权是否仍然有效必须由安全层独立核实，
而不是让引擎自己猜。授权撤销后，老决策再被查到时必须判失效（`STALE`）。

这里刻意只做最小、可解释的集合登记：

- 不做角色/继承/通配符匹配（`user:*` 之类不是本阶段需求，模糊匹配会扩大授权面）；
- 不持久化到工作区文件：运行期授权由配置（`UA_PROACTIVE_AUTHORIZED_REFS`）或
  显式 API 注入；持久化授权体系属于后续任务，不在本模块静默发明；
- 授权集合只在**执行候选决策的产生与复核**时被查询；它不改变 UA-1 的权限档位、
  工具审批链路或安全策略（`Policy` 仍是工具执行的唯一审批入口）。
"""

from __future__ import annotations

import threading
from collections.abc import Iterable

_MAX_REF_LENGTH = 128


def _clean_ref(ref: str | None) -> str | None:
    if ref is None:
        return None
    text = ref.strip()
    if not text:
        return None
    if len(text) > _MAX_REF_LENGTH:
        raise ValueError(f"authorization ref too long (max {_MAX_REF_LENGTH} chars)")
    return text


class ProactiveAuthorizer:
    """Proactive 执行候选的授权引用登记表（进程内、线程安全、可撤销）。"""

    def __init__(self, authorized_refs: Iterable[str] = ()) -> None:
        self._lock = threading.RLock()
        self._refs: set[str] = set()
        for ref in authorized_refs:
            cleaned = _clean_ref(ref)
            if cleaned is not None:
                self._refs.add(cleaned)

    def grant(self, ref: str) -> bool:
        """登记一条显式授权引用；已存在返回 False（幂等）。"""
        cleaned = _clean_ref(ref)
        if cleaned is None:
            raise ValueError("authorization ref must not be blank")
        with self._lock:
            if cleaned in self._refs:
                return False
            self._refs.add(cleaned)
            return True

    def revoke(self, ref: str) -> bool:
        """撤销一条授权引用；不存在返回 False（幂等）。撤销立即对后续校验生效。"""
        cleaned = _clean_ref(ref)
        if cleaned is None:
            return False
        with self._lock:
            if cleaned not in self._refs:
                return False
            self._refs.remove(cleaned)
            return True

    def is_authorized(self, ref: str | None) -> bool:
        """判断引用当前是否有效。空值、空白、未登记一律为 False（fail-closed）。"""
        try:
            cleaned = _clean_ref(ref)
        except ValueError:
            return False
        if cleaned is None:
            return False
        with self._lock:
            return cleaned in self._refs

    @property
    def authorized_refs(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._refs))


__all__ = ["ProactiveAuthorizer"]
