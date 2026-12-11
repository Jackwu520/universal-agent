"""动作验证：把"点了之后屏幕到底变没变"翻译成 `ActionStatus` + 证据。

**为什么单独一个纯函数文件**：这是 M1 里唯一能被穷举测试的部分。
`dump.py` 负责"屏幕是什么"，这里负责"这次操作算不算成功"，
两者都不碰 adb，所以「点到空白 / 点到可点控件 / 前台变化 / 节点变化 / 已在桌面」
这些组合可以不用真机全部覆盖。真机只负责证明链路通，不负责证明每条分支对。

三条判据的来源：

- `foreground`：前台组件变了，说明**页面切换**了；
- `fingerprint`：节点集合变了，说明**同一页内容变了**（弹窗、勾选、列表刷新）；
- `hit`：点击位置落在哪个可点控件上（用**动作前**的快照算，动作后那个控件可能已经没了）。

判定原则（与 M0 的"退出码不等于正常"同源）：**没有正向证据就不说成功**。
但"没有证据"和"证据相反"必须分开说——这就是 `Verification` 存在的原因。
"""

from __future__ import annotations

import hashlib
import re
from typing import Literal

from pydantic import BaseModel

from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.mobile.resources.model import (
    ContentMovement,
    MobileSnapshot,
    UiNode,
    Verification,
)

# 内容位移阈值。**与手势最小距离是两件事**：手势 60px 管"能不能算一次滑动"，
# 位移阈值管"内容到底动没动"。混用会让"手指划了 200px、内容只动 10px"被误判成手势无效。
#
# 两层阈值，来自真机数据（SEA-AL10 / 设置页 / 容器高 1970px）：
# - 边界橡皮筋与局部重排产生 **41~71px** 的残位移（连着划会来回抵消，净位移 0）；
# - 真实滚动是 **122 / 129 / 169 / 235 / 416 / 1621px**。
# 只用一个 24px 的地板会把 41~71px 判成"滚动成功"——那是假阳性。
# 所以地板之上再加一条**相对视口**的门槛：橡皮筋是随视口缩放的，固定像素不随屏幕走。
_MIN_CONTENT_SHIFT_PX = 24
_MIN_CONTENT_SHIFT_RATIO = 0.05
# 少于两个可匹配节点就不叫"测量"：单个节点的位移可能只是它自己重排了。
_MIN_MATCHED_NODES = 2


class Verdict(BaseModel):
    """一次验证的结论。`evidence` 是给人和日志看的依据，`detail` 是给模型看的解释。"""

    status: ActionStatus
    verification: Verification
    evidence: str
    detail: str

    @property
    def ok(self) -> bool:
        return self.status is ActionStatus.SUCCEEDED


def foreground_of(snapshot: MobileSnapshot) -> str | None:
    return snapshot.foreground.component if snapshot.foreground is not None else None


def package_of(snapshot: MobileSnapshot) -> str | None:
    return snapshot.foreground.package if snapshot.foreground is not None else None


def tree_nodes(snapshot: MobileSnapshot) -> list[UiNode]:
    """只留**控件树实测**的节点，把视觉猜出来的候选剔掉。

    视觉候选的 `bounds` 是单点、`clickable` 是假设值、`text` 是小模型看图写的一句话。
    它们适合让模型知道"屏幕上大概有什么"，但**不能作为判定成败的依据**——
    拿一个猜出来的落点去证明"点了有反应/没反应"，等于把猜测当成了事实。
    """
    return [node for node in snapshot.nodes if node.source == "tree"]


def node_fingerprint(snapshot: MobileSnapshot) -> str:
    """节点集合的稳定指纹。

    取"人能看见或能点"的属性，**不含 index**：index 是过滤后的序号，
    界面多一个节点就会整体后移，用它做指纹会把"完全没变"误判成"变了"。

    ## 状态必须进指纹，这是修一个真机上的硬 bug

    只取 `(text, desc, resource_id, class_name, bounds)` 时，"点了没反应"和
    "点了选中了"在数据上完全一样——时间盘上点一下只改 `selected`，复选框只改
    `checked`，输入框只改 `focused`，这五个属性一个都不动。真机实测 32 次滑动里
    26 次被判"没动"（19 次在时间盘），48 次点击里 15 次"命中控件但界面没变"
    （11 次在时间盘）——那些点击其实都生效了。

    `enabled` 同样纳入：按钮从可用变禁用是**可见**的变化，漏掉它会让
    "点了之后按钮灰了"被判成没反应。

    ## 视觉节点必须排除，这是修第二个硬 bug

    视觉补充出来的候选节点只在 `observe` 时并进快照，**写动作后的快照里没有**
    （动作路径不调视觉）。所以只要指纹算上它们，任何一次"带视觉的 before + 原始树
    的 after"都必然得出"界面变了"——不管这次点击到底有没有生效。这不是概率问题，
    是**结构性的必错**：判定函数在最需要它说真话的那条路径上永远说"变了"。
    """
    items = sorted(
        (
            node.text,
            node.desc,
            node.resource_id,
            node.class_name,
            node.bounds or (0, 0, 0, 0),
            node.enabled,
            node.selected,
            node.checked,
            node.focused,
        )
        for node in tree_nodes(snapshot)
    )
    digest = hashlib.sha1(repr(items).encode("utf-8")).hexdigest()
    return digest[:16]


def hit_test(nodes: list[UiNode], x: int, y: int) -> UiNode | None:
    """点 (x, y) 落在哪个**可交互**节点上。

    取面积最小的那个：uiautomator 会把一个列表项和它内部的按钮都报成 clickable，
    取最外层会得到"点在了整个 RecyclerView 上"这种没用的结论。
    """
    best: UiNode | None = None
    best_area: int | None = None
    for node in nodes:
        if not node.clickable or not node.enabled or node.bounds is None:
            continue
        x1, y1, x2, y2 = node.bounds
        if not (x1 <= x <= x2 and y1 <= y <= y2):
            continue
        area = max(0, x2 - x1) * max(0, y2 - y1)
        if best_area is None or area < best_area:
            best, best_area = node, area
    return best


def _changed(before: MobileSnapshot, after: MobileSnapshot) -> tuple[bool, bool]:
    """返回 (前台变了, 节点变了)。两个都算"界面发生了变化"。"""
    return (
        foreground_of(before) != foreground_of(after),
        node_fingerprint(before) != node_fingerprint(after),
    )


