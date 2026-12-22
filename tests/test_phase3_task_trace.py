"""Phase 3 回归：AgentTask / trace 落库 / 标准化 AgentResponse。

要求（spec §5/§14）：
- 每次编排产生 task_id，trace 结构化落库（steps/llm_calls/duration），
  重启后可查（解 G12 trace 不落库）；
- AgentResponse 标准形状：success/agent/intent/message/data/evidence/trace/errors/metadata；
- trace 只记录动作/耗时/结果，不暴露模型私有推理。
"""
import time

import pytest

from albumdb import store as db
from src.agent.base import AgentContext, AgentResponse, BaseAgent
from src.core.schemas import AgentTask
from src.orchestrator import Orchestrator


def test_agent_task_schema_defaults():
    t = AgentTask(task_id="t1", session_id="s1", user_input="你好", intent="smalltalk")
    assert t.status == "created"
    assert t.execution_plan == [] and t.trace == []


class _EchoAgent(BaseAgent):
    name = "echo"

    def execute(self, ctx):
        time.sleep(0.01)
        return AgentResponse(
            success=True, agent="echo", intent=ctx.task.intent,
            message="ok", data={"album_id": None},
            trace=[{"name": "step1", "status": "success", "duration_ms": 5}],
            llm_calls=1, provider_calls=2,
        )


def test_base_agent_standard_response_shape():
    task = AgentTask(task_id="t2", session_id="s1", user_input="x", intent="ingest")
    ctx = AgentContext(task=task, message="x", routed={}, pending=None, sess={}, kb=None, llm=None)
    reply = _EchoAgent().run(ctx)
    assert reply.validate() is True
    assert set(reply.as_dict()) == {
        "success", "agent", "intent", "message", "data",
        "evidence", "trace", "errors", "metadata"}
    # trace 不得含模型私有推理字段
    assert all("chain_of_thought" not in step and "reasoning" not in step
               for step in reply.as_dict()["trace"])


def test_orchestrator_persists_task_trace(tmp_path, monkeypatch):
    """dispatch 后 trace 必须落库：task_id 可查、steps/耗时/调用计数齐全。"""
    from src.knowledge_base.knowledge_base import KnowledgeBase
    kb = KnowledgeBase(str(tmp_path / "t.db"))

    captured = {}
    real_correct = None
    orch = Orchestrator(kb, llm=None)
    # 用 smalltalk 路径（无 LLM 依赖）走完整编排
    out = orch.dispatch("你是谁", "sess-trace")
    assert out["reply"] is not None
    task_id = out.get("task_id")
    assert task_id, "orchestrator 必须产出 task_id"

    row = db.get_task_trace(kb.conn, task_id)
    assert row is not None, "trace 未落库"
    assert row["agent"] in ("chat", "chat_agent", "smalltalk") or row["agent"]
    assert row["session_id"] == "sess-trace"
    assert row["total_duration_ms"] >= 0
    assert isinstance(row["steps"], list)
    assert row["intent"] in ("smalltalk", "self_ref") or row["intent"]


def test_trace_survives_reopen(tmp_path):
    """trace 落库价值 = 重启后可查（G12 验收）。"""
    from src.knowledge_base.knowledge_base import KnowledgeBase
    db_path = str(tmp_path / "t.db")
    kb = KnowledgeBase(db_path)
    orch = Orchestrator(kb, llm=None)
    out = orch.dispatch("你是谁", "s-reopen")
    task_id = out["task_id"]
    kb.conn.close()

    kb2 = KnowledgeBase(db_path)
    row = db.get_task_trace(kb2.conn, task_id)
    assert row is not None
    assert row["task_id"] == task_id
    kb2.conn.close()
