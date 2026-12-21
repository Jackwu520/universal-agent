"""敏感特征判定：把"这一下该不该由 agent 做"从模型自觉变成 World 内的硬规则（P8）。

## 为什么判定在 World 里，而不走 Policy

`Policy.check()` 在 ToolExecutor 里、handler **之前**运行，它只看得到工具名、参数和
静态 `danger`——而手机写动作的参数是**像素坐标**。要让它知道"这一下落在支付按钮上"，
就得让执行器先替手机观察一次屏幕，那等于让 Core 认识手机 World。

所以判定放在 handler 内部、**动作发出之前**：先 `observe()`，再决定碰不碰设备。

代价是**没有"批准后继续"这条路**：命中敏感特征就是拒绝，重发同样的调用还是拒绝，
需要人做的那一步由人在手机上完成。这不是偷懒——任何让模型自己声明"我已获授权"的
通道都违反 P8，而把审批流接进 `extensions/worlds/` 会违反分层（`worlds` 不许 import
`runtime` / `session` / `product`）。

## 三条规则，作用域各不相同

| 规则 | 触发条件 | 拦谁 |
|---|---|---|
| 落点 `sensitive_target` | 动作落点节点的文字命中 `target_level` | tap |
| 整屏 `sensitive_page` | 屏上有**可点**节点命中 `page_level` | tap / input_text |
| 密码框 `sensitive_password_field` | 屏上有 `password=True` 的节点 | input_text |

**只有 tap 与 input_text 会被拦。** back / home / launch_app / swipe 是导航，
拦它们会把 agent 困在敏感页上——恰恰相反，越该让它能退出来。

## 已知边界（不是遗漏，是取舍）

- 整屏规则只看**可点**节点：把"支付宝"这类只是提到支付的标题文字算成交易入口，
  会把整屏锁死。代价是提交按钮没被标成 clickable 的界面（自绘、部分 WebView）漏拦。
- 落点规则只覆盖 `hit_test` 选中的那个节点；它没标 clickable 同样漏拦。
- 「删除账户」页上点「下一步」不在三条规则里：整屏规则只收交易类词，
  因为把「删除」放进整屏规则会让设置页的正常浏览全部被拦。

## 特征表是数据，不是代码

`sensitive_features.json` 与本模块同目录、受 git 跟踪。改表不改代码。
读不到、写坏、或整屏规则被清空时退回内置默认值：**fail-closed**，宁可多拦。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from universal_agent.world.mobile.resources.model import (
    MobileSnapshot,
    UiNode,
)

logger = logging.getLogger(__name__)

_FEATURES_PATH = Path(__file__).with_name("sensitive_features.json")

# 特征表不可用时的兜底。**必须存在**：读不到表就放行，等于把 P8 变成模型自觉。
# 与 json 里的默认值保持一致是刻意的——两处漂移时，兜底那份说了算。
_DEFAULT_PAGE_LEVEL = (
    "确认支付",
    "立即支付",
    "去支付",
    "确认付款",
    "立即付款",
    "立即购买",
    "确认下单",
    "提交订单",
    "确认转账",
    "立即转账",
    "免密支付",
    "指纹支付",
    "刷脸支付",
    "支付密码",
)
_DEFAULT_TARGET_EXTRA = ("删除", "清空", "发送", "授权", "允许", "密码")

_DEFAULT_PAGE: tuple[str, ...] = _DEFAULT_PAGE_LEVEL
_DEFAULT_TARGET: tuple[str, ...] = _DEFAULT_PAGE_LEVEL + _DEFAULT_TARGET_EXTRA


@dataclass(frozen=True, slots=True)
class SensitiveHit:
    """一次命中。`evidence` 是给日志和前端看的机器串，其余两个是给人看的。"""

    evidence: str
    feature: str
    label: str


def _clean(raw: object) -> tuple[str, ...]:
    """把 json 里的列表收成"去空、去重、保序"的元组。

    保序是刻意的：命中哪个特征会写进拒绝文案，顺序飘了文案就飘了，测试也会假红。
    """
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _features() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """返回 (整屏规则, 落点规则)。落点规则恒为整屏规则的超集。"""
    try:
        raw = json.loads(_FEATURES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("敏感特征表不可用（%s），退回内置默认值", exc)
        return _DEFAULT_PAGE, _DEFAULT_TARGET
    if not isinstance(raw, dict):
        logger.warning("敏感特征表不是对象，退回内置默认值")
        return _DEFAULT_PAGE, _DEFAULT_TARGET
    page = _clean(raw.get("page_level"))
    if not page:
        # 整屏规则被清空等于把最强的那条规则关掉，不能照办。
        logger.warning("敏感特征表的 page_level 为空，退回内置默认值")
        return _DEFAULT_PAGE, _DEFAULT_TARGET
    extra = _clean(raw.get("target_level"))
    return page, page + tuple(item for item in extra if item not in page)


def _words(node: UiNode) -> str:
    """节点上"人能读到的字"。只取 text 与 desc：resource_id / class_name 是控件身份。"""
    return f"{node.text}\n{node.desc}"


def _first_match(words: str, features: tuple[str, ...]) -> str | None:
    for feature in features:
        if feature in words:
            return feature
    return None


def _page_hit(snapshot: MobileSnapshot, page: tuple[str, ...]) -> SensitiveHit | None:
    for node in snapshot.nodes:
        if not node.clickable:
            continue
        feature = _first_match(_words(node), page)
        if feature is not None:
            return SensitiveHit("sensitive_page", feature, node.label())
    return None


def assess_action(snapshot: MobileSnapshot, target: UiNode | None) -> SensitiveHit | None:
    """tap 的判定：先看落点，再看整屏。`target` 来自 `verify.hit_test`。"""
    page, target_level = _features()
    if target is not None:
        feature = _first_match(_words(target), target_level)
        if feature is not None:
            return SensitiveHit("sensitive_target", feature, target.label())
    return _page_hit(snapshot, page)


def assess_typing(snapshot: MobileSnapshot) -> SensitiveHit | None:
    """input_text 的判定：整屏交易入口 + 密码框。

    没有"落点"这一条：快照里拿不到当前焦点控件（`dumpsys` 给的是前台窗口），
    所以只能按整屏判。密码框用 `UiNode.password` 认，不靠文字猜。
    """
    page, _ = _features()
    hit = _page_hit(snapshot, page)
    if hit is not None:
        return hit
    for node in snapshot.nodes:
        if node.password:
            return SensitiveHit("sensitive_password_field", "password", node.label())
    return None


__all__ = ["SensitiveHit", "assess_action", "assess_typing"]