def verify_tap(before: MobileSnapshot, after: MobileSnapshot, x: int, y: int) -> Verdict:
    """点击的判定。**不能只看"界面变了没有"**——要看这一点上本来有什么。"""
    fg_changed, nodes_changed = _changed(before, after)
    changed = fg_changed or nodes_changed
    hit = hit_test(before.nodes, x, y)
    # 落点是**看图猜的**，不是控件树指的。
    #
    # 这个区别决定了敢不敢说两句话："命中了控件"（不知道，图上说是就是）与
    # "控件无响应"（更不知道，可能是猜歪了几个像素）。所以猜出来的落点
    # 一律退到"界面变了/没变"这种最弱的证据上，绝不进 target_effect / no_effect 分支。
    guessed = hit is not None and hit.source == "vision"

    if hit is not None and not guessed and changed:
        what = "前台切换到 " + str(foreground_of(after)) if fg_changed else "页面内容发生变化"
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="target_effect",
            detail=f"命中可点控件「{hit.label()}」，{what}",
        )
    if hit is not None and not guessed:
        # 命中了控件却没有反应：这是**明确的**异常信号，不是"无法判断"。
        detail = (
            f"命中可点控件「{hit.label()}」，但界面没有任何变化"
            "（控件无响应，或变化是瞬时的 Toast/涟漪）。重发同样的点击不会有用"
        )
        if is_wheel(hit):
            # 真机实测：时间盘上的三个 NumberPicker 点多少次都是"没有变化"，滑动才改值。
            # 不说这句话，模型会一直点，或者以为这个控件坏了。
            detail += "。注意这是一个滚轮（NumberPicker）：点击不会改变它的值，要在它上面滑动"
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="no_effect",
            evidence="target_no_effect",
            detail=detail,
        )
    if hit is not None and guessed and not changed:
        # 图上说这里有个控件，点下去什么都没发生。**不能说"控件无响应"**：
        # 视觉给的是千分比坐标换算出来的一个点，差几像素就落在按钮外面。
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="vision_target_no_effect",
            detail=(
                f"这个位置是按图上的「{hit.label()}」推出来的（视觉落点，未经控件树核对），"
                "点下去界面没有任何变化：可能猜歪了，也可能它真的不响应点击。"
                "不要连着重发同一个坐标——先用 mobile_screenshot 看图确认它在哪，"
                "或改用 mobile_tap(text=...) 走控件树定位"
            ),
        )
    if changed:
        if hit is not None and guessed:
            return Verdict(
                status=ActionStatus.SUCCEEDED,
                verification="confirmed",
                evidence="screen_changed_after_visual_tap",
                detail=(
                    f"界面确实发生了变化（点的是图上猜的位置「{hit.label()}」）。"
                    "变化是不是被这次点击引起的**无法归因**——猜的位置不算可命名的前提"
                ),
            )
        # 点在空白处却变了：变化不能归因于某个控件（可能是列表滚动、画布类区域）。
        # 仍然算成功，但证据只到"界面变化"为止，不假装知道是谁引起的。
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="screen_changed_without_target",
            detail="该位置没有可交互控件，但界面确实发生了变化（可能是滚动或画布区域）",
        )
    # 点在空白处且没变化：只有在**树里确实有东西**时才是"可验证的 no-op"。
    #
    # 树为空时，"这一屏真的没有可点控件"与"dump 什么都没读到"在快照里长得一模一样
    # （自绘界面、WebView、正在动画、休眠空壳树都会给出空树）。这时说"点空白符合预期"
    # 是把"我不知道"包装成"我确认了"——真机上复现过：亮屏但树为空时盲点一下，
    # 屏幕毫无变化，工具报 succeeded「点空白本来就是 no-op」。
    #
    # 判空看的是**树节点**而不是 `snapshot.nodes`：视觉补充会往 `nodes` 里塞候选，
    # 而"有视觉候选"恰恰说明树当时不可用，不能让它们把空树洗成"树里有东西"。
    if not tree_nodes(before):
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="empty_tree",
            detail=(
                "这次快照里**没有任何节点**，无法判断点击是否生效：树为空可能是这一屏"
                "真的是自绘界面，也可能是 dump 没读到内容。请先用 mobile_screenshot "
                "存一张图人工确认，或重新 mobile_observe 再决定要不要重试"
            ),
        )
    # 树里有内容、这个位置确实没有可交互控件：这才是可验证的 no-op。
    return Verdict(
        status=ActionStatus.SUCCEEDED,
        verification="inert_target",
        evidence="inert_target",
        detail="该位置没有可交互控件，界面未变化与预期一致（点空白本来就是 no-op）",
    )


def verify_home(
    before: MobileSnapshot, after: MobileSnapshot, home_package: str | None
) -> Verdict:
    """回桌面：有**可命名的目标状态**，所以判定比 tap/back 强。

    只认前台切换：同一前台里节点变了（弹窗、列表刷新）不代表"回到了桌面"。
    """
    fg_changed, _ = _changed(before, after)
    after_pkg = package_of(after)
    before_pkg = package_of(before)

    if home_package is not None and after_pkg == home_package:
        # 动作前就在桌面 → "本来就满足"；动作前不在、现在在 → "到达了"。
        # 两者都是成功，但对"这次操作有没有起作用"的回答完全不同。
        if before_pkg == home_package:
            return Verdict(
                status=ActionStatus.SUCCEEDED,
                verification="already_satisfied",
                evidence="already_home",
                detail="动作前就在桌面，界面无变化符合预期",
            )
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="reached",
            evidence="home_reached",
            detail=f"前台已是桌面（{home_package}）",
        )
    if fg_changed:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="unexpected_screen",
            evidence="unexpected_screen",
            detail=f"按了 home，但前台是 {foreground_of(after)}，不是桌面",
        )
    # 实测：锁屏/熄屏时按 home，系统会把 home 吞掉，前台仍是锁屏后面那个 App。
    # 这时的"界面没有变化"说明不了 home 有没有生效，只能说看不见。
    unseen = before.unseen or after.unseen
    if unseen is not None:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="screen_not_visible",
            detail=(
                f"命令已执行，但**无法确认效果**：{unseen}——锁屏/熄屏时 home 会被系统拦下，"
                "看不到界面也判断不了有没有回到桌面。需要用户点亮屏幕并解锁后用 mobile_observe 再看"
            ),
        )
    if home_package is None:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="insufficient",
            # 关键：说"无法确认"，不说"失败"。命令确实被设备接受了。
            detail=(
                "命令已执行，但**无法确认效果**：界面没有变化，且本机拿不到桌面组件名，"
                "因此判断不了「已经在桌面」还是「home 没生效」。请用 mobile_observe 再看一次"
            ),
        )
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="insufficient",
        evidence="insufficient",
        detail=(
            "命令已执行，但**无法确认效果**：界面没有变化，而动作前的前台不是桌面。"
            "可能 home 被应用拦截，也可能界面变化在抓取时已经结束"
        ),
    )


