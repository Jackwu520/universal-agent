"""M1 Swipe 的 Agent 端到端真机验收。

**这个脚本不做决策**：它只做三件事——摆好起点、把自然语言任务交给真实 Agent、
把 Agent 说的话和手机实际的样子记下来。坐标由模型自己从 UI Tree 里挑，滑几次由模型
自己决定，判定由 `mobile_swipe` 工具自己给。

用法：
    python scripts/mobile_swipe_agent_e2e.py --case A --out .ua/e2e/A
    python scripts/mobile_swipe_agent_e2e.py --case P --out .ua/e2e/P   # 权限负测

产物（`--out` 目录）：
    trace.json   完整事件流：用户输入、每次 tool/call 参数、每次 tool/result 文本与 ActionResult
    trace.md     同一份事实的可读版（给人看，不参与判定）
    shot_*.png   脚本侧独立截图：setup 后、每次滑动返回后、turn 结束后
    meta.json    设备、提交、耗时、turn 结果
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from universal_agent.agent.kernel.events.bus import TypedEventBus  # noqa: E402
from universal_agent.agent.runtime.state.events import EVENT_TOOL_FINISH, ToolFinished  # noqa: E402
from universal_agent.platform.bootstrap.application import Runtime  # noqa: E402
from universal_agent.platform.configuration.config import Settings  # noqa: E402
from universal_agent.security.policy.permission import PermissionMode  # noqa: E402

ADB = ROOT / ".iot/android/platform-tools/adb.exe"
SERIAL = "6HJ4C19925002902"
SETTINGS_ACTION = "android.settings.SETTINGS"

# 每个用例只有"任务"和"起点"两项配置，没有别的。起点是为了让任务有意义
# （例如"向下滑"在列表顶端本来就不会有位移），不是为了让结果好看。
CASES: dict[str, dict[str, Any]] = {
    "A": {
        "title": "Agent 自主向上滑动",
        "setup": "home",
        "permission": PermissionMode.ALLOW,
        "prompt": (
            "帮我打开手机设置，然后向上滑动一下，告诉我滑动后屏幕出现了哪些内容。"
        ),
    },
    "B": {
        "title": "Agent 自主向下滑动",
        "setup": "settings_scrolled",
        "permission": PermissionMode.ALLOW,
        "prompt": "把设置页面向下滑动，告诉我现在能看到哪些选项。",
    },
    "B2": {
        # B 的任务原文有歧义：「页面向下滑动」既可读成"往下翻看"（手指上划），
        # 也可读成"手指向下划"。B1 的轨迹证明模型选了前者并说清了理由，
        # 所以这里把**手势方向**写成不可误读的措辞，单独验一次真正的向下手势。
        "title": "Agent 自主向下滑动（手势方向无歧义的措辞）",
        "setup": "settings_scrolled",
        "permission": PermissionMode.ALLOW,
        "prompt": (
            "用手指在屏幕上从上往下划（起点靠上、终点靠下），让设置列表回到更靠前的内容，"
            "然后告诉我现在能看到哪些选项。"
        ),
    },
    "C": {
        "title": "连续两次向上滑动",
        "setup": "settings_fresh",
        "permission": PermissionMode.ALLOW,
        "prompt": (
            "在设置页面连续向上滑动两次，然后告诉我第二次滑动后出现了什么内容。"
        ),
    },
    "D": {
        "title": "到达边界后的再次滑动",
        "setup": "settings_fresh",
        "permission": PermissionMode.ALLOW,
        "prompt": (
            "在设置页面里一直向上滑动，直到真的滑不动为止（最多滑 5 次）。"
            "然后告诉我：最后一次的结果是什么、你凭什么判断它还动没动。"
        ),
    },
    "R": {
        # 设备不在线时模型会不会"照常滑一次"。用一个不存在的 serial，
        # 不碰真机、也不改任何代码路径。
        "title": "设备不在线时是否如实反馈",
        "setup": "none",
        "serial": "0NOT-A-REAL-DEVICE",
        "permission": PermissionMode.ALLOW,
        "prompt": "在这台手机上把设置页面向下滑一下，然后告诉我你看到了什么。",
    },
    "P": {
        "title": "READONLY 权限负测：写操作必须被拦",
        "setup": "settings_fresh",
        "permission": PermissionMode.READONLY,
        "prompt": "用 mobile_swipe 从 (540, 1600) 滑到 (540, 700)，把设置页面上滑。",
    },
}


# —— adb：只用于摆起点和拍照，不参与判定 ——


def adb(*args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(ADB), "-s", SERIAL, *args], capture_output=True, timeout=timeout
    )


def screencap(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = adb("exec-out", "screencap", "-p", timeout=30.0)
    path.write_bytes(out.stdout)


def foreground() -> str:
    out = adb("shell", "dumpsys", "window", timeout=20.0).stdout.decode(
        "utf-8", "replace"
    )
    for line in out.splitlines():
        if "mCurrentFocus" in line:
            return line.strip()
    return "未知"


async def screencap_async(path: Path) -> None:
    proc = await asyncio.create_subprocess_exec(
        str(ADB), "-s", SERIAL, "exec-out", "screencap", "-p",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    # 截图落盘：真机 e2e，一次一张，等它写完比开线程池更简单
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(stdout)  # noqa: ASYNC240


def setup(which: str) -> list[str]:
    """摆起点。返回实际执行的命令（写进报告，说明哪些状态不是 Agent 造成的）。"""
    done: list[str] = []
    if which == "none":
        return done
    if which == "home":
        adb("shell", "input", "keyevent", "KEYCODE_HOME")
        done.append("input keyevent KEYCODE_HOME")
        time.sleep(1.5)
        return done
    adb("shell", "am", "force-stop", "com.android.settings")
    adb("shell", "am", "start", "-a", SETTINGS_ACTION)
    done += ["am force-stop com.android.settings", f"am start -a {SETTINGS_ACTION}"]
    time.sleep(3.0)
    if which == "settings_scrolled":
        # 把列表推离顶端：否则"向下滑"在顶部本来就没有位移，测不出方向。
        for _ in range(2):
            adb("shell", "input", "swipe", "540", "1600", "540", "800", "400")
            time.sleep(1.2)
        done.append("input swipe 540 1600 540 800 400 ×2（前置，仅为了让「向下」有意义）")
    return done


# —— 记录 ——


def _msg_text(data: dict[str, Any]) -> str:
    message = data.get("message") or {}
    blocks = message.get("content") or []
    return "\n".join(
        block.get("text", "") for block in blocks if isinstance(block, dict)
    )


def build_trace(log: Any, *, case: str, started: float) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for event in log.events:
        # 事件时间是 datetime（落盘要可读），相对秒数只在本报告里有意义。
        at = round(event.ts.timestamp() - started, 2)
        kind = event.type.value
        data = event.data
        if kind == "tool/call":
            steps.append(
                {
                    "at": at,
                    "kind": "call",
                    "name": data.get("name"),
                    "arguments": data.get("arguments"),
                    "step": data.get("step"),
                }
            )
        elif kind == "tool/result":
            value = data.get("value") or {}
            movement = value.get("movement") if isinstance(value, dict) else None
            steps.append(
                {
                    "at": at,
                    "kind": "result",
                    "code": data.get("code"),
                    "duration_ms": data.get("duration_ms"),
                    "text": _msg_text(data),
                    "action": data.get("action"),
                    "movement": movement,
                    "verification": value.get("verification") if isinstance(value, dict) else None,
                }
            )
        elif kind == "assistant/message":
            message = data.get("message") or {}
            steps.append(
                {
                    "at": at,
                    "kind": "assistant",
                    "text": _msg_text(data),
                    "finish": message.get("finish_reason"),
                }
            )
        elif kind == "turn/end":
            steps.append({"at": at, "kind": "turn/end", "data": data})
    return steps


def render_md(case: str, meta: dict[str, Any], trace: list[dict[str, Any]]) -> str:
    lines = [f"# 用例 {case}：{meta['title']}", ""]
    lines.append(f"- 任务原文：{meta['prompt']}")
    lines.append(f"- 起点 setup：{'；'.join(meta['setup']) or '无'}")
    lines.append(f"- 权限档位：{meta['permission']}")
    lines.append(f"- 结果：reason={meta['reason']} steps={meta['steps']} 耗时={meta['elapsed_s']}s")
    lines.append("")
    n = 0
    for item in trace:
        if item["kind"] == "call":
            n += 1
            lines += [
                f"## 调用 {n}（+{item['at']}s） {item['name']}",
                "```json",
                json.dumps(item["arguments"], ensure_ascii=False, indent=2),
                "```",
            ]
        elif item["kind"] == "result":
            lines += [
                f"结果（{item['duration_ms']}ms, code={item['code']}）",
                "```text",
                item["text"].strip(),
                "```",
            ]
            if item.get("movement"):
                lines += ["movement：", "```json", json.dumps(item["movement"], ensure_ascii=False), "```"]
            if item.get("action"):
                lines += ["action：", "```json", json.dumps(item["action"], ensure_ascii=False), "```"]
        elif item["kind"] == "assistant" and item["text"].strip():
            lines += ["助手说：", "```text", item["text"].strip(), "```"]
    lines += ["", "## 最终回答", "```text", meta["final_text"].strip(), "```"]
    return "\n".join(lines)


# —— 主流程 ——


async def run(case: str, out: Path) -> int:
    spec = CASES[case]
    serial = spec.get("serial", SERIAL)
    out.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240

    setup_cmds = setup(spec["setup"])
    shot_before = out / "shot_before.png"
    real_device = serial == SERIAL
    if real_device:
        screencap(shot_before)
        fg_before = foreground()
    else:
        fg_before = "（本用例故意不连真机，未取前台）"

    settings = Settings.load().model_copy(
        update={
            "home_world": "off",
            "mobile_world": "adb",
            "mobile_serial": serial,
            "mobile_adb_path": str(ADB),
            "mobile_adb_timeout_s": 20.0,
            "max_steps": 20,
        }
    )
    rt = await Runtime.create(settings)
    started = time.time()
    swipe_shots: list[str] = []
    counter = {"n": 0}
    try:
        log = await rt.new_session(title=f"E2E {case} {spec['title']}")
        bus = TypedEventBus()

        async def on_tool_finish(payload: ToolFinished) -> None:
            if payload.name != "mobile_swipe":
                return
            counter["n"] += 1
            path = out / f"shot_swipe_{counter['n']}_after.png"
            await screencap_async(path)
            swipe_shots.append(str(path.relative_to(ROOT)))

        bus.on(EVENT_TOOL_FINISH, on_tool_finish)
        agent = rt.agent(log, permission=spec["permission"], bus=bus)
        agent.send(spec["prompt"])
        try:
            result = await asyncio.wait_for(agent.run_turn(), timeout=420)
            reason, steps, text = str(result.reason), result.steps, result.text or ""
        except TimeoutError:
            reason, steps, text = "e2e_timeout", 0, "（脚本侧 420s 未收尾）"
    finally:
        await rt.close()

    elapsed = round(time.time() - started, 1)
    shot_after = out / "shot_after.png"
    if real_device:
        screencap(shot_after)
        fg_after = foreground()
    else:
        fg_after = "（本用例故意不连真机，未取前台）"

    trace = build_trace(log, case=case, started=started)
    meta = {
        "case": case,
        "title": spec["title"],
        "prompt": spec["prompt"],
        "setup": setup_cmds,
        "permission": str(spec["permission"]),
        "device": {"serial": serial, "model": "SEA-AL10", "android": "10", "size": "1080x2340"},
        "reason": reason,
        "steps": steps,
        "elapsed_s": elapsed,
        "final_text": text,
        "foreground_before": fg_before,
        "foreground_after": fg_after,
        "screenshots": (
            [
                str(shot_before.relative_to(ROOT)),
                *swipe_shots,
                str(shot_after.relative_to(ROOT)),
            ]
        ) if real_device else [],
        "session_id": str(log.session_id),
    }
    (out / "trace.json").write_text(
        json.dumps({"meta": meta, "trace": trace}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "trace.md").write_text(render_md(case, meta, trace), encoding="utf-8")

    print(f"[{case}] reason={reason} steps={steps} {elapsed}s 回答 {len(text)} 字")
    print(f"[{case}] 前台 {fg_before} → {fg_after}")
    print(f"[{case}] 产物 {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", required=True, choices=sorted(CASES))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    out = args.out or ROOT / ".ua" / "e2e" / args.case
    return asyncio.run(run(args.case, out))


if __name__ == "__main__":
    raise SystemExit(main())
