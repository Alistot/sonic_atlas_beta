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


_V001_ROW_SNAPSHOT: dict[str, int] = {}


def _precheck_v001(conn: sqlite3.Connection) -> None:
    """V001 前置校验：现库必须无违规值，否则拒绝迁移（先人工裁决）。"""
    global _V001_ROW_SNAPSHOT
    # 行数快照：迁移是保护性操作，任何行数变化都视为失败
    _V001_ROW_SNAPSHOT = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("review", "review_insight")
    }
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
    """V001 后置校验：行数不丢、约束真实生效、视图复原。"""
    for table, before in _V001_ROW_SNAPSHOT.items():
        after = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if after != before:
            raise MigrationError(
                f"V001 后置校验失败：{table} 行数 {before} -> {after}，迁移必须保行数"
            )
    for table in ("review", "review_insight"):
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()[0]
        if "CHECK" not in (sql or ""):
            raise MigrationError(f"V001 后置校验失败：{table} 缺少 CHECK 约束")
    view = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='v_review'"
    ).fetchone()
    if not view:
        raise MigrationError("V001 后置校验失败：视图 v_review 未复原")


def _precheck_v002(conn: sqlite3.Connection) -> None:
    pass  # 纯新增表，无前置条件


def _postcheck_v002(conn: sqlite3.Connection) -> None:
    for table in ("profile_snapshot", "identity_resolution"):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not exists:
            raise MigrationError(f"V002 后置校验失败：{table} 未创建")


def _postcheck_v003(conn: sqlite3.Connection) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_trace'"
    ).fetchone()
    if not exists:
        raise MigrationError("V003 后置校验失败：task_trace 未创建")


def _postcheck_v004(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(preference_memory)")}
    if not {"origin_key", "dismissed_by"}.issubset(cols):
        raise MigrationError("V004 后置校验失败：preference_memory 缺少新列")


def _postcheck_v005(conn: sqlite3.Connection) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='artist_alias'"
    ).fetchone()
    if not exists:
        raise MigrationError("V005 后置校验失败：artist_alias 未创建")
    # 唯一约束必须真实生效：重复插入同一 alias_norm 必须报错
    try:
        conn.execute(
            "INSERT INTO artist_alias (alias_norm, alias, canonical, source, created_at) "
            "VALUES ('__v005_probe__', 'x', 'y', 'probe', '2026-01-01')")
        conn.execute(
            "INSERT INTO artist_alias (alias_norm, alias, canonical, source, created_at) "
            "VALUES ('__v005_probe__', 'x2', 'y2', 'probe', '2026-01-01')")
    except sqlite3.IntegrityError:
        pass
    else:
        raise MigrationError("V005 后置校验失败：alias_norm 唯一约束未生效")
    finally:
        conn.execute("DELETE FROM artist_alias WHERE alias_norm='__v005_probe__'")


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
    {
        "version": "V003",
        "name": "add_task_trace",
        "sql_file": "V003_add_task_trace.sql",
        "pre_check": None,
        "post_check": _postcheck_v003,
    },
    {
        "version": "V004",
        "name": "preference_origin_key",
        "sql_file": "V004_preference_origin_key.sql",
        "pre_check": None,
        "post_check": _postcheck_v004,
    },
    {
        "version": "V005",
        "name": "artist_alias",
        "sql_file": "V005_artist_alias.sql",
        "pre_check": None,
        "post_check": _postcheck_v005,
    },
]


def _split_sql_script(script: str) -> list[str]:
    """把 SQL 脚本按语句拆分（保留注释行无害执行）。

    不用 executescript：它会先隐式 COMMIT 掉显式事务，破坏原子性，
    且其后的语句跑在自动提交模式——2026-12-22 主库级联丢数据事故的
    根因之一（defer_foreign_keys 随隐式提交失效）。
    """
    statements: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        buf.append(line)
        if sqlite3.complete_statement("\n".join(buf)):
            stmt = "\n".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _apply_one(conn: sqlite3.Connection, mig: dict) -> None:
    """单迁移执行：真原子事务 + 校验，失败整体回滚。

    迁移期间必须关闭外键动作（PRAGMA foreign_keys=OFF）：V001 这类
    重建表迁移会 DROP 被子表引用的表，若 FK 开启，SQLite 的隐式
    DELETE FROM 会触发 ON DELETE CASCADE 把子表数据级联清空
    （2026-12-22 主库事故）。迁移完成后用 foreign_key_check 验证
    引用完整性，保证"关 FK"不会掩盖真正的引用破坏。
    """
    pre_check: Callable | None = mig.get("pre_check")
    post_check: Callable | None = mig.get("post_check")
    sql = (MIGRATIONS_DIR / mig["sql_file"]).read_text(encoding="utf-8")
    statements = _split_sql_script(sql)

    try:
        conn.commit()                           # 清掉外部遗留的半开事务
        conn.execute("PRAGMA foreign_keys=OFF")  # 必须在事务外设置才生效
        conn.execute("BEGIN IMMEDIATE")
        if pre_check:
            pre_check(conn)
        for stmt in statements:
            conn.execute(stmt)
        if post_check:
            post_check(conn)
        _record_applied(conn, mig["version"])
        conn.commit()
    except Exception as exc:
        conn.rollback()
        raise MigrationError(f"迁移 {mig['version']} ({mig['name']}) 失败并已回滚：{exc}") from exc
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise MigrationError(
                f"迁移 {mig['version']} 后引用完整性校验失败：{violations[:5]}"
            )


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
