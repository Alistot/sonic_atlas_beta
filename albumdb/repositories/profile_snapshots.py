"""口味画像快照：profile_snapshot 表的版本化读写与两两对比。

V002 已建表（id / created_at / payload JSON / note），这里只做读写，
不负责建表。diff 只对比 payload 里实际存在的键——缺什么就不报什么，
禁止编造。
"""
from __future__ import annotations

import json
import sqlite3

from .connection import now


def save_profile_snapshot(conn: sqlite3.Connection, payload: dict,
                          note: str | None = None) -> int:
    """写入一份画像快照，返回快照 id。payload 必须是可 JSON 序列化的 dict。"""
    cur = conn.execute(
        "INSERT INTO profile_snapshot(created_at, payload, note) VALUES (?,?,?)",
        (now(), json.dumps(payload, ensure_ascii=False), note))
    conn.commit()
    return cur.lastrowid


def list_profile_snapshots(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    """按时间倒序列出快照，payload 反序列化为 dict。"""
    rows = conn.execute(
        "SELECT id, created_at, payload, note FROM profile_snapshot "
        "ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        try:
            payload = json.loads(r["payload"])
        except (TypeError, ValueError):
            payload = {}
        out.append({"id": r["id"], "created_at": r["created_at"],
                    "payload": payload if isinstance(payload, dict) else {},
                    "note": r["note"]})
    return out


def get_profile_snapshot(conn: sqlite3.Connection, snapshot_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, created_at, payload, note FROM profile_snapshot WHERE id=?",
        (snapshot_id,)).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = {}
    return {"id": row["id"], "created_at": row["created_at"],
            "payload": payload if isinstance(payload, dict) else {}, "note": row["note"]}


def _genre_names(payload: dict, key: str) -> list[str] | None:
    g = payload.get(key)
    if not isinstance(g, list):
        return None
    return [x.get("genre") for x in g if isinstance(x, dict) and x.get("genre")]


def snapshot_diff(conn: sqlite3.Connection, old_id: int, new_id: int) -> dict:
    """对比两份快照，返回口味演变摘要。

    只对比两边 payload 实际共有的部分：
    - top_genres / avoid_genres：新增 / 消失的流派
    - memories：新增 / 消失 / 措辞变化的偏好 statement
    - stats：平均分与专辑数的变化（old 值缺失时不算 delta）
    """
    old, new = get_profile_snapshot(conn, old_id), get_profile_snapshot(conn, new_id)
    if not old or not new:
        missing = old_id if not old else new_id
        return {"ok": False, "reason": f"快照 {missing} 不存在"}

    po, pn = old["payload"], new["payload"]
    d: dict = {"ok": True, "old_id": old_id, "new_id": new_id,
               "old_created_at": old["created_at"], "new_created_at": new["created_at"]}

    # 流派（top / avoid 都对比，键存在才算）
    for key, prefix in (("top_genres", "genres"), ("avoid_genres", "avoid_genres")):
        if key in po or key in pn:
            og, ng = _genre_names(po, key) or [], _genre_names(pn, key) or []
            d[f"{prefix}_added"] = [g for g in ng if g not in og]
            d[f"{prefix}_removed"] = [g for g in og if g not in ng]

    # 偏好 statement 变化
    if "memories" in po or "memories" in pn:
        om = {m.get("statement") for m in po.get("memories") or []
              if isinstance(m, dict) and m.get("statement")}
        nm = {m.get("statement") for m in pn.get("memories") or []
              if isinstance(m, dict) and m.get("statement")}
        d["memory_added"] = sorted(nm - om)
        d["memory_removed"] = sorted(om - nm)

    # 统计变化：只算两边都有值的部分
    so, sn = po.get("stats"), pn.get("stats")
    if isinstance(so, dict) and isinstance(sn, dict):
        if so.get("avg_stars") is not None and sn.get("avg_stars") is not None:
            d["avg_stars"] = {"old": so["avg_stars"], "new": sn["avg_stars"],
                              "delta": round(sn["avg_stars"] - so["avg_stars"], 2)}
        if so.get("albums") is not None and sn.get("albums") is not None:
            d["albums"] = {"old": so["albums"], "new": sn["albums"],
                           "delta": sn["albums"] - so["albums"]}
    return d
