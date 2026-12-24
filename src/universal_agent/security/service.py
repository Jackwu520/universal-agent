"""统一授权服务：风险分级、授权生命周期、持久化审批、撤权与审计。

唯一判定入口仍是 `ToolExecutor`；本服务只给它三样东西：判定（Policy 的扩展）、
审批凭据（Approver 的扩展）与执行前有效性结论（validity_guard 的扩展）。
不新建执行器、任务驱动或调度器。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from uuid import uuid4

from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.security.contracts import (
    RISK_RANK,
    TASK_TERMINAL_STATUSES,
    ApprovalDecisionScope,
    ApprovalRecord,
    ApprovalStatus,
    ApprovalToken,
    AuditEvent,
    AuditKind,
    AuthorizationDecision,
    AuthorizationGrant,
    GrantScope,
    GrantStatus,
    ResumeIntent,
    ResumeStatus,
    RiskLevel,
)
from universal_agent.security.permission import (
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
)

_SENSITIVE = (
    "api_key",
    "apikey",
    "token",
    "password",
    "passwd",
    "secret",
    "credential",
    "private_key",
    "authorization",
    "card_number",
    "iban",
    "payment",
)
_PAYMENT_HINTS = ("pay", "payment", "transfer", "checkout", "refund", "purchase")
_EXTERNAL_HINTS = ("message", "send", "email", "sms", "webhook", "upload", "publish")
_DESTRUCTIVE_HINTS = ("delete", "remove", "rm", "install", "uninstall", "format", "reset")
# B5：审批恢复绑定的默认规则版本。策略模型本身没有 version 字段，故由服务层显式持有；
# 升级规则时由装配层传入新值，旧审批/恢复意图因绑定失配自动失效（fail-closed）。
DEFAULT_RULE_VERSION = "authz-rules-v1"

_READ_TOOLS = frozenset(
    {
        "read_file",
        "read_image",
        "read_video",
        "list_dir",
        "glob_files",
        "grep",
        "code_outline",
        "recall",
        "experience_search",
        "task_manage",
        "task_plan",
    }
)


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: ("***" if str(key).lower() in _SENSITIVE else _redact(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def _text(arguments: Mapping[str, Any]) -> str:
    """展示/风险分类用的脱敏文本。绝不用于安全判定键。"""
    return json.dumps(_redact(arguments), ensure_ascii=False, sort_keys=True, default=str)


def _canonical_text(arguments: Mapping[str, Any]) -> str:
    """审批指纹专用的规范化文本：**不脱敏**。

    脱敏会把命中 `_SENSITIVE` 的键名值统一替换为 ``***``，若用它计算指纹，
    则"除敏感值外相同、敏感值不同"的两个调用会得到同一个指纹——一次批准
    就能放行不同 token/密钥/收款参数的操作。指纹是安全判定键，必须覆盖原始实参。
    """
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)


# 破坏性操作识别：只用于把"删除文件 / 破坏性命令"抬到 R4 强制逐次确认，不改变
# 其它风险判定。ALLOW 模式下 R3 仍沿用既有放行（echo/ls/查询类不增加审批），
# 但删除/格式化/清理类操作必须问人，不能被全自动静默放行。
_DESTRUCTIVE_TOOL_NAME = re.compile(
    r"(?:^|[_\-.])(?:delete|remove|uninstall|format|wipe|purge|destroy|erase|kill|terminate)"
    r"(?:[_\-.]|$)",
    re.IGNORECASE,
)
_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|[^\s]+')
_SHELL_WRAPPERS = frozenset(
    {
        "sudo",
        "env",
        "nohup",
        "time",
        "call",
        "exec",
        "command",
        "start",
        "cmd",
        "powershell",
        "pwsh",
        "bash",
        "sh",
        "zsh",
        "python",
        "python3",
        "py",
        "node",
    }
)
_DELETE_COMMANDS = frozenset(
    {
        "rm",
        "rmdir",
        "unlink",
        "shred",
        "del",
        "erase",
        "rd",
        "remove-item",
        "ri",
        "format",
        "diskpart",
        "fdisk",
        "parted",
        "wipefs",
        "truncate",
        "sdelete",
        "recurse-remove",
    }
)
_DESTRUCTIVE_SCRIPT = re.compile(
    r"(?:shutil\.rmtree|os\.(?:remove|unlink|rmdir|removedirs)|\.unlink\s*\(|send2trash|"
    r"fs\.rmSync|rimraf)",
    re.IGNORECASE,
)
_COMMAND_ARG_KEYS = ("command", "cmd", "commands", "script", "shell", "args", "argv", "arguments")


def _unquote(token: str) -> str:
    return token.strip().strip('"').strip("'").strip()


def _base_command(token: str) -> str:
    bare = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".com", ".bat", ".cmd"):
        if bare.endswith(suffix):
            return bare[: -len(suffix)]
    return bare


def _first_command_reason(base: str, rest: list[str]) -> str | None:
    if base in _DELETE_COMMANDS or base.startswith("mkfs"):
        return f"破坏性命令：{base}"
    if base == "find" and any(t == "-delete" for t in rest):
        return "破坏性命令：find -delete"
    if base == "reg" and any(t.lower() == "delete" for t in rest):
        return "破坏性命令：reg delete"
    if "czkawka" in base:
        for token in rest:
            low = token.lower()
            if low in {"--delete-files", "--delete-method", "--move-to-trash"}:
                return f"czkawka 删除参数：{token}"
            if (
                token.startswith("-")
                and not token.startswith("--")
                and any(flag in token[1:] for flag in ("D", "y"))
            ):
                return f"czkawka 删除参数：{token}"
        return None
    if base in {"7z", "7za", "7zr", "7zz"}:
        if any(t.lower() in {"-sdel", "-delete"} for t in rest):
            return "7z 删除开关"
        for token in rest:
            if not token.startswith("-"):
                if token.lower() == "d":
                    return "7z d 删除归档内条目"
                break
        return None
    return None


def _segment_reason(segment: str) -> str | None:
    tokens = [_unquote(t) for t in _TOKEN.findall(segment)]
    tokens = [t for t in tokens if t]
    if not tokens:
        return None
    first = _base_command(tokens[0])
    rest = tokens[1:]
    if first in {"echo", "printf", "type", "cat"}:
        # 只是把文本打出来，后续词不是命令。
        return None
    if first in _SHELL_WRAPPERS:
        if first in {"python", "python3", "py", "node"}:
            if _DESTRUCTIVE_SCRIPT.search(" ".join(rest)):
                return f"破坏性脚本调用（{first}）"
            return None
        for token in rest:
            if token.startswith(("-", "/")):
                continue
            nested = _destructive_command_reason(token) if " " in token else None
            return nested or _segment_reason(token)
        return None
    return _first_command_reason(first, rest)


def _split_segments(command: str) -> list[str]:
    """按 shell 分隔符切段，但尊重引号内的 `; | &`（如 python -c "...; ..."）。"""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if quote is not None:
            buf.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ('"', "'"):
            quote = char
            buf.append(char)
            index += 1
            continue
        if char in ";|&\n":
            segments.append("".join(buf))
            buf = []
            while index + 1 < len(command) and command[index + 1] in "|&":
                index += 1
            index += 1
            continue
        buf.append(char)
        index += 1
    segments.append("".join(buf))
    return segments


def _destructive_command_reason(command: str) -> str | None:
    for segment in _split_segments(command):
        reason = _segment_reason(segment)
        if reason is not None:
            return reason
    return None


def _command_texts(arguments: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    for key in _COMMAND_ARG_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            texts.append(value)
        elif (
            isinstance(value, (list, tuple))
            and value
            and all(isinstance(item, str) for item in value)
        ):
            texts.append(" ".join(value))
    return texts


def destructive_reason(tool: str, arguments: Mapping[str, Any], danger: DangerLevel) -> str | None:
    """识别需要强制确认的破坏性操作（删除文件、格式化、清理/终止类命令）。

    只返回原因文本，不判断是否放行；真正的确认在既有 `_evaluate` R4 分支与
    ToolExecutor 审批里完成（ALLOW 模式不绕过，full_auto_no_ask 也不放行 R4）。
    """
    if danger is DangerLevel.READ:
        return None
    if danger is DangerLevel.DESTRUCTIVE:
        return f"破坏性工具：{tool}"
    if _DESTRUCTIVE_TOOL_NAME.search(tool):
        return f"破坏性工具：{tool}"
    for text in _command_texts(arguments):
        hit = _destructive_command_reason(text)
        if hit is not None:
            return hit
    return None


class AuthorizationService:
    """授权事实源。所有写操作在实例锁内完成，避免限次授权并发超额。"""

    @staticmethod
    def redact_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
        """公开脱敏入口：供产品接口层展示审批参数，复用审计同一套敏感词规则。"""
        redacted = _redact(arguments)
        return dict(redacted) if isinstance(redacted, Mapping) else {}

    @property
    def rule_version(self) -> str:
        """当前授权规则版本；用于审批指纹与恢复意图的显式绑定。"""
        return self._rule_version

    def approval_expiry(self, now: datetime | None = None) -> datetime:
        """按服务 TTL 计算审批过期时间；调用方把它同时传给指纹与审批创建，避免漂移。"""
        return (now or self._clock.now()) + timedelta(seconds=self._approval_ttl_s)

    def __init__(
        self,
        path: Path,
        clock: Clock | None = None,
        policy: Policy | None = None,
        *,
        approval_ttl_s: float = 3600.0,
        rule_version: str = DEFAULT_RULE_VERSION,
    ) -> None:
        self._path = path
        self._clock = clock or SystemClock()
        self._policy = policy or Policy(mode=PermissionMode.ASK)
        self._approval_ttl_s = approval_ttl_s
        self._rule_version = str(rule_version or DEFAULT_RULE_VERSION)
        self._lock = asyncio.Lock()
        self._grants: dict[str, AuthorizationGrant] = {}
        self._approvals: dict[str, ApprovalRecord] = {}
        self._tokens: dict[str, ApprovalToken] = {}
        self._audit: list[AuditEvent] = []
        self._emergency = False
        self._deny_rules: tuple[str, ...] = ()
        self._session_grants: dict[str, str] = {}
        self._cancelled_approvals: set[str] = set()
        self._resume_intents: dict[str, ResumeIntent] = {}
        # F05：终态任务按显式 task_id 可见。current_for_session 只返回活动任务，
        # 这里补一张终态表，执行前守卫据此识别 CANCELLED/ARCHIVED。
        self._terminal_tasks: dict[str, str] = {}
        self._load()

    # —— 持久化 ——

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for item in raw.get("grants", []):
            try:
                grant = AuthorizationGrant.model_validate(item)
            except Exception:
                continue
            self._grants[grant.id] = grant
        for item in raw.get("approvals", []):
            try:
                approval = ApprovalRecord.model_validate(item)
            except Exception:
                continue
            self._approvals[approval.id] = approval
            if approval.status is ApprovalStatus.PENDING:
                self._cancelled_approvals.discard(approval.id)
        for item in raw.get("tokens", []):
            try:
                token = ApprovalToken.model_validate(item)
            except Exception:
                continue
            self._tokens[token.id] = token
        for item in raw.get("resume_intents", []):
            try:
                intent = ResumeIntent.model_validate(item)
            except Exception:
                continue
            self._resume_intents[intent.id] = intent
        for item in raw.get("audit", []):
            try:
                self._audit.append(AuditEvent.model_validate(item))
            except Exception:
                continue
        for task_id, status in raw.get("terminal_tasks", {}).items():
            normalized = str(status).lower()
            if normalized in TASK_TERMINAL_STATUSES:
                self._terminal_tasks[str(task_id)] = normalized
        self._emergency = bool(raw.get("emergency", False))
        self._deny_rules = tuple(str(item) for item in raw.get("deny_rules", []))
        self._audit.append(
            AuditEvent(
                id=self._new_id("aud"),
                at=self._clock.now(),
                kind=AuditKind.RECOVERED,
                actor="system",
                detail={
                    "grants": len(self._grants),
                    "pending_approvals": sum(
                        1 for a in self._approvals.values() if a.status is ApprovalStatus.PENDING
                    ),
                },
            )
        )
        self._save()

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "grants": [g.model_dump(mode="json") for g in self._grants.values()],
            "approvals": [a.model_dump(mode="json") for a in self._approvals.values()],
            "tokens": [t.model_dump(mode="json") for t in self._tokens.values()],
            "audit": [e.model_dump(mode="json") for e in self._audit[-500:]],
            "emergency": self._emergency,
            "deny_rules": list(self._deny_rules),
            "resume_intents": [r.model_dump(mode="json") for r in self._resume_intents.values()],
            "terminal_tasks": dict(self._terminal_tasks),
        }
        temp = self._path.with_suffix(self._path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self._path)

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}_{uuid4().hex[:12]}"

    def _record_audit(
        self,
        kind: AuditKind,
        *,
        actor: str = "system",
        session_id: str | None = None,
        task_id: str | None = None,
        tool: str | None = None,
        resource: str | None = None,
        grant_id: str | None = None,
        approval_id: str | None = None,
        decision: str | None = None,
        risk: RiskLevel | None = None,
        reason: str = "",
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        self._audit.append(
            AuditEvent(
                id=self._new_id("aud"),
                at=self._clock.now(),
                kind=kind,
                actor=actor,
                session_id=session_id,
                task_id=task_id,
                tool=tool,
                resource=resource,
                grant_id=grant_id,
                approval_id=approval_id,
                decision=decision,
                risk=risk,
                reason=reason,
                detail=dict(_redact(detail or {})),
            )
        )
        self._audit = self._audit[-500:]

    # —— 风险分级 ——

    def classify(self, tool: str, danger: DangerLevel, arguments: Mapping[str, Any]) -> RiskLevel:
        name = tool.lower()
        text = f"{name} {_text(arguments)}".lower()
        if any(hint in text for hint in _PAYMENT_HINTS) or (
            any(hint in name for hint in _EXTERNAL_HINTS) and any(k in text for k in _SENSITIVE)
        ):
            return RiskLevel.R4
        if destructive_reason(tool, arguments, danger) is not None:
            # 删除文件 / 破坏性命令 / 删除类工具：即使 ALLOW 全自动也要逐次确认。
            return RiskLevel.R4
        if danger is DangerLevel.READ:
            if any(key in text for key in _SENSITIVE) or any(h in name for h in _EXTERNAL_HINTS):
                return RiskLevel.R3
            return RiskLevel.R0 if tool in _READ_TOOLS else RiskLevel.R1
        if danger is DangerLevel.WRITE:
            path = str(arguments.get("path", ""))
            if path.startswith(("/", "~", "..")) or "windows" in path.lower():
                return RiskLevel.R3
            return RiskLevel.R2
        if any(hint in name for hint in _DESTRUCTIVE_HINTS):
            return RiskLevel.R3
        return RiskLevel.R3  # EXEC / 未知：保守

    # —— 授权生命周期 ——

    async def create_grant(
        self,
        grant_id: str,
        *,
        scope: GrantScope,
        actor: str = "user",
        name: str = "",
        tools: tuple[str, ...] = (),
        resources: tuple[str, ...] = (),
        actions: tuple[str, ...] = (),
        max_risk: RiskLevel = RiskLevel.R2,
        mode: PermissionMode = PermissionMode.ASK,
        session_id: str | None = None,
        task_id: str | None = None,
        subject: str | None = None,
        expires_at: Any = None,
        max_uses: int | None = None,
        reason: str = "",
    ) -> AuthorizationGrant:
        if scope is GrantScope.LONG_TERM and RISK_RANK[max_risk] >= RISK_RANK[RiskLevel.R4]:
            raise ValueError("long-term grant cannot cover R4")
        now = self._clock.now()
        async with self._lock:
            grant = AuthorizationGrant(
                id=grant_id,
                name=name,
                scope=scope,
                status=GrantStatus.ACTIVE,
                mode=mode,
                tools=tuple(tools),
                resources=tuple(resources),
                actions=tuple(actions),
                max_risk=max_risk,
                session_id=session_id,
                task_id=task_id,
                subject=subject,
                expires_at=expires_at,
                max_uses=max_uses,
                actor=actor,
                reason=reason,
                created_at=now,
                updated_at=now,
            )
            self._grants[grant.id] = grant
            self._record_audit(
                AuditKind.GRANT_CREATED, actor=actor, grant_id=grant.id, reason=reason
            )
            self._save()
            return grant

    async def update_grant(self, grant_id: str, **changes: Any) -> AuthorizationGrant:
        async with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                raise KeyError(grant_id)
            allowed = {
                "name",
                "tools",
                "resources",
                "actions",
                "max_risk",
                "expires_at",
                "max_uses",
                "subject",
                "task_id",
                "session_id",
            }
            unknown = set(changes) - allowed
            if unknown:
                raise ValueError(f"unsupported grant fields: {sorted(unknown)}")
            grant = grant.model_copy(update={**changes, "updated_at": self._clock.now()})
            self._grants[grant_id] = grant
            self._record_audit(AuditKind.GRANT_UPDATED, grant_id=grant_id, detail=changes)
            self._save()
            return grant

    async def set_grant_status(
        self, grant_id: str, status: GrantStatus, *, actor: str
    ) -> AuthorizationGrant:
        async with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                raise KeyError(grant_id)
            grant = grant.model_copy(update={"status": status, "updated_at": self._clock.now()})
            self._grants[grant_id] = grant
            kind = (
                AuditKind.GRANT_REVOKED
                if status is GrantStatus.REVOKED
                else AuditKind.GRANT_DISABLED
            )
            self._record_audit(kind, actor=actor, grant_id=grant_id, reason=status.value)
            self._save()
            return grant

    def list_grants(self) -> list[AuthorizationGrant]:
        return sorted(self._grants.values(), key=lambda item: item.id)

    def get_grant(self, grant_id: str) -> AuthorizationGrant | None:
        return self._grants.get(grant_id)

    def list_tokens(self) -> list[ApprovalToken]:
        return sorted(self._tokens.values(), key=lambda item: item.id)

    def snapshot(self) -> dict[str, Any]:
        return {
            "emergency": self._emergency,
            "grants": [g.model_dump(mode="json") for g in self.list_grants()],
            "approvals": [
                a.model_dump(mode="json")
                for a in sorted(self._approvals.values(), key=lambda item: item.id)
            ],
            "audit": [e.model_dump(mode="json") for e in self._audit[-200:]],
            "resume_intents": [r.model_dump(mode="json") for r in self._resume_intents.values()],
        }

    # —— 授权判定 ——

    def _expire(self) -> None:
        now = self._clock.now()
        for grant in list(self._grants.values()):
            if grant.status is GrantStatus.ACTIVE and grant.expires_at is not None:
                if grant.expires_at <= now:
                    self._grants[grant.id] = grant.model_copy(
                        update={"status": GrantStatus.EXPIRED, "updated_at": now}
                    )
        for approval in list(self._approvals.values()):
            if approval.status is ApprovalStatus.PENDING and approval.expires_at is not None:
                if approval.expires_at <= now:
                    self._approvals[approval.id] = approval.model_copy(
                        update={"status": ApprovalStatus.EXPIRED, "resolved_at": now}
                    )
                    self._cancelled_approvals.add(approval.id)

    def _match_grant(
        self,
        grant: AuthorizationGrant,
        tool: str,
        arguments: Mapping[str, Any],
        risk: RiskLevel,
        *,
        session_id: str,
        task_id: str | None,
        subject: str | None,
    ) -> bool:
        if grant.status is not GrantStatus.ACTIVE:
            return False
        if grant.session_id is not None and grant.session_id != session_id:
            return False
        if grant.task_id is not None and grant.task_id != task_id:
            return False
        if grant.subject is not None and grant.subject != subject:
            return False
        if grant.tools and not any(fnmatchcase(tool, pattern) for pattern in grant.tools):
            return False
        if grant.actions and not any(
            fnmatchcase(str(subject), pattern) for pattern in grant.actions
        ):
            return False
        if grant.resources:
            values = [str(v) for v in arguments.values() if isinstance(v, (str, int, float))]
            if not any(
                fnmatchcase(value, pattern) for value in values for pattern in grant.resources
            ):
                return False
        if RISK_RANK[risk] > RISK_RANK[grant.max_risk]:
            return False
        if grant.scope is GrantScope.LONG_TERM and risk is RiskLevel.R4:
            return False
        if grant.max_uses is not None and grant.used >= grant.max_uses:
            return False
        return True

    def _scope_applies(
        self,
        grant: AuthorizationGrant,
        tool: str,
        *,
        session_id: str,
        task_id: str | None,
        subject: str | None,
    ) -> bool:
        """授权记录是否"管辖"当前操作的范围维度（会话/任务/主体/工具/动作）。

        与 `_match_grant` 的区别：本方法**不**检查 status、uses、risk、resources。
        它只回答"这条记录是不是为当前上下文设立的约束"。答案用于建立授权边界：
        只要有一条记录管辖当前操作，基础 ALLOW 就不得绕过它——即使该记录已经
        过期、耗尽、撤销。否则"失效即回退 base ALLOW"就是一条提权后门。

        不检查 resources 是刻意的：资源不匹配正是要拦下的情形，若让它参与判断
        就会漏拦。范围维度用 session/task/subject 隔离，因此针对任务 A 的记录
        不会意外限制无关任务 B。
        """
        if grant.session_id is not None and grant.session_id != session_id:
            return False
        if grant.task_id is not None and grant.task_id != task_id:
            return False
        if grant.subject is not None and grant.subject != subject:
            return False
        if grant.tools and not any(fnmatchcase(tool, pattern) for pattern in grant.tools):
            return False
        if grant.actions and not any(
            fnmatchcase(str(subject), pattern) for pattern in grant.actions
        ):
            return False
        return True

    def _evaluate(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        danger: DangerLevel,
        *,
        session_id: str,
        task_id: str | None,
        subject: str | None,
        consume: bool,
        mode: PermissionMode | None = None,
        capture: list[list[AuthorizationGrant]] | None = None,
    ) -> AuthorizationDecision:
        risk = self.classify(tool, danger, arguments)
        self._expire()
        if self._emergency:
            return AuthorizationDecision(
                kind=DecisionKind.DENY,
                reason="global emergency stop is active",
                rule="emergency-stop",
                risk=risk,
            )
        if any(fnmatchcase(tool, pattern) for pattern in self._deny_rules):
            return AuthorizationDecision(
                kind=DecisionKind.DENY,
                reason="global deny rule",
                rule="global-deny",
                risk=risk,
            )
        base_policy = self._policy if mode is None else Policy(mode=mode, rules=self._policy.rules)
        base = base_policy.check(tool, dict(arguments), danger)
        if base.kind is DecisionKind.DENY:
            return AuthorizationDecision(
                kind=DecisionKind.DENY, reason=base.reason, rule=base.rule, risk=risk
            )
        # FIX-01：授权取"所有适用限制的交集"，而不是"任一命中即放行"。
        # applicable = 管辖当前上下文/工具的全部授权；matching = 其中真正满足
        # 资源/风险/次数/状态约束的。只有两者一致（全部适用授权都允许）才放行，
        # 否则一条宽松授权无法"拼接"出另一条严格授权禁止的操作；任一条失效也不会
        # 被 base ALLOW 救回（见下方 base 分支的边界判定）。
        applicable = [
            item
            for item in self._grants.values()
            if self._scope_applies(
                item, tool, session_id=session_id, task_id=task_id, subject=subject
            )
        ]
        matching = [
            item
            for item in applicable
            if self._match_grant(
                item,
                tool,
                arguments,
                risk,
                session_id=session_id,
                task_id=task_id,
                subject=subject,
            )
        ]
        # F04：granted 是「全部 applicable 均满足约束」时那批真正放行的授权。
        # 不只消费第一条——applicable 的限次约束按其定义一并记账。
        granted = matching if applicable and len(matching) == len(applicable) else []
        if capture is not None:
            capture.append(granted)
        grant = granted[0] if granted else None
        has_boundary = bool(applicable)
        if subject == "proactive" and grant is None and RISK_RANK[risk] >= RISK_RANK[RiskLevel.R2]:
            # 主动意图不能靠全局 ALLOW 自动获得写权限；必须绑定用户授权。
            return AuthorizationDecision(
                kind=DecisionKind.ASK,
                reason="proactive task needs explicit authorization",
                rule="proactive-gate",
                risk=risk,
                remember=False,
            )
        if risk is RiskLevel.R4 or (risk is RiskLevel.R3 and base.kind is not DecisionKind.ALLOW):
            # R4 必须逐次确认；R3 在全局 ALLOW（用户已显式授权）下沿用既有行为，
            # 其余档位必须走持久化审批。授权只能缩小范围，不能跳过确认。
            return AuthorizationDecision(
                kind=DecisionKind.ASK,
                reason=f"risk {risk.value} requires approval",
                rule="risk-gate",
                remember=False,
                risk=risk,
                grant_id=grant.id if grant is not None else None,
                must_confirm=risk is RiskLevel.R4 or not base.remember,
            )
        if granted:
            # granted 非空时 grant 恒为首条放行授权；这里显式收窄类型供下方引用。
            grant = granted[0]
            if consume:
                # 全部 applicable 限次授权在同一把实例锁内一次性计算并写入，
                # 最后一次 _save 落盘：杜绝「只扣第一条」与并发下的超额放行。
                # 拒绝/超时/取消根本走不到本分支 → 自然不消费额度；结果未知
                # 也不在这里退还，避免不限次重试绕过限次（见 decide 文档）。
                now = self._clock.now()
                for item in granted:
                    used = item.used + 1
                    status = (
                        GrantStatus.EXHAUSTED
                        if item.max_uses is not None and used >= item.max_uses
                        else GrantStatus.ACTIVE
                    )
                    self._grants[item.id] = item.model_copy(
                        update={"used": used, "status": status, "updated_at": now}
                    )
                self._session_grants[session_id] = grant.id
                self._record_audit(
                    AuditKind.TOOL_DECIDED,
                    tool=tool,
                    session_id=session_id,
                    task_id=task_id,
                    grant_id=grant.id,
                    risk=risk,
                    decision="allow",
                    reason=f"matched {len(granted)} authorization grant(s)",
                )
                self._save()
            return AuthorizationDecision(
                kind=DecisionKind.ALLOW,
                reason=f"matched grant {grant.id}",
                rule="authorization-grant",
                risk=risk,
                grant_id=grant.id,
            )
        if base.kind is DecisionKind.ALLOW:
            # FIX-01：局部授权边界优先于基础 ALLOW。
            # 走到这里说明没有任何一条有效 grant 放行本次操作；若当前上下文被显式
            # 授权记录管辖（资源不符 / 次数耗尽 / 过期 / 撤销 / task 不匹配），基础
            # ALLOW 不得把它"救回来"——否则局部限制形同虚设，且多个授权会拼接出
            # 本不具备的权限。没有管辖记录时保留既有合法 ALLOW 行为。
            if has_boundary:
                return AuthorizationDecision(
                    kind=DecisionKind.ASK,
                    reason="explicit authorization boundary blocks base ALLOW fallback",
                    rule="authorization-boundary",
                    remember=False,
                    risk=risk,
                    must_confirm=False,
                )
            return AuthorizationDecision(
                kind=DecisionKind.ALLOW, reason=base.reason, rule=base.rule, risk=risk
            )
        return AuthorizationDecision(
            kind=DecisionKind.ASK,
            reason=base.reason,
            rule=base.rule,
            remember=base.remember,
            risk=risk,
            must_confirm=False,
        )

    async def decide(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        danger: DangerLevel,
        *,
        session_id: str,
        task_id: str | None = None,
        subject: str | None = None,
        consume: bool = True,
        mode: PermissionMode | None = None,
    ) -> AuthorizationDecision:
        """最终准入：决定 ALLOW / ASK / DENY，并在实例锁内原子消费全部适用限次授权。

        与 `peek_decide`（授权预判）的边界：预判同步只读、不扣额度、不写审计；
        本方法一旦返回 ALLOW 即视为已准入，额度在此刻扣减。因此调用方必须把
        执行前有效性校验放在判定之前（ToolExecutor 已在 check_async 前守卫）；
        准入之后的拒绝 / 审批超时 / 执行前取消不由本服务退还额度，结果未知也
        不自动退还重试——否则同一 grant 可被无限次重试绕过限次。
        """
        async with self._lock:
            return self._evaluate(
                tool,
                arguments,
                danger,
                session_id=session_id,
                task_id=task_id,
                subject=subject,
                consume=consume,
                mode=mode,
            )

    def peek_decide(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        danger: DangerLevel,
        *,
        session_id: str,
        task_id: str | None = None,
        subject: str | None = None,
        mode: PermissionMode | None = None,
    ) -> AuthorizationDecision:
        """授权预判（非最终准入）：同步只读，同批并行判断用，不扣额度、不写审计。

        预判返回 ALLOW 不代表已获得额度；真正准入必须再走 `decide`。
        """
        return self._evaluate(
            tool,
            arguments,
            danger,
            session_id=session_id,
            task_id=task_id,
            subject=subject,
            consume=False,
            mode=mode,
        )

    async def finalize_admission(
        self,
        grant_id: str | None,
        tool: str,
        arguments: Mapping[str, Any],
        danger: DangerLevel,
        *,
        session_id: str,
        task_id: str | None = None,
        subject: str | None = None,
        mode: PermissionMode | None = None,
        risk: RiskLevel | None = None,
        rule: str | None = None,
        pre_check: Callable[[], str | None] | None = None,
    ) -> AuthorizationDecision | None:
        """R06：最终执行准入——handler 前一步才消费额度。

        `decide()` 保留原有 consume 语义供既有调用方使用；装配层把执行器的
        `check_async` 换成只读预判（见 runtime_support._PrecheckAuthorizationPolicy），
        因此预检查/拒绝/审批超时/取消都不会走到这里，也就不会扣额度。

        返回 None 表示准入通过（无 grant 绑定时无需消费）；返回 DENY 决策表示
        执行器必须拒绝执行。额度与审批凭据完全分离：这里只改 grant.used，
        不碰 ApprovalToken.consumed / ApprovalRecord.status。

        CLOSE-04：`pre_check` 是执行器注入的**同步**最终有效性复检（任务终态、
        撤权、不可逆降级等），在本服务实例锁内、**消费额度之前**执行——返回
        阻塞原因则直接 DENY，额度分文不扣（"确定未执行的操作不得消耗授权额度"）。
        复检通过并消费后，调用方与 handler 之间不再有 await 窗口，准入即执行。
        """
        async with self._lock:
            if pre_check is not None:
                try:
                    blocked = pre_check()
                except Exception as exc:  # 复检异常 fail-closed，且不消费额度
                    return AuthorizationDecision(
                        kind=DecisionKind.DENY,
                        reason=f"final admission recheck failed: {type(exc).__name__}: {exc}",
                        rule="admission-recheck-failed",
                    )
                if blocked is not None:
                    return AuthorizationDecision(
                        kind=DecisionKind.DENY,
                        reason=blocked,
                        rule="admission-recheck-blocked",
                    )
            captured: list[list[AuthorizationGrant]] = []
            fresh = self._evaluate(
                tool,
                arguments,
                danger,
                session_id=session_id,
                task_id=task_id,
                subject=subject,
                consume=False,
                mode=mode,
                capture=captured,
            )
            if fresh.kind is DecisionKind.DENY:
                return fresh
            if risk is not None and fresh.risk != risk:
                return AuthorizationDecision(
                    kind=DecisionKind.DENY,
                    reason="risk changed before final execution admission",
                    rule="admission-risk-changed",
                    risk=fresh.risk,
                )
            if grant_id is None:
                # 基础 ALLOW / 无绑定的 ASK 没有可消费额度，保持旧行为。
                return None
            grants = captured[0] if captured else []
            if fresh.grant_id != grant_id:
                return AuthorizationDecision(
                    kind=DecisionKind.DENY,
                    reason="authorization grant changed before final execution admission",
                    rule="admission-grant-changed",
                    risk=fresh.risk,
                    grant_id=grant_id,
                )
            if not grants:
                # 交集为空：任一条 grant 耗尽/过期/撤销/资源不符都会走到这里。
                return AuthorizationDecision(
                    kind=DecisionKind.DENY,
                    reason="authorization grant no longer available before execution",
                    rule="admission-grant-unavailable",
                    risk=fresh.risk,
                    grant_id=grant_id,
                )
            now = self._clock.now()
            originals = {item.id: item for item in grants}
            previous_session = self._session_grants.get(session_id)
            audit_index = len(self._audit)
            try:
                for item in grants:
                    used = item.used + 1
                    status = (
                        GrantStatus.EXHAUSTED
                        if item.max_uses is not None and used >= item.max_uses
                        else GrantStatus.ACTIVE
                    )
                    self._grants[item.id] = item.model_copy(
                        update={"used": used, "status": status, "updated_at": now}
                    )
                self._session_grants[session_id] = grant_id
                self._record_audit(
                    AuditKind.TOOL_DECIDED,
                    tool=tool,
                    session_id=session_id,
                    task_id=task_id,
                    grant_id=grant_id,
                    risk=fresh.risk,
                    decision="allow",
                    reason=f"final admission consumed {len(grants)} authorization grant(s)",
                    detail={"rule": rule, "grant_ids": [item.id for item in grants]},
                )
                self._save()
            except Exception as exc:
                # 写盘失败：内存态回滚并 fail-closed，绝不静默放行。
                del self._audit[audit_index:]
                for item_id, item in originals.items():
                    self._grants[item_id] = item
                if previous_session is None:
                    self._session_grants.pop(session_id, None)
                else:
                    self._session_grants[session_id] = previous_session
                self._record_audit(
                    AuditKind.GRANT_CONSUME_FAILED,
                    tool=tool,
                    session_id=session_id,
                    task_id=task_id,
                    grant_id=grant_id,
                    risk=fresh.risk,
                    decision="deny",
                    reason=f"quota consume persistence failed: {type(exc).__name__}: {exc}",
                    detail={"grant_ids": [item.id for item in grants]},
                )
                with suppress(Exception):
                    self._save()
                return AuthorizationDecision(
                    kind=DecisionKind.DENY,
                    reason="quota consume persistence failed; execution blocked",
                    rule="grant-consume-failed",
                    risk=fresh.risk,
                    grant_id=grant_id,
                )
            return None

    # —— 审批 ——

    @staticmethod
    def fingerprint(
        request: ApprovalRequest,
        *,
        task_id: str | None,
        risk: RiskLevel,
        version: int | None = None,
        expires_at: datetime | None = None,
        rule_version: str | None = None,
    ) -> str:
        """审批/恢复指纹。

        原有六维保持不变；B5 新增的可选三维（version / expires_at / rule_version）
        由调用方显式传入时才进入摘要——旧调用方仍得到旧摘要，历史记录可读。
        恢复路径要求新三维齐全且逐项匹配，缺失或失配一律 BLOCKED，绝不默许。
        """
        parts: list[str] = [
            request.session_id,
            task_id or "",
            request.tool,
            request.tool_call_id,
            str(risk.value),
            _canonical_text(request.arguments),
        ]
        if version is not None:
            parts.append(f"ver={int(version)}")
        if expires_at is not None:
            parts.append(f"exp={expires_at.isoformat()}")
        if rule_version is not None:
            parts.append(f"rule={rule_version}")
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]

    async def request_approval(
        self,
        request: ApprovalRequest,
        *,
        task_id: str | None = None,
        risk: RiskLevel | None = None,
        version: int = 1,
        expires_at: datetime | None = None,
        rule_version: str | None = None,
    ) -> ApprovalRecord:
        """创建审批。新增 `expires_at` / `rule_version` 为可选绑定参数：

        两者都不传时保持旧摘要算法，历史/测试调用方零改动；任一传入即启用 B5 绑定，
        同时把 version/expires/rule 写入摘要与审批记录，恢复时逐项校验。
        """
        level = risk or self.classify(request.tool, request.danger, request.arguments)
        bound = expires_at is not None or rule_version is not None
        # 稳定查找键不含过期时间；授权判定指纹含过期时间。重放先用稳定键定位，
        # 再逐项核验 version/rule_version/未过期，避免每次请求的新时间戳造成误拒绝。
        lookup = self.fingerprint(request, task_id=task_id, risk=level)
        digest = self.fingerprint(
            request,
            task_id=task_id,
            risk=level,
            version=version if bound else None,
            expires_at=expires_at,
            rule_version=rule_version,
        )
        async with self._lock:
            self._expire()
            existing = next(
                (
                    item
                    for item in self._approvals.values()
                    if item.status is ApprovalStatus.PENDING
                    and (
                        item.fingerprint == digest
                        or (
                            bound
                            and item.lookup_fingerprint == lookup
                            and item.version == version
                            and item.rule_version == rule_version
                        )
                    )
                ),
                None,
            )
            if existing is not None:
                return existing
            now = self._clock.now()
            expiry = expires_at or self.approval_expiry(now)
            record = ApprovalRecord(
                id=self._new_id("apr"),
                fingerprint=digest,
                lookup_fingerprint=lookup if bound else None,
                session_id=request.session_id,
                tool_call_id=request.tool_call_id,
                task_id=task_id,
                tool=request.tool,
                arguments=dict(_redact(request.arguments)),
                danger=str(request.danger),
                risk=level,
                reason=request.reason,
                must_confirm=request.must_confirm,
                created_at=now,
                expires_at=expiry,
                version=version,
                rule_version=rule_version if bound else None,
            )
            self._approvals[record.id] = record
            self._record_audit(
                AuditKind.APPROVAL_REQUESTED,
                session_id=request.session_id,
                task_id=task_id,
                tool=request.tool,
                approval_id=record.id,
                risk=level,
                reason=request.reason,
            )
            self._save()
            return record

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        approved: bool,
        actor: str,
        scope: ApprovalDecisionScope = ApprovalDecisionScope.ONCE,
        note: str | None = None,
        version: int | None = None,
    ) -> ApprovalToken | None:
        async with self._lock:
            record = self._approvals.get(approval_id)
            if record is None or record.status is not ApprovalStatus.PENDING:
                return None
            if version is not None and version != record.version:
                return None
            now = self._clock.now()
            if record.expires_at is not None and record.expires_at <= now:
                self._approvals[approval_id] = record.model_copy(
                    update={"status": ApprovalStatus.EXPIRED, "resolved_at": now}
                )
                self._save()
                return None
            status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
            self._approvals[approval_id] = record.model_copy(
                update={
                    "status": status,
                    "decision_scope": scope,
                    "note": note,
                    "resolved_at": now,
                }
            )
            token: ApprovalToken | None = None
            if approved:
                token = ApprovalToken(
                    id=self._new_id("atok"),
                    approval_id=approval_id,
                    fingerprint=record.fingerprint,
                    lookup_fingerprint=record.lookup_fingerprint,
                    created_at=now,
                )
                self._tokens[token.id] = token
                # FIX-03：批准时即持久化恢复意图。它记录"原操作尚未执行、批准后可
                # 重放"的最小信息；若同进程仍有 future 在等，原 turn 会自然消费它，
                # 该 intent 随后由 consumer 标记为 executed；若进程重启过，则由此
                # intent 驱动自动续跑（见 UnifiedApprovalBroker / ResumeExecutor）。
                intent = ResumeIntent(
                    id=self._new_id("res"),
                    approval_id=approval_id,
                    fingerprint=record.fingerprint,
                    session_id=record.session_id,
                    task_id=record.task_id,
                    tool_call_id=record.tool_call_id,
                    tool=record.tool,
                    arguments=dict(record.arguments),
                    danger=record.danger,
                    risk=record.risk,
                    version=record.version,
                    approval_expires_at=record.expires_at,
                    rule_version=record.rule_version,
                    created_at=now,
                )
                self._resume_intents[intent.id] = intent
                self._record_audit(
                    AuditKind.RESUME_SCHEDULED,
                    actor=actor,
                    session_id=record.session_id,
                    task_id=record.task_id,
                    tool=record.tool,
                    approval_id=approval_id,
                    risk=record.risk,
                    reason="approved operation scheduled for resume",
                )
            self._record_audit(
                AuditKind.APPROVAL_APPROVED if approved else AuditKind.APPROVAL_REJECTED,
                actor=actor,
                session_id=record.session_id,
                task_id=record.task_id,
                tool=record.tool,
                approval_id=approval_id,
                risk=record.risk,
                reason=note or "",
                detail={"scope": scope.value},
            )
            self._save()
            return token

    async def consume_approval_by_fingerprint(
        self,
        fingerprint: str,
        *,
        version: int | None = None,
        expires_at: datetime | None = None,
        rule_version: str | None = None,
        lookup_fingerprint: str | None = None,
    ) -> bool:
        """FIX-03：重放同一操作时复用已批准且未消费的凭据，避免重复审批。

        只在参数/任务/风险指纹完全一致、审批仍为 APPROVED、未过期时消费一次；
        B5 起显式传入的 version/expires_at/rule_version 也必须逐项匹配，缺失绑定的
        旧记录不会被新绑定调用消费（fail-closed）。
        """
        async with self._lock:
            now = self._clock.now()
            for token in list(self._tokens.values()):
                matched = token.fingerprint == fingerprint or (
                    lookup_fingerprint is not None
                    and token.lookup_fingerprint == lookup_fingerprint
                )
                if token.consumed or token.revoked or not matched:
                    continue
                record = self._approvals.get(token.approval_id)
                if record is None or record.status is not ApprovalStatus.APPROVED:
                    continue
                if record.expires_at is not None and record.expires_at <= now:
                    continue
                if version is not None and record.version != version:
                    continue
                if expires_at is not None and record.expires_at != expires_at:
                    continue
                if rule_version is not None and record.rule_version != rule_version:
                    continue
                if (expires_at is not None or rule_version is not None) and (
                    record.expires_at is None or record.rule_version is None
                ):
                    continue
                self._tokens[token.id] = token.model_copy(update={"consumed": True})
                self._approvals[record.id] = record.model_copy(
                    update={"status": ApprovalStatus.CONSUMED}
                )
                self._record_audit(
                    AuditKind.TOOL_DECIDED,
                    session_id=record.session_id,
                    task_id=record.task_id,
                    tool=record.tool,
                    approval_id=record.id,
                    risk=record.risk,
                    decision="allow",
                    reason="resume reused prior approval (fingerprint matched)",
                )
                self._save()
                return True
            return False

    async def consume_token(self, token_id: str, fingerprint: str) -> bool:
        async with self._lock:
            token = self._tokens.get(token_id)
            if token is None or token.consumed or token.revoked or token.fingerprint != fingerprint:
                return False
            record = self._approvals.get(token.approval_id)
            if record is None or record.status is not ApprovalStatus.APPROVED:
                return False
            self._tokens[token_id] = token.model_copy(update={"consumed": True})
            self._approvals[record.id] = record.model_copy(
                update={"status": ApprovalStatus.CONSUMED}
            )
            self._save()
            return True

    # —— FIX-03：审批恢复意图 ——

    def resume_binding_error(
        self, intent: ResumeIntent, record: ApprovalRecord | None = None
    ) -> str | None:
        """B5：恢复前逐项核对 version / 过期时间 / 规则版本。

        返回 None 表示绑定一致；旧记录（无新绑定字段）返回明确原因，由调用方
        标记 BLOCKED 并要求人工核验，绝不因为"重启了"而默许恢复。
        """
        if record is None:
            record = self._approvals.get(intent.approval_id)
        if record is None:
            return "approval record missing"
        if intent.fingerprint != record.fingerprint:
            return "fingerprint mismatch"
        if intent.version != record.version:
            return "approval version mismatch"
        if intent.approval_expires_at is None or record.expires_at is None:
            return "approval expiry binding missing"
        if intent.approval_expires_at != record.expires_at:
            return "approval expiry mismatch"
        # 规则版本按"形状一致"判定：两侧同为 None（旧式无绑定，默认路径）是合法
        # 一致，不是绑定缺失；只有一侧 None 才算绑定缺失。否则默认路径（无规则
        # 版本）批准后创建的恢复意图会在 pending_resumes 的非 legacy 过滤里被
        # resume_binding_error 永久拒绝，意图不可见。
        if (intent.rule_version is None) != (record.rule_version is None):
            return "rule version binding missing"
        if intent.rule_version is not None and intent.rule_version != record.rule_version:
            return "rule version mismatch"
        return None

    def pending_resumes(self, session_id: str | None = None) -> list[ResumeIntent]:
        """返回待重新驱动执行的恢复意图（未消费、未过期、状态 PENDING）。"""
        now = self._clock.now()
        out: list[ResumeIntent] = []
        for item in sorted(self._resume_intents.values(), key=lambda value: value.id):
            if item.status is not ResumeStatus.PENDING:
                continue
            if session_id is not None and item.session_id != session_id:
                continue
            record = self._approvals.get(item.approval_id)
            # 只有"批准仍在、对应凭据未消费"的操作才可重放；拒绝/过期/取消/撤权
            # 都会让 approval 不再是 APPROVED 或 token 已消费。
            if record is None or record.status is not ApprovalStatus.APPROVED:
                continue
            if record.expires_at is not None and record.expires_at <= now:
                continue
            if not any(
                not token.consumed and not token.revoked and token.fingerprint == item.fingerprint
                for token in self._tokens.values()
                if token.approval_id == item.approval_id
            ):
                continue
            # 新绑定意图必须逐项匹配；旧意图（无新字段）仍返回以便上层显式 BLOCKED，
            # 不让"历史可读"变成"历史可自动复活"。
            legacy = item.approval_expires_at is None and item.rule_version is None
            if not legacy and self.resume_binding_error(item, record) is not None:
                continue
            out.append(item)
        return out

    async def mark_resume(
        self, resume_id: str, status: ResumeStatus, *, reason: str = ""
    ) -> ResumeIntent | None:
        """更新恢复意图状态并留审计。BLOCKED/INVALIDATED 不会消费凭据。"""
        async with self._lock:
            item = self._resume_intents.get(resume_id)
            if item is None:
                return None
            updated = item.model_copy(
                update={"status": status, "reason": reason, "resolved_at": self._clock.now()}
            )
            self._resume_intents[resume_id] = updated
            kind = {
                ResumeStatus.EXECUTED: AuditKind.RESUME_EXECUTED,
                ResumeStatus.BLOCKED: AuditKind.RESUME_BLOCKED,
                ResumeStatus.INVALIDATED: AuditKind.RESUME_BLOCKED,
                ResumeStatus.PENDING: AuditKind.RESUME_SCHEDULED,
            }[status]
            self._record_audit(
                kind,
                session_id=item.session_id,
                task_id=item.task_id,
                tool=item.tool,
                approval_id=item.approval_id,
                reason=reason,
            )
            self._save()
            return updated

    def get_resume(self, resume_id: str) -> ResumeIntent | None:
        return self._resume_intents.get(resume_id)

    def pending_resumes_for_approval(self, approval_id: str) -> list[ResumeIntent]:
        return [
            item
            for item in self._resume_intents.values()
            if item.approval_id == approval_id and item.status is ResumeStatus.PENDING
        ]

    def pending_approvals(self, session_id: str | None = None) -> list[ApprovalRecord]:
        return [
            item
            for item in sorted(self._approvals.values(), key=lambda value: value.id)
            if item.status is ApprovalStatus.PENDING
            and (session_id is None or item.session_id == session_id)
        ]

    def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        return self._approvals.get(approval_id)

    def find_pending_by_call(self, tool_call_id: str) -> ApprovalRecord | None:
        return next(
            (
                item
                for item in self._approvals.values()
                if item.tool_call_id == tool_call_id and item.status is ApprovalStatus.PENDING
            ),
            None,
        )

    def cancelled_approvals_for_task(self, task_id: str) -> list[ApprovalRecord]:
        return [
            item
            for item in self._approvals.values()
            if item.task_id == task_id and item.status is ApprovalStatus.CANCELLED
        ]

    async def cancel_approvals_for_task(self, task_id: str, *, actor: str) -> int:
        count = 0
        async with self._lock:
            for item in list(self._approvals.values()):
                # FIX-03：APPROVED 但未消费的审批同样要作废——它可能正在等待恢复执行，
                # 任务取消后不得再重放。CONSUMED/已执行的不动（副作用已发生，取消无意义）。
                if item.task_id == task_id and item.status in (
                    ApprovalStatus.PENDING,
                    ApprovalStatus.APPROVED,
                ):
                    self._approvals[item.id] = item.model_copy(
                        update={
                            "status": ApprovalStatus.CANCELLED,
                            "resolved_at": self._clock.now(),
                        }
                    )
                    self._cancelled_approvals.add(item.id)
                    self._record_audit(
                        AuditKind.APPROVAL_CANCELLED,
                        actor=actor,
                        approval_id=item.id,
                        task_id=task_id,
                        reason="task cancelled",
                    )
                    count += 1
            # 作废该任务下所有待恢复意图，避免自动续跑。
            for intent in list(self._resume_intents.values()):
                if intent.task_id == task_id and intent.status is ResumeStatus.PENDING:
                    self._resume_intents[intent.id] = intent.model_copy(
                        update={
                            "status": ResumeStatus.INVALIDATED,
                            "reason": "task cancelled",
                            "resolved_at": self._clock.now(),
                        }
                    )
                    self._record_audit(
                        AuditKind.RESUME_BLOCKED,
                        actor=actor,
                        task_id=task_id,
                        approval_id=intent.approval_id,
                        reason="task cancelled before resume",
                    )
            if count:
                self._save()
        return count

    async def cancel_for_task(
        self,
        task_id: str,
        reason: str = "task cancelled",
        *,
        actor: str = "user",
        subagent_runs: Any | None = None,
    ) -> dict[str, Any]:
        """B5：任务取消/撤权的统一结算入口。

        保留审计：已执行（CONSUMED）的审批与产物一律不动；只取消 PENDING/APPROVED、
        撤回未消费 grant/token、作废旧 resume intent、登记终态，并可把取消传播到
        子代理登记处。返回结算清单（全程 fail-closed，不启动任何新动作）。
        """
        approvals_cancelled: list[str] = []
        grants_revoked: list[str] = []
        tokens_revoked: list[str] = []
        resumes_invalidated: list[str] = []
        subagent_settlement: Any = None
        async with self._lock:
            now = self._clock.now()
            affected_approvals = [
                item
                for item in list(self._approvals.values())
                if item.task_id == task_id
                and item.status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED)
            ]
            approval_ids = {item.id for item in affected_approvals}
            linked_grants = {item.grant_id for item in affected_approvals if item.grant_id}
            for item in affected_approvals:
                self._approvals[item.id] = item.model_copy(
                    update={"status": ApprovalStatus.CANCELLED, "resolved_at": now}
                )
                self._cancelled_approvals.add(item.id)
                self._record_audit(
                    AuditKind.APPROVAL_CANCELLED,
                    actor=actor,
                    session_id=item.session_id,
                    task_id=task_id,
                    tool=item.tool,
                    approval_id=item.id,
                    reason=reason,
                )
                approvals_cancelled.append(item.id)
            for token in list(self._tokens.values()):
                if token.approval_id not in approval_ids or token.consumed or token.revoked:
                    continue
                self._tokens[token.id] = token.model_copy(update={"revoked": True})
                tokens_revoked.append(token.id)
            for grant in list(self._grants.values()):
                if grant.id not in linked_grants and grant.task_id != task_id:
                    continue
                if grant.status is not GrantStatus.ACTIVE:
                    continue
                self._grants[grant.id] = grant.model_copy(
                    update={"status": GrantStatus.REVOKED, "updated_at": now}
                )
                self._record_audit(
                    AuditKind.GRANT_REVOKED,
                    actor=actor,
                    task_id=task_id,
                    grant_id=grant.id,
                    reason=reason,
                )
                grants_revoked.append(grant.id)
            for intent in list(self._resume_intents.values()):
                if intent.task_id != task_id or intent.status is not ResumeStatus.PENDING:
                    continue
                self._resume_intents[intent.id] = intent.model_copy(
                    update={
                        "status": ResumeStatus.INVALIDATED,
                        "reason": reason,
                        "resolved_at": now,
                    }
                )
                self._record_audit(
                    AuditKind.RESUME_BLOCKED,
                    actor=actor,
                    task_id=task_id,
                    approval_id=intent.approval_id,
                    reason=f"{reason}; no replay after cancellation",
                )
                resumes_invalidated.append(intent.id)
            if self._terminal_tasks.get(task_id) != "cancelled":
                self._terminal_tasks[task_id] = "cancelled"
                self._record_audit(
                    AuditKind.TASK_TERMINAL,
                    actor=actor,
                    task_id=task_id,
                    reason=reason,
                )
            self._save()
        if subagent_runs is not None:
            hook = getattr(subagent_runs, "cancel_for_task", None)
            if callable(hook):
                try:
                    result = hook(task_id, reason)
                    if inspect.isawaitable(result):
                        result = await result
                    subagent_settlement = result
                except Exception as exc:  # 子代理传播失败不影响授权结算，但必须留痕
                    subagent_settlement = {"error": f"{type(exc).__name__}: {exc}"}
                    async with self._lock:
                        self._record_audit(
                            AuditKind.RESUME_BLOCKED,
                            actor=actor,
                            task_id=task_id,
                            reason=f"subagent cancellation failed: {exc}",
                        )
                        self._save()
        return {
            "ok": True,
            "task_id": task_id,
            "reason": reason,
            "actor": actor,
            "approvals_cancelled": approvals_cancelled,
            "grants_revoked": grants_revoked,
            "tokens_revoked": tokens_revoked,
            "resumes_invalidated": resumes_invalidated,
            "subagents": subagent_settlement,
            "terminal": "cancelled",
        }

    # —— 撤权 / 紧急停止 ——

    async def emergency_stop(self, *, actor: str) -> None:
        async with self._lock:
            self._emergency = True
            self._record_audit(
                AuditKind.EMERGENCY_STOP, actor=actor, reason="global emergency stop"
            )
            self._save()

    async def emergency_resume(self, *, actor: str) -> None:
        async with self._lock:
            self._emergency = False
            self._record_audit(AuditKind.EMERGENCY_RESUME, actor=actor, reason="global resume")
            self._save()

    @property
    def emergency(self) -> bool:
        return self._emergency

    async def mark_task_terminal(
        self,
        task_id: str,
        status: str,
        *,
        session_id: str | None = None,
        actor: str = "system",
    ) -> None:
        """登记终态任务（CANCELLED / ARCHIVED），供执行前守卫按 ID 拦截。

        幂等；不改授权额度、不消费审批。终态任务仍可按显式 task_id 命中——
        这正是 `current_for_session` 只返回活动任务时缺失的可见性（F05）。
        由宿主在任务转终态时调用；本服务不 import runtime 层。
        """
        normalized = str(status).lower()
        if normalized not in TASK_TERMINAL_STATUSES:
            raise ValueError(f"not a terminal task status: {status}")
        async with self._lock:
            if self._terminal_tasks.get(task_id) == normalized:
                return
            self._terminal_tasks[task_id] = normalized
            self._record_audit(
                AuditKind.TASK_TERMINAL,
                actor=actor,
                session_id=session_id,
                task_id=task_id,
                reason=f"task entered terminal state {normalized}",
            )
            self._save()

    def mark_task_terminal_sync(
        self,
        task_id: str,
        status: str,
        *,
        session_id: str | None = None,
        actor: str = "system",
    ) -> None:
        """同步版终态登记，供任务服务在同步状态迁移中调用。

        与 `mark_task_terminal` 写入同一份 `_terminal_tasks`；不在事件循环内
        抢占 `_lock`（字典赋值在 CPython 下是原子的，审计与落盘沿用同一实例）。
        """
        normalized = str(status).lower()
        if normalized not in TASK_TERMINAL_STATUSES:
            return
        if self._terminal_tasks.get(task_id) == normalized:
            return
        self._terminal_tasks[task_id] = normalized
        self._record_audit(
            AuditKind.TASK_TERMINAL,
            actor=actor,
            session_id=session_id,
            task_id=task_id,
            reason=f"task entered terminal state {normalized}",
        )
        self._save()

    async def clear_task_terminal(self, task_id: str, *, actor: str = "system") -> None:
        """任务被显式重建/恢复时清除终态标记；不改额度。"""
        async with self._lock:
            if self._terminal_tasks.pop(task_id, None) is not None:
                self._record_audit(
                    AuditKind.TASK_TERMINAL,
                    actor=actor,
                    task_id=task_id,
                    reason="terminal marker cleared",
                )
                self._save()

    def task_terminal_reason(
        self, task_id: str | None, *, session_id: str | None = None
    ) -> str | None:
        """按显式 task_id 查终态；命中返回明确拒绝原因，未命中返回 None。

        `session_id` 仅作预留过滤位，当前按 task_id 全局唯一命中。
        """
        if task_id is None:
            return None
        status = self._terminal_tasks.get(task_id)
        return f"unified task is {status}" if status is not None else None

    def tool_execution_block_reason(
        self, session_id: str, *, task_id: str | None = None
    ) -> str | None:
        if self._emergency:
            return "global emergency stop is active"
        terminal = self.task_terminal_reason(task_id, session_id=session_id)
        if terminal is not None:
            return terminal
        grant_id = self._session_grants.get(session_id)
        if grant_id is not None:
            grant = self._grants.get(grant_id)
            if grant is not None and grant.status is not GrantStatus.ACTIVE:
                return f"authorization grant {grant_id} is {grant.status.value}"
        for item in self._approvals.values():
            if (
                item.session_id == session_id
                and item.id in self._cancelled_approvals
                and item.status in (ApprovalStatus.CANCELLED, ApprovalStatus.EXPIRED)
            ):
                return f"approval {item.id} is no longer valid"
        return None

    def audit_tool_execution(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        decision: str,
        *,
        session_id: str,
        task_id: str | None = None,
        risk: RiskLevel | None = None,
    ) -> None:
        """由 ToolExecutor 在每次落定结果时回调；敏感参数统一脱敏。"""
        self._record_audit(
            AuditKind.TOOL_EXECUTED,
            actor="system",
            session_id=session_id,
            task_id=task_id,
            tool=tool,
            decision=decision,
            risk=risk,
            detail={"arguments": dict(arguments)},
        )
        self._save()

    async def add_deny_rule(self, pattern: str, *, actor: str) -> tuple[str, ...]:
        """全局禁止规则优先于任何局部授权，模型工具无法调用本方法。"""
        async with self._lock:
            if pattern not in self._deny_rules:
                self._deny_rules = (*self._deny_rules, pattern)
                self._record_audit(
                    AuditKind.GRANT_UPDATED,
                    actor=actor,
                    reason=f"global deny rule added: {pattern}",
                )
                self._save()
            return self._deny_rules

    async def remove_deny_rule(self, pattern: str, *, actor: str) -> tuple[str, ...]:
        async with self._lock:
            self._deny_rules = tuple(item for item in self._deny_rules if item != pattern)
            self._record_audit(
                AuditKind.GRANT_UPDATED,
                actor=actor,
                reason=f"global deny rule removed: {pattern}",
            )
            self._save()
            return self._deny_rules

    @property
    def deny_rules(self) -> tuple[str, ...]:
        return self._deny_rules

    def register_plugin_claim(
        self, plugin_id: str, claims: Mapping[str, Any], *, actor: str
    ) -> None:
        """插件只能声明所需权限；声明本身不授予任何执行能力。"""
        self._record_audit(
            AuditKind.PLUGIN_CLAIM,
            actor=actor,
            reason=f"plugin {plugin_id} declared requirements (not granted)",
            detail={"plugin": plugin_id, "claims": dict(claims)},
        )
        self._save()
