"""Phase 8 集成验证：HTTP 层（TestClient）+ 离线降级 + trace 端点。

补 test_t15 只测函数、未过 FastAPI 校验层的缺口（架构审计 G35 之 11）。
策略：导入 server 前清掉 LLM_API_KEY（探活不联网、直接离线模式），
再把模块级 kb/orchestrator 换成 tmp 库。
"""
from __future__ import annotations

import os

# 必须在导入 server 之前：禁用 LLM → 探活跳过，全链路离线规则模式
os.environ["LLM_API_KEY"] = ""
os.environ.setdefault("LLM_BASE_URL", "")

import pytest
from fastapi.testclient import TestClient

from src import server as srv
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.orchestrator import Orchestrator


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("phase8")
    kb = KnowledgeBase(str(tmp / "it.db"))
    srv.kb = kb
    srv.orchestrator = Orchestrator(kb, llm=None)
    with TestClient(srv.app) as c:
        yield c


def test_health_reports_offline_mode(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["llm"]["provider"] in ("offline", "none") or \
        data["llm"].get("available") in (False, None), \
        f"LLM 被禁用但 health 未报离线: {data['llm']}"


def test_chat_sse_full_event_stream(client):
    """对话端到端：SSE 事件序列 intent → task → message → done。"""
    r = client.post("/api/chat", json={"message": "你是谁", "session_id": "it-1"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = []
    for chunk in r.text.split("\n\n"):
        chunk = chunk.strip()
        if chunk.startswith("data: "):
            import json
            events.append(json.loads(chunk[6:]))
    types = [e.get("type") for e in events]
    assert types[0] == "intent"
    assert "task" in types, "SSE 缺 task 事件"
    assert types[-1] == "done"
    msg = next(e for e in events if e.get("type") == "message")
    assert msg["text"]


def test_trace_endpoint_roundtrip(client):
    """对话产生的 task_id 可通过 /api/tasks/{id}/trace 查回（重启等价于再查询）。"""
    r = client.post("/api/chat", json={"message": "你好", "session_id": "it-2"})
    assert r.status_code == 200
    import json
    events = [json.loads(c[6:]) for c in r.text.split("\n\n") if c.strip().startswith("data: ")]
    task_id = next(e["task_id"] for e in events if e.get("type") == "task")

    tr = client.get(f"/api/tasks/{task_id}/trace")
    assert tr.status_code == 200
    data = tr.json()["trace"]
    assert data["task_id"] == task_id
    assert data["session_id"] == "it-2"
    assert data["total_duration_ms"] >= 0

    assert client.get("/api/tasks/nonexistent/trace").status_code == 404


def test_tasks_list_endpoint(client):
    r = client.get("/api/tasks", params={"session_id": "it-2"})
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_albums_and_preferences_crud(client):
    # 曲库列表（空库）
    r = client.get("/api/albums")
    assert r.status_code == 200
    # 偏好 CRUD 往返
    r = client.post("/api/preferences", json={
        "statement": "集成测试显式偏好", "kind": "taste", "polarity": 1, "basis": "explicit"})
    assert r.status_code == 200
    pref_id = r.json()["id"] if "id" in r.json() else r.json().get("memory", {}).get("id")
    assert pref_id, f"偏好创建响应缺 id: {r.json()}"
    r2 = client.patch(f"/api/preferences/{pref_id}", json={"status": "dismissed"})
    assert r2.status_code == 200
    assert r2.json().get("status") == "dismissed" or \
        r2.json().get("memory", {}).get("status") == "dismissed"
    r3 = client.delete(f"/api/preferences/{pref_id}")
    assert r3.status_code == 200


def test_snapshots_endpoints(client):
    r = client.post("/api/memory/snapshot")
    assert r.status_code == 200
    lst = client.get("/api/memory/snapshots")
    assert lst.status_code == 200
    snaps = lst.json().get("snapshots") or lst.json().get("items") or []
    assert isinstance(snaps, list)


def test_session_state_survives_new_orchestrator(client, tmp_path_factory):
    """会话上下文跨重启接续（验收 10）：同一 tmp 库重建 Orchestrator，
    last_album / pending 从 session_state 接回。"""
    import json as _json
    # 先录一张专辑（走对话太重，直接建库 + 用 chat 制造 last_album 不可靠；
    # 直接验证 session_state 的持久化往返）
    sid = "restart-check"
    from albumdb import store as core
    core.set_session_state(srv.kb.conn, sid, "last_album",
                           {"title": "重启测试专辑", "artist": "X"})
    core.set_session_state(srv.kb.conn, sid, "pending",
                           {"kind": "resolver_pick", "candidates": [{"title": "A"}]})
    srv.kb.conn.commit()

    fresh = Orchestrator(srv.kb, llm=None)
    sess = fresh._get_session(sid)
    assert (sess.get("last_album") or {}).get("title") == "重启测试专辑"
    assert (sess.get("pending") or {}).get("kind") == "resolver_pick"
