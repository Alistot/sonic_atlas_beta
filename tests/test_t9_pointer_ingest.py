"""上下文切换：聊完一张专辑后，紧接着「给这张打分」必须接上上一张，而不是把
「这张」当成专辑名去 MusicBrainz 搜。

对应一次真实事故：用户先「聊一聊 BCNR 的 Forever Howlong」，下一句
「我给这张专辑打 3.9 分」，agent 回「没找到『我给这张专辑打3.9分』这张专辑」。
根因是 ingest 分支没接会话，IngestAgent.resolve 只会拿「这张」当标题线索。
"""
import pytest

from albumdb import store as core
from src.agent.ingest_agent import IngestAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft


def make_album(kb, rg, title, artist, genre="art rock", year=2025):
    p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": "GB", "primary_language": "eng",
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": genre, "votes": 5}], "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    return aid


@pytest.fixture()
def kb(tmp_path):
    k = KnowledgeBase(str(tmp_path / "ptr.db"))
    return k


def test_pointer_scores_library_album_without_mb(kb, monkeypatch, no_catalog):
    """库内专辑：聊完接「这张」，直接命中本地库，一次 MB 都不能碰。"""
    aid = make_album(kb, "rg-fh", "Forever Howlong", "Black Country, New Road")
    # 上一轮聊过这张（facts 结构），但库里其实已有——由 find_in_library 命中
    called = []
    monkeypatch.setattr(kb.music, "search_mb",
                        lambda *a, **k: called.append(1) or [])
    sess = {"last_album": {"title": "Forever Howlong",
                           "artist": "Black Country, New Road",
                           "year": 2025, "album_id": aid, "in_library": True}}
    r = IngestAgent(kb, None).run("我给这张专辑打3.9分", {}, None, sess)
    assert not called, "库内已有这张，不能再去抓 MusicBrainz"
    eff = kb.reviews.effective(aid)
    assert eff is not None and eff["rating"] == 3.9
    assert "Forever Howlong" in r.text


def test_pointer_uses_session_when_library_missing(kb, monkeypatch, fake_catalog):
    """库外专辑：聊完接「这张打分」，用 title+artist 经 Resolver 精确抓，抓到就录入并记分。"""
    from conftest import FakeProvider, cand
    from src.music.providers import Candidate

    seen = {}

    class SpyProvider(FakeProvider):
        def search(self, title, artist=None, limit=10):
            seen.update(title=title, artist=artist)
            return super().search(title, artist, limit)

    mb_cand = cand("musicbrainz", "rg-fh-mb", "Forever Howlong",
                   "Black Country, New Road", 2025, genres=["art rock"])
    fake_catalog(SpyProvider("musicbrainz", [mb_cand]))

    import src.agent.tools as tools

    def fake_ingest(kb, rgid, max_releases=3):
        p = {"mb_rg_id": rgid, "title": "Forever Howlong",
             "title_norm": core.norm_title("Forever Howlong"),
             "primary_type": "Album", "secondary_types": [], "release_year": 2025,
             "primary_country": "GB", "primary_language": "eng",
             "artist_display": "Black Country, New Road",
             "artists": [{"name": "Black Country, New Road"}],
             "genres": [{"name": "art rock", "votes": 5}], "rating": None,
             "editions": []}
        from src.knowledge_base.models.music import AlbumDraft
        d = AlbumDraft(**p)
        aid, created = core.upsert_album(kb.conn, p)
        return d, aid, created

    monkeypatch.setattr(tools, "tool_album_ingest", fake_ingest)

    sess = {"last_album": {"title": "Forever Howlong",
                           "artist": "Black Country, New Road",
                           "year": 2025, "album_id": None, "in_library": False}}
    r = IngestAgent(kb, None).run("我给这张专辑打3.9分", {}, None, sess)
    assert seen.get("artist") == "Black Country, New Road", \
        "接续打分时必须带上上一张的艺人名去核对，否则同名撞车"
    rows = kb.conn.execute(
        "SELECT a.id, a.title FROM album a WHERE a.title='Forever Howlong'").fetchall()
    assert rows, "这张库外专辑应被录入"
    eff = kb.reviews.effective(rows[0]["id"])
    assert eff is not None and eff["rating"] == 3.9


def test_pointer_without_context_does_not_search_garbage(kb, monkeypatch, no_catalog):
    """没有上下文时，「这张」不能拿去当标题搜；应直接问清是哪张。"""
    called = []
    monkeypatch.setattr(kb.music, "search_mb",
                        lambda *a, **k: called.append(a) or [])
    r = IngestAgent(kb, None).run("我给这张专辑打3.9分", {}, None, {})
    assert not called, "没有上一张，不该把「这张」当标题去搜"
    # 无法定位时给出引导，而不是报出「没找到《这张》」
    assert "这张" not in (r.text or "").split("「")[0] or "没找到" in r.text


def test_explicit_title_beats_pointer(kb, monkeypatch, no_catalog):
    """「我给《Kid A》打4分」里带书名号标题，不能因为句子里有别的指代就乱接。"""
    aid = make_album(kb, "rg-kida", "Kid A", "Radiohead")
    sess = {"last_album": {"title": "Forever Howlong",
                           "artist": "Black Country, New Road",
                           "album_id": None, "in_library": False}}
    called = []
    monkeypatch.setattr(kb.music, "search_mb",
                        lambda *a, **k: called.append(1) or [])
    r = IngestAgent(kb, None).run("我给《Kid A》打4分", {}, None, sess)
    eff = kb.reviews.effective(aid)
    assert eff is not None and eff["rating"] == 4.0, "书名号标题必须压过上一张"