def verify_back(
    before: MobileSnapshot, after: MobileSnapshot, home_package: str | None
) -> Verdict:
    """返回：期望"离开当前界面"，但没有一个可命名的目标，所以只能靠变化来判断。"""
    fg_changed, nodes_changed = _changed(before, after)
    before_pkg = package_of(before)

    # 前台来自 dumpsys，是独立于控件树的事实：熄屏、锁屏时照样读得到，所以先判它。
    if fg_changed:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="screen_changed",
            detail=f"已离开原界面，前台切换到 {foreground_of(after)}",
        )
    # 熄屏 / 变暗 / 锁屏时 uiautomator 给的不是应用界面，节点没变说明不了任何事——
    # 这时既不能说"返回生效了"，也不能说"没生效"。
    unseen = before.unseen or after.unseen
    if unseen is not None:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="screen_not_visible",
            detail=(
                f"命令已执行，但**无法确认效果**：{unseen}，看不到界面内容，"
                "判断不了返回有没有生效。需要用户点亮屏幕并解锁后用 mobile_observe 再看一次"
            ),
        )
    if nodes_changed:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="screen_changed",
            detail="已离开原界面，页面内容发生变化",
        )
    if home_package is not None and before_pkg == home_package:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="already_satisfied",
            evidence="already_home",
            detail="动作前就在桌面，返回本来就是 no-op，界面无变化符合预期",
        )
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="insufficient",
        evidence="insufficient",
        # 不是"返回失败"：命令被接受了，只是屏幕没给证据。
        detail=(
            "命令已执行，但**无法确认效果**：界面没有变化。可能当前已经是该应用的根界面，"
            "也可能返回被应用吞掉了。请用 mobile_observe 看当前屏幕再决定"
        ),
    )


def verify_key(before: MobileSnapshot, after: MobileSnapshot, key: str) -> Verdict:
    """back/home 之外的**通用按键**判定：只回答"这个键有没有造成可见变化"。

    为什么不能套用 `verify_back`：enter 的语义是"提交"，而提交后的界面可能**看起来
    还是同一个页面**——搜索框从"联想词列表"变成"结果列表"，前台组件没变。所以这里
    前台与节点任一变化都算有证据。

    也不能要求"必须变"：在空输入框里按 enter、在已经是根界面按 back，本来就没有
    变化。没变化只能说**无法确认**，不能说失败——命令确实被设备接受了。

    判定强度刻意比 tap 弱：tap 有"落点上本来是什么控件"这个可命名的前提，enter 没有。
    所以这里最高只给 `confirmed`（有变化），绝不给"成功"之外的解释。
    """
    unseen = before.unseen or after.unseen
    if unseen is not None:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="screen_not_visible",
            detail=(
                f"命令已送达，但**无法确认效果**：{unseen}——看不到界面就判断不了"
                f"「{key}」有没有生效。需要用户点亮屏幕并解锁后用 mobile_observe 再看"
            ),
        )

    fg_changed, nodes_changed = _changed(before, after)
    if fg_changed:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="screen_changed",
            detail=f"界面已切换，前台是 {foreground_of(after)}",
        )
    if nodes_changed:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="content_changed",
            detail=f"按下「{key}」后界面内容发生了变化",
        )
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="insufficient",
        evidence="insufficient",
        detail=(
            f"命令已执行，但**无法确认效果**：界面没有任何变化。"
            f"「{key}」可能没有生效（例如焦点不在输入框上），"
            "也可能这一屏本来就不需要变化。用 mobile_observe 看当前屏幕再决定下一步"
        ),
    )


def text_occurrences(snapshot: MobileSnapshot, needle: str) -> int:
    """目标串在快照可见文本里出现了几次。

    用**次数**而不是"有没有"：往一个已经有 `abc` 的框里再输入 `abc`，结果里
    `abc` 依然"有"，但次数从 1 变成 2。只看布尔值会把这种成功判成失败。

    只扫 `text` 与 `desc`：`resource_id` 与 `class_name` 是控件的身份，
    不是界面上的文字，把目标串拿去匹配它们会凭空制造命中。

    同样只看**树节点**：视觉候选的 `text` 是小模型看图写的一句话，不是这一屏的原文。
    拿它当"文字出现了"的证据，等于让小模型的一句话冒充输入法真的输进去了。
    """
    if not needle:
        return 0
    total = 0
    for node in tree_nodes(snapshot):
        total += node.text.count(needle)
        total += node.desc.count(needle)
    return total


def verify_text(before: MobileSnapshot, after: MobileSnapshot, text: str) -> Verdict:
    """文本输入的判定：屏幕上必须**多出**这段文字。

    `input text` 的效果落点非常具体——它只改某个输入框的 `text`，前台不动、
    大部分节点也不动。所以判据既不能是"界面变了"（软键盘弹出也会变），
    也不能是"前台变了"（几乎永远不变），只能是"这段文字出现了，而且是新增的"。
    """
    before_hits = text_occurrences(before, text)
    after_hits = text_occurrences(after, text)

    if after_hits > before_hits:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="text_appeared",
            detail=f"屏幕上出现了「{text}」（出现次数 {before_hits} → {after_hits}）",
        )

    if after.truncated:
        # 节点数超过上限被截断：目标可能正好落在没列出来的那部分里。
        # 这是"测不出"，不是"没输入"——把这两件事混为一谈正是 M1 要治的病。
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient_evidence",
            evidence="snapshot_truncated",
            detail=(
                f"界面节点超过上限被截断，**无法确认**「{text}」是否已输入。"
                "请用 mobile_observe 看完整文本，不要直接重发同样的输入"
            ),
        )

    if before_hits > 0:
        # 动作前后都能找到：文字本来就在屏幕上（是提示语、标签或上一次的输入），
        # 无法区分"这次输入进去了"与"只是页面上的同名文字"。
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="text_pre_existing",
            detail=(
                f"「{text}」在动作前后都出现在屏幕上（各 {before_hits} 次），"
                "无法区分「这次真的输入了」与「那只是页面上原有的同名文字」"
            ),
        )

    fg_changed, nodes_changed = _changed(before, after)
    if fg_changed or nodes_changed:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="screen_changed_text_missing",
            detail=(
                f"界面发生了变化，但屏幕上找不到「{text}」：可能焦点不在输入框"
                "（软键盘弹出也算界面变化），也可能应用拒收了这个输入"
            ),
        )
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="no_effect",
        evidence="no_text_no_change",
        detail=(
            f"命令已送达，但界面与文本都没有任何变化，也找不到「{text}」："
            "最可能的原因是当前没有获得焦点的输入框。请先点一下输入框再输入"
        ),
    )


def verify_open_uri(before: MobileSnapshot, after: MobileSnapshot, package: str | None) -> Verdict:
    """deep link 的判定：能解析出目标包就走 `verify_launch`，否则按前台变化判。

    为什么不能只走 `verify_launch`：`am start -d` 的输出里不总有 `cmp=...`
    （部分 ROM 不打印），而 deep link 命中的页面**可能在已经打开的目标 app 里**——
    那时前台本来就没变，"无法确认"才是诚实的结论。
    """
    if package:
        return verify_launch(before, after, package)
    before_pkg = package_of(before)
    after_pkg = package_of(after)
    if after_pkg and after_pkg != before_pkg:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="reached",
            evidence="foreground_changed",
            detail=(
                f"前台切换到了 {after_pkg}（这次没从 am 输出里解析出目标包名，"
                "按前台变化判定）"
            ),
        )
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="insufficient",
        evidence="insufficient",
        detail=(
            "命令已执行，但**无法确认**页面是否已切换：前台没有变化，也没有解析出目标包名。"
            "可能本来就在目标 app 里（deep link 只切了页），也可能被系统静默拒绝。"
            "请用 mobile_observe 看当前界面再决定"
        ),
    )


