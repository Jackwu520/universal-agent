"""安全与权限：这一步能不能做。

依赖方向：`kernel` + `agent/intelligence/contracts/types.py`（只为 `StrictModel`）。

    policy/        4 档权限（read / write / exec / destructive）· glob 规则 · 审批协议
    authentication/ 身份认证                                  —— 预留，当前无实现
    authorization/  权限控制                                  —— 预留，当前由 policy 单点承担
    approval/       用户审批通道                              —— 预留，当前三处审批分散在入口层
    audit/          审计记录                                  —— 预留，当前由 context/session 事实层承担
    sandbox/        沙盒隔离                                  —— 预留，当前由 execution 的路径监狱承担
"""
