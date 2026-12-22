"""Phase 5 / G20 回归：偏好记忆的两个边界 bug。

1. 用户改过 statement 的推断偏好，derive 按模板 statement 再生一个副本
   （幂等键是 statement，改完后模板句找不到匹配 → 新建，与用户改过的那条并存）。
2. 极性翻转不处理：证据仍 >=2 条但均值翻负时，旧的正向偏好保持 active
   且证据列表陈旧，不降级也不翻转。

方案（V004）：preference_memory 增加 origin_key（推导来源键）与
dismissed_by（user/system）两列：
- derive 以 origin_key 为幂等键，用户改过的 statement 不再产生副本；
- 用户手动 dismissed 的偏好，证据再充分也不被 derive 复活；
- 不再被支持的 active 推断偏好一律 system dismissed（处理极性翻转）。
"""
import pytest

from albumdb import store as core
from src.knowledge_base.analysis import preference_memory as pm


def _insight(conn, rid, dim, polarity, review_id):
    conn.execute(
        "INSERT OR REPLACE INTO review_insight (id, review_id, dim, polarity) VALUES (?,?,?,?)",
        (rid, review_id, dim, polarity))


@pytest.fixture()
def kb(tmp_path):
    from src.knowledge_base.knowledge_base import KnowledgeBase
    k = KnowledgeBase(str(tmp_path / "g20.db"))
    aid = core.upsert_album(k.conn, {
        "mb_rg_id": "rg1", "title": "T", "title_norm": "t", "primary_type": "Album",
        "secondary_types": [], "release_year": 2000, "primary_country": "GB",
        "primary_language": "eng", "artist_display": "A", "artists": [{"name": "A"}],
        "genres": [], "rating": None, "editions": []})[0]
    # 两条正向 production 评价 → 生成 production taste
    for i, rid in enumerate((1, 2)):
        core.add_review(k.conn, aid, f"评价 {rid}", created_at=f"2026-01-0{i+1}",
                        supersede=False) if False else None
    yield k


def _add_review_with_insight(kb, rid, dim, polarity):
    r, _ = core.add_review(kb.conn, 1, f"评价 {rid} {dim} {polarity}",
                           created_at=f"2026-01-{rid:02d}T00:00:00")
    kb.conn.execute(
        "INSERT OR REPLACE INTO review_insight (id, review_id, dim, polarity) VALUES (?,?,?,?)",
        (rid, r, dim, polarity))
    kb.conn.commit()
    return r


def test_edited_statement_does_not_duplicate(kb):
    _add_review_with_insight(kb, 1, "production", 2)
    _add_review_with_insight(kb, 2, "production", 1)
    pm.derive(kb.conn)
    rows = pm.active(kb.conn)
    target = [m for m in rows if "production" in m["statement"] or "制作" in m["statement"]]
    assert target, "应生成 production 维度偏好"
    mid = target[0]["id"]
    core.update_preference_memory(kb.conn, mid, statement="用户自己的话：制作好加分")

    pm.derive(kb.conn)          # 重算：不得按模板再生副本
    stmts = [m["statement"] for m in core.list_preference_memories(kb.conn, include_dismissed=True)]
    dupes = [s for s in stmts if "做得好的专辑更容易拿到高分" in s]
    assert not dupes, f"用户改过 statement 后 derive 再生了模板副本: {dupes}"
    assert "用户自己的话：制作好加分" in stmts


def test_polarity_flip_dismisses_old_side(kb):
    _add_review_with_insight(kb, 1, "production", 2)
    _add_review_with_insight(kb, 2, "production", 1)
    pm.derive(kb.conn)
    before = [m for m in pm.active(kb.conn) if m["kind"] == "taste" and "制作" in m["statement"]]
    assert before, "前置：应先生成正向制作偏好"

    # 追加三条强烈负向 → 均值翻负（2,1,-2,-2,-2 → avg=-0.6）
    _add_review_with_insight(kb, 3, "production", -2)
    _add_review_with_insight(kb, 4, "production", -2)
    _add_review_with_insight(kb, 5, "production", -2)
    pm.derive(kb.conn)

    active = pm.active(kb.conn)
    old = [m for m in active if m["kind"] == "taste" and "制作" in m["statement"]]
    new = [m for m in active if m["kind"] == "aversion" and "制作" in m["statement"]]
    assert not old, "极性翻转后旧正向偏好仍 active"
    assert new, "极性翻转后未生成负向偏好"


def test_user_dismissed_survives_derive(kb):
    _add_review_with_insight(kb, 1, "production", 2)
    _add_review_with_insight(kb, 2, "production", 1)
    pm.derive(kb.conn)
    target = [m for m in pm.active(kb.conn) if m["kind"] == "taste" and "制作" in m["statement"]][0]
    core.update_preference_memory(kb.conn, target["id"], status="dismissed")

    pm.derive(kb.conn)          # 证据仍支持，但用户明确 dismiss 过 → 不复活
    still = [m for m in core.list_preference_memories(kb.conn, include_dismissed=True)
             if m["id"] == target["id"]]
    assert still and still[0]["status"] == "dismissed", "用户 dismissed 的偏好被 derive 复活"
