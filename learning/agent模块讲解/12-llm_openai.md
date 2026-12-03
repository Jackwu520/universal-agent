# 12 · llm_openai.py —— 真实适配器

> 文件：`agent/llm_openai.py`（约 505 行，零第三方依赖——只用标准库 urllib）
> Harness 原型：`packages/llm/llm-deepseek/src/adapter.ts`
> 接线：实现 `llm.py` 的 `LLM` Protocol，`core.py` 一行没改就换上真模型（能力 seam 的实战验证）

## 全文件功能概括

适配器的全部工作 = **两向翻译**（内部消息模型 ↔ provider wire 格式）+ **传输容错**（重试、退避、错误分类）。它让 Phase 1-7 的机制第一次暴露在真实网络里，解决了三类 mock 永远暴露不了的问题：

1. **wire 格式不对称**：内部 arguments 是 dict，OpenAI wire 要求 JSON 字符串；tools 为空要省略整个字段（空数组会造成伪 series 变更）；tool 消息必须带 tool_call_id 配对；
2. **usage 口径不对称**：OpenAI 的 prompt_tokens **含**缓存（要做减法），Anthropic 的 input_tokens **不含**（做减法反而算错）——口径错了，meter 锚点直接虚高/归零，压缩门禁全错；
3. **传输层的真实脾气**：网关要路由头（缺了 400）、WAF 拦默认 UA、429/5xx 可重试而 4xx 重试只是浪费钱。

两条纪律：**适配器无状态**（历史唯一权威来源是 Session 日志——它自己攒历史的话，压缩后的视图就和它不一致）；**传输抽象成函数**（`Transport = Callable[..., (status, bytes)]`，返回状态码而非抛异常，重试策略与 HTTP 细节解耦，测试注入假 transport 即可离线验证全部翻译逻辑）。

## 重要函数解析

### 配置

| 函数/字段 | 作用 |
|---|---|
| `OpenAIConfig.from_env()` | 从环境变量/.env 构造；缺任何一项直接报错——**不给 API key 编默认值** |
| `load_env_file(path)` | 极简 .env 读取（KEY=VALUE + 注释）；已存在的环境变量优先（12-factor：进程环境覆盖文件，方便临时切模型不改文件） |
| `OpenAIConfig.call_config()` | 转成 Agent 侧 `CallConfig`——provider/model 进 request/header，决定 series 判定，写错则前缀缓存分析全错 |
| `session_header` + `usage_schema` | session_header：网关会话黏性路由头（同一会话黏同一后端，KV cache 才可能命中）；usage_schema：usage 记账口径（openai/anthropic），**与 wire 格式是两个独立维度**（很多网关用 OpenAI wire 转卖 Claude，usage 却是 Anthropic 口径） |

### 传输

| 函数 | 作用 |
|---|---|
| `urllib_transport(url, headers, body, timeout)` | 唯一碰网络的地方。HTTP 错误也不抛，统一返回 (状态码, 响应体)；URLError（DNS/连接/TLS 失败）才抛 `LLMError` |
| `RETRYABLE_STATUS` | `{408, 409, 429, 500, 502, 503, 504}`——限流+临时故障可重试；**400/401/403/404 重试一万次也是同样结果，只会多花钱** |
| `_post_with_retry(body, headers)` | 最多 max_retries+1 次尝试；可重试失败 → 指数退避（1.5s、3s、6s，真实网关限流窗口是秒级）；耗尽后抛带 status/code 的 LLMError |

### 请求翻译

| 函数 | 作用 |
|---|---|
| `build_payload(messages, tools)` | 内部消息 → wire 请求体。三条易错规则：tools 为空**整个字段省略**；assistant 带 tool_calls 时 content 允许 null 但字段要保留；`max_tokens`/`temperature` 只在配置了才发 |
| `_wire_message(message)` | 逐条翻译：tool 消息带 `tool_call_id`；assistant 的 tool_calls 里 `arguments = json.dumps(dict)`（wire 要字符串）；普通消息直接 role+content |
| `build_headers(request_key)` | Bearer 鉴权 + 可配置 UA（WAF 会拦默认 UA）+ **session_header = request_key（黏性路由）** + extra_headers。与 request series 的分工：series 管"字节前缀是否可复用"，request_key 管"复用请求被路由到哪里"——缺一不可 |

