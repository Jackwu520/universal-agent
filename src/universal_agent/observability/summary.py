"""把一次工具调用压成一行人能读的摘要。

终端流式渲染和 markdown 导出都走这里。规则集中在一个函数里，是因为
"这次工具调用到底干了什么"只该有一个定义——两处各写一份必然漂移。

摘要优先读 `ToolOutcome.value`（结构化载荷，见 D-025），而不是解析 content 文本：
content 的措辞是写给模型看的，会随实现改动；value 是契约。本字段引入前的老日志
没有 value，此时退化为"工具名 + 首行截断"，允许信息量下降，但不允许报错。

失败不走本函数：失败时真正该展示的是原因（首行），而不是"写入了 39 字节"。
见 `failure_reason`。
"""

from __future__ import annotations

from universal_agent.model.types import JsonValue

_ROOT_LABEL = "工作区根目录"
_CLIP = 80
_CMD_CLIP = 60


def tool_summary(
    name: str,
    arguments: JsonValue = None,
    value: JsonValue = None,
    content: str = "",
) -> str:
    """成功的工具调用 → 一句中文摘要。未知工具退化到首行截断，不抛异常。"""
    args = arguments if isinstance(arguments, dict) else {}
    val = value if isinstance(value, dict) else {}
    path = _path(args.get("path"))

    match name:
        case "read_file":
            lines = _int(val.get("lines"))
            return f"读取 {path}" + (f"（共 {lines} 行）" if lines is not None else "")
        case "write_file":
            size = _int(val.get("bytes"))
            return f"写入 {path}" + (f"（{size} 字节）" if size is not None else "")
        case "edit_file":
            replaced = _int(val.get("replacements"))
            return f"编辑 {path}" + (f"（替换 {replaced} 处）" if replaced is not None else "")
        case "propose_patch":
            replaced = _int(val.get("replacements"))
            return f"提议修改 {path}" + (f"（替换 {replaced} 处）" if replaced is not None else "")
        case "apply_change":
            rel = _text(val.get("path")) or path
            return f"应用变更 {rel}"
        case "revert_change":
            rel = _text(val.get("path")) or path
            return f"回滚 {rel}"
        case "delete_path":
            listed = args.get("paths")
            if isinstance(listed, list):
                entries = list(listed)
            elif _text(args.get("path")):
                entries = [args.get("path")]
            else:
                entries = []
            if len(entries) == 1:
                label = _text(entries[0]) or path
            else:
                label = f"共 {len(entries)} 个条目"
            verb = "彻底删除" if args.get("permanent") is True else "删除（进回收站）"
            done = _int(val.get("deleted"))
            tail = f"（成功 {done} 条）" if done is not None else ""
            return f"{verb} {label}{tail}"
        case "code_outline":
            if args.get("action") == "maintain":
                inserted = _int(val.get("inserted"))
                return f"维护大纲 {path}" + (
                    f"（插入 {inserted} 处分节注释）" if inserted is not None else ""
                )
            sections = _int(val.get("sections_count"))
            symbols = _int(val.get("symbols_count"))
            stats = (
                f"（分节 {sections} 个，符号 {symbols} 个）"
                if sections is not None and symbols is not None
                else ""
            )
            return f"查看大纲 {path}{stats}"
        case "list_dir":
            count = _int(val.get("count"))
            if count is None:
                return f"列出 {path}"
            return f"列出 {path}（{'空目录' if count == 0 else f'{count} 项'}）"
        case "glob":
            count = _int(val.get("count"))
            pattern = _text(args.get("pattern"))
            return f"匹配 {pattern}" + (f"（{count} 个文件）" if count is not None else "")
        case "grep":
            count = _int(val.get("count"))
            pattern = _text(args.get("pattern"))
            include = _text(args.get("include"))
            scope = f" in {include}" if include else ""
            return f"搜索 {pattern}{scope}" + (f"（{count} 处命中）" if count is not None else "")
        case "shell":
            command = _clip(_text(args.get("command")).replace("\n", " "), _CMD_CLIP)
            # 转后台的调用没有 exit_code（进程还在跑）。不区分的话终端会把它显示成
            # "执行 xxx"，看起来像已经跑完了——而它其实还在写。
            if _text(val.get("status")) == "running":
                return f"后台运行 {command}（{_text(val.get('job_id'))}）"
            code = _int(val.get("exit_code"))
            return f"执行 {command}" + (f"（exit={code}）" if code is not None else "")
        case "shell_output":
            job = _text(val.get("job_id"))
            return f"读取 {job} 的输出（{_text(val.get('status'))}）"
        case "shell_kill":
            return f"终止后台命令 {_text(val.get('job_id'))}"
        case "memory_write":
            return "写入一条长期记忆"
        case "memory_search":
            count = _int(val.get("count"))
            return "检索长期记忆" + (f"（{count} 条）" if count is not None else "")
        case "todo_write":
            todos = val.get("todos")
            if not isinstance(todos, list):
                return "更新计划"
            if not todos:
                return "清空计划"
            done = sum(
                1 for item in todos if isinstance(item, dict) and item.get("status") == "completed"
            )
            return f"更新计划（{done}/{len(todos)} 项完成）"
        case "get_goal":
            goal = val.get("goal")
            if not isinstance(goal, dict):
                return "读目标（当前没有）"
            return f"读目标（{_text(goal.get('phase'))}）"
        case "update_goal":
            action = _text(args.get("action"))
            label = {
                "create": "建立目标",
                "edit": "修改目标",
                "pause": "暂停目标",
                "resume": "恢复目标",
                "complete": "完成目标",
                "block": "目标受阻",
                "clear": "清除目标",
            }.get(action, "更新目标")
            goal = val.get("goal")
            if isinstance(goal, dict):
                return f"{label}「{_clip(_text(goal.get('objective')), 28)}」"
            return label
        case "task":
            title = _text(args.get("description"))
            steps = _int(val.get("steps"))
            reason = _text(val.get("reason"))
            label = f"子代理「{_clip(title, 24)}」" if title else "子代理"
            if reason and reason != "completed":
                return f"{label} 未完成（{reason}）"
            return label + (f"（{steps} 步）" if steps is not None else "")
        case _:
            # 不带工具名：调用方（CLI 的 `✓ name summary`、导出的同名格式）左边已经写了名字。
            # 这里再拼一遍会得到 "mock_observe mock_observe 已读取..."。
            # 去掉行尾冒号：首行常常是"共 6 个实体（revision=0）："，而摘要后面没有下文了。
            head = _first_line(content).rstrip(":：").strip()
            return _clip(head, _CLIP) if head else name


def failure_reason(content: str) -> str:
    """失败/阻断时的展示文本：工具给出的原因就在 content 首行。"""
    head = _first_line(content)
    return _clip(head, _CLIP * 2) if head else "失败（工具未返回原因）"


def _first_line(content: str) -> str:
    for line in content.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _text(raw: JsonValue) -> str:
    return raw if isinstance(raw, str) else ""


def _int(raw: JsonValue) -> int | None:
    # bool 是 int 的子类，会被 type checker 放行但语义错误，显式排除。
    if isinstance(raw, bool):
        return None
    return raw if isinstance(raw, int) else None


def _path(raw: JsonValue) -> str:
    text = _text(raw).strip()
    return text if text and text != "." else _ROOT_LABEL


__all__ = ["failure_reason", "tool_summary"]
