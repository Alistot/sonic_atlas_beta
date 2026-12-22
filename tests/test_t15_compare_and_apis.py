"""专辑对比 + 2.1 新 API（手动建档/别名/曲目评价/音乐关系）。"""
import pytest

from albumdb import store as core
from src.agent import chat_agent as chatmod
from src.agent.chat_agent import ChatAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft
from src.music import research as research_mod
from src.orchestrator import Orchestrator
from conftest import FakeProvider, cand

EMPTY_RESEARCH = {"identity": {"title": "", "artist": "", "year": None},
                  "tracks": [], "reviews": [], "backgrounds": [], "sources": [],
                  "missing": [], "cached": False}


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t15.db"))


@pytest.fixture()
def stub_research(monkeypatch):
    calls = []

    def _collect(kb_, target, focus="overview", **kw):
        calls.append({"target": target, "focus": focus, "kw": kw})
        return dict(EMPTY_RESEARCH, identity={**EMPTY_RESEARCH["identity"],
                                              "title": target.get("title"),
                                              "artist": target.get("artist"),
                                              "year": target.get("year")},
                    sources=[{"source": "musicbrainz", "retrieved_at": "2026-01-01T00:00:00"}])

    monkeypatch.setattr(research_mod, "collect", _collect)
    return calls


CATALOG = [
    cand("musicbrainz", "rg-kida", "Kid A", "Radiohead", 2000, genres=["art rock"]),
    cand("musicbrainz", "rg-ir", "In Rainbows", "Radiohead", 2007, genres=["art rock"]),
    cand("musicbrainz", "rg-lux1", "Lux", "Disappears", 2013),
    cand("musicbrainz", "rg-lux2", "LUX", "Rosalía", 2025),
]


def _add_library_album(kb, rg, title, artist, year, stars=None):
    p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": "GB", "primary_language": "eng",
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": "art rock", "votes": 5}], "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    if stars is not None:
        kb.reviews.add(aid, ReviewDraft(stars=stars, body="好", dims={"production": 2}))
    return aid


# ---------------- 解析与对比 ----------------

def test_parse_two_albums_from_quotes_and_plain_text():
    a = ChatAgent(None, None)
    assert a._parse_two_albums("对比一下《Kid A》和《In Rainbows》") == ("Kid A", "In Rainbows")
    assert a._parse_two_albums("比较 Kid A 和 In Rainbows") == ("Kid A", "In Rainbows")
    assert a._parse_two_albums("聊聊《Kid A》") is None


def test_compare_two_matched_albums(kb, fake_catalog, stub_research):
    fake_catalog(FakeProvider("musicbrainz", CATALOG))
    _add_library_album(kb, "rg-kida", "Kid A", "Radiohead", 2000, stars=4.8)
    _add_library_album(kb, "rg-ir", "In Rainbows", "Radiohead", 2007, stars=4.5)
    r = ChatAgent(kb, None).album_chat("对比一下 Radiohead 的《Kid A》和《In Rainbows》",
                                       {"compare": True}, {})
    assert "compare" in r.data
    titles = [x["title"] for x in r.data["compare"]]
    assert titles == ["Kid A", "In Rainbows"]
    assert all(x["in_library"] for x in r.data["compare"])
    assert len(stub_research) == 2
    assert all(s["target"]["title"] in ("Kid A", "In Rainbows") for s in stub_research)
    # 没有模型时也要把两张的事实并排摆出来，而不是空话
    assert "Kid A" in r.text and "In Rainbows" in r.text
    assert "4.8" in r.text and "4.5" in r.text


def test_compare_ambiguous_side_asks_then_continues(kb, fake_catalog, stub_research):
    fake_catalog(FakeProvider("musicbrainz", CATALOG))
    _add_library_album(kb, "rg-kida", "Kid A", "Radiohead", 2000)
    orch = Orchestrator(kb, None)
    r1 = orch.dispatch("对比一下《Kid A》和《Lux》", "s1")
    pending = orch.sessions["s1"]["pending"]
    assert pending and pending["kind"] == "resolver_pick" and pending["compare"] is True
    assert pending["compare_other"] == "Kid A"
    assert "1." in r1["reply"].message
    # 回序号 → 接着对比
    r2 = orch.dispatch("2", "s1")
    assert "compare" in r2["reply"].data
    titles = [x["title"] for x in r2["reply"].data["compare"]]
    assert "Kid A" in titles and "LUX" in titles
    assert orch.sessions["s1"]["pending"] is None


