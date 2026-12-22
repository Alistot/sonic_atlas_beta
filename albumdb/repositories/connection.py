"""连接与初始化层：建库、补列、迁移、FTS 自愈。

store.py 的连接职责搬迁至此；store.py 从这里重导出以保持既有 import 路径。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path

_log = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schema.sql"
# 删除前的 JSON 备份目录；指向项目根下 data/deleted，不随启动 cwd 漂移
DELETED_DIR = Path(__file__).resolve().parents[2] / "data" / "deleted"


def _default_db() -> Path:
    """默认库路径：环境变量 > 项目 config（会读 .env）> ~/.albumdb。

    以前只认环境变量，导致脚本里裸调 connect() 会静默打开另一个空库
    （.env 的 ALBUMDB_PATH 没被 dotenv 加载），看起来像「库里没数据」。
    """
    env = os.environ.get("ALBUMDB_PATH")
    if env:
        return Path(env)
    try:
        from src.config import DB_PATH, ROOT  # 内部已 _load_dotenv

        p = Path(DB_PATH)
        # .env 里写的是相对路径（data/albums.db），按项目根解析，避免跟着 cwd 漂
        return p if p.is_absolute() else ROOT / p
    except Exception:
        return Path.home() / ".albumdb" / "albums.db"


DEFAULT_DB = _default_db()


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def connect(path: str | Path | None = None, init: bool = True) -> sqlite3.Connection:
    p = Path(path) if path else DEFAULT_DB
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    if init:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        _ensure_columns(conn)
        conn.commit()
        ensure_fts_index(conn)
        _apply_migrations(conn)
    return conn


def _apply_migrations(conn) -> None:
    """应用版本化迁移（albumdb/migrations/）。

    失败时快速失败并抛出：宁可应用起不来，也不带着未迁移的 schema 运行。
    要跳过迁移检查（如备份核对场景）请用 connect(init=False)。
    """
    try:
        from albumdb.migrations import runner
        runner.apply_pending(conn)
    except Exception as exc:
        raise RuntimeError(
            f"数据库迁移失败（{DEFAULT_DB}），应用已停止启动。原始错误：{exc}"
        ) from exc


def _ensure_columns(conn) -> None:
    """旧库补列：CREATE TABLE IF NOT EXISTS 不会给已有表加 origin 列。"""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(album)")}
        if cols and "origin" not in cols:
            conn.execute(
                "ALTER TABLE album ADD COLUMN origin TEXT NOT NULL DEFAULT 'musicbrainz'")
    except sqlite3.Error:
        pass


def fts_status(conn) -> dict:
    """review_fts 与 review 的一致性：缺行 / 孤儿行。"""
    reviews = conn.execute("SELECT COUNT(*) FROM review").fetchone()[0]
    indexed = conn.execute("SELECT COUNT(*) FROM review_fts").fetchone()[0]
    missing = conn.execute(
        "SELECT COUNT(*) FROM review r WHERE NOT EXISTS "
        "(SELECT 1 FROM review_fts f WHERE f.rowid = r.id)").fetchone()[0]
    orphan = conn.execute(
        "SELECT COUNT(*) FROM review_fts f WHERE NOT EXISTS "
        "(SELECT 1 FROM review r WHERE r.id = f.rowid)").fetchone()[0]
    return {"reviews": reviews, "indexed": indexed, "missing": missing,
            "orphan": orphan, "ok": missing == 0 and orphan == 0}


def reset_index(conn) -> int:
    """按 review 全量重建全文索引，返回重建后的条目数。"""
    conn.execute("DELETE FROM review_fts")
    conn.execute("""INSERT INTO review_fts(rowid, body, album_title, artist_name)
                    SELECT r.id, r.body, a.title, COALESCE(a.artist_display,'')
                      FROM review r JOIN album a ON a.id = r.album_id""")
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM review_fts").fetchone()[0]


def ensure_fts_index(conn) -> bool:
    """索引漂移自愈：数量或缺行/孤儿不一致时自动重建。返回是否重建过。"""
    st = fts_status(conn)
    if st["ok"]:
        return False
    n = reset_index(conn)
    _log.warning("review_fts 索引不一致（%s），已重建 %d 条", st, n)
    return True
