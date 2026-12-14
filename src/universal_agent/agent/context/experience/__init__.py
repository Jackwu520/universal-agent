"""经验（experience）：从会话历史里发现值得记住的做法，并把它变成可复核的候选。

五件事分给五个模块，互不越界：

- `signals.py` 读事件、认模式、指出"哪几段值得看"。纯函数，不写盘、不调模型。
- `digest.py` 把那些 seq 渲染成给人看的证据摘要。同样不调模型。
- `origin.py` 复核一条经历声称的出处是否真实、是否越权。跨轮证据（`failure_then_success`
  的失败那一次可以往回几轮）靠一个**显式窗口**放行，窗口宽度按信号种类给；默认仍是
  "正好这一轮"，因为"放宽轮次"与"不管轮次"只差一点。
- `prompt.py` 是唯一"对模型说话"的地方：提炼子会话的指令。
- `watch.py` 是调度：turn 收尾时看一眼，值得提炼就把活丢给装配层给的子会话回调。
  它不认识 `Agent`、`SessionLog`、`ToolExecutor`——子会话怎么造就一个构造函数的事。

`signals` 与 `digest` **不碰 `MemoryStore`**：记忆的存储与生命周期归
`agent/context/memory/providers/store.py`，这里只生产"证据"与"判断依据"，
写不写、写什么由调用方（runtime 侧的提炼调度）决定。反过来做的代价很具体：
`store.py` 会开始 import 会话层，而分层规则不允许它这么做。

`origin.py` 只共用 `Origin` 这一个模型（它是这条数据的**唯一**定义，复制一份就会出现
两个 `Origin`），除此之外不读不写记忆。它自己的方向也守着同一条线：`store.py` 看到的
只是一个 `OriginVerifier` Protocol，不认会话层。

`watch.py` 只调度，**不写记忆、不造 Agent**：`ExtractHook` 里的那个回调由装配层给，
所以这一层对 `platform` 一无所知，分层上也就不需要任何逆流边。

E1 阶段这里没有自动确认、没有语义去重、没有 Skill 生成——候选永远等用户点头。
"""

from universal_agent.agent.context.experience.digest import (
    ARGUMENT_CHARS,
    CITABLE_EVENT_TYPES,
    MAX_ITEMS,
    OUTPUT_CHARS,
    TOTAL_CHARS,
    DigestGap,
    ExperienceDigest,
    PlanEvidence,
    RejectionEvidence,
    ToolEvidence,
    Utterance,
    build_digest,
)
from universal_agent.agent.context.experience.evidence import (
    QUOTE_MAX_CHARS,
    QUOTE_MIN_CHARS,
    EvidenceDenial,
    EvidenceProblem,
    EvidenceRejected,
    EvidenceVerifier,
    VerifiedQuote,
    build_evidence_verifier,
    event_text,
    normalize_quote,
    verify_quote,
    verify_quote_in,
)
from universal_agent.agent.context.experience.hint import (
    HINT_MAX_CHARS,
    TOOL_LIMIT,
    ExperienceHintSource,
)
from universal_agent.agent.context.experience.origin import (
    ORIGIN_EVENT_TYPES,
    ORIGIN_EXCLUDED_TYPES,
    ORIGIN_TURN_SPAN,
    OriginDenial,
    OriginEvidence,
    OriginProblem,
    OriginRejected,
    OriginScope,
    SessionReader,
    VerifiedOrigin,
    build_origin_verifier,
    origin_seqs_from_digest,
    origin_turn_span,
    seq_turns,
    uncertain_seqs,
    verify_digest_origin,
    verify_origin,
    verify_origin_in,
)
from universal_agent.agent.context.experience.prompt import render_extract_prompt
from universal_agent.agent.context.experience.signals import (
    LOOKBACK_TURNS,
    PROCEDURE_MIN_CALLS,
    PROCEDURE_MIN_ITEMS,
    PROCEDURE_MIN_TOOLS,
    ExperienceSignal,
    ForeignFailure,
    PlanSnapshot,
    SignalKind,
    ToolAttempt,
    detect_signals,
    extract_attempts,
    plan_snapshots,
)
from universal_agent.agent.context.experience.watch import (
    MODES,
    ExperienceWatcher,
    ExtractHook,
    ExtractSpawn,
    ExtractTask,
)

__all__ = [
    "ARGUMENT_CHARS",
    "CITABLE_EVENT_TYPES",
    "HINT_MAX_CHARS",
    "LOOKBACK_TURNS",
    "MAX_ITEMS",
    "MODES",
    "ORIGIN_EVENT_TYPES",
    "ORIGIN_EXCLUDED_TYPES",
    "ORIGIN_TURN_SPAN",
    "OUTPUT_CHARS",
    "PROCEDURE_MIN_CALLS",
    "PROCEDURE_MIN_ITEMS",
    "PROCEDURE_MIN_TOOLS",
    "QUOTE_MAX_CHARS",
    "QUOTE_MIN_CHARS",
    "TOOL_LIMIT",
    "TOTAL_CHARS",
    "DigestGap",
    "EvidenceDenial",
    "EvidenceProblem",
    "EvidenceRejected",
    "EvidenceVerifier",
    "ExperienceDigest",
    "ExperienceHintSource",
    "ExperienceSignal",
    "ExperienceWatcher",
    "ExtractHook",
    "ExtractSpawn",
    "ExtractTask",
    "ForeignFailure",
    "OriginDenial",
    "OriginEvidence",
    "OriginProblem",
    "OriginRejected",
    "OriginScope",
    "PlanEvidence",
    "PlanSnapshot",
    "RejectionEvidence",
    "SessionReader",
    "SignalKind",
    "ToolAttempt",
    "ToolEvidence",
    "Utterance",
    "VerifiedOrigin",
    "VerifiedQuote",
    "build_digest",
    "build_evidence_verifier",
    "build_origin_verifier",
    "detect_signals",
    "event_text",
    "extract_attempts",
    "normalize_quote",
    "origin_seqs_from_digest",
    "origin_turn_span",
    "plan_snapshots",
    "render_extract_prompt",
    "seq_turns",
    "uncertain_seqs",
    "verify_digest_origin",
    "verify_origin",
    "verify_origin_in",
    "verify_quote",
    "verify_quote_in",
]