def verify_launch(before: MobileSnapshot, after: MobileSnapshot, package: str) -> Verdict:
    """启动 App 的判定：前台必须变成目标包名。

    与 `verify_home` 同构，差别只在目标从"解析出的桌面组件"变成"调用方给的包名"。
    只认**前台包名**：同一前台里节点变了（启动画面、骨架屏、加载动画）不代表 App 起来了。
    """
    after_pkg = package_of(after)
    before_pkg = package_of(before)

    if after_pkg == package:
        if before_pkg == package:
            return Verdict(
                status=ActionStatus.SUCCEEDED,
                verification="already_satisfied",
                evidence="already_foreground",
                detail=f"动作前 {package} 就已经在前台，界面无变化符合预期",
            )
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="reached",
            evidence="launch_reached",
            detail=f"前台已切换到 {package}",
        )
    fg_changed, _ = _changed(before, after)
    if fg_changed:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="unexpected_screen",
            evidence="unexpected_screen",
            detail=f"启动 {package} 之后前台是 {foreground_of(after)}，不是目标 App",
        )
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="insufficient",
        evidence="insufficient",
        detail=(
            f"命令已执行，但**无法确认** {package} 是否已启动：前台没有变化。"
            "冷启动可能还没完成，请用 mobile_observe 再看一次再决定"
        ),
    )


class Shift(BaseModel):
    """两次快照之间"同一批节点"的位移统计。`matched` 是可信度的唯一来源。"""

    matched: int = 0
    dx: int = 0
    dy: int = 0


class SwipeVerdict(Verdict):
    """滑动判定 = 结论 + **测量结果**。

    两者分开是因为它们回答不同的问题：`verdict` 说"这次划动达到目的了吗"，
    `movement` 说"我到底测到了什么"。把它们揉成一句话，就会出现
    "没动"和"测不出"被写成同一个结论——这正是本阶段要杜绝的混淆。
    """

    movement: ContentMovement


def _identity(node: UiNode) -> tuple[str, str, str]:
    """节点的跨快照身份。

    **不含 bounds**（滚动时它一定变）**也不含 index**（过滤后序号会整体后移）。
    用 `desc or class_name` 兜底：纯图标按钮往往只有 content-desc，
    而没有 desc 的容器只有类名可用——两者都比"空字符串"更能区分不同节点。
    """
    return (node.resource_id, node.text, node.desc or node.class_name)


def _median(values: list[int]) -> int:
    """上中位数：结果一定是**真实观测到的**某个位移量，不会凭空造出中间值。

    偶数个配对时取偏上的那个，而不是取平均。理由：位移是离散的整数像素，
    平均出来的 150.5 对谁都不成立；取真值至少能说"有一批节点确实移了这么多"。
    """
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _pair_point(node: UiNode) -> tuple[int, int] | None:
    """这个节点能不能参与位移配对；能则返回它的左上角坐标。

    三种"不能"都来自真机误判（`MOBILE_M1_SWIPE_AGENT_E2E_REPORT.md` §4.2）：

    - `bounds` 退化：uiautomator 给"在树上但不在屏上"的节点报 `(0,0,0,0)`，
      那是占位不是坐标，拿它做差会凭空造出上千像素的位移；
    - `scrollable`：它的 bounds 描述的是**视口**，内容滚了它不动，留在样本里
      会把中位数往 0 拖；
    - 身份全空：无 `resource_id` / `text` / `desc` 的容器彼此同名，配对得到的
      是 ±一行高的**别名**——设置页 13 行同名的 LinearLayout 就能把中位数压到反方向。
    """
    bounds = node.bounds
    if bounds is None:
        return None
    x1, y1, x2, y2 = bounds
    if x2 <= x1 or y2 <= y1:
        return None
    if node.scrollable:
        return None
    if not (node.resource_id or node.text or node.desc):
        return None
    return (x1, y1)


def content_shift(
    before: MobileSnapshot,
    after: MobileSnapshot,
    *,
    region: tuple[int, int, int, int] | None = None,
) -> Shift:
    """把前后快照里"还是同一个东西"的节点配对，求位移中位数。

    四个刻意的选择，每个都有代价，都写在注释里：

    1. **只配 `_pair_point` 放行的节点**：退化 bounds、可滚动容器、匿名容器都不参与
       （理由见 `_pair_point`）。真机上不这么过滤，8 次滑动里 4 次判定与事实相反；
    2. **用中位数不用均值**：列表顶部进来一个新行时配对会整体错位一位，
       均值会被一两个离谱值带偏，中位数不会；
    3. **同名节点数量不等就整组放弃**：两个"WLAN"一进一出时，按 y 排序配对会
       得到方向相反的两个位移，这种"证据"不如不要；
    4. **不设匹配比例门槛**：一个长列表滚了很远时，能对上的节点本来就少，
       设"必须匹配 50%"会让真实滚动反而测不出。

    `region`：只统计落在这个矩形（通常是**手势所在的滚动容器**）内部的配对。
    真机 2026-12-08 的教训：设置的应用管理页一次快滑换掉整屏行标签，列表外
    的固定部件（「应用信息」「所有应用」标签、「更多」按钮）照常配对且位移
    为 0，以 5:1 把中位数投毒成 0——界面明明滚了十几行，判定却是"没有位移"。
    固定部件在容器外，按 region 剔除后，剩下的才是承载滚动的证据。

    返回的 `matched` 决定这次测量算不算数（见 `verify_swipe` 的 `measurable`）。
    """
    before_map: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    after_map: dict[tuple[str, str, str], list[tuple[int, int]]] = {}

    def _keep(point: tuple[int, int]) -> bool:
        if region is None:
            return True
        x, y = point
        return region[0] <= x <= region[2] and region[1] <= y <= region[3]

    for node in before.nodes:
        point = _pair_point(node)
        if point is not None and _keep(point):
            before_map.setdefault(_identity(node), []).append(point)
    for node in after.nodes:
        point = _pair_point(node)
        if point is not None and _keep(point):
            after_map.setdefault(_identity(node), []).append(point)

    dxs: list[int] = []
    dys: list[int] = []
    for key, before_points in before_map.items():
        after_points = after_map.get(key)
        if after_points is None or len(after_points) != len(before_points):
            continue
        # 长度上面刚比过，strict=True 只是把这条不变式写成断言，不改变行为。
        for (bx, by), (ax, ay) in zip(
            sorted(before_points), sorted(after_points), strict=True
        ):
            dxs.append(ax - bx)
            dys.append(ay - by)

    if not dxs:
        return Shift()
    return Shift(matched=len(dxs), dx=_median(dxs), dy=_median(dys))


