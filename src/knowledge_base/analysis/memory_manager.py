"""记忆系统门面（Phase 5）：把分散的记忆能力收敛成六层显式接口。

六层（参照记忆分层惯例，按本项目实际能力裁剪）：
- working    ：当前任务的临时变量（进程内存，任务结束即弃）
- session    ：跨轮会话上下文 + 最近对话轮（委托 conversations 仓储）
- episodic   ：历史事件流（对话轮 / 推荐事件 / 偏好记忆变更，按时间合并）
- semantic   ：实体关系知识（委托 music_relationship）
- preferences：长期偏好（委托 preference_memory）
- snapshot   ：口味画像版本化（委托 profile_view.collect + profile_snapshot 表）

纪律：全部委托既有实现，不重复业务逻辑；除 kb 外不持有持久状态
（working 层是进程内 dict，随实例存活）。episodic 里的跨表聚合是
只读 SELECT，与 preference_analyzer 的只读统计同级，不写库。
"""
from __future__ import annotations

import sqlite3

from albumdb import store as db
from albumdb.repositories.profile_snapshots import save_profile_snapshot
from . import preference_memory as pm
from . import profile_view


class MemoryManager:
    """六层记忆门面。上层（agent / API）只依赖这个对象，不各自摸仓储。"""

    def __init__(self, kb):
        self.kb = kb
        self._working: dict[str, dict] = {}

    # 1) working：当前执行的临时变量
    def working(self, task_id: str, **vars) -> dict:
        slot = self._working.setdefault(task_id, {})
        if vars:
            slot.update(vars)
        return dict(slot)

    # 2) session：会话上下文 + 最近对话轮
    def session(self, session_id: str) -> dict:
        conn = self.kb.conn
        return {
            "session_id": session_id,
            "state": db.get_session_state(conn, session_id) or {},
            "recent_turns": db.recent_turns(conn, session_id),
        }

    # 3) episodic：历史事件流（对话轮 + 推荐事件 + 偏好记忆变更）
    def episodic(self, session_id: str | None = None, limit: int = 50) -> list[dict]:
        conn = self.kb.conn
        events: list[dict] = []

        if session_id:
            for t in db.recent_turns(conn, session_id, limit=limit):
                events.append({"type": "conversation", "at": t["created_at"],
                               "summary": f"{t['role']}: {t['content']}",
                               "ref": {"session_id": session_id,
                                       "intent": t.get("intent")}})
        else:
            rows = conn.execute(
                """SELECT session_id, role, content, intent, created_at
                     FROM conversation_turn ORDER BY id DESC LIMIT ?""", (limit,)).fetchall()
            for t in reversed(rows):
                events.append({"type": "conversation", "at": t["created_at"],
                               "summary": f"{t['role']}: {t['content']}",
                               "ref": {"session_id": t["session_id"],
                                       "intent": t["intent"]}})

        for r in conn.execute(
                """SELECT id, album_id, mb_rg_id, recommended_at, trigger, rank,
                          score, reason_text, user_action
                     FROM rec_event ORDER BY id DESC LIMIT ?""", (limit,)):
            summary = r["reason_text"] or f"触发 {r['trigger']}，rank {r['rank']}"
            if r["user_action"]:
                summary += f"（{r['user_action']}）"
            events.append({"type": "recommendation", "at": r["recommended_at"],
                           "summary": summary,
                           "ref": {"rec_event_id": r["id"], "album_id": r["album_id"],
                                   "mb_rg_id": r["mb_rg_id"]}})

        for m in db.list_preference_memories(conn, include_dismissed=True):
            events.append({"type": "preference", "at": m["created_at"],
                           "summary": m["statement"],
                           "ref": {"preference_id": m["id"], "kind": m["kind"],
                                   "polarity": m["polarity"], "status": m["status"]}})

        events.sort(key=lambda e: e["at"], reverse=True)
        return events[:max(1, limit)]

    # 4) semantic：实体关系知识
    def semantic(self, entity: str | None = None) -> list[dict]:
        return db.get_relationships(self.kb.conn, entity=entity)

    # 5) preferences：长期偏好（保证带证据评价 id）
    def preferences(self) -> list[dict]:
        out = []
        for m in pm.active(self.kb.conn):
            ev = m.get("evidence_review_ids")
            if not isinstance(ev, list):
                ev = []
            out.append({**m, "evidence_review_ids": ev})
        return out

    # 6) snapshot：口味画像版本化
    def snapshot(self, conn: sqlite3.Connection | None = None, save: bool = True,
                 note: str | None = None) -> dict:
        """生成画像快照。save=True 时写入 profile_snapshot 表并返回快照 id。"""
        data = profile_view.collect(self.kb)
        snapshot_id = (save_profile_snapshot(conn or self.kb.conn, data, note=note)
                       if save else None)
        return {"snapshot_id": snapshot_id, "profile": data}
