"""数据层：去重、append-only 评价、改口链、偏好快照。全部用临时库，不碰真实数据。"""
import json
import sqlite3

import pytest

from albumdb import store as core
from src.knowledge_base.knowledge_base import KnowledgeBase


def payload(rg="rg-test-1", title="Test Album", artist="Test Artist"):
    return {
        "mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
        "primary_type": "Album", "secondary_types": [], "first_release_date": "1999-05-01",
        "date_precision": 0, "release_year": 1999, "primary_country": "GB",
        "country_source": "artist", "artist_country": "GB", "countries": ["GB"],
        "primary_language": "eng", "language_confidence": "high", "disambiguation": None,
        "artist_display": artist, "artists": [{"mb_artist_id": "ar-1", "name": artist}],
        "genres": [{"name": "shoegaze", "votes": 10}],
        "rating": {"source": "mb", "score": 4.2, "scale_max": 5.0, "votes_count": 30},
        "editions": [{"mb_release_id": "rel-1", "country_codes": ["GB"], "release_date": "1999-05-01",
                      "date_precision": 0, "status": "Official", "is_primary": 1}],
        "metadata_completeness": 100, "payload_hash": "abc", "fetched_at": "2026-01-01T00:00:00",
    }


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t.db"))


def test_ingest_creates_one_album(kb):
    p = payload()
    a1, c1 = core.upsert_album(kb.conn, p)
    a2, c2 = core.upsert_album(kb.conn, p)
    assert c1 is True and c2 is False and a1 == a2
    assert kb.conn.execute("SELECT COUNT(*) FROM album").fetchone()[0] == 1


def test_genre_reingest_does_not_duplicate(kb):
    p = payload()
    aid, _ = core.upsert_album(kb.conn, p)
    core.upsert_album(kb.conn, p)
    n = kb.conn.execute("SELECT COUNT(*) FROM album_genre WHERE album_id=?", (aid,)).fetchone()[0]
    assert n == 1


def test_rating_keeps_scale(kb):
    aid, _ = core.upsert_album(kb.conn, payload())
    r = kb.conn.execute("SELECT score, scale_max, score_norm, confidence FROM rating WHERE album_id=?",
                        (aid,)).fetchone()
    assert (r["score"], r["scale_max"], r["score_norm"]) == (4.2, 5.0, 0.84)
    assert r["confidence"] == "high"


def test_review_append_and_supersede(kb):
    aid, _ = core.upsert_album(kb.conn, payload())
    r1, _ = kb.reviews.add(aid, ReviewDraftFactory(4.0, "第一版：很好"))
    assert kb.reviews.effective(aid)["rating"] == 4.0
    r2, created = kb.reviews.add(aid, ReviewDraftFactory(3.0, "改口：没那么好"), supersede=True)
    assert created is True
    eff = kb.reviews.effective(aid)
    assert eff["rating"] == 3.0 and eff["supersedes_id"] == r1
    assert kb.conn.execute("SELECT COUNT(*) FROM review").fetchone()[0] == 2


def test_review_dedup_same_body_same_time(kb):
    aid, _ = core.upsert_album(kb.conn, payload())
    r1, c1 = kb.reviews.add(aid, ReviewDraftFactory(5.0, "一样的话"), created_at="2026-01-01")
    r2, c2 = kb.reviews.add(aid, ReviewDraftFactory(5.0, "一样的话"), created_at="2026-01-01")
    assert c1 is True and c2 is False and r1 == r2


def test_profile_analyzer_from_details(kb):
    aid, _ = core.upsert_album(kb.conn, payload())
    kb.reviews.add(aid, ReviewDraftFactory(4.5, "鼓很顶，后半张有点重复"))
    p = kb.analyzer.analyze()
    assert p.albums == 1 and p.reviews == 1
    assert any(g.genre == "shoegaze" for g in p.decisive_genres)


def test_rec_event_allows_external_candidate(kb):
    eid = kb.log_recommendation(None, trigger="recommend", rank=1, score=0.8,
                                breakdown={"a": 0.1}, reason="库外候选", mb_rg_id="rg-x")
    row = kb.conn.execute("SELECT album_id, mb_rg_id FROM rec_event WHERE id=?", (eid,)).fetchone()
    assert row["album_id"] is None and row["mb_rg_id"] == "rg-x"


class ReviewDraftFactory:
    """测试用：构造 ReviewDraft 的简写。"""
    def __new__(cls, stars, body):
        from src.knowledge_base.models.review import ReviewDraft
        return ReviewDraft(stars=stars, body=body)
