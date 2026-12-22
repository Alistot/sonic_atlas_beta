"""Phase 2d：核心任务 schema（Pydantic 化 routed/pending/seed）。

背景（架构审计 G8）：编排层此前用三套隐式 dict 协议传递状态——
routed / pending / seed，`pending.kind` 的取值散落 5 个文件，
拼错 key 不会有任何报错，只有行为静默异常。

本模块给这三套协议一个唯一、集中的定义：
- RoutedIntent：路由结果（7 个意图的 Literal 白名单）
- PendingState：待确认状态（resolver_pick / album_pick / manual_album /
  confirm_delete / need_title）
- IdentitySeed：识别结果 seed（四状态）

采用 extra="allow"（宽容额外字段）+ Literal（严卡枚举值）的组合：
路由/枚举值拼错立刻暴露，新字段可以渐进迁移不炸存量。
编排层在边界处校验，校验失败记录 ERROR 日志但不阻断请求
（bug 探测器而非运行时门禁，避免 schema 演进期误伤用户）。
"""
from __future__ import annotations

import logging
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

_log = logging.getLogger(__name__)

INTENTS = Literal[
    "ingest", "album_chat", "artist_chat", "library_query",
    "recommend", "correct", "smalltalk",
]
PENDING_KINDS = Literal[
    "resolver_pick", "album_pick", "manual_album", "confirm_delete", "need_title",
]
RESOLVE_STATUSES = Literal[
    "matched", "partial_match", "multiple_matches", "not_found",
]


class _CoreModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class RoutedIntent(_CoreModel):
    """router.route() 的输出协议。"""
    intent: INTENTS
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    album_hint: str = ""
    artist_hint: str = ""
    query: str = ""
    # 可选槽位（compare/refine/self_ref/action/resolver_choice/compare_other/source），
    # extra="allow" 允许渐进收编


class PendingState(_CoreModel):
    """会话待确认状态（orchestrator pending）。"""
    kind: PENDING_KINDS
    candidates: list[dict] = []
    reason: str | None = None
    intent: str | None = None
    title: str | None = None
    artist: str | None = None
    source_text: str | None = None
    compare: bool = False
    compare_other: str | None = None
    album_id: int | None = None


class IdentitySeed(_CoreModel):
    """音乐实体识别 seed（agent/identity.py 的产出协议）。"""
    entity_type: str | None = None
    title: str | None = None
    artist: str | None = None
    year: int | None = None
    status: RESOLVE_STATUSES = "not_found"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence: list = []
    sources: list = []
    requires_confirmation: bool = False
    artist_input: str | None = None
    title_input: str | None = None


class AgentTask(_CoreModel):
    """编排层的统一任务单元（spec §5）。

    一次 dispatch = 一个 AgentTask：task_id 贯穿日志/trace/SSE，
    status 随执行推进（created → running → done/failed）。
    trace 只记录动作与耗时，不存模型私有推理（spec §14）。
    """
    task_id: str
    session_id: str
    user_input: str
    intent: str = "smalltalk"
    status: Literal["created", "running", "done", "failed"] = "created"
    context: dict = {}
    entities: list = []
    constraints: dict = {}
    execution_plan: list = []
    trace: list = []
    llm_calls: int = 0
    provider_calls: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    total_duration_ms: int = 0


def validate_logged(model_cls: type[BaseModel], data: dict, *, where: str):
    """边界校验：成功返回实例；失败记 ERROR 并返回 None。

    语义：这是 bug 探测器。编排层拿到 None 时继续按旧 dict 处理，
    但日志里会留下拼错协议的现场。
    """
    try:
        return model_cls.model_validate(data)
    except ValidationError as exc:
        _log.error("任务 schema 校验失败（%s, %s）: %s | data=%r",
                   where, model_cls.__name__, exc.errors()[:3], data)
        return None
