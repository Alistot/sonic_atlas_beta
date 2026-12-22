"""会话领域：对话轮次与跨轮上下文（session_state）的读写。

从 store.py 逐字搬迁；store.py 重导出以保持既有 import 路径。
"""
from __future__ import annotations

import json
import sqlite3

from .connection import now

def add_turn(conn, session_id: str, role: str, content: str, intent: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO conversation_turn(session_id, role, content, intent, created_at) VALUES (?,?,?,?,?)",
        (session_id, role, (content or "")[:2000], intent, now()))
    conn.commit()
    return cur.lastrowid


def recent_turns(conn, session_id: str, limit: int = 12) -> list[dict]:
    rows = conn.execute(
        """SELECT role, content, intent, created_at FROM conversation_turn
            WHERE session_id=? ORDER BY id DESC LIMIT ?""", (session_id, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def set_session_state(conn, session_id: str, key: str, value) -> None:
    """把跨轮上下文（last_album / pending）按 session 落盘，进程重启后还能接上。"""
    if not session_id or not key:
        return
    payload = json.dumps(value, ensure_ascii=False)
    conn.execute(
        """INSERT INTO session_state(session_id, key, value, updated_at)
           VALUES (?,?,?,?)
           ON CONFLICT(session_id, key) DO UPDATE SET
               value = excluded.value, updated_at = excluded.updated_at""",
        (session_id, key, payload, now()))
    conn.commit()


def get_session_state(conn, session_id: str, key: str | None = None):
    """读会话上下文。给 key 返回该值（缺省 None）；不给 key 返回整包 dict。"""
    if not session_id:
        return None if key else {}
    try:
        if key:
            row = conn.execute(
                "SELECT value FROM session_state WHERE session_id=? AND key=?",
                (session_id, key)).fetchone()
            return json.loads(row["value"]) if row else None
        rows = conn.execute(
            "SELECT key, value FROM session_state WHERE session_id=?", (session_id,)).fetchall()
        out = {}
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value"])
            except (TypeError, ValueError):
                continue
        return out
    except sqlite3.Error:
        return None if key else {}
