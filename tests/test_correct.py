"""更正 Agent 的定位优先级与改口语义 —— 删错专辑是不可逆事故，必须钉死。"""
import pytest

from albumdb import store as core
from src.agent.correct_agent import CorrectAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft


def payload(rg, title, artist="某艺人"):
    return {
        "mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
        "primary_type": "Album", "secondary_types": [], "first_release_date": "1999-05-01",
        "date_precision": 0, "release_year": 1999, "primary_country": "GB",
        "country_source": "artist", "artist_country": "GB", "countries": ["GB"],
        "primary_language": "eng", "language_confidence": "high", "disambiguation": None,
        "artist_display": artist, "artists": [{"mb_artist_id": "ar-" + rg, "name": artist}],
        "genres": [{"name": "rock", "votes": 5}],
        "rating": None,
        "editions": [{"mb_release_id": "rel-" + rg, "country_codes": ["GB"],
                      "release_date": "1999-05-01", "date_precision": 0,
                      "status": "Official", "is_primary": 1}],
        "metadata_completeness": 80, "payload_hash": "h-" + rg, "fetched_at": "2026-01-01T00:00:00",
    }


@pytest.fixture()
def kb(tmp_path):
    kb = KnowledgeBase(str(tmp_path / "t.db"))
    a, _ = core.upsert_album(kb.conn, payload("rg-1", "The Queen Is Dead", "The Smiths"))
    b, _ = core.upsert_album(kb.conn, payload("rg-2", "范特西", "周杰倫"))
    kb.reviews.add(a, ReviewDraft(body="主唱声音迷人，整体性好", stars=3.8, complaint="段落重复"))
    kb.reviews.add(b, ReviewDraft(body="编曲聪明，但太满", stars=4.5))
    return kb, a, b


def test_explicit_name_beats_context_pointer(kb):
    """「删掉范特西这张专辑」带"这张"——若先看指代词，会删掉上一张（实测踩过）。"""
    k, a, b = kb
    ca = CorrectAgent(k, None)
    dflt = {"album_hint": "", "action": "delete_album", "query": ""}
    aid, prof = ca._locate("删掉范特西这张专辑", dflt, {"last_album_id": a}, [])
    assert prof["title"] == "范特西", "显式专辑名必须压过上一张"
    assert aid == b


def test_context_used_when_no_name(kb):
    k, a, b = kb
    ca = CorrectAgent(k, None)
    aid, prof = ca._locate("刚才那张改成 4 星", {"album_hint": ""}, {"last_album_id": a}, [])
    assert aid == a and prof["title"] == "The Queen Is Dead"


def test_amend_keeps_body_and_chains_versions(kb):
    k, a, b = kb
    ca = CorrectAgent(k, None)
    before = k.reviews.effective(a)
    r = ca.run("把 The Queen Is Dead 的评分改成 4.2", {"action": "amend"}, {"last_album_id": a})
    after = k.reviews.effective(a)
    assert after["rating"] == 4.2
    assert after["body"] == before["body"], "只改分不该丢原话"
    assert after["supersedes_id"] == before["id"], "必须串成版本链，不覆盖历史"
    assert "4.2" in r.text


def test_negation_clears_complaint_and_flips_dim(kb):
    k, a, b = kb
    ca = CorrectAgent(k, None)
    ca.run("更正评价：段落重复不是嫌弃点，而是整体性的体现", {"action": "amend"},
           {"last_album_id": a})
    eff = k.reviews.effective(a)
    assert eff["complaint_quote"] is None
    dims = {r["dim"]: r["polarity"] for r in k.conn.execute(
        "SELECT dim, polarity FROM review_insight WHERE review_id=?", (eff["id"],))}
    assert dims.get("coherence", 0) > 0, "被否定的嫌弃点应翻成正向"


def test_delete_requires_confirmation_then_backs_up(kb):
    k, a, b = kb
    ca = CorrectAgent(k, None)
    sess = {}
    first = ca.run("删掉范特西这张专辑", {"action": "delete_album"}, sess)
    assert first.data["pending"]["kind"] == "confirm_delete"
    assert k.conn.execute("SELECT COUNT(*) FROM album WHERE id=?", (b,)).fetchone()[0] == 1
    sess["confirm_delete"] = b
    second = ca.run("确认删除", {"action": "delete_album"}, sess)
    assert k.conn.execute("SELECT COUNT(*) FROM album WHERE id=?", (b,)).fetchone()[0] == 0
    backup = second.data["backup"]
    import os
    assert os.path.exists(backup), "删除必须留下可还原的备份"

    # 还原回来，证明备份可用（不是只写了个文件名）
    new_id = core.restore_album(k.conn, backup)
    assert k.conn.execute("SELECT title FROM album WHERE id=?", (new_id,)).fetchone()[0] == "范特西"
    assert k.conn.execute("SELECT COUNT(*) FROM review WHERE album_id=?",
                          (new_id,)).fetchone()[0] == 1
