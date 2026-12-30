"""测试用假 `codex app-server`：按真实 0.178 协议回放 JSON-RPC（逐行 stdin/stdout）。

用法（由测试生成启动器 `.cmd` / sh 脚本调用，参数固定为 `app-server`）：

- 环境变量 `UA_FAKE_AS_LOG`：把收到的每个请求与日志行追加写到该文件；
- 环境变量 `UA_FAKE_BARRIER_DIR`：提示词含 `barrier` 时在目录里落 `.started` 标记，
  与同伴（假 Claude CLI）互相等待，用来证明两个参与者是**并行**执行的；
- 提示词关键字：`slow`（不回 turn/completed，等 turn/interrupt）、`fail`（turn/failed）、
  `crash`（直接退出进程）、`needapproval`（发一个服务端审批请求；不用 `ask` 是因为
  提示词里的 `ua orchestration ask` 协议会误触发）、`tool`（命令执行失败）、
  `commentary`（中间播报）、`delay`（睡 0.4 秒）、`barrier`（并行屏障）。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time

LOG = os.environ.get("UA_FAKE_AS_LOG")


def _kw(prompt: str, word: str) -> bool:
    """按整词匹配触发词：`failed` 这类词不能误触发 `fail`。"""
    return re.search(rf"\b{re.escape(word)}\b", prompt) is not None


ARGS = sys.argv[1:]
BARRIER = os.environ.get("UA_FAKE_BARRIER_DIR")
LOCK = threading.Lock()
STATE: dict[str, object] = {"threads": 0, "turns": 0, "curturn": {}, "next_req": 98}
# 服务端发起的请求（审批）等客户端回复再继续：键是请求 id，值是唤醒事件。
REPLY_EVENTS: dict[object, threading.Event] = {}


def _log(obj: dict[str, object]) -> None:
    if not LOG:
        return
    with LOCK:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _send(obj: dict[str, object]) -> None:
    with LOCK:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def _notif(method: str, params: dict[str, object]) -> None:
    _send({"method": method, "params": params})


def _wait_peer(name: str) -> bool:
    if not BARRIER:
        return True
    os.makedirs(BARRIER, exist_ok=True)
    with open(os.path.join(BARRIER, f"{name}.started"), "w", encoding="utf-8") as fh:
        fh.write("1")
    peer = os.path.join(BARRIER, "claude.started" if name == "codex" else "codex.started")
    for _ in range(100):
        if os.path.exists(peer):
            return True
        time.sleep(0.05)
    return False


def _agent_message_item(item_id: str, phase: str) -> dict[str, object]:
    return {"type": "agentMessage", "id": item_id, "text": "", "phase": phase}


def _drive_turn(thread_id: str, turn_id: str, prompt: str) -> None:
    _notif("turn/started", {"threadId": thread_id, "turn": {"id": turn_id, "status": "inProgress"}})
    time.sleep(0.02)
    if _kw(prompt, "crash"):
        os._exit(3)
    if _kw(prompt, "needapproval"):
        with LOCK:
            STATE["next_req"] = int(STATE["next_req"]) + 1
            req_id = int(STATE["next_req"])
            reply_event = threading.Event()
            REPLY_EVENTS[req_id] = reply_event
        _send(
            {
                "id": req_id,
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "itemId": "call-ask",
                    "command": "echo hi",
                    "reason": "需要执行命令",
                },
            }
        )
        # 真实 codex 在收到客户端决定前不会继续；等回复（超时兜底避免测试挂死）。
        reply_event.wait(timeout=10.0)
    if _kw(prompt, "tool"):
        base: dict[str, object] = {"type": "commandExecution", "id": "exec-1", "command": "echo hi"}
        _notif(
            "item/started",
            {"threadId": thread_id, "turnId": turn_id, "item": dict(base, status="inProgress")},
        )
        _notif(
            "item/completed",
            {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": dict(base, status="failed", exitCode=-1, aggregatedOutput="命令失败"),
            },
        )
    if _kw(prompt, "commentary"):
        _notif(
            "item/started",
            {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": _agent_message_item("c1", "commentary"),
            },
        )
        _notif(
            "item/agentMessage/delta",
            {"threadId": thread_id, "turnId": turn_id, "itemId": "c1", "delta": "中间播报"},
        )
        _notif(
            "item/completed",
            {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": dict(_agent_message_item("c1", "commentary"), text="中间播报"),
            },
        )
    if _kw(prompt, "slow"):
        _notif(
            "item/started",
            {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": _agent_message_item("m-slow", "final_answer"),
            },
        )
        _notif(
            "item/agentMessage/delta",
            {"threadId": thread_id, "turnId": turn_id, "itemId": "m-slow", "delta": "慢"},
        )
        return
    if _kw(prompt, "fail"):
        _notif(
            "item/started",
            {
                "threadId": thread_id,
                "turnId": turn_id,
                "item": _agent_message_item("m-fail", "final_answer"),
            },
        )
        _notif(
            "item/agentMessage/delta",
            {"threadId": thread_id, "turnId": turn_id, "itemId": "m-fail", "delta": "半截"},
        )
        _notif(
            "turn/failed",
            {"threadId": thread_id, "turnId": turn_id, "error": {"message": "boom"}},
        )
        return
    if _kw(prompt, "barrier"):
        peer = _wait_peer("codex")
        _log({"barrier": "codex", "peer_seen": peer, "pid": os.getpid()})
    if _kw(prompt, "delay"):
        time.sleep(0.4)
    _notif(
        "item/started",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "item": _agent_message_item("m1", "final_answer"),
        },
    )
    _notif(
        "item/agentMessage/delta",
        {"threadId": thread_id, "turnId": turn_id, "itemId": "m1", "delta": "你"},
    )
    _notif(
        "item/agentMessage/delta",
        {"threadId": thread_id, "turnId": turn_id, "itemId": "m1", "delta": "好"},
    )
    _notif(
        "item/completed",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "item": dict(_agent_message_item("m1", "final_answer"), text="你好"),
        },
    )
    _notif(
        "thread/tokenUsage/updated",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "tokenUsage": {
                "last": {"inputTokens": 7, "cachedInputTokens": 2, "outputTokens": 3},
                "total": {"inputTokens": 100},
            },
        },
    )
    _notif(
        "turn/completed",
        {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed", "items": []}},
    )


def _handle(msg: dict[str, object]) -> None:
    method = msg.get("method")
    if method is None:
        _log({"server_reply": msg})
        with LOCK:
            waiter = REPLY_EVENTS.get(msg.get("id"))
        if waiter is not None:
            waiter.set()
        return
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    _log({"method": method, "params": params, "pid": os.getpid()})
    mid = msg.get("id")
    if mid is None:
        return
    if method == "initialize":
        _send(
            {
                "id": mid,
                "result": {
                    "userAgent": "fake-app-server 0.1",
                    "codexHome": "/tmp",
                    "platformFamily": "test",
                    "platformOs": "test",
                },
            }
        )
    elif method == "thread/start":
        STATE["threads"] = int(STATE["threads"]) + 1
        thread_id = f"th-{STATE['threads']}"
        _send({"id": mid, "result": {"thread": {"id": thread_id, "cwd": params.get("cwd")}}})
    elif method == "thread/resume":
        thread_id = params.get("threadId") or "th-?"
        _send({"id": mid, "result": {"thread": {"id": thread_id}}})
    elif method == "turn/start":
        STATE["turns"] = int(STATE["turns"]) + 1
        thread_id = str(params.get("threadId") or "")
        turn_id = f"tu-{STATE['turns']}"
        curturn = STATE["curturn"]
        if isinstance(curturn, dict):
            curturn[thread_id] = turn_id
        prompt = ""
        for block in params.get("input") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                prompt += str(block.get("text") or "")
        _send({"id": mid, "result": {"turn": {"id": turn_id, "status": "inProgress"}}})
        threading.Thread(target=_drive_turn, args=(thread_id, turn_id, prompt), daemon=True).start()
    elif method == "turn/interrupt":
        thread_id = str(params.get("threadId") or "")
        curturn = STATE["curturn"]
        turn_id = params.get("turnId") or (
            curturn.get(thread_id) if isinstance(curturn, dict) else None
        )
        _send({"id": mid, "result": {}})
        _send(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {"id": turn_id, "status": "interrupted", "items": []},
                },
            }
        )
    else:
        _send({"id": mid, "error": {"code": -32601, "message": "unknown method"}})


def main() -> None:
    _log(
        {
            "boot": True,
            "pid": os.getpid(),
            "argv": ARGS,
            "proxy": {k: v for k, v in os.environ.items() if "proxy" in k.lower()},
        }
    )
    while True:
        raw = sys.stdin.buffer.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            _handle(msg)


if __name__ == "__main__":
    main()
