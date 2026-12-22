"""偏好记忆领域：长期偏好的写入、合并、修改与删除。

从 store.py 逐字搬迁；store.py 重导出以保持既有 import 路径。
"""
from __future__ import annotations

import json
import sqlite3

from .connection import now

def add_preference_memory(conn, statement: str, *, kind: str = "taste",
                          polarity: int = 1, basis: str = "inferred",
                          confidence: float | None = None,
                          evidence: list[int] | None = None,
                          status: str = "active",
                          origin_key: str | None = None) -> tuple[int, bool]:
    """新增/合并一条长期偏好。inferred 需要 >=2 条证据，否则不写入。

    返回 (id, created)。查找顺序：origin_key（模板来源，G20）优先，其次
    (kind, statement)。命中后只更新证据并集与置信度、不改 statement；
    用户手动 dismissed（dismissed_by='user'）的记录不被复活。
    """
    st = (statement or "").strip()
    if not st:
        raise ValueError("偏好内容不能为空")
    kind = kind if kind in ("taste", "aversion", "exploration") else "taste"
    ev = sorted({int(x) for x in (evidence or []) if str(x).isdigit() or isinstance(x, int)})
    if basis == "inferred" and len(ev) < 2:
        raise ValueError("推断偏好至少需要 2 条评价作为证据；单次对话不能升级为长期偏好")
    if confidence is None:
        confidence = min(0.95, 0.45 + 0.1 * len(ev)) if basis == "inferred" else 0.8
    ts = now()
    existing = None
    if origin_key:
        existing = conn.execute(
            "SELECT * FROM preference_memory WHERE user_id='local' AND kind=? AND origin_key=?",
            (kind, origin_key)).fetchone()
    if existing is None:
        existing = conn.execute(
            "SELECT * FROM preference_memory WHERE user_id='local' AND kind=? AND statement=?",
            (kind, st)).fetchone()
    if existing:
        old_ev = []
        try:
            old_ev = json.loads(existing["evidence_review_ids"] or "[]")
        except ValueError:
            old_ev = []
        merged = sorted(set(old_ev) | set(ev))
        # 明确的用户表达优先于推断；其余不覆盖已有内容
        new_basis = "explicit" if "explicit" in (existing["basis"], basis) else "inferred"
        # G20：用户手动 dismissed 的不复活；系统 dismissed 的证据重新成立时可复活
        resurrect = existing["status"] == "dismissed" and \
            (existing["dismissed_by"] or "system") != "user"
        new_status = "active" if (status == "active" and (existing["status"] == "active"
                                                          or resurrect)) else existing["status"]
        conn.execute(
            """UPDATE preference_memory SET evidence_review_ids=?, confidence=MAX(confidence,?),
                   basis=?, polarity=?, status=?, origin_key=COALESCE(origin_key,?),
                   updated_at=? WHERE id=?""",
            (json.dumps(merged), float(confidence), new_basis, int(polarity),
             new_status, origin_key or ("stmt:" + st), ts, existing["id"]))
        conn.commit()
        return existing["id"], False
    cur = conn.execute(
        """INSERT INTO preference_memory(user_id, statement, kind, polarity, basis, confidence,
               evidence_review_ids, status, origin_key, created_at, updated_at)
           VALUES ('local',?,?,?,?,?,?,?,?,?,?)""",
        (st, kind, int(polarity), basis, float(confidence), json.dumps(ev), status,
         origin_key or ("stmt:" + st), ts, ts))
    conn.commit()
    return cur.lastrowid, True


def _fmt_pref(r: sqlite3.Row) -> dict:
    d = dict(r)
    try:
        d["evidence_review_ids"] = json.loads(d.get("evidence_review_ids") or "[]")
    except ValueError:
        d["evidence_review_ids"] = []
    return d


def list_preference_memories(conn, *, status: str | None = None,
                             include_dismissed: bool = False) -> list[dict]:
    sql = "SELECT * FROM preference_memory WHERE user_id='local'"
    args: list = []
    if status:
        sql += " AND status=?"
        args.append(status)
    elif not include_dismissed:
        sql += " AND status='active'"
    sql += " ORDER BY polarity DESC, confidence DESC, id"
    return [_fmt_pref(r) for r in conn.execute(sql, args)]


def update_preference_memory(conn, memory_id: int, **fields) -> dict | None:
    """修改偏好：statement / kind / polarity / status / confidence / basis / dismissed_by。"""
    row = conn.execute("SELECT * FROM preference_memory WHERE id=?", (memory_id,)).fetchone()
    if not row:
        return None
    sets, args = [], []
    for k in ("statement", "kind", "polarity", "status", "confidence", "basis",
              "dismissed_by", "origin_key"):
        if k in fields and fields[k] is not None:
            sets.append(f"{k}=?")
            args.append(fields[k])
    # 用户通过此入口 dismiss → 记为 user 意志，derive 不得复活（G20）
    if fields.get("status") == "dismissed" and "dismissed_by" not in fields:
        sets.append("dismissed_by=?")
        args.append("user")
    if not sets:
        return _fmt_pref(row)
    sets.append("updated_at=?")
    args += [now(), memory_id]
    conn.execute(f"UPDATE preference_memory SET {', '.join(sets)} WHERE id=?", args)
    conn.commit()
    return _fmt_pref(conn.execute("SELECT * FROM preference_memory WHERE id=?", (memory_id,)).fetchone())


def delete_preference_memory(conn, memory_id: int) -> bool:
    cur = conn.execute("DELETE FROM preference_memory WHERE id=?", (memory_id,))
    conn.commit()
    return cur.rowcount > 0
