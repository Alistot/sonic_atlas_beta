"""Phase 4 / G17 回归：identity 会话兜底收窄。

事故背景（架构审计）：`len(t) <= 12` 即沿用 last_album——不含指代词、
无书名号的**裸短标题**（如 "LUX"）会被误判为对上一张的追问，发生错误沿用。

修复语义：短句沿用之前，先查库里是否有同标题专辑或别名——
命中 → 是新专辑请求，走 resolver；未命中 → 保留旧行为（沿用上一张），
不破坏既有会话连续性（test_t8/test_t9/test_t12 钉住的行为）。
"""
import pytest

from albumdb import store as core
from src.agent import identity


def make_album(kb, rg, title, artist, genre="rock", year=2020):
    p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": "GB", "primary_language": "eng",
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": genre, "votes": 5}], "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    return aid


@pytest.fixture()
def kb(tmp_path):
    from src.knowledge_base.knowledge_base import KnowledgeBase
    k = KnowledgeBase(str(tmp_path / "g17.db"))
    make_album(k, "rg-lux", "LUX", "Rosalía")
    make_album(k, "rg-old", "上一张的专辑", "别人")
    return k


def _sess_with_last():
    return {"last_album": {"title": "上一张的专辑", "artist": "别人",
                           "album_id": None, "status": "matched"}}


def test_bare_short_title_resolves_to_library_album_not_last(kb):
    """裸短标题 "LUX" 是新专辑请求，不得沿用会话里的上一张。"""
    seed = identity.resolve(kb, None, "LUX", {}, _sess_with_last())
    assert seed["title"] == "LUX", f"裸短标题被错误沿用为上一张: {seed.get('title')}"
    assert identity.status_of(seed) == "matched"


def test_bare_short_title_with_pointer_still_reuses_last(kb):
    """指代词的语义优先级高于库命中：'这张 LUX' 仍指上一张（不回退该行为）。"""
    seed = identity.resolve(kb, None, "这张", {}, _sess_with_last())
    assert seed["title"] == "上一张的专辑"


def test_unknown_short_text_still_reuses_last(kb):
    """库里没有的短句（如"怎么样"类）保留旧行为：沿用上一张。"""
    seed = identity.resolve(kb, None, "还行吗", {}, _sess_with_last())
    assert seed["title"] == "上一张的专辑"


def test_alias_hit_also_routes_to_resolver(kb):
    core.add_alias(kb.conn, make_album(kb, "rg-x", "Long Title Here", "X"), "短名")
    seed = identity.resolve(kb, None, "短名", {}, _sess_with_last())
    assert seed["title"] == "Long Title Here", "别名命中的短输入应走 resolver"
