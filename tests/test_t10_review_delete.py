"""评价管理的删除语义：删当前回退、删中段缝合、删唯一变未评、备份可追溯。"""
import json

import pytest

from albumdb import store as core
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft


def _payload(title="Delete Test", artist="Tester"):
    return {
        "mb_rg_id": "rg-del-1", "title": title, "title_norm": core.norm_title(title),
        "primary_type": "Album", "secondary_types": [], "first_release_date": "2020-01-01",
        "date_precision": 0, "release_year": 2020, "artist_display": artist,
        "artists": [{"mb_artist_id": "ar-del", "name": artist}],
        "genres": [{"name": "art pop", "votes": 3}], "metadata_completeness": 80,
    }


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t.db"))


def test_delete_latest_review_restores_previous(kb, tmp_path):
    aid, _ = core.upsert_album(kb.conn, _payload())
    r1, _ = kb.reviews.add(aid, ReviewDraft(stars=4.0, body="第一版：不错"))
    r2, _ = kb.reviews.add(aid, ReviewDraft(stars=3.2, body="改口：后半张塌"), supersede=True)

    res = core.delete_review(kb.conn, r2, backup_dir=tmp_path / "deleted")
    assert res["album_id"] == aid and res["new_effective_id"] == r1
    eff = kb.reviews.effective(aid)
    assert eff["rating"] == 4.0 and eff["body"] == "第一版：不错"
    assert kb.conn.execute("SELECT COUNT(*) FROM review WHERE album_id=?", (aid,)).fetchone()[0] == 1
    # 全文索引同步清掉，不会再搜到已删版本
    assert kb.conn.execute("SELECT COUNT(*) FROM review_fts WHERE rowid=?", (r2,)).fetchone()[0] == 0
    backup = json.loads((tmp_path / "deleted" / res["backup"].split("/")[-1]).read_text(encoding="utf-8"))
    assert backup["review"]["id"] == r2 and backup["review"]["rating"] == 3.2


def test_delete_middle_review_reconnects_chain(kb, tmp_path):
    aid, _ = core.upsert_album(kb.conn, _payload())
    r1, _ = kb.reviews.add(aid, ReviewDraft(stars=4.0, body="v1"))
    r2, _ = kb.reviews.add(aid, ReviewDraft(stars=3.5, body="v2"), supersede=True)
    r3, _ = kb.reviews.add(aid, ReviewDraft(stars=4.6, body="v3"), supersede=True)

    res = core.delete_review(kb.conn, r2, backup_dir=tmp_path / "deleted")
    assert res["new_effective_id"] == r3
    row3 = kb.conn.execute("SELECT supersedes_id FROM review WHERE id=?", (r3,)).fetchone()
    assert row3["supersedes_id"] == r1          # 中段删掉后，v3 直接接 v1
    assert kb.reviews.effective(aid)["rating"] == 4.6
    assert kb.conn.execute("SELECT COUNT(*) FROM review WHERE album_id=?", (aid,)).fetchone()[0] == 2


def test_delete_only_review_leaves_album_unrated(kb, tmp_path):
    aid, _ = core.upsert_album(kb.conn, _payload())
    r1, _ = kb.reviews.add(aid, ReviewDraft(stars=4.3, body="唯一一条"))
    res = core.delete_review(kb.conn, r1, backup_dir=tmp_path / "deleted")

    assert res["new_effective_id"] is None
    assert kb.reviews.effective(aid) is None
    assert kb.conn.execute("SELECT COUNT(*) FROM album WHERE id=?", (aid,)).fetchone()[0] == 1
    prof = core.album_profile(kb.conn, aid)
    assert prof["stars"] is None and prof["reviews"] == []
    # 专辑本身还在，只是回到未评分
    assert core.stats(kb.conn)["albums"] == 1


def test_profile_marks_effective_version(kb):
    aid, _ = core.upsert_album(kb.conn, _payload())
    r1, _ = kb.reviews.add(aid, ReviewDraft(stars=4.0, body="v1"))
    r2, _ = kb.reviews.add(aid, ReviewDraft(stars=4.4, body="v2"), supersede=True)
    prof = core.album_profile(kb.conn, aid)
    flags = {r["review_id"]: r["is_effective"] for r in prof["reviews"]}
    assert flags == {r1: False, r2: True}


def test_delete_missing_review_raises(kb, tmp_path):
    with pytest.raises(ValueError):
        core.delete_review(kb.conn, 9999, backup_dir=tmp_path / "deleted")