class ValueChange(BaseModel):
    """同一个控件、同一个位置，文字（或无障碍描述）变了。"""

    label: str
    before: str
    after: str
    # 这个控件的类名是不是 NumberPicker。是，"滑动改的是值"就是量出来的；
    # 不是，那只是按"位置没动、文字变了"推的，措辞要留有余地。
    wheel: bool = False


# "还是它"的槽位：`("id", resource_id)`，或者没有 id 时的 `("place", 类名, x1, y1, x2, y2)`。
type _ValueSlot = tuple[str | int, ...]

# 值变化的例子最多列这么多个：滚轮一次只改一两个值，列表整行滚动会改十几处。
_VALUE_EXAMPLES = 3
# 不超过这个数才算"滚轮/计数器改了值"；再多半是整批内容换了位置上的文字。
_VALUE_CHANGES_MAX = 3


def _value_slot(node: UiNode) -> _ValueSlot | None:
    """这个控件在"值"这个维度上的槽位：跨快照认出"还是它"的最小身份。

    有 `resource_id` 就用它；没有的（不少自绘滚轮、第三方控件）退到"类名 + 位置"。
    **不含文字**——文字正是要比较的东西。
    """
    if node.resource_id:
        return ("id", node.resource_id)
    bounds = node.bounds
    if bounds is None:
        return None
    x1, y1, x2, y2 = bounds
    if x2 <= x1 or y2 <= y1:
        return None
    return ("place", node.class_name, x1, y1, x2, y2)


def _value_slots(snapshot: MobileSnapshot) -> dict[_ValueSlot, list[UiNode]]:
    found: dict[_ValueSlot, list[UiNode]] = {}
    for node in tree_nodes(snapshot):
        slot = _value_slot(node)
        if slot is not None:
            found.setdefault(slot, []).append(node)
    return found


def value_changes(before: MobileSnapshot, after: MobileSnapshot) -> list[ValueChange]:
    """前后两份快照里，**同一个控件**的文字变了的地方。

    滑动验证原本只量"节点位置移了多少"，于是滚轮、计数器、开关这类控件（滑动改的是值，
    位置一动不动）全被判成"没动"。真机上最惨的一次：小时从 10 时一格一格拨到 07 时，
    连续 5 次滑动都生效，每一次都被报成"位移 0px，等于没动，不要连续重发"。

    两条纪律：

    - **槽位必须两边都唯一**。列表里十几行共用同一个 `resource_id`，按 id 认"同一个控件"
      会把这一行和那一行配对，凭空造出"值变了"。不唯一的槽位整组跳过。
    - **只认控件树节点**。看图猜出来的候选连文字都不可靠，不能拿来当证据。
    """
    before_slots = _value_slots(before)
    after_slots = _value_slots(after)
    changes: list[ValueChange] = []
    for slot, old_nodes in before_slots.items():
        new_nodes = after_slots.get(slot)
        if new_nodes is None or len(old_nodes) != 1 or len(new_nodes) != 1:
            continue
        old, new = old_nodes[0], new_nodes[0]
        if (old.text, old.desc) == (new.text, new.desc):
            continue
        # 名字取控件的身份而不是它现在的文字：文字一会儿是「07时」一会儿是「05时」，当不了名字。
        name = new.resource_id.rsplit("/", 1)[-1] or new.class_name.rsplit(".", 1)[-1]
        changes.append(
            ValueChange(
                label=name,
                before=old.text or old.desc or "（空）",
                after=new.text or new.desc or "（空）",
                wheel=is_wheel(new),
            )
        )
    return changes


def value_change_phrase(changes: list[ValueChange]) -> str:
    """把"值变了"说成一句模型能照着做的话。

    两类要说开：滚轮/计数器改了一两个值（继续滑就能继续调），和同一位置上的文字
    整批换了（内容正好滚过一行的高度，或者翻了页——位置一样，按位置比不出位移）。
    """
    shown = "；".join(f"「{c.before}」→「{c.after}」" for c in changes[:_VALUE_EXAMPLES])
    more = f" 等 {len(changes)} 处" if len(changes) > _VALUE_EXAMPLES else ""
    if len(changes) <= _VALUE_CHANGES_MAX:
        if all(change.wheel for change in changes):
            # 类名是量出来的：NumberPicker 就是滚轮，不用猜。
            kind = "这些是滚轮（NumberPicker）"
        else:
            kind = "这通常是滚轮、计数器、开关一类的控件"
        return (
            f"内容没有位移，但有 {len(changes)} 个控件的值变了（{shown}{more}）。"
            f"{kind}：滑动改的是它们的值，不是它们的位置，"
            "这一下滑动生效了。要继续调这个值，按同样的方式再滑。"
        )
    return (
        f"内容没有位移，但同一位置上有 {len(changes)} 处文字变了（{shown}{more}）："
        "内容滚过的高度正好等于行高，或者这一划翻了页，按位置比不出位移。"
        "这一下滑动生效了。"
    )


def is_wheel(node: UiNode) -> bool:
    """时间盘、日期盘这类 `NumberPicker`：它的文字是**当前值**，滑动才改，点击不变。"""
    return node.class_name.rsplit(".", 1)[-1] == "NumberPicker"


_DIGIT_RUN = re.compile(r"\d+")


def wheel_value(node: UiNode) -> str:
    """滚轮的**当前值**。文字优先；图标滚轮的值常在无障碍描述里。"""
    return node.text or node.desc or ""


def normalize_wheel_value(text: str) -> str:
    """滚轮值的**可比较**形式：去空白，数字部分去前导零，其余原样。

    "09时"和"9时"是同一个值，必须判等；"12时"和"12分"不是——**单位必须保留**，
    否则给分钟轮传「12时」会被误判成已经到位。
    """
    stripped = "".join(text.split())

    def strip_zeros(match: re.Match[str]) -> str:
        return match.group(0).lstrip("0") or "0"

    return _DIGIT_RUN.sub(strip_zeros, stripped)


def wheel_value_number(text: str) -> int | None:
    """滚轮值里的第一个整数（"03时"→3、"35分"→35）；不是数值型滚轮返回 None。

    只用来**瞄准**（离目标还差多少、该往哪边拨），不用于判定——判定只认
    `normalize_wheel_value` 的全文相等，所以"23小时59分钟后响铃"这种混排文本
    取 23 也不会造成假成功。
    """
    match = _DIGIT_RUN.search("".join(text.split()))
    return int(match.group(0)) if match else None


def same_node(snapshot: MobileSnapshot, node: UiNode) -> UiNode | None:
    """在一份新快照里找回**同一个**节点：先按（bounds, 类名），退到 resource_id。

    滚轮拨动期间页面不该变，但弹窗被误触、页签被划走都会让树重排——
    找不回来就不能假装拨成功了，必须如实失败。
    """
    for candidate in snapshot.nodes:
        if candidate.bounds is not None and candidate.bounds == node.bounds:
            if candidate.class_name == node.class_name:
                return candidate
    if node.resource_id:
        for candidate in snapshot.nodes:
            if candidate.resource_id == node.resource_id:
                return candidate
    return None


