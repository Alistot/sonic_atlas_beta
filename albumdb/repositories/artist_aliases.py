"""艺人别名仓库：中文译名/昵称/拼写变体 → 目录通用写法。

学习闭环的三条来源：
- builtin：内置译名表命中（确定性，无需落库）；
- llm：LLM 归一成功并经目录核实（落库，下次免 LLM）；
- user_confirmed：用户在候选确认后回写（最可信，落库）。
"""
from __future__ import annotations

import sqlite3

from ..util import fold, norm_title
from .connection import now


def save_artist_alias(conn: sqlite3.Connection, alias: str, canonical: str,
                      source: str = "llm") -> bool:
    """记录/更新一条别名映射。同 alias_norm 已存在时仅在用户确认时覆盖
    （用户明确选择的优先级最高，其余来源不互相覆盖）。"""
    an = norm_title(alias)
    cn = (canonical or "").strip()
    if not an or not cn:
        return False
    existing = conn.execute(
        "SELECT id, canonical, source FROM artist_alias WHERE alias_norm=?", (an,)
    ).fetchone()
    if existing:
        # 用户确认 > 其他来源；同写法不重复写
        if existing["canonical"] == cn:
            return False
        if source != "user_confirmed":
            return False
        conn.execute(
            "UPDATE artist_alias SET canonical=?, source=?, created_at=? WHERE id=?",
            (cn, source, now(), existing["id"]))
    else:
        conn.execute(
            "INSERT INTO artist_alias (alias_norm, alias, canonical, source, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (an, alias.strip(), cn, source, now()))
    return True


def find_artist_alias(conn: sqlite3.Connection, alias: str) -> str | None:
    """按别名查目录通用写法；没有命中返回 None。"""
    an = norm_title(alias)
    if not an:
        return None
    r = conn.execute(
        "SELECT canonical FROM artist_alias WHERE alias_norm=?", (an,)).fetchone()
    return r["canonical"] if r else None


def artist_alias_hits(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """全部别名（调试/展示用）。"""
    rows = conn.execute(
        "SELECT alias, canonical, source, created_at FROM artist_alias "
        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]
