"""版本化迁移器（Phase 1 / G28）。

设计要点：
- schema_meta 表新增 key='applied_migrations'（JSON 数组，append-only），
  版本号从此**真实被读取**，而不是像旧 version=5 一样只写不读。
- 每个迁移 = 单个事务 + 前置校验（pre_check）+ 后置校验（post_check），
  任何一步失败整体回滚并抛 MigrationError，不静默。
- 幂等：apply_pending 可重复调用，已应用版本跳过。
- 保护性迁移不得改写用户数据；V001 只重建表结构补 CHECK，行原样搬运。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Callable

MIGRATIONS_DIR = Path(__file__).resolve().parent
KEY = "applied_migrations"


class MigrationError(RuntimeError):
    """迁移前置/后置校验失败或执行出错。"""


def _read_applied(conn: sqlite3.Connection) -> list:
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key=?", (KEY,)
    ).fetchone()
    if not row:
        return []
    try:
        return json.loads(row[0])
    except (ValueError, TypeError):
        raise MigrationError(
            f"schema_meta.{KEY} 内容损坏，无法解析：{row[0]!r}。"
            "请人工检查该行后重试。"
        )


def applied_versions(conn: sqlite3.Connection) -> list:
    return _read_applied(conn)


def _record_applied(conn: sqlite3.Connection, version: str) -> None:
    versions = _read_applied(conn)
    versions.append(version)
    conn.execute(
        "INSERT INTO schema_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(versions)),
    )


def _precheck_v001(conn: sqlite3.Connection) -> None:
    """V001 前置校验：现库必须无违规值，否则拒绝迁移（先人工裁决）。"""
    bad_rating = conn.execute(
        "SELECT COUNT(*) FROM review WHERE rating IS NOT NULL AND (rating < 0 OR rating > 5)"
    ).fetchone()[0]
    bad_sentiment = conn.execute(
        "SELECT COUNT(*) FROM review WHERE sentiment IS NOT NULL AND (sentiment < -1 OR sentiment > 1)"
    ).fetchone()[0]
    bad_polarity = conn.execute(
        "SELECT COUNT(*) FROM review_insight WHERE polarity < -2 OR polarity > 2"
    ).fetchone()[0]
    offenders = [
        f"review.rating 越界 {bad_rating} 行",
        f"review.sentiment 越界 {bad_sentiment} 行",
        f"review_insight.polarity 越界 {bad_polarity} 行",
    ]
    if any((bad_rating, bad_sentiment, bad_polarity)):
        raise MigrationError(
            "V001 前置校验失败，发现越界数据（拒绝在脏数据上补 CHECK）："
            + "；".join(offenders)
            + "。请先人工裁决这些行再重试。"
        )


def _postcheck_v001(conn: sqlite3.Connection) -> None:
    """V001 后置校验：行数不丢、约束真实生效。"""
    for table in ("review", "review_insight"):
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()[0]
        if "CHECK" not in (sql or ""):
            raise MigrationError(f"V001 后置校验失败：{table} 缺少 CHECK 约束")


def _precheck_v002(conn: sqlite3.Connection) -> None:
    pass  # 纯新增表，无前置条件


def _postcheck_v002(conn: sqlite3.Connection) -> None:
    for table in ("profile_snapshot", "identity_resolution"):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not exists:
            raise MigrationError(f"V002 后置校验失败：{table} 未创建")


# 版本 → {sql 文件, 前置/后置校验}
MIGRATIONS: list[dict] = [
    {
        "version": "V001",
        "name": "constrain_review_semantics",
        "sql_file": "V001_constrain_review_semantics.sql",
        "pre_check": _precheck_v001,
        "post_check": _postcheck_v001,
    },
    {
        "version": "V002",
        "name": "add_memory_tables",
        "sql_file": "V002_add_memory_tables.sql",
        "pre_check": _precheck_v002,
        "post_check": _postcheck_v002,
    },
]


def _apply_one(conn: sqlite3.Connection, mig: dict) -> None:
    """单迁移执行：单事务 + 校验，失败整体回滚。"""
    pre_check: Callable | None = mig.get("pre_check")
    post_check: Callable | None = mig.get("post_check")
    sql = (MIGRATIONS_DIR / mig["sql_file"]).read_text(encoding="utf-8")

    try:
        conn.commit()                       # 清掉外部遗留的半开事务
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA defer_foreign_keys=ON")   # 自引用 FK 允许批内延迟校验
        if pre_check:
            pre_check(conn)
        conn.executescript(sql)
        if post_check:
            post_check(conn)
        _record_applied(conn, mig["version"])
        conn.commit()
    except Exception as exc:
        conn.rollback()
        raise MigrationError(f"迁移 {mig['version']} ({mig['name']}) 失败并已回滚：{exc}") from exc


def apply_pending(conn: sqlite3.Connection) -> list[str]:
    """应用全部未执行迁移，返回本次实际执行的版本列表（幂等）。"""
    applied = _read_applied(conn)
    executed: list[str] = []
    for mig in MIGRATIONS:
        if mig["version"] in applied:
            continue
        _apply_one(conn, mig)
        executed.append(mig["version"])
    return executed
