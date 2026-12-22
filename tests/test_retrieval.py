"""检索与打分：中文全文召回、流派过滤、打分单调性与惩罚项。"""
import pytest

from albumdb import store as core
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft
from src.knowledge_base.retrieval.review_search import search_reviews


def make_album(kb, rg, title, genre, year=2000, artist="A"):
    p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": "GB", "primary_language": "eng",
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": genre, "votes": 5}], "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    return aid


@pytest.fixture()
def kb(tmp_path):
    k = KnowledgeBase(str(tmp_path / "r.db"))
    a1 = make_album(k, "rg1", "Loveless", "shoegaze", 1991, "MBV")
    a2 = make_album(k, "rg2", "Kid A", "electronic", 2000, "Radiohead")
    k.reviews.add(a1, ReviewDraft(stars=5, body="像把整块噪音拧成一块糖含着，深夜戴耳机"))
    k.reviews.add(a2, ReviewDraft(stars=4, body="前四首是神，后半张像在雾里走"))
    return k


def test_chinese_fulltext(kb):
    rows = search_reviews(kb.conn, "噪音")
    assert rows and rows[0]["title"] == "Loveless"


def test_fulltext_multichar(kb):
    rows = search_reviews(kb.conn, "后半张")
    assert [r["title"] for r in rows] == ["Kid A"]


def test_genre_filter(kb):
    rows = search_reviews(kb.conn, "", genre="shoegaze")
    assert len(rows) == 1 and rows[0]["title"] == "Loveless"


def test_star_filter(kb):
    rows = search_reviews(kb.conn, "", star_min=4.5)
    assert len(rows) == 1 and rows[0]["title"] == "Loveless"


def test_empty_query_does_not_crash(kb):
    assert isinstance(search_reviews(kb.conn, ""), list)


def test_rag_retrieve_returns_citations(kb):
    items = kb.retriever.retrieve("噪音 深夜")
    assert items and all(i["citation"].startswith("review#") for i in items)