def scrollable_at(nodes: list[UiNode], x: int, y: int) -> UiNode | None:
    """起点落在哪个**可滚动**容器里。

    用"起点包含"而不是"手势包围盒相交"：触摸事件派发给按下位置的那个 view，
    用包围盒会让"整屏铺满一个 RecyclerView"变成永远为真，判断就失去意义。
    取面积最小的那个，理由与 `hit_test` 相同——列表项容器和被它包住的滚动区
    都会被报成 scrollable，取最外层得到的是"整屏都能滚"这种没用的结论。
    """
    best: UiNode | None = None
    best_area: int | None = None
    for node in nodes:
        if not node.scrollable or node.bounds is None:
            continue
        x1, y1, x2, y2 = node.bounds
        if not (x1 <= x <= x2 and y1 <= y <= y2):
            continue
        area = max(0, x2 - x1) * max(0, y2 - y1)
        if best_area is None or area < best_area:
            best, best_area = node, area
    return best


def _direction(axis: str, px: int) -> Literal["up", "down", "left", "right"]:
    if axis == "x":
        return "right" if px > 0 else "left"
    return "down" if px > 0 else "up"


def shift_phrase(axis: str, px: int) -> str:
    """把"带符号的位移"翻成一句人话。纵向时说"往上/下"，并点出列表往哪翻。"""
    if axis == "x":
        return f"内容{'右' if px > 0 else '左'}移 {abs(px)}px"
    if px < 0:
        return f"内容上移 {abs(px)}px（列表往下翻）"
    return f"内容下移 {abs(px)}px（列表往回滚）"


def _swipe_verdict(
    status: ActionStatus,
    verification: Verification,
    evidence: str,
    detail: str,
    movement: ContentMovement,
) -> SwipeVerdict:
    return SwipeVerdict(
        status=status,
        verification=verification,
        evidence=evidence,
        detail=detail,
        movement=movement,
    )


def _viewport_span(
    before: MobileSnapshot, axis: str, x: int, y: int
) -> int:
    """视口在该轴上的长度：优先用起点所在的可滚动容器，退化为整屏。"""
    container = scrollable_at(before.nodes, x, y)
    if container is not None and container.bounds is not None:
        x1, y1, x2, y2 = container.bounds
        span = (y2 - y1) if axis == "y" else (x2 - x1)
        if span > 0:
            return span
    span = (before.device.height if axis == "y" else before.device.width) or 0
    return int(span)


