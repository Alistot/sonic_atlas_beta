"""任务执行轨迹仓储（Phase 3 / G12）：trace 落库与查询。"""
from __future__ import annotations

import json

from .connection import now


def save_task_trace(conn, *, task_id: str, session_id: str | None, agent: str,
                    intent: str | None, status: str = "done",
                    steps: list | None = None, evidence: list | None = None,
                    llm_calls: int = 0, provider_calls: int = 0,
                    total_duration_ms: int = 0, error_summary: str | None = None) -> None:
    """写入/覆盖一条任务轨迹（task_id 唯一，重跑幂等覆盖）。"""
    conn.execute(
        """INSERT INTO task_trace (task_id, session_id, agent, intent, status,
               steps, evidence, llm_calls, provider_calls, total_duration_ms,
               error_summary, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(task_id) DO UPDATE SET
               status=excluded.status, steps=excluded.steps,
               evidence=excluded.evidence, llm_calls=excluded.llm_calls,
               provider_calls=excluded.provider_calls,
               total_duration_ms=excluded.total_duration_ms,
               error_summary=excluded.error_summary""",
        (task_id, session_id, agent, intent, status,
         json.dumps(steps or [], ensure_ascii=False),
         json.dumps(evidence or [], ensure_ascii=False),
         llm_calls, provider_calls, total_duration_ms,
         error_summary, now()))
    conn.commit()


def get_task_trace(conn, task_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM task_trace WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["steps"] = json.loads(d.get("steps") or "[]")
    d["evidence"] = json.loads(d.get("evidence") or "[]")
    return d


def recent_task_traces(conn, *, session_id: str | None = None,
                       limit: int = 50) -> list[dict]:
    if session_id:
        rows = conn.execute(
            "SELECT task_id, agent, intent, status, llm_calls, provider_calls,"
            " total_duration_ms, created_at FROM task_trace WHERE session_id=?"
            " ORDER BY id DESC LIMIT ?", (session_id, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT task_id, agent, intent, status, llm_calls, provider_calls,"
            " total_duration_ms, created_at FROM task_trace"
            " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]
