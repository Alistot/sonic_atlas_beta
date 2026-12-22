"""Agent 统一接口层（Phase 3，spec §5）。

现状：4 个业务 agent 的 run() 签名各异（IngestAgent.run(text, routed, pending, sess)、
CorrectAgent.run(text, routed, sess)、RecommendAgent.run(text, routed, sess)、
ChatAgent 的三个公开方法），Orchestrator 的 elif 分派与签名强耦合，
新增意图要同时改 router + orchestrator + prompt 三处（架构审计 G9）。

本模块提供目标形态，渐进收编：
- AgentContext：统一上下文（task/message/routed/pending/sess/kb/llm）
- AgentResponse：标准化响应（success/agent/intent/message/data/evidence/
  trace/errors/metadata + llm_calls/provider_calls 计数）
- BaseAgent：run(ctx) 编排模板（validate → execute → format_response）。

既有 agent 通过适配器（或后续重构直接继承）接入；编排层只认 BaseAgent.run。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 避免循环 import；运行时鸭子类型即可
    from src.core.schemas import AgentTask


@dataclass
class AgentContext:
    """一次 agent 执行的全部输入。"""
    task: "AgentTask"
    message: str
    routed: dict = field(default_factory=dict)
    pending: dict | None = None
    sess: dict = field(default_factory=dict)
    kb: Any = None
    llm: Any = None


@dataclass
class AgentResponse:
    """标准化 agent 响应（spec §5 的统一结构）。"""
    success: bool
    agent: str
    intent: str
    message: str
    data: dict = field(default_factory=dict)
    evidence: list = field(default_factory=list)
    trace: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    llm_calls: int = 0
    provider_calls: int = 0

    def as_dict(self) -> dict:
        """对外结构固定 9 键；计数进 metadata。"""
        return {
            "success": self.success,
            "agent": self.agent,
            "intent": self.intent,
            "message": self.message,
            "data": self.data,
            "evidence": self.evidence,
            "trace": self.trace,
            "errors": self.errors,
            "metadata": {**self.metadata,
                         "llm_calls": self.llm_calls,
                         "provider_calls": self.provider_calls},
        }

    def validate(self) -> bool:
        """输出合法性：trace 不含模型私有推理（spec §14）。"""
        forbidden = ("chain_of_thought", "reasoning", "cot")
        for step in self.trace:
            if isinstance(step, dict) and any(k in step for k in forbidden):
                return False
        if self.success and not self.message:
            return False
        return True

    @classmethod
    def failure(cls, agent: str, intent: str, message: str,
                errors: list | None = None, trace: list | None = None) -> "AgentResponse":
        return cls(success=False, agent=agent, intent=intent, message=message,
                   errors=errors or [], trace=trace or [])


class BaseAgent(ABC):
    """统一 agent 接口：validate → execute → format_response。"""
    name: str = "base"

    def run(self, ctx: AgentContext) -> AgentResponse:
        response = self.execute(ctx)
        if not self.validate(response):
            response.success = False
            response.errors.append({"step": "validate", "reason": "response shape invalid"})
        return self.format_response(response)

    @abstractmethod
    def execute(self, ctx: AgentContext) -> AgentResponse:
        ...

    def validate(self, response: AgentResponse) -> bool:
        return response.validate()

    def format_response(self, response: AgentResponse) -> AgentResponse:
        return response
