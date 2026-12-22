"""测试3.0 暴露的几处：评分精度、指代追问、脏候选、英文推荐词、疑问词别当艺人。

每一条都对应一句真实用户原话，防止"修好又被改回去"。
"""
import pytest

from src.agent.chat_agent import ChatAgent
from src.agent.recommend_agent import RecommendAgent
from src.agent.router import rule_intent
from src.knowledge_base.extraction import signals
from src.knowledge_base.extraction.review_extractor import guess_title_hints
from src.knowledge_base.models.preference import Candidate


# ---------- 1. 评分精度：用户说 3.9 就必须是 3.9 ----------

@pytest.mark.parametrize("text, want", [
    ("我给834.194评分3.9，我觉得它很有夏日的感觉", 3.9),
    ("给它打 4.2", 4.2),
    ("听了《Loveless》，4.5 分", 4.5),
    ("我给它 8.5 分", 4.3),
])
def test_stars_keep_one_decimal(text, want):
    stars, _ = signals.parse_stars(text)
    assert stars == want


def test_digit_title_is_not_a_score():
    """专辑名叫 834.194 时，别把它当成分数，也别漏掉这个标题。"""
    text = "我给834.194评分3.9"
    assert guess_title_hints(text)[0] == "834.194"
    stars, _ = signals.parse_stars(text)
    assert stars == 3.9


# ---------- 2. 指代追问不能跑到艺人分支 ----------

@pytest.mark.parametrize("text", ["这张的制作有什么讲究？", "那它的概念是什么", "这张专辑的歌词呢"])
def test_pointer_question_routes_to_album_chat(text):
    assert rule_intent(text)["intent"] == "album_chat"


def test_star_review_with_conjunction_stays_ingest():
    """「还有种迷幻感」里的"还有"不是问句，别把一次打分降级成查库。"""
    text = "我给834.194评分3.9，有些单曲还有种迷幻感，很喜欢，歌词也很好。"
    assert rule_intent(text)["intent"] == "ingest"


@pytest.mark.parametrize("text, want", [
    ("有没有类似的专辑推荐？", ""),
    ("推荐点类似 Bob Dylan 的", "Bob Dylan"),
    ("推荐点像 张悬 那样的", "张悬"),
    ("来点像 Radiohead 这种的", "Radiohead"),
])
def test_artist_slot_rejects_placeholder(text, want):
    assert rule_intent(text)["artist_hint"] == want


# ---------- 3. 脏候选 ----------

@pytest.mark.parametrize("row", [
    {"title": "GODIEGO GREAT BEST VOL. 2", "artist": "GODIEGO", "first_release_date": "1994"},
    {"title": "Roses", "artist": "Various Artists", "first_release_date": "2006"},
    {"title": "COVER PARADE", "artist": "MUCC", "first_release_date": "2006"},
    {"title": "Show", "artist": "X", "first_release_date": "2001",
     "secondary_types": ["Live"]},
    {"title": "No Date", "artist": "X", "first_release_date": ""},
])
def test_junk_release_filtered(row):
    assert RecommendAgent._junk_release(row) is True


def test_real_album_passes_filter():
    assert RecommendAgent._junk_release(
        {"title": "アダプト", "artist": "サカナクション", "first_release_date": "2022-05-25"}) is False


# ---------- 4. 推荐词必须是中文 ----------

def test_rule_intro_never_dumps_english():
    c = Candidate(title="Brighter", artist="Dont Look Back", year=2006,
                  genres=["post-rock"], source="mb")
    intro = RecommendAgent._rule_intro(
        c, "[tavily] The sources indicate that there are two albums titled Don't Look Back.")
    assert intro.startswith("Dont Look Back")
    assert "The sources" not in intro


def test_zh_only_rejects_english():
    assert RecommendAgent._zh_only("The sources indicate that there are two albums.") == ""
    assert RecommendAgent._zh_only("2007 年器乐后摇，重型长曲与噪音铺陈。") != ""


# ---------- 5. 追问时不拿疑问词去搜艺人 ----------

@pytest.mark.parametrize("hint, ok", [
    ("制作有什么讲究", False),
    ("这张", False),
    ("The Smiths", True),
    ("834.194", True),
])
def test_looks_like_name(hint, ok):
    assert ChatAgent._looks_like_name(hint) is ok
