from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCall:
    id:str
    name:str
    arguments:dict[str,Any]


@dataclass
class Message:
    role:str
    content:str
    tool_calls:list[ToolCall]=field(default_factory=list)
    tool_call_id:str | None=None


@dataclass
class LLMResponse:

    content: str = ""
    tool_calls:list[ToolCall]=field(default_factory=list)

class LLM(Protocol):
    def chat(self, messages: list[Message], tools: list[dict[str, Any]]) -> LLMResponse: ...

class MockLLM:
    """规则驱动的假模型，用来在无 API/无网络的情况下验证 Agent Loop。

    行为：
    - 看到用户提到"天气"且注册了 get_weather → 返回 tool call
    - 看到用户提到"计算"且注册了 calculator → 返回 tool call
    - 看到最后一条是 tool 消息（工具结果已回）→ 给出最终回答
    - 其他情况 → 简单回显
    """
    def __init__(self)->None:
        self.calls=0

    def chat(self,messages:list[Message],tools:list[dict[str,Any]])->LLMResponse:
        self.calls+=1
        last=messages[-1]

        if last.role=="tool":
            return LLMResponse(content=f"已完成，结果是：{last.content}")

        text=last.content
        available= {tool["name"] for tool in tools}

        if "天气" in text and "get_weather" in available:
            city = "北京" if "北京" in text else ("上海" if "上海" in text else "北京")
            return LLMResponse(
                tool_calls=[
                    ToolCall(
                        id=f"call_{self.calls}",
                        name="get_weather",
                        arguments={"city": city},
                    )
                ]
            )

        if "计算" in text and "calculator" in available:
            expression = text.split("计算", 1)[-1].strip()
            return LLMResponse(
                tool_calls=[
                    ToolCall(
                        id=f"call_{self.calls}",
                        name="calculator",
                        arguments={"expression": expression},
                    )
                ]
            )

        return LLMResponse(content=f"(mock) 收到：{text}")