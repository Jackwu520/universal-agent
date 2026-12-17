"""任务工作记忆的混合检索：结构化 + 关键词/BM25 + 有限关联扩展（Context 2.0）。

只读、确定性、默认不调用任何模型或向量服务。Embedding 与辅助重排保留可替换
接入点，默认关闭；超时/失败/返回空回退基础检索。
"""

from __future__ import annotations

from universal_agent.agent.context.retrieval.hybrid import (
    AuxReranker,
    EmbeddingProvider,
    RecallHit,
    RecallPage,
    render_recall_page,
    search_records,
    search_records_async,
    tokenize,
)

__all__ = [
    "AuxReranker",
    "EmbeddingProvider",
    "RecallHit",
    "RecallPage",
    "render_recall_page",
    "search_records",
    "search_records_async",
    "tokenize",
]
