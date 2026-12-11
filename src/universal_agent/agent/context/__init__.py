"""上下文与知识：会话事实、上下文装配、记忆。

依赖方向：`agent/kernel` / `agent/intelligence` / `security` /
`extensions/capabilities`（只用其契约）/ `platform/infrastructure`。

    session/       会话事实层：事件、日志、投影、修复、导出
    builder/       把事实裁剪成一次请求装得下的形状
    memory/        长期记忆：providers 是实现，strategies 是策略（预留）
    contracts/     上下文管理的接口契约
    knowledge/     知识库（RAG / 向量检索）—— 预留
    retrieval/     跨知识库与记忆的统一检索 —— 预留
    user_context/  用户画像与偏好 —— 预留
"""

from __future__ import annotations
