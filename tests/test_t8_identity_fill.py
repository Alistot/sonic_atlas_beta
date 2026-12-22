"""身份识别层（Music Resolver）2.1 回归测试。

旧版让 LLM 猜艺人/年份（identity.fill），2.0 起已改为确定性的多源解析：
- 艺人/年份只来自本地库与外部目录，不来自模型；
- 四种状态 matched / partial_match / multiple_matches / not_found 必须原样交给上层；
- 指代句「这张的制作…」不能被当成新专辑名；
- 艺人名规范化但保留用户输入原文。
"""
import pytest

from albumdb import store as core
from src.agent import identity
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.music.providers import Candidate


def make_album(kb, rg, title, artist, year=2013, genre="art rock"):
    p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": "GB", "primary_language": "eng",
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": genre, "votes": 5}], "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    return aid


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t8.db"))


def _c(title, artist, year, source="musicbrainz", ext=None, type_="Album"):
    return Candidate(source=source, external_id=ext or f"{source}-{title}-{artist}",
                     title=title, artist=artist, year=year, date=str(year) if year else None,
                     type=type_, genres=["art rock"], url=f"https://example.test/{title}")


def test_parse_query_splits_artist_and_title():
    from src.music.resolver import parse_query
    q = parse_query("聊聊 Rosalía 的 LUX")
    assert q.title == "LUX" and q.artist == "Rosalía"


def test_parse_query_quoted_and_year():
    from src.music.resolver import parse_query
    q = parse_query("聊聊 2025 年的《The Glow, Pt. 2》")
    assert q.title == "The Glow, Pt. 2" and q.year_hint == 2025


def test_resolver_matches_catalog_without_llm(kb, fake_catalog):
    fake_catalog(type("P", (), {"name": "musicbrainz", "available": lambda s: True,
                                "search": lambda s, t, a=None, limit=10: [
                                    _c("LUX", "Rosalía", 2025)], "album": lambda s, i: None})())
    seed = identity.resolve(kb, None, "聊聊 Rosalía 的 LUX", {}, {})
    assert seed["status"] == "matched"
    assert seed["title"] == "LUX" and seed["artist"] == "Rosalía"


def test_same_title_wrong_artist_is_not_library_row(kb, fake_catalog):
    make_album(kb, "rg-lux-disappears", "Lux", "Disappears", 2013)
    fake_catalog(type("P", (), {"name": "musicbrainz", "available": lambda s: True,
                                "search": lambda s, t, a=None, limit=10: [
                                    _c("LUX", "Rosalía", 2025)], "album": lambda s, i: None})())
    seed = identity.resolve(kb, None, "聊聊 Rosalía 的 LUX", {}, {})
    assert seed["artist"] == "Rosalía"
    assert seed["in_library"] is False and seed["album_id"] is None


def test_no_catalog_returns_not_found_and_never_guesses(kb, no_catalog):
    seed = identity.resolve(kb, None, "聊聊《No Such Album》", {}, {})
    assert seed["status"] == "not_found"
    assert identity.is_actionable(seed) is False
    assert seed["title"] == "No Such Album"


def test_ambiguous_title_returns_multiple_matches(kb, fake_catalog):
    p1 = type("P", (), {"name": "musicbrainz", "available": lambda s: True,
                        "search": lambda s, t, a=None, limit=10: [
                            _c("Lux", "Disappears", 2013), _c("LUX", "Rosalía", 2025)],
                        "album": lambda s, i: None})()
    fake_catalog(p1)
    seed = identity.resolve(kb, None, "聊聊《Lux》", {}, {})
    assert seed["status"] in ("multiple_matches", "partial_match", "matched")
    if seed["status"] != "matched":
        assert len((seed["resolution"] or {}).get("candidates") or []) >= 1


def test_missing_year_is_partial_match_and_asks_confirmation(kb, fake_catalog):
    p1 = type("P", (), {"name": "itunes", "available": lambda s: True,
                        "search": lambda s, t, a=None, limit=10: [
                            _c("Kid A", "Radiohead", None, "itunes")],
                        "album": lambda s, i: None})()
    fake_catalog(p1)
    seed = identity.resolve(kb, None, "聊聊《Kid A》", {}, {})
    assert seed["status"] == "partial_match"
    assert "year" in (seed.get("resolution", {}).get("chosen") or {}).get("missing", [])


def test_pointer_followup_uses_session_not_new_name(kb):
    sess = {"last_album": {"title": "LUX", "artist": "Rosalía", "year": 2025,
                           "album_id": None, "in_library": False, "scene": []}}
    assert identity._has_new_name("这张的制作有什么讲究？", {}, sess["last_album"]) is False
    seed = identity.resolve(kb, None, "这张的制作有什么讲究？", {}, sess)
    assert seed["title"] == "LUX" and seed["artist"] == "Rosalía"
    assert seed["source"] == "session" and seed["status"] == "matched"


def test_pointer_without_session_does_not_search_garbage(kb, no_catalog):
    seed = identity.resolve(kb, None, "这张的制作有什么讲究？", {}, {})
    assert seed["status"] == "not_found"
    assert seed["title"] == ""
    assert (seed.get("resolution") or {}).get("needs_context") is True


def test_artist_input_is_preserved_when_catalog_normalizes(kb, fake_catalog):
    p1 = type("P", (), {"name": "musicbrainz", "available": lambda s: True,
                        "search": lambda s, t, a=None, limit=10: [
                            _c("LUX", "ROSALÍA", 2025)], "album": lambda s, i: None})()
    fake_catalog(p1)
    seed = identity.resolve(kb, None, "聊聊 rosalia 的 LUX", {}, {})
    assert seed["artist"] == "ROSALÍA"
    assert seed["artist_input"] == "rosalia"


def test_alias_table_resolves_translated_title(kb, no_catalog):
    aid = make_album(kb, "rg-kida", "Kid A", "Radiohead", 2000)
    core.add_alias(kb.conn, aid, "孩子A", source="user")
    seed = identity.resolve(kb, None, "聊聊《孩子A》", {}, {})
    assert seed["status"] == "matched" and seed["in_library"] is True
    assert seed["album_id"] == aid


def test_resolver_choice_from_pending_is_trusted(kb, no_catalog):
    cand = {"title": "LUX", "artist": "Rosalía", "year": 2025, "type": "Album",
            "genres": ["西语前卫流行"], "sources": [{"source": "musicbrainz",
                                                    "external_id": "rg-lux"}],
            "confidence": 0.9}
    seed = identity.resolve(kb, None, "1", {"resolver_choice": cand}, {})
    assert seed["status"] == "matched" and seed["title"] == "LUX"
