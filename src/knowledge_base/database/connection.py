"""数据库连接与初始化。底层 schema 复用 albumdb/schema.sql（单一真相）。"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from ... import config
from albumdb import store as core

_log = logging.getLogger(__name__)

# 需要就地升级的表：新增列无法 ALTER 时重建（这些表都是日志/缓存性质，重建成本可接受）
_REBUILD_IF_MISSING = {"rec_event": ("mb_rg_id", "album_id")}


def connect(path: str | Path | None = None, init: bool = True) -> sqlite3.Connection:
    return core.connect(path or config.DB_PATH, init=init)


def init_db(conn: sqlite3.Connection) -> None:
    schema = core.SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(schema)
    conn.commit()
    _migrate(conn, schema)
    # 版本化迁移（Phase 1）：KnowledgeBase 的独立初始化路径也必须应用，
    # 否则该路径创建的库永远拿不到 V001+ 的新 schema（Phase 3 调试发现）
    core._apply_migrations(conn)
    # 索引漂移自愈：任何旁路写入 / 历史缺行都在初始化时重建，不把错误留到检索时
    if core.ensure_fts_index(conn):
        _log.warning("review_fts 已按 review 全量重建")


def _migrate(conn: sqlite3.Connection, schema: str) -> None:
    core._ensure_columns(conn)
    conn.commit()
    for table, required in _REBUILD_IF_MISSING.items():
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not cols or set(required).issubset(cols):
            continue
        conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.executescript(schema)
        conn.commit()


def reset_index(conn: sqlite3.Connection) -> int:
    """重建全文索引（评价原文改动后调用）。实现在 store，这里保留兼容入口。"""
    return core.reset_index(conn)