def verify_swipe(
    before: MobileSnapshot,
    after: MobileSnapshot,
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    stable: bool = True,
) -> SwipeVerdict:
    """滑动的判定树（M1 第二阶段）。

    与 tap 最本质的区别：**"界面变了"不能算成功**。通知栏下拉、Toast、
    页面自身刷新都会让 UI 树变化，但都不是滚动。所以要测"内容整体位移了多少"。

    方向约定（最容易写反的一处）：手指上划 → 内容**跟着**上移 → 节点 y 变小。
    位移与手势**同号**，是直接操纵的必然结果。（滚动偏移量与它符号相反，我们不测偏移量。）

    `stable=False` 表示 store 等到上限界面还没静止：此时任何位移数字都不可信，
    必须放弃结论而不是把中途快照当成最终状态。
    """
    sx, sy = start
    ex, ey = end
    finger_dx, finger_dy = ex - sx, ey - sy
    axis: Literal["x", "y"] = "x" if abs(finger_dx) > abs(finger_dy) else "y"
    finger = finger_dx if axis == "x" else finger_dy
    expected_sign = 1 if finger > 0 else -1

    container = scrollable_at(before.nodes, sx, sy)
    # 位移测量只统计滚动容器内部的配对：容器外的固定部件（页签、底部按钮）
    # 位置永远不动，快滚换屏时它们会以多压少把中位数投毒成 0（真机 2026-12-08）。
    region = container.bounds if container is not None else None
    shift = content_shift(before, after, region=region)
    raw = shift.dx if axis == "x" else shift.dy
    measurable = shift.matched >= _MIN_MATCHED_NODES
    # 位移只是滑动的一种效果。滚轮、计数器改的是值，位置纹丝不动——先把它量出来，
    # 免得"没有位移"被直接说成"没动"。
    changed_values = value_changes(before, after)
    # 阈值随视口缩放：同一块橡皮筋在小屏上是 30px，在大屏上是 70px，固定像素挡不住。
    threshold = max(
        _MIN_CONTENT_SHIFT_PX,
        round(_MIN_CONTENT_SHIFT_RATIO * _viewport_span(before, axis, sx, sy)),
    )
    big_enough = abs(raw) >= threshold
    movement = ContentMovement(
        measurable=measurable,
        # 测不出时 moved 必须是 False：把"没测成"写成"没动"正是 D1 禁止的事。
        moved=measurable and big_enough,
        axis=axis,
        px=raw,
        direction=_direction(axis, raw) if measurable and big_enough else None,
        matched=shift.matched,
        threshold_px=threshold,
    )

    fg_changed, nodes_changed = _changed(before, after)

    # ① 前台变了：这一划不是滚动，是被系统当成了返回/切页手势。
    #    必须排在位移之前——页面都换了，位移数字毫无意义。
    if fg_changed:
        return _swipe_verdict(
            ActionStatus.MISMATCH,
            "unexpected_screen",
            "unexpected_screen",
            f"滑动后前台变成了 {foreground_of(after)}：这一划被系统当成了返回/切页手势，不是滚动。"
            "可能是起点太靠近屏幕边缘，也可能是这个界面本身就用横划翻页。",
            movement,
        )

    # ② 画面还在动：位移量可能被中途截断，宁可说"测不准"。
    if not stable:
        return _swipe_verdict(
            ActionStatus.MISMATCH,
            "insufficient_evidence",
            "unstable",
            "界面在等待上限内没有静止（仍在惯性滚动），这份快照不能当作最终状态："
            f"即便测到 {abs(raw)}px 的位移也不作结论。请用 mobile_observe 再看一次当前屏幕。",
            movement,
        )

    # ③ 测得出位移：先看幅度，再看方向。
    if measurable:
        if big_enough and (1 if raw > 0 else -1) == expected_sign:
            return _swipe_verdict(
                ActionStatus.SUCCEEDED,
                "confirmed",
                "content_shift",
                f"{shift_phrase(axis, raw)}，方向与手势一致；{shift.matched} 个可匹配节点参与测量。",
                movement,
            )
        if big_enough:
            return _swipe_verdict(
                ActionStatus.MISMATCH,
                "insufficient_evidence",
                "reverse_shift",
                f"{shift_phrase(axis, raw)}，方向与手势相反：通常是滑动结束时的回弹，"
                "或页面自己在刷新。这不构成「滚动成功」的证据；如果确实要往反方向翻，请按内容当前的"
                "朝向重新发起一次滑动。",
                movement,
            )
        if changed_values:
            return _swipe_verdict(
                ActionStatus.SUCCEEDED,
                "confirmed",
                "value_changed",
                value_change_phrase(changed_values),
                movement,
            )
        return _swipe_verdict(
            ActionStatus.MISMATCH,
            "no_movement",
            "no_movement",
            f"内容测过了，没有位移，也没有任何控件的值变化：{shift.matched} 个可匹配节点，"
            f"位移 {raw}px（阈值 {threshold}px）。"
            "两种可能：① 已经到列表边界——这是正常结果；"
            "② 手势没被识别（起点不在这块内容上，或距离太短）。"
            "先看这一屏现在的样子再决定：是边界就换个方向或换一块内容，没被识别就换个起点重试。",
            movement,
        )

    # ④ 测不出：这里只能陈述"测不出"，绝不能写成"没动"。
    if nodes_changed:
        # 只改了一两个值的，"值变了"比下面的"整屏替换"说得准；整批文字都换了的，
        # 交给"整屏替换"——那是更具体的结论。
        if changed_values and len(changed_values) <= _VALUE_CHANGES_MAX:
            return _swipe_verdict(
                ActionStatus.SUCCEEDED,
                "confirmed",
                "value_changed",
                value_change_phrase(changed_values),
                movement,
            )
        # 门槛是"可配对节点不足 2 个"而不是"一个都对不上"：整屏替换时往往还剩
        # 一两个固定 chrome 配得上，只认 0 会让这次测量算作"测过、没动"。
        if shift.matched < _MIN_MATCHED_NODES and tree_nodes(before) and tree_nodes(after):
            return _swipe_verdict(
                ActionStatus.SUCCEEDED,
                "confirmed",
                "content_replaced",
                "整屏内容被替换（翻页或大跨度滚动）：前后可配对的节点不足 "
                f"{_MIN_MATCHED_NODES} 个，位移量测不出，但变化量级是「整屏」——"
                "这已经超出了普通刷新的范围。",
                movement,
            )
        return _swipe_verdict(
            ActionStatus.MISMATCH,
            "insufficient_evidence",
            "inconclusive_change",
            f"界面有变化，但既测不出整体位移、也不是整屏替换（可匹配节点 {shift.matched} 个）："
            "变化可能来自 Toast、输入法或页面自身刷新，不能算作滚动。",
            movement,
        )

    if container is None:
        # 与 `verify_tap` 同一条纪律：树为空时"没有可滚动容器"与"没读到树"是两件事。
        # 这时说"这里本来就滚不动"是把"我不知道"包装成"我确认了"。
        if not tree_nodes(before):
            return _swipe_verdict(
                ActionStatus.MISMATCH,
                "insufficient_evidence",
                "empty_tree",
                "这一屏的控件树里**没有任何节点**：可能是自绘界面/视频/正在动画，"
                "也可能是 dump 没读到内容。两种情况都测不出内容动没动，"
                "所以既不能说滚动了、也不能说滚不动。请先 mobile_observe 再看一次，"
                "或用 mobile_screenshot 存图人工确认。",
                movement,
            )
        return _swipe_verdict(
            ActionStatus.SUCCEEDED,
            "inert_target",
            "inert_target",
            f"起点 ({sx}, {sy}) 所在的区域在 UI 树里没有标记为可滚动的容器，界面也没有变化——"
            "与「这里本来就滚不动」一致。若你认为这里应该能滚（自绘列表可能不上报 scrollable），"
            "请用 mobile_observe 复核这一屏的节点。",
            movement,
        )
    # 起点在滚动容器里。此时"树没变"算不算"没动"的证据，取决于**树看不看得见
    # 容器里的内容**：滚轮的文字、列表的文字行都是树可见的——逐字节相同就是
    # 没动的直接观测；图片网格/视频/纯自绘的内容树看不见，树没变说明不了
    # 任何事，只能承认"测不出"。（region 修正之前，"没动"这个结论靠容器外
    # chrome 的 0 位移配对凑出来，是巧合不是证据。）
    cb = container.bounds
    watched = False
    if cb is not None:
        for n in before.nodes:
            b = n.bounds
            if not (n.text or n.desc) or b is None:
                continue
            if b[0] < cb[2] and b[2] > cb[0] and b[1] < cb[3] and b[3] > cb[1]:
                watched = True
                break
    if watched:
        return _swipe_verdict(
            ActionStatus.MISMATCH,
            "no_movement",
            "no_movement",
            "起点在滚动容器里，但前后两次快照的控件树完全相同：内容没有位移，"
            "也没有任何控件的值变化。两种可能：① 已经到列表边界——这是正常结果；"
            "② 手势没被识别（起点不在内容上，或距离/时长不够）。"
            "先看这一屏现在的样子再决定：是边界就换个方向，没被识别就换个起点重试。",
            movement,
        )
    return _swipe_verdict(
        ActionStatus.MISMATCH,
        "insufficient_evidence",
        "insufficient_evidence",
        f"**无法测量**：本次快照里只有 {shift.matched} 个可匹配节点，至少要 {_MIN_MATCHED_NODES} 个才能测出位移，"
        "所以判断不了内容有没有移动。注意这不是「没动」，是「测不出」——命令确实送达了。"
        "常见于图片网格、视频、纯自绘界面。用 mobile_screenshot 存一张图人工确认，"
        "或换到一个有文字的列表上再试。",
        movement,
    )


def field_text(snapshot: MobileSnapshot) -> str:
    """这一屏所有输入框里的文字拼起来。

    只看 `EditText`：清空动作只改输入框的内容，而页面上的标题、提示语不会因为
    清空而变化，把它们算进来会把"什么都没变"和"清空了"混成一谈。

    **注意**：空着的 EditText 可能把提示语（hint）当 `text` 读出来——MIUI 的设置搜索页
    空着时读到的是「搜索…」而不是空串（手机知识库 C6）。所以这里拿到的不一定是
    "用户输入的内容"，判空时见 `verify_cleared` 的处理。
    """
    return "".join(
        node.text for node in snapshot.nodes if node.class_name.endswith("EditText")
    )


