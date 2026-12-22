"""Phase 1 / G28 回归：版本化迁移框架。

schema_meta.version=5 此前"只写不读"——任何 schema 演进都没有机制支撑。
本测试钉住迁移器的三个硬要求：
1. 幂等：重复 apply 不重复执行、不报错；
2. 版本记录：applied_migrations 必须真实写入并可读回；
3. 约束下放：V001 后 review.rating / review.sentiment / review_insight.polarity
   的非法值必须被 SQLite 拒绝（不再是"靠约定"）。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from albumdb import store
from albumdb.migrations import runner


ALBUM_PAYLOAD = {
    "mb_rg_id": "rg-test", "title": "Test", "title_norm": "test",
    "primary_type": "Album", "secondary_types": [], "release_year": 2000,
    "primary_country": "GB", "primary_language": "eng",
    "artist_display": "A", "artists": [{"name": "A"}],
    "genres": [{"name": "rock", "votes": 5}], "rating": None, "editions": [],
}


@pytest.fixture()
def fresh_conn(tmp_path):
    """按现有 schema.sql 初始化的全新库（未应用任何迁移）。"""
    db = tmp_path / "mig.db"
    conn = store.connect(str(db), init=True)
    # 建一张专辑以便插入评价
    store.upsert_album(conn, ALBUM_PAYLOAD)
    yield conn
    conn.close()


def _insert_review(conn, rating=4.0, sentiment=0.5):
    cur = conn.execute(
        "INSERT INTO review (album_id, rating, rating_scale, body, created_at, recorded_at, sentiment)"
        " VALUES (1, ?, 5, 'body', '2026-01-01', '2026-01-01', ?)",
        (rating, sentiment),
    )
    conn.commit()
    return cur.lastrowid


def test_apply_pending_is_idempotent_and_recorded(fresh_conn):
    conn = fresh_conn
    runner.apply_pending(conn)
    v1 = runner.applied_versions(conn)
    runner.apply_pending(conn)          # 第二次必须是无操作
    assert runner.applied_versions(conn) == v1
    assert v1, "applied_migrations 必须记录已应用的版本"
    # 记录真实落在 schema_meta 表里
    raw = conn.execute(
        "SELECT value FROM schema_meta WHERE key='applied_migrations'"
    ).fetchone()
    assert raw and json.loads(raw[0]) == v1


def test_v001_rejects_out_of_range_values(fresh_conn):
    """迁移后语义约束由数据库强制：非法评分/情绪/极性必须抛 IntegrityError。"""
    conn = fresh_conn
    runner.apply_pending(conn)

    rid = _insert_review(conn, rating=4.0, sentiment=0.5)
    conn.execute("INSERT INTO review_insight (review_id, dim, polarity) VALUES (?, 'lyrics', 1)", (rid,))
    conn.commit()

    with pytest.raises(sqlite3.IntegrityError):
        _insert_review(conn, rating=5.7)          # rating > 5
    with pytest.raises(sqlite3.IntegrityError):
        _insert_review(conn, sentiment=1.5)       # sentiment > 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO review_insight (review_id, dim, polarity) VALUES (?, 'lyrics', 3)", (rid,)
        )
        conn.commit()


def test_v001_preserves_existing_rows_and_fts(fresh_conn):
    """迁移是保护性操作：已有评价行、rowid、FTS 内容必须原样保留。"""
    conn = fresh_conn
    rid = _insert_review(conn, rating=4.3, sentiment=0.5)
    conn.execute(
        "INSERT INTO review_fts(rowid, body, album_title, artist_name) VALUES (?,?,?,?)",
        (rid, "body", "Test", "A"),
    )
    conn.commit()

    runner.apply_pending(conn)

    row = conn.execute(
        "SELECT id, rating, sentiment, body FROM review WHERE id=?", (rid,)
    ).fetchone()
    assert tuple(row) == (rid, 4.3, 0.5, "body")
    fts = conn.execute("SELECT rowid, body FROM review_fts WHERE rowid=?", (rid,)).fetchone()
    assert tuple(fts) == (rid, "body")


def test_v002_creates_memory_tables(fresh_conn):
    conn = fresh_conn
    runner.apply_pending(conn)
    for table in ("profile_snapshot", "identity_resolution"):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        assert exists, f"V002 未创建 {table}"
    # 新表可用
    conn.execute(
        "INSERT INTO profile_snapshot (created_at, payload) VALUES ('2026-01-01', '{}')"
    )
    conn.commit()


def test_apply_on_real_schema_copy(tmp_path):
    """在真实 schema 的副本上演练：迁移不丢数据、不破坏 FTS 一致性。"""
    import shutil
    src = store._default_db()
    if not src.exists():
        pytest.skip("本机无真实数据库")
    dst = tmp_path / "rehearsal.db"
    shutil.copy2(src, dst)
    conn = sqlite3.connect(str(dst))
    before = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("album", "review", "review_insight", "preference_memory",
                  "rec_event", "conversation_turn")
    }
    runner.apply_pending(conn)
    after = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in before
    }
    assert after == before, f"迁移改变了几行数: {before} -> {after}"
    # FTS 一致性检查复用 store 的自愈逻辑
    store.ensure_fts_index(conn)
    conn.close()
