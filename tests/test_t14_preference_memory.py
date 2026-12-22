"""偏好记忆（Preference Memory）：长期偏好必须有证据，可查看/修改/删除，可被新评价修正。"""
import pytest

from albumdb import store as core
from src.knowledge_base.analysis import preference_memory as pm
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t14.db"))


def _album(kb, title, artist, genre="art rock", year=2020, stars=4.5, dims=None):
    p = {"mb_rg_id": f"rg-{title}", "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": "GB", "primary_language": "eng",
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": genre, "votes": 5}], "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    rid, _ = kb.reviews.add(aid, ReviewDraft(stars=stars, body="笔记", dims=dims or {}))
    return aid, rid


def test_single_review_does_not_become_long_term_preference(kb):
    _album(kb, "One", "A", dims={"production": 2})
    supported = pm.derive(kb.conn)
    assert supported == []
    assert core.list_preference_memories(kb.conn) == []


def test_two_reviews_create_inferred_preference_with_evidence(kb):
    _, rid1 = _album(kb, "One", "A", dims={"production": 2})
    _, rid2 = _album(kb, "Two", "B", dims={"production": 1})
    pm.derive(kb.conn)
    mems = core.list_preference_memories(kb.conn)
    prod = next((m for m in mems if "制作" in m["statement"]), None)
    assert prod is not None
    assert prod["basis"] == "inferred" and prod["kind"] == "taste" and prod["polarity"] == 1
    assert set(prod["evidence_review_ids"]) == {rid1, rid2}


def test_negative_dim_becomes_aversion(kb):
    _album(kb, "One", "A", dims={"energy": -2})
    _album(kb, "Two", "B", dims={"energy": -1})
    pm.derive(kb.conn)
    mems = core.list_preference_memories(kb.conn)
    av = next((m for m in mems if "能量" in m["statement"]), None)
    assert av is not None and av["kind"] == "aversion" and av["polarity"] == -1


def test_genre_preference_requires_two_reviews_and_high_avg(kb):
    _album(kb, "G1", "A1", genre="shoegaze", stars=4.6)
    _, rid2 = _album(kb, "G2", "A2", genre="shoegaze", stars=4.4)
    pm.derive(kb.conn)
    mems = core.list_preference_memories(kb.conn)
    g = next((m for m in mems if "shoegaze" in m["statement"]), None)
    assert g is not None and g["polarity"] == 1 and rid2 in g["evidence_review_ids"]


def test_explicit_memory_allows_single_statement(kb):
    mid, created = core.add_preference_memory(
        kb.conn, "我喜欢长曲目和慢热的后半张", kind="taste", polarity=1, basis="explicit")
    assert created is True
    mems = core.list_preference_memories(kb.conn)
    assert any(m["id"] == mid and m["basis"] == "explicit" for m in mems)
    # derive 不会把明确表达降级
    pm.derive(kb.conn)
    still = core.list_preference_memories(kb.conn)
    assert any(m["id"] == mid for m in still)


def test_inferred_memory_requires_two_evidence(kb):
    with pytest.raises(ValueError):
        core.add_preference_memory(kb.conn, "只凭一句话的偏好", kind="taste",
                                   polarity=1, basis="inferred", evidence=[1])


def test_update_dismiss_and_delete(kb):
    mid, _ = core.add_preference_memory(kb.conn, "喜欢厚重音墙", kind="taste",
                                        polarity=1, basis="explicit")
    upd = core.update_preference_memory(kb.conn, mid, statement="喜欢厚重音墙与慢速铺陈",
                                        status="dismissed")
    assert upd["statement"].endswith("铺陈") and upd["status"] == "dismissed"
    assert all(m["id"] != mid for m in core.list_preference_memories(kb.conn))
    assert any(m["id"] == mid for m in core.list_preference_memories(kb.conn,
                                                                     include_dismissed=True))
    assert core.delete_preference_memory(kb.conn, mid) is True
    assert not core.delete_preference_memory(kb.conn, mid)


def test_preference_is_corrected_when_evidence_disappears(kb):
    _, rid1 = _album(kb, "One", "A", dims={"production": 2})
    _, rid2 = _album(kb, "Two", "B", dims={"production": 2})
    pm.derive(kb.conn)
    assert core.list_preference_memories(kb.conn)
    kb.conn.execute("DELETE FROM review WHERE id=?", (rid2,))
    kb.conn.commit()
    pm.derive(kb.conn)
    active = core.list_preference_memories(kb.conn)
    assert not any("制作" in m["statement"] for m in active), "证据不足的推断偏好应自动降级"
    dismissed = core.list_preference_memories(kb.conn, include_dismissed=True)
    assert any("制作" in m["statement"] and m["status"] == "dismissed" for m in dismissed)


def test_positive_and_negative_terms_helpers(kb):
    core.add_preference_memory(kb.conn, "喜欢钢琴铺底", polarity=1, basis="explicit")
    core.add_preference_memory(kb.conn, "避开失真噪音", kind="aversion", polarity=-1,
                               basis="explicit")
    assert any("钢琴" in t for t in pm.positive_terms(kb.conn))
    assert any("失真" in t for t in pm.negative_terms(kb.conn))


def test_preference_api_roundtrip(kb, monkeypatch):
    """通过 FastAPI 路由函数检查偏好与手建专辑/别名/关系/曲目评价接口。"""
    import src.server as srv
    monkeypatch.setattr(srv, "kb", kb)
    created = srv.preference_add(srv.PreferenceIn(statement="喜欢鼓组突出的专辑",
                                                  kind="taste", polarity=1, basis="explicit"))
    mid = created["id"]
    listed = srv.preferences(include_dismissed=True, refresh=False)
    assert any(m["id"] == mid for m in listed["memories"])
    patched = srv.preference_patch(mid, srv.PreferencePatch(statement="喜欢鼓组突出、节奏复杂的专辑"))
    assert "节奏复杂" in patched["memory"]["statement"]
    assert srv.preference_delete(mid)["ok"] is True