def test_compare_unknown_album_never_invents(kb, fake_catalog, stub_research):
    fake_catalog(FakeProvider("musicbrainz", CATALOG))
    _add_library_album(kb, "rg-kida", "Kid A", "Radiohead", 2000)
    r = ChatAgent(kb, None).album_chat("对比一下 Radiohead 的《Kid A》和《No Such Album》",
                                       {"compare": True}, {})
    assert "compare_missing" in r.data
    assert "没找到" in r.text
    assert "compare" not in r.data
    assert stub_research == []


# ---------------- 新 API ----------------

def _json(resp):
    """把接口可能返回的 JSONResponse 统一成 dict。"""
    import json
    return json.loads(resp.body)


def _srv(kb, monkeypatch):
    import src.server as srv
    monkeypatch.setattr(srv, "kb", kb)
    monkeypatch.setattr(srv, "orchestrator", Orchestrator(kb, None))
    return srv


def test_manual_album_api_then_resolver_finds_it(kb, fake_catalog, monkeypatch):
    fake_catalog()  # 目录里没有：只能靠本地建档
    srv = _srv(kb, monkeypatch)
    res = srv.album_create(srv.AlbumCreateIn(title="自制专辑", artist="无名乐队",
                                             year=2024, genres=["lo-fi"], alias="Homemade"))
    assert res["ok"] and res["created"] is True
    aid = res["album_id"]
    detail = srv.album_detail(aid)
    assert detail["album"]["title"] == "自制专辑"
    assert detail["album"]["aliases"] == ["Homemade"]

    from src.agent import identity
    seed = identity.resolve(kb, None, "聊聊同名专辑", {"album_hint": "Homemade"})
    assert seed["status"] == "matched" and seed["album_id"] == aid


def test_alias_and_track_review_apis(kb, monkeypatch):
    srv = _srv(kb, monkeypatch)
    aid = _add_library_album(kb, "rg-x", "正经标题", "某人", 2020)
    added = srv.album_alias_add(aid, srv.AliasIn(alias="小名", source="user"))
    assert added["ok"] and added["aliases"] == ["小名"]
    assert _json(srv.album_alias_add(99999, srv.AliasIn(alias="x")))["ok"] is False

    tr = srv.track_review_add(aid, srv.TrackReviewIn(track_title="第一首", body="开场就炸",
                                                    rating=4.5))
    assert tr["ok"] and len(tr["track_reviews"]) == 1
    assert tr["track_reviews"][0]["body"] == "开场就炸"
    bad = srv.track_review_add(aid, srv.TrackReviewIn(track_title=" ", body=" "))
    assert _json(bad)["ok"] is False

    detail = srv.album_detail(aid)
    assert len(detail["album"]["track_reviews"]) == 1
    assert detail["album"]["aliases"] == ["小名"]


def test_relationship_api_roundtrip(kb, monkeypatch):
    srv = _srv(kb, monkeypatch)
    rid = srv.relationship_add(srv.RelationshipIn(
        source_entity="Radiohead", target_entity="Portishead",
        relationship_type="influenced_by", source="test", confidence=0.8))
    assert rid["ok"] and rid["id"]
    got = srv.relationships(entity="radiohead")
    assert len(got["relationships"]) == 1
    row = got["relationships"][0]
    assert row["relationship_type"] == "influenced_by"
    assert row["target_entity"] == "Portishead"
    assert srv.relationships(entity="radiohead", relationship_type="member_of")["relationships"] == []
    bad = srv.relationship_add(srv.RelationshipIn(source_entity="", target_entity="x",
                                                 relationship_type="t"))
    assert _json(bad)["ok"] is False
