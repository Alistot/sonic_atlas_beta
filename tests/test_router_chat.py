"""路由与查库的两处实测坑：问 agent 自己、问库里有哪些专辑。

这两句一错，用户看到的就是「你是谁 → 想聊哪位艺人？」和
「我库里有哪些 → 只有一张，别的没有」——都是被实测截图骂过的。
"""
import pytest

from albumdb import store as core
from src.agent.chat_agent import ChatAgent
from src.agent.router import rule_intent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft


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
    k = KnowledgeBase(str(tmp_path / "rc.db"))
    for i, (t, g, y, ar) in enumerate([
            ("Loveless", "shoegaze", 1991, "MBV"),
            ("Kid A", "electronic", 2000, "Radiohead"),
            ("Kind of Blue", "jazz", 1959, "Miles Davis")]):
        aid = make_album(k, f"rg{i}", t, g, y, ar)
        k.reviews.add(aid, ReviewDraft(stars=4 + i / 10, body=f"{t} 听感记录"))
    return k


@pytest.mark.parametrize("text", [
    "你是谁", "你能干什么？", "你先自我介绍一下", "你会什么", "介绍一下你自己"])
def test_self_question_routes_to_smalltalk(text):
    r = rule_intent(text)
    assert r["intent"] == "smalltalk", f"{text} 被路由成 {r['intent']}"


def test_artist_question_still_routes_to_artist_chat():
    assert rule_intent("介绍一下 the smiths 这个乐队还有他的主唱")["intent"] == "artist_chat"


def test_list_library_shows_every_album(kb):
    """清点类问法必须把整库列出来，而不是全文检索命中一条就宣布"没有别的"。"""
    ca = ChatAgent(kb, None)
    r = ca.library_query("我的库里有哪些专辑？")
    assert r.data["rows"], "应当返回全部专辑"
    assert len(r.data["rows"]) == 3
    for t in ("Loveless", "Kid A", "Kind of Blue"):
        assert t in r.text
    assert "3 张" in r.text


def test_star_filter_is_not_a_listing(kb):
    """带结构化条件时仍走检索，不能被清点分支吞掉。"""
    ca = ChatAgent(kb, None)
    r = ca.library_query("我给过 4 星以上的有哪些")
    assert "3 张专辑" not in r.text
