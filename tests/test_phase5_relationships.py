"""Phase 5 语义记忆层：从库内确定性事实规则化生成 music_relationship。

纪律（审计 G19）：
- 关系只能来自确定性事实（同艺人、同流派强评分、推荐共现），绝不靠 LLM 编造；
- 幂等：重复 build 不产生重复行；
- strength/confidence 是按证据数推导的确定性 0-1 值，不随机、不模型生成。
"""
import pytest

from albumdb import store as core
from src.knowledge_base.analysis import relationship_builder as rb
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t_phase5_rel.db"))


def _album(kb, title, artist, genre=None, year=2020):
    p = {"mb_rg_id": f"rg-{title}", "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": "GB", "primary_language": "eng",
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": genre, "votes": 5}] if genre else [],
         "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    return aid


def _review(kb, aid, stars):
    rid, _ = kb.reviews.add(aid, ReviewDraft(stars=stars, body=f"笔记{stars}"))
    return rid


def _mb_rating(kb, aid, score_norm):
    from albumdb.repositories.connection import now
    kb.conn.execute(
        """INSERT INTO rating(album_id, source, score, scale_max, score_norm, votes_count,
               fetched_at) VALUES (?,?,?,?,?,?,?)""",
        (aid, "mb", score_norm * 10, 10, score_norm, 50, now()))
    kb.conn.commit()


def _rec_event(kb, album_ids, session="s1"):
    from albumdb.repositories.connection import now
    for aid in album_ids:
        kb.conn.execute(
            """INSERT INTO rec_event(album_id, recommended_at, session_id, trigger,
                   user_action) VALUES (?,?,?,?, 'shown')""",
            (aid, now(), session, "query"))
    kb.conn.commit()


def _pairs(conn, rtype):
    return {(r["source_entity"], r["target_entity"])
            for r in core.get_relationships(conn, relationship_type=rtype)}


# ---------- 1) 同艺人多专辑 ----------

def test_same_artist_two_albums_creates_relation(kb):
    a1 = _album(kb, "Ants From Up There", "Black Country, New Road")
    a2 = _album(kb, "For the First Time", "Black Country, New Road")
    stats = rb.build_relationships(kb.conn)
    rels = core.get_relationships(kb.conn, relationship_type="same_artist")
    ents = _pairs(kb.conn, "same_artist")
    assert ents == {tuple(sorted([f"album:{a1}", f"album:{a2}"]))}
    assert stats["created"] == 1
    # strength：确定性 0.9，不随机
    assert rels[0]["confidence"] == pytest.approx(0.9)
    assert rels[0]["source"] and "rule" in rels[0]["source"]


def test_same_artist_single_album_no_relation(kb):
    _album(kb, "Only One", "Solo Artist")
    stats = rb.build_relationships(kb.conn)
    assert _pairs(kb.conn, "same_artist") == set()
    assert stats["created"] == 0


def test_same_artist_three_albums_three_pairs(kb):
    a1 = _album(kb, "A One", "X")
    a2 = _album(kb, "A Two", "X")
    a3 = _album(kb, "A Three", "X")
    rb.build_relationships(kb.conn)
    ents = _pairs(kb.conn, "same_artist")
    want = {tuple(sorted(p)) for p in
            [(f"album:{a1}", f"album:{a2}"), (f"album:{a1}", f"album:{a3}"),
             (f"album:{a2}", f"album:{a3}")]}
    assert ents == want


# ---------- 2) 同流派强评分 ----------

def test_same_genre_strong_ratings_create_relation(kb):
    a1 = _album(kb, "G One", "P1", genre="shoegaze")
    a2 = _album(kb, "G Two", "P2", genre="shoegaze")
    _review(kb, a1, 4.5)
    _review(kb, a2, 4.0)
    rb.build_relationships(kb.conn)
    ents = _pairs(kb.conn, "same_genre_strong")
    assert ents == {tuple(sorted([f"album:{a1}", f"album:{a2}"]))}


def test_same_genre_weak_ratings_no_relation(kb):
    a1 = _album(kb, "W One", "P1", genre="jazz")
    a2 = _album(kb, "W Two", "P2", genre="jazz")
    _review(kb, a1, 3.5)
    _review(kb, a2, 3.0)
    rb.build_relationships(kb.conn)
    assert _pairs(kb.conn, "same_genre_strong") == set()


def test_same_genre_uses_rating_table_score_norm(kb):
    """mb 评分表的 score_norm >= 0.8 也算强评分证据。"""
    a1 = _album(kb, "R One", "P1", genre="metal")
    a2 = _album(kb, "R Two", "P2", genre="metal")
    _mb_rating(kb, a1, 0.85)
    _mb_rating(kb, a2, 0.9)
    rb.build_relationships(kb.conn)
    assert len(_pairs(kb.conn, "same_genre_strong")) == 1


def test_same_genre_superseded_review_not_evidence(kb):
    """改口串链：旧评价被 supersedes 后不再作证据。"""
    a1 = _album(kb, "S One", "P1", genre="folk")
    a2 = _album(kb, "S Two", "P2", genre="folk")
    kb.reviews.add(a1, ReviewDraft(stars=4.5, body="旧"))
    kb.reviews.add(a1, ReviewDraft(stars=2.5, body="新"), supersede=True)
    _review(kb, a2, 4.2)
    rb.build_relationships(kb.conn)
    assert _pairs(kb.conn, "same_genre_strong") == set()


def test_same_genre_confidence_is_evidence_ratio(kb):
    """confidence = 流派内强评分专辑占比（确定性推导，非随机）。"""
    a1 = _album(kb, "C One", "P1", genre="grunge")
    a2 = _album(kb, "C Two", "P2", genre="grunge")
    a3 = _album(kb, "C Three", "P3", genre="grunge")
    _review(kb, a1, 4.5)
    _review(kb, a2, 4.2)
    _review(kb, a3, 2.0)   # 同流派但不强
    rb.build_relationships(kb.conn)
    rels = core.get_relationships(kb.conn, relationship_type="same_genre_strong")
    assert len(rels) == 1
    assert rels[0]["confidence"] == pytest.approx(round(2 / 3, 2))


# ---------- 3) 推荐共现 ----------

def test_co_recommended_same_session(kb):
    a1 = _album(kb, "Rec One", "R1")
    a2 = _album(kb, "Rec Two", "R2")
    _rec_event(kb, [a1, a2], session="sess-1")
    rb.build_relationships(kb.conn)
    ents = _pairs(kb.conn, "co_recommended")
    assert ents == {tuple(sorted([f"album:{a1}", f"album:{a2}"]))}


def test_co_recommended_out_of_library_skipped(kb):
    """库外推荐（album_id 为空）不参与共现。"""
    a1 = _album(kb, "Rec Three", "R3")
    from albumdb.repositories.connection import now
    kb.conn.execute(
        """INSERT INTO rec_event(album_id, recommended_at, session_id, trigger)
               VALUES (NULL, ?, 'sess-x', 'query')""", (now(),))
    _rec_event(kb, [a1], session="sess-x")
    rb.build_relationships(kb.conn)
    assert _pairs(kb.conn, "co_recommended") == set()


def test_co_recommended_confidence_grows_with_sessions(kb):
    a1 = _album(kb, "Rec Four", "R4")
    a2 = _album(kb, "Rec Five", "R5")
    _rec_event(kb, [a1, a2], session="s1")
    rb.build_relationships(kb.conn)
    one = core.get_relationships(kb.conn, relationship_type="co_recommended")[0]["confidence"]
    _rec_event(kb, [a1, a2], session="s2")
    rb.build_relationships(kb.conn)
    rels = core.get_relationships(kb.conn, relationship_type="co_recommended")
    assert len(rels) == 1
    assert rels[0]["confidence"] > one
    assert rels[0]["confidence"] <= 1.0


# ---------- 4) 幂等 / 入口 ----------

def test_build_idempotent_row_count_and_stats(kb):
    a1 = _album(kb, "I One", "I1", genre="punk rock")
    a2 = _album(kb, "I Two", "I1", genre="punk rock")
    _review(kb, a1, 4.5)
    _review(kb, a2, 4.6)
    _rec_event(kb, [a1, a2], session="si")

    first = rb.build_relationships(kb.conn)
    n1 = len(core.get_relationships(kb.conn))
    assert first["created"] == 3          # same_artist + same_genre_strong + co_recommended

    second = rb.build_relationships(kb.conn)
    n2 = len(core.get_relationships(kb.conn))
    assert n2 == n1                       # 行数不翻倍
    assert second["created"] == 0
    assert second["updated"] == 0
    assert second["skipped"] == 3         # 已存在且证据未变 → skip


def test_refresh_relationships_kb_entry(kb):
    a1 = _album(kb, "E One", "E1")
    a2 = _album(kb, "E Two", "E1")
    stats = rb.refresh_relationships(kb)
    assert stats["created"] == 1
    assert _pairs(kb.conn, "same_artist") == {tuple(sorted([f"album:{a1}", f"album:{a2}"]))}


def test_build_on_empty_db_is_noop(kb):
    stats = rb.build_relationships(kb.conn)
    assert stats == {"created": 0, "updated": 0, "skipped": 0}
    assert core.get_relationships(kb.conn) == []