### 响应翻译

| 函数 | 作用 |
|---|---|
| `parse_response(data)` | 取 choices[0] → content / tool_calls / usage / finish_reason。推理模型的思考在 reasoning_content：正文仍是答案，reasoning 只通过 usage 计数 |
| `_parse_tool_call(raw)` | arguments 容错解析：字符串 JSON 解析失败**不抛异常**，记入 `ToolCall.arguments_error`、用空参数继续——"模型犯的可恢复错"由工具执行器当结果回给模型自纠 |
| `_map_usage(usage, schema)` | provider usage → 内部四桶（不重叠）。**硬不变式：total() == 该 provider 的输入总量 + 输出，任何分支不允许同一批 token 计两次** |
| `_map_usage_openai` | prompt_tokens 含缓存 → `input = prompt − cached − cache_write`；兼容网关自定义块（opencode），只在标准字段缺失时兜底避免重复累加 |
| `_map_usage_anthropic` | 三桶本来分开报，直接取用；全缓存命中时 input_tokens=0 是正常的，别当解析失败 |
| `_decode_json` / `_error_code` / `_describe_error` | 响应体解码 + 错误码提取 + 错误压成一句人话（保留原文前 300 字排障） |

## 文件流程图

```
chat(messages, tools, request_key)
   │
   ├─ build_payload：内部 Message → OpenAI wire
   │     ├─ tool 消息：content + tool_call_id（配对！）
   │     ├─ assistant.tool_calls：arguments → JSON 字符串（wire 要求）
   │     └─ tools 为空 → 整个字段省略（不发 "tools": []）
   │
   ├─ build_headers：Bearer + UA + session_header=request_key（黏性路由）
   ▼
_post_with_retry（最多 max_retries+1 次）
   │
   │  transport(url, headers, body, timeout)   ← 唯一碰网络的地方
   │     ├─ 200 ──────────────▶ 返回 JSON
   │     ├─ 可重试（429/408/5xx/网络错）─▶ sleep 指数退避（1.5s,3s,6s…）─▶ 重试
   │     └─ 不可重试（400/401/403/404）─▶ 抛 LLMError（重试只是浪费钱）
   ▼
parse_response
   ├─ content（reasoning_content 不当答案，只进 usage 计数）
   ├─ tool_calls：_parse_tool_call ── arguments 非法 JSON？
   │        └─ 不抛异常 → arguments_error 记下，空参数继续 → 模型自纠
   ├─ _map_usage（openai/anthropic 口径 → 四桶不重叠，锚点之源）
   └─ finish_reason（stop/tool_calls/length/截断）
   ▼
LLMResponse ──▶ session.append_assistant（usage/finish_reason 入账）
                   └─▶ token_meter 折叠出 usage 锚点 → 压缩门禁
```

## 关联模块

| 模块 | 关系 |
|---|---|
| [01-llm.md](01-llm.md) | 实现 `LLM` Protocol；`TokenUsage` 四桶口径由 `_map_usage` 保证 |
| [08-token_meter.md](08-token_meter.md) | usage 是锚点的唯一真实来源——口径错误 = 锚点虚高/归零 |
| [04-request.md](04-request.md) | `call_config()` 进 request/header；session_header 与 series 是缓存两翼 |
| `real_run.py` | 联调脚本：Q1 工具往返 / Q2 usage 锚点 / Q3 缓存命中 / Q4 series 意义 |
| `tests/test_llm_openai.py` | 假 transport 下离线验证全部翻译与重试逻辑 |
