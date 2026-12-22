"""推荐领域：推荐事件记录、采纳/忽略反馈回写、物化统计。

从 store.py 逐字搬迁；store.py 重导出以保持既有 import 路径。
"""
from __future__ import annotations

import json

from .connection import now

def record_feedback(conn, album_id: int | None, mb_rg_id: str | None, action: str,
                    note: str | None = None) -> bool:
    """采纳/忽略回写：更新最近一次 rec_event，并同步物化统计。返回是否命中过 rec_event。"""
    ts = now()
    row = conn.execute(
        """SELECT id FROM rec_event
            WHERE (album_id = ? AND ? IS NOT NULL) OR (mb_rg_id = ? AND ? IS NOT NULL)
            ORDER BY id DESC LIMIT 1""",
        (album_id, album_id, mb_rg_id, mb_rg_id)).fetchone()
    if row:
        conn.execute(
            "UPDATE rec_event SET user_action=?, action_at=?, feedback_note=? WHERE id=?",
            (action, ts, note, row["id"]))
    if album_id is not None:
        col = {"accepted": "accept_count", "rejected": "reject_count",
               "ignored": "ignore_count"}[action]
        streak = "0" if action != "ignored" else "ignore_streak + 1"
        conn.execute(
            f"""INSERT INTO album_stats(album_id, {col}, ignore_streak, updated_at)
                VALUES (?,1,{1 if action == 'ignored' else 0},?)
                ON CONFLICT(album_id) DO UPDATE SET
                    {col} = {col} + 1,
                    ignore_streak = {streak},
                    updated_at = excluded.updated_at""", (album_id, ts))
    conn.commit()
    return bool(row)


def feedback_actions(conn, key: str | None, album_id: int | None, limit: int = 20) -> list[str]:
    rows = conn.execute(
        """SELECT user_action FROM rec_event
            WHERE mb_rg_id = ? OR (album_id IS NOT NULL AND album_id = ?)
            ORDER BY id DESC LIMIT ?""", (key, album_id or -1, limit)).fetchall()
    return [r["user_action"] for r in rows]


def album_stats_row(conn, album_id: int) -> dict | None:
    r = conn.execute(
        "SELECT * FROM album_stats WHERE album_id=?", (album_id,)).fetchone()
    return dict(r) if r else None


def log_recommendation(conn, album_id: int | None, *, trigger: str, rank: int,
                       score: float, breakdown: dict, reason: str,
                       action: str = "shown", mb_rg_id: str | None = None) -> int:
    ts = now()
    cur = conn.execute(
        """INSERT INTO rec_event(album_id, mb_rg_id, recommended_at, trigger, rank, score,
               score_breakdown, reason_text, user_action, action_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (album_id, mb_rg_id, ts, trigger, rank, round(score, 4),
         json.dumps(breakdown, ensure_ascii=False), reason, action, ts))
    if album_id:
        conn.execute(
            """INSERT INTO album_stats(album_id, recommend_count, last_recommended_at,
                   shown_count, updated_at)
               VALUES (?,1,?,1,?)
               ON CONFLICT(album_id) DO UPDATE SET
                   recommend_count = recommend_count + 1,
                   shown_count = shown_count + 1,
                   last_recommended_at = excluded.last_recommended_at,
                   updated_at = excluded.updated_at""", (album_id, ts, ts))
    conn.commit()
    return cur.lastrowid
