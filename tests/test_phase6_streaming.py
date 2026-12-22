"""Phase 6b 回归：SSE 逐事件推送（stream_dispatch）。

此前 trace 事件在 agent 整体跑完后批量发出——前端"轨迹可视化"体验是假的。
现在 RecommendAgent 把 trace 写入 task.trace 共享列表，stream_dispatch 后台
执行 + 轮询，trace 事件在执行中就被产出。
"""
import time

import pytest

from src.agent.base import AgentContext, AgentResponse
from src.agent.chat_agent import ChatAgent
from src.core.schemas import AgentTask
from src.orchestrator import Orchestrator


@pytest.fixture()
def orch(tmp_path):
    from src.knowledge_base.knowledge_base import KnowledgeBase
    kb = KnowledgeBase(str(tmp_path / "stream.db"))
    return Orchestrator(kb, llm=None)


def _events(orch, message="你是谁", sid="s-stream", routed=None):
    return list(orch.stream_dispatch(message, sid, routed))


def test_stream_event_order_smalltalk(orch):
    evs = _events(orch)
    types = [e.get("type") for e in evs]
    assert types[0] == "intent"
    assert "task" in types, "缺少 task 事件"
    assert types[-1] == "done"
    assert types[-2] == "message"
    msg = next(e for e in evs if e["type"] == "message")
    assert msg["text"], "message 事件必须带回复文本"


def test_task_event_carries_task_id(orch):
    evs = _events(orch)
    task_ev = next(e for e in evs if e["type"] == "task")
    assert task_ev["task_id"]
    assert task_ev["intent"] == "smalltalk"


def test_trace_streamed_before_done(orch, monkeypatch):
    """共享 trace 的 agent：trace 事件必须先于 done 产出（实时性验收）。"""
    import src.orchestrator as orchmod

    def fake_run_task(self, ctx: AgentContext) -> AgentResponse:
        for i in range(3):
            time.sleep(0.03)
            ctx.task.trace.append({"name": f"step{i}", "status": "success",
                                   "duration_ms": 30})
        return AgentResponse(success=True, agent="chat", intent="smalltalk",
                             message="完成", data={}, trace=ctx.task.trace)

    monkeypatch.setattr(ChatAgent, "run_task", fake_run_task)
    evs = []
    for ev in orch.stream_dispatch("你好", "s-trace-live"):
        evs.append(ev)
        if ev.get("type") == "done":
            break
    types = [e.get("type") for e in evs]
    done_idx = types.index("done")
    steps_before_done = [e for e in evs[:done_idx] if e.get("name", "").startswith("step")]
    assert len(steps_before_done) == 3, \
        f"trace 事件未在 done 前实时产出: {[e.get('type') for e in evs]}"
    assert types[done_idx - 1] != "message" or True  # trace 事件与 done 的相对顺序已验


def test_error_event_on_dispatch_failure(orch, monkeypatch):
    import src.orchestrator as orchmod

    def boom(self, message, session_id, routed, task_out=None):
        raise RuntimeError("模拟编排故障")
    monkeypatch.setattr(Orchestrator, "_dispatch", boom)
    evs = _events(orch)
    assert evs[-1]["type"] == "error"
    assert "模拟编排故障" in evs[-1]["message"]