def verify_cleared(before: MobileSnapshot, after: MobileSnapshot) -> Verdict:
    """清空输入框的判定：输入框里的文字必须**真的变少**。

    与 `verify_text` 同构但方向相反，所以判据是字数而不是出现次数。
    只清掉一部分（光标不在末尾时 `deleteSurroundingText` 的常见结果）算"测不准"，
    不算成功——模型需要知道还得再清一次，而不是以为干净了。

    三种"变短"要分开：剩下的文字是原内容的**开头** → 只删了一部分；剩下的文字与原内容
    **无关** → 那是输入框的提示语（占位符），原来的内容已经清空；前台变了 → 已经不是
    同一个输入框，不下结论。
    """
    before_text, after_text = field_text(before), field_text(after)

    if not before_text:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="field_already_empty",
            detail="动作前这一屏的输入框里就没有文字，没有东西可清（或者焦点不在输入框上）",
        )
    if after.truncated:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient_evidence",
            evidence="snapshot_truncated",
            detail=(
                "界面节点超过上限被截断，**无法确认**输入框是否清空。"
                "请用 mobile_observe 看完整文本，不要直接重发"
            ),
        )
    if foreground_of(before) != foreground_of(after):
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="unexpected_screen",
            detail=(
                f"动作之后前台变成了 {foreground_of(after)}：已经不是原来那个输入框，"
                "无法确认清空有没有生效。请用 mobile_observe 看当前屏幕"
            ),
        )
    if not after_text:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="field_emptied",
            detail=f"输入框里的文字已清空（原 {len(before_text)} 字 → 0 字）",
        )
    if after_text == before_text:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="no_effect",
            evidence="field_unchanged",
            detail=(
                f"命令已送达，但输入框里的文字没有变化（仍是 {len(before_text)} 字）。"
                "两种可能，**先看是不是第一种**："
                "① 这段字是提示语（如「搜索…」「请输入」）或上一页留下的虚影——"
                "它本来就不是用户输入的内容，清不掉也不用清，**别再清第二次**，"
                "要换成别的字直接用 mobile_set_text 一步做完；"
                "② 它确实是用户输入的内容，只是当前没有焦点或命令没被输入法接收——"
                "先点一下输入框再试"
            ),
        )
    if before_text.startswith(after_text):
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="field_partially_cleared",
            detail=(
                f"输入框里的文字从 {len(before_text)} 字变成 {len(after_text)} 字，"
                "而且剩下的正是原文开头——只清掉了一部分：多半是光标不在末尾。"
                "请先点一下输入框末尾再清一次"
            ),
        )
    # 剩下的文字不是原内容的一部分：那是输入框自带的提示语（占位符），不是没清干净。
    return Verdict(
        status=ActionStatus.SUCCEEDED,
        verification="confirmed",
        evidence="field_shows_hint",
        detail=(
            f"输入框里的文字从「{before_text}」变成「{after_text}」："
            f"剩下的「{after_text}」不是原内容的一部分，判断为输入框的提示语（占位符，"
            "如「搜索…」），原内容已清空"
        ),
    )


def _field_nodes(snapshot: MobileSnapshot) -> list[UiNode]:
    """这一屏的输入框节点（`EditText`）。

    与 `field_text` 的差别是保留**每个框各自的内容**：一屏有两个输入框时
    （账号 + 密码、出发地 + 目的地），把它们的文字拼起来跟目标文本比较毫无意义。
    """
    return [node for node in snapshot.nodes if node.class_name.endswith("EditText")]


def verify_set_text(before: MobileSnapshot, after: MobileSnapshot, text: str) -> Verdict:
    """「替换式输入」的判定：输入框里现在是不是**就是**这段文字。

    与 `verify_text`（追加式，看出现次数有没有变多）刻意不同。替换式输入要回答的是
    "改造完的框里到底是什么"，因为模型最容易踩的两个坑恰好相反：

    - 框里留着提示语/上次的残留，它以为没清干净，反复清空（真机上会一直转圈）；
    - 框里其实是「旧内容 + 新内容」的拼接，它以为输完了，搜出来的词是错的。

    所以先按**单框全等**判成功，再看"是不是以我输入的结尾"抓拼接，最后才退到
    `verify_text` 的"屏幕上多出这段文字"——自绘输入框（WebView、Flutter）可能
    根本不把内容暴露在控件树里，那时全等永远不成立，不能因此判失败。
    """
    fields = _field_nodes(after)
    for node in fields:
        if node.text == text:
            return Verdict(
                status=ActionStatus.SUCCEEDED,
                verification="confirmed",
                evidence="field_replaced",
                detail=f"输入框里现在是「{text}」，就是要填的内容",
            )
    for node in fields:
        current = node.text
        if current.endswith(text) and len(current) > len(text):
            return Verdict(
                status=ActionStatus.MISMATCH,
                verification="insufficient",
                evidence="field_prefix_remains",
                detail=(
                    f"输入框里现在是「{current}」——你要填的「{text}」在末尾，"
                    "但前面还留着原有的内容，清空没有生效。"
                    "**不要重复清空**：直接把这个框里要填的完整内容用 mobile_set_text 再填一次，"
                    "或者按用户的意思决定要不要保留前面那段"
                ),
            )
        if text in current and current != text:
            return Verdict(
                status=ActionStatus.MISMATCH,
                verification="insufficient",
                evidence="field_prefix_remains",
                detail=(
                    f"输入框里现在是「{current}」，你要的「{text}」夹在中间："
                    "光标不在末尾，文字被插到了原有内容里。用 mobile_set_text 重填一次"
                ),
            )

    # 控件树里读不到（自绘输入框）或根本没有输入框：退到"屏幕上有没有多出这段字"。
    before_hits, after_hits = text_occurrences(before, text), text_occurrences(after, text)
    if after_hits > before_hits:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="text_appeared",
            detail=(
                f"屏幕上出现了「{text}」（出现次数 {before_hits} → {after_hits}）："
                "这个输入框的内容没有暴露在控件树里，按屏幕上的文字判定"
            ),
        )
    if after.truncated:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient_evidence",
            evidence="snapshot_truncated",
            detail=(
                f"界面节点超过上限被截断，**无法确认**「{text}」有没有填进去。"
                "请用 mobile_observe 看完整文本，不要直接重发"
            ),
        )
    if foreground_of(before) != foreground_of(after):
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="unexpected_screen",
            detail=(
                f"动作之后前台变成了 {foreground_of(after)}：已经不是原来那个输入框，"
                "无法确认填的是什么。请用 mobile_observe 看当前屏幕"
            ),
        )
    fg_changed, nodes_changed = _changed(before, after)
    if fg_changed or nodes_changed:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="screen_changed_text_missing",
            detail=(
                f"界面有变化，但输入框里和屏幕上都没有「{text}」：可能这个框不接受输入法"
                "（自绘搜索框常见），也可能文字被应用改写或过滤了。请用 mobile_observe 看现在框里是什么"
            ),
        )
    current = field_text(after) or "（空）"
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="no_effect",
        evidence="no_text_no_change",
        detail=(
            f"命令已送达，但界面没有任何变化，输入框里还是「{current}」："
            "最可能是这个框没有拿到焦点。请先点一下输入框再试，或改用 field 参数指定要点哪个框"
        ),
    )


__all__ = [
    "Shift",
    "SwipeVerdict",
    "ValueChange",
    "Verdict",
    "content_shift",
    "field_text",
    "foreground_of",
    "hit_test",
    "is_wheel",
    "node_fingerprint",
    "normalize_wheel_value",
    "package_of",
    "same_node",
    "scrollable_at",
    "shift_phrase",
    "text_occurrences",
    "tree_nodes",
    "value_change_phrase",
    "value_changes",
    "verify_back",
    "verify_cleared",
    "verify_home",
    "verify_launch",
    "verify_open_uri",
    "verify_set_text",
    "verify_swipe",
    "verify_tap",
    "verify_text",
    "wheel_value",
    "wheel_value_number",
]
