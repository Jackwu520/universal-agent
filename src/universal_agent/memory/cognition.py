"""认知卷（P2-2）：工作区 `.ua/cognition/index.json` + 文件指纹与忽略规则。

三个工具：

- `cognition_read`：无参返回路径地图；按 paths / labels / query 匹配返回条目详情；
  无索引时返回建卷指南。
- `cognition_edit`：add / update / remove 批量维护条目（≤50 条），可同时更新忽略规则；
  `S`（总结）层必须带 `src=<path>:<line>` 出处。
- `cognition_status`：统计缺失、过期（指纹变化）、孤儿文件（基线里未索引）、预算余量；
  baseline 缺失时先建立基线并标记 unbaselined。

存储是工作区内的轻量 JSON 卷，不引入新依赖；文件访问经 `ctx.services["execution"]`
的当前工作区根目录，工作区切换后自然跟随。
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, field_validator

from universal_agent.kernel.fs import atomic_write_text
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

COGNITION_BUDGET_CHARS = 24000
INDEX_REL_PATH = ".ua/cognition/index.json"
DEFAULT_IGNORE = (
    ".git/**",
    "node_modules/**",
    ".ua/**",
    "__pycache__/**",
    "*.pyc",
    ".venv/**",
    "dist/**",
    "build/**",
)
_MAX_SCAN_FILES = 2000
_MAX_ENTRIES = 50
_SRC_RE = re.compile(r"^src=.+:\d+$")


class CognitionStore:
    """工作区认知索引的读写与指纹计算（同步、轻量、无后台状态）。"""

    def __init__(self, root: Path, *, clock: Any | None = None) -> None:
        self._root = root
        self._clock = clock

    @property
    def index_path(self) -> Path:
        return self._root / INDEX_REL_PATH

    def _now(self) -> str:
        now = self._clock.now() if self._clock is not None else datetime.now(UTC)
        return now.isoformat()

    def load(self) -> dict[str, Any]:
        path = self.index_path
        if not path.exists():
            return {"version": 1, "entries": {}, "ignore": list(DEFAULT_IGNORE), "baseline": None}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "entries": {}, "ignore": list(DEFAULT_IGNORE), "baseline": None}
        if not isinstance(raw, dict):
            raw = {}
        entries = raw.get("entries")
        ignore = raw.get("ignore")
        return {
            "version": 1,
            "entries": entries if isinstance(entries, dict) else {},
            "ignore": list(ignore) if isinstance(ignore, list) else list(DEFAULT_IGNORE),
            "baseline": raw.get("baseline") if isinstance(raw.get("baseline"), dict) else None,
        }

    def save(self, index: dict[str, Any]) -> None:
        path = self.index_path
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(index, ensure_ascii=False, indent=2))

    # ---------------------------------------------------------- 忽略与扫描

    @staticmethod
    def _ignored(rel: str, patterns: list[str]) -> bool:
        parts = rel.split("/")
        for raw in patterns:
            pattern = str(raw).strip()
            if not pattern:
                continue
            if "/" in pattern:
                if fnmatch.fnmatchcase(rel, pattern) or fnmatch.fnmatchcase(
                    rel, pattern.rstrip("/") + "/*"
                ):
                    return True
                if pattern.endswith("/**") and rel == pattern[:-3]:
                    return True
            else:
                if any(fnmatch.fnmatchcase(part, pattern) for part in parts):
                    return True
        return False

    def scan_files(self, patterns: list[str], *, limit: int = _MAX_SCAN_FILES) -> list[str]:
        """按忽略规则扫描工作区文件（相对 posix 路径，有上限，排序稳定）。"""
        found: list[str] = []
        if not self._root.exists():
            return found
        for dirpath, dirnames, filenames in os.walk(self._root):
            rel_dir = Path(dirpath).relative_to(self._root).as_posix()
            prefix = "" if rel_dir == "." else rel_dir + "/"
            dirnames[:] = sorted(
                name for name in dirnames if not self._ignored(prefix + name + "/", patterns)
            )
            for name in sorted(filenames):
                rel = prefix + name
                if self._ignored(rel, patterns):
                    continue
                found.append(rel)
                if len(found) >= limit:
                    return found
        return found

    def fingerprint(self, rel: str, patterns: list[str]) -> str | None:
        """文件/目录指纹；不存在返回 None。"""
        target = self._root / rel
        if not target.exists():
            return None
        if target.is_file():
            try:
                size = target.stat().st_size
                digest = hashlib.sha256()
                with target.open("rb") as handle:
                    digest.update(handle.read(1024 * 1024))
                return f"file:{size}:{digest.hexdigest()[:16]}"
            except OSError:
                return None
        if target.is_dir():
            digest = hashlib.sha256()
            count = 0
            try:
                for dirpath, dirnames, filenames in os.walk(target):
                    dirnames.sort()
                    for name in sorted(filenames):
                        child = Path(dirpath) / name
                        rel_child = child.relative_to(self._root).as_posix()
                        if self._ignored(rel_child, patterns):
                            continue
                        try:
                            size = child.stat().st_size
                        except OSError:
                            continue
                        digest.update(f"{rel_child}:{size}".encode())
                        count += 1
                        if count >= 500:
                            break
                    if count >= 500:
                        break
            except OSError:
                return None
            return f"dir:{count}:{digest.hexdigest()[:16]}"
        return None

    def entries_chars(self, entries: dict[str, Any]) -> int:
        return sum(
            len(str(path)) + len(str(meta.get("label", ""))) + len(str(meta.get("summary", "")))
            for path, meta in entries.items()
            if isinstance(meta, dict)
        )


def _normalize_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if not text:
        raise ValueError("path 不能为空")
    if text.startswith("/") or ":" in text.split("/")[0]:
        raise ValueError(f"path 必须是工作区相对路径：{raw!r}")
    if any(part == ".." for part in text.split("/")):
        raise ValueError(f"path 不能越出工作区：{raw!r}")
    return text


def _entry_covers(entry_path: str, file_path: str) -> bool:
    return (
        entry_path == file_path
        or file_path.startswith(entry_path + "/")
        or fnmatch.fnmatchcase(file_path, entry_path)
    )


class CognitionEntryInput(BaseModel):
    path: str = Field(min_length=1, description="工作区相对路径（文件或目录）")
    layer: Literal["F", "R", "A", "S"] = Field(
        default="F",
        description="F=事实 / R=规则 / A=产物 / S=总结（S 必须带 src=<path>:<line> 出处）",
    )
    label: str = Field(default="", max_length=120, description="短标签")
    summary: str = Field(default="", max_length=600, description="条目摘要")
    source: str = Field(
        default="", max_length=300, description="出处（S 层必填，格式 src=<path>:<line>）"
    )

    @field_validator("path")
    @classmethod
    def _valid_path(cls, value: str) -> str:
        return _normalize_path(value)


class CognitionReadArgs(BaseModel):
    paths: list[str] = Field(default_factory=list, description="按路径/路径前缀筛选")
    labels: list[str] = Field(default_factory=list, description="按标签匹配")
    query: str = Field(default="", description="按路径/标签/摘要关键词检索")


class CognitionEditArgs(BaseModel):
    op: Literal["add", "update", "remove"] = Field(description="add=新增；update=修改；remove=移除")
    entries: list[CognitionEntryInput] = Field(
        default_factory=list, max_length=_MAX_ENTRIES, description="条目列表（≤50 条）"
    )
    ignore: list[str] | None = Field(
        default=None, description="新的忽略规则（glob 列表，整体替换）；省略则不改"
    )
    reason: str = Field(default="", max_length=300, description="本次修改原因（可选）")


class CognitionStatusArgs(BaseModel):
    verbose: bool = Field(default=False, description="是否列出具体路径")


def build_cognition_tools() -> list[ToolDefinition]:
    """装配 cognition_read / cognition_edit / cognition_status。"""

    def _store(ctx: ToolContext) -> CognitionStore:
        execution = ctx.require("execution", LocalExecution)
        return CognitionStore(execution.workspace.root)

    async def cognition_read(ctx: ToolContext, args: CognitionReadArgs) -> ToolOutcome:
        store = _store(ctx)
        index = store.load()
        entries: dict[str, Any] = index["entries"]
        if not entries:
            return ToolOutcome(
                content=(
                    '认知索引为空，尚无条目。可用 cognition_edit(op="add", entries=[{"path": "相对路径", '
                    '"label": "标签", "summary": "摘要", "layer": "F"}]) 建卷，'
                    "再通过 cognition_status 查看缺失/过期/孤儿文件。"
                ),
                value={"count": 0, "entries": []},
            )
        paths = [p.strip() for p in args.paths if p.strip()]
        labels = [label.strip() for label in args.labels if label.strip()]
        query = args.query.strip().casefold()
        if not paths and not labels and not query:
            lines = []
            for path in sorted(entries):
                meta = entries[path]
                if not isinstance(meta, dict):
                    continue
                label = meta.get("label") or "(无标签)"
                layer = meta.get("layer") or "F"
                lines.append(f"- [{layer}] {path} — {label}")
            return ToolOutcome(
                content="认知路径地图：\n" + "\n".join(lines),
                value={"count": len(lines), "paths": cast(JsonValue, sorted(entries))},
            )
        matched: list[tuple[str, dict[str, Any]]] = []
        for path in sorted(entries):
            meta = entries.get(path)
            if not isinstance(meta, dict):
                continue
            label = str(meta.get("label", ""))
            summary = str(meta.get("summary", ""))
            if paths and not any(
                path == p or path.startswith(p.rstrip("/") + "/") or fnmatch.fnmatchcase(path, p)
                for p in paths
            ):
                continue
            if labels and not any(
                label.casefold() == item.casefold()
                or item.casefold() in label.casefold()
                or fnmatch.fnmatchcase(label, item)
                for item in labels
            ):
                continue
            if (
                query
                and query not in path.casefold()
                and query not in label.casefold()
                and query not in summary.casefold()
            ):
                continue
            matched.append((path, meta))
        if not matched:
            return ToolOutcome(
                content="没有匹配的认知条目。可去掉筛选条件查看路径地图，或用 cognition_edit 添加条目。",
                value={"count": 0},
            )
        lines = []
        for path, meta in matched:
            bits = [f"[{meta.get('layer', 'F')}] {path}"]
            if meta.get("label"):
                bits.append(str(meta["label"]))
            if meta.get("summary"):
                bits.append(str(meta["summary"]))
            if meta.get("source"):
                bits.append(f"({meta['source']})")
            lines.append("- " + " — ".join(bits))
        return ToolOutcome(
            content="\n".join(lines),
            value={"count": len(matched), "paths": [path for path, _ in matched]},
        )

    async def cognition_edit(ctx: ToolContext, args: CognitionEditArgs) -> ToolOutcome:
        store = _store(ctx)
        index = store.load()
        entries: dict[str, Any] = index["entries"]
        patterns: list[str] = list(index["ignore"])
        if args.ignore is not None:
            patterns = [str(item).strip() for item in args.ignore if str(item).strip()]
            index["ignore"] = patterns
        op = args.op
        if op in ("add", "update") and not args.entries and args.ignore is None:
            return ToolOutcome(content=f"{op} 需要至少一个条目", is_error=True)
        if op == "remove" and not args.entries:
            return ToolOutcome(content="remove 需要至少一个条目（填 path）", is_error=True)
        added = updated = removed = 0
        errors: list[str] = []
        now = store._now()
        for entry in args.entries:
            try:
                path = entry.path
                if op == "remove":
                    if path in entries:
                        del entries[path]
                        removed += 1
                    else:
                        errors.append(f"{path}: 条目不存在")
                    continue
                if op == "add" and path in entries:
                    errors.append(f"{path}: 已存在，请用 op=update")
                    continue
                if op == "update" and path not in entries:
                    errors.append(f"{path}: 不存在，请用 op=add")
                    continue
                label = entry.label.strip()
                summary = entry.summary.strip()
                source = entry.source.strip()
                if not label and not summary:
                    errors.append(f"{path}: label 与 summary 至少填一个")
                    continue
                if entry.layer == "S" and not _SRC_RE.match(source):
                    errors.append(f"{path}: S 层必须带 source，格式 src=<path>:<line>")
                    continue
                raw_previous = entries.get(path)
                previous: dict[str, Any] = raw_previous if isinstance(raw_previous, dict) else {}
                entries[path] = {
                    "layer": entry.layer,
                    "label": label or str(previous.get("label", "")),
                    "summary": summary or str(previous.get("summary", "")),
                    "source": source or str(previous.get("source", "")),
                    "fingerprint": store.fingerprint(path, patterns),
                    "updated_at": now,
                    **({"reason": args.reason.strip()} if args.reason.strip() else {}),
                }
                if op == "add":
                    added += 1
                else:
                    updated += 1
            except ValueError as exc:
                errors.append(str(exc))
        if op != "remove" and args.entries and added == 0 and updated == 0 and errors:
            # 全部失败：不落盘（避免仅 ignore 的修改被误当成功）
            if args.ignore is None:
                return ToolOutcome(content="；".join(errors), is_error=True)
        store.save(index)
        summary = f"cognition_edit({op}): 新增 {added}，更新 {updated}，移除 {removed}"
        if errors:
            summary += "；失败：" + "；".join(errors[:5])
        return ToolOutcome(
            content=summary,
            value={
                "added": added,
                "updated": updated,
                "removed": removed,
                "errors": cast(JsonValue, errors),
            },
            is_error=bool(errors) and added == 0 and updated == 0 and removed == 0,
        )

    async def cognition_status(ctx: ToolContext, args: CognitionStatusArgs) -> ToolOutcome:
        store = _store(ctx)
        index = store.load()
        entries: dict[str, Any] = index["entries"]
        patterns: list[str] = list(index["ignore"])
        baseline = index["baseline"]
        unbaselined = baseline is None
        if unbaselined:
            files = store.scan_files(patterns)
            baseline = {
                "created_at": store._now(),
                "files": {rel: store.fingerprint(rel, patterns) for rel in files},
            }
            index["baseline"] = baseline
            store.save(index)
        baseline_files = baseline.get("files", {}) if isinstance(baseline, dict) else {}
        missing: list[str] = []
        stale: list[str] = []
        for path, meta in sorted(entries.items()):
            if not isinstance(meta, dict):
                continue
            current = store.fingerprint(path, patterns)
            if current is None:
                missing.append(path)
                continue
            stored_fp = meta.get("fingerprint")
            if stored_fp != current:
                stale.append(path)
        orphans: list[str] = []
        entry_paths = list(entries)
        for rel in sorted(baseline_files):
            if not any(_entry_covers(entry_path, rel) for entry_path in entry_paths):
                orphans.append(rel)
        chars = store.entries_chars(entries)
        fingerprint = hashlib.sha256(
            json.dumps(entries, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        remaining = max(0, COGNITION_BUDGET_CHARS - chars)
        needs_reread = bool(missing or stale)
        head = [
            f"认知状态：条目 {len(entries)} 个，占用 {chars}/{COGNITION_BUDGET_CHARS} 字，余量 {remaining} 字",
            f"指纹 {fingerprint}；缺失 {len(missing)}，过期 {len(stale)}，孤儿 {len(orphans)}；"
            f"needsReread={'yes' if needs_reread else 'no'}",
        ]
        if unbaselined:
            head.append("基线缺失：已按当前工作区生成基线（unbaselined）。")
        detail: list[str] = []
        if missing:
            detail.append("缺失：" + "、".join(missing))
        if stale:
            detail.append("过期：" + "、".join(stale))
        if orphans:
            shown = orphans if args.verbose else orphans[:5]
            more = "" if args.verbose or len(orphans) <= 5 else f" 等 {len(orphans)} 个"
            detail.append("孤儿（未索引）：" + "、".join(shown) + more)
        content = "\n".join(head + detail)
        return ToolOutcome(
            content=content,
            value={
                "entries": len(entries),
                "chars": chars,
                "remaining_chars": remaining,
                "fingerprint": fingerprint,
                "missing": cast(JsonValue, missing),
                "stale": cast(JsonValue, stale),
                "orphans": cast(JsonValue, orphans if args.verbose else orphans[:5]),
                "orphan_count": len(orphans),
                "needs_reread": needs_reread,
                "unbaselined": unbaselined,
            },
        )

    return [
        ToolDefinition(
            name="cognition_read",
            description=(
                "读取工作区认知索引：不传筛选返回路径地图；传 paths/labels/query 匹配条目并返回详情；"
                "索引为空时给出建卷指南。"
            ),
            args_model=CognitionReadArgs,
            handler=cognition_read,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            category="memory",
            timeout_s=15.0,
        ),
        ToolDefinition(
            name="cognition_edit",
            description=(
                "维护认知索引：op=add/update/remove 批量增改删条目（≤50 条），可同时整体替换 ignore "
                "忽略规则；layer=S 的总结条目必须带 source=`src=<path>:<line>`。"
            ),
            args_model=CognitionEditArgs,
            handler=cognition_edit,
            danger=DangerLevel.WRITE,
            category="memory",
            timeout_s=20.0,
        ),
        ToolDefinition(
            name="cognition_status",
            description=(
                "查看认知索引状态：缺失/过期（文件指纹变化）/孤儿文件、预算余量、指纹与 needsReread；"
                "基线缺失时自动生成。"
            ),
            args_model=CognitionStatusArgs,
            handler=cognition_status,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            category="memory",
            timeout_s=20.0,
        ),
    ]


__all__ = [
    "COGNITION_BUDGET_CHARS",
    "CognitionStore",
    "build_cognition_tools",
]
