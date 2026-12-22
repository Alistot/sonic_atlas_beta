"""聊专辑的回答形状（2.1）：按话题对话，不套固定八步 / 五段 / 强制提问 / 强制扩写。

守住的底线：
1. 后台自述与套话整句删掉（_scrub）；
2. 资料卡与最近对话真的进了 prompt；没有材料就是（无），不喂"没取到"；
3. 回答不再有固定计划列表、不再强制五段、不再强制结尾提问、不再写后自查；
4. 话题从自然语言判断（总览 / 制作 / 叙事 / 曲目 / 背景 / 追问）。
"""
import pytest

from src.agent import chat_agent as chatmod
from src.agent.chat_agent import ChatAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.music import research as research_mod
from src.music.providers import Candidate

BAD_TAIL = (
    "——但那条页面是 Approaching Mountains 的同名作，和你说的这张对不上号，"
    "我不敢把它当成这张的评语，分数也没取到。"
    "所以下面全是我凭自己的耳朵和听这类音乐的经验在说，不是引用。"
    "库里没有能跟这张直接对上的唱片，所以我不拿你的口味去套。"
)


class FakeLLM:
    available = True

    def __init__(self, chat_text="", chat_reply=None):
        self.chat_text = chat_text
        self.chat_reply = chat_reply
        self.seen: list[str] = []
        self.systems: list[str] = []

    def json(self, system, user, **kw):
        self.seen.append(user)
        return {}

    def chat(self, messages, **kw):
        self.systems.append(messages[0]["content"])
        self.seen.append("\n".join(m["content"] for m in messages))
        return self.chat_reply if self.chat_reply is not None else self.chat_text


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t5.db"))


LUX = {"title": "LUX", "artist": "Rosalía", "year": 2025,
       "scene": ["西语前卫流行", "实验流行"], "confidence": 0.9,
       "status": "matched", "in_library": False, "album_id": None,
       "sources": [{"source": "musicbrainz", "external_id": "rg-lux",
                    "url": "https://musicbrainz.org/release-group/rg-lux"}]}

GOOD = ("《LUX》是 Rosalía 2025 年的专辑。\n\n"
        "这是她把弗拉门戈的唱腔搬进教堂空间的一张，弦乐、合唱和合成器长音铺底，"
        "鼓基本退到后面，留出大片混响。\n\n"
        "你听下来更吃这种被包住的人声，还是她突然裸出来只剩一条干声的那几段？")

RESEARCH = {
    "identity": {"title": "LUX", "artist": "Rosalía", "year": 2025, "type": "Album",
                 "genres": ["西语前卫流行"], "label": "Columbia", "sources": ["musicbrainz", "itunes"]},
    "tracks": [{"disc": 1, "position": 1, "title": "LUX", "duration_ms": 200000}],
    "tracklist": "", "sources": [{"title": "Pitchfork",
                                  "url": "https://pitchfork.com/reviews/albums/rosalia-lux/"}],
    "reviews": [{"source": "Pitchfork", "source_url": "https://pitchfork.com/reviews/albums/rosalia-lux/",
                 "content": "LUX 把弗拉门戈的声腔放进管弦乐与电子纹理里。",
                 "payload": {"score": "8.6", "bnm": True}}],
    "backgrounds": [], "missing": [], "cached": False,
}


@pytest.fixture()
def fake_research(monkeypatch):
    calls: list[dict] = []

    def _collect(kb, target, focus="overview", **kw):
        calls.append({"target": target, "focus": focus, **kw})
        return RESEARCH

    monkeypatch.setattr(research_mod, "collect", _collect)
    return calls


@pytest.fixture()
def fake_identity(monkeypatch):
    def _resolve(kb, llm, text, slots=None, sess=None, **kw):
        return dict(LUX)

    monkeypatch.setattr(chatmod.identity, "resolve", _resolve)
    return _resolve


# ---------- 1. 自述式废话整句删掉 ----------

def test_scrub_removes_meta_disclaimer():
    text = GOOD + "\n\n" + BAD_TAIL
    out = ChatAgent._scrub(text)
    for bad in ("没取到", "对不上号", "同名作", "不是引用", "凭我自己的耳朵", "不拿你的口味"):
        assert bad not in out
    assert "《LUX》是 Rosalía" in out
    assert out.rstrip().endswith("？")


def test_scrub_removes_from_read_pattern():
    text = "《Kid A》，Radiohead，2000。\n\n从这张的留白里能读到一种冷。\n\n你更在意鼓还是人声？"
    out = ChatAgent._scrub(text)
    assert "能读到" not in out
    assert "《Kid A》" in out and "你更在意鼓还是人声？" in out


def test_scrub_does_not_cap_paragraphs():
    """2.1 不再强制五段：长回答不被人为截断。"""
    text = "\n\n".join([f"第{i}段。" for i in range(1, 8)])
    assert len(ChatAgent._scrub(text).split("\n\n")) == 7


# ---------- 2. 资料卡与对话历史进 prompt ----------

def test_common_block_empty_is_blank_marker():
    assert ChatAgent._common_block({}) == "（无）"


def test_research_block_lists_sources_and_tracklist():
    block = ChatAgent._research_block(RESEARCH)
    assert "Pitchfork" in block and "https://pitchfork.com" in block
    assert "8.6" in block and "LUX" in block and "曲目表" in block
    assert "（无）" == ChatAgent._research_block({"reviews": [], "tracks": [], "identity": {}})


def test_compose_payload_has_research_and_recent_dialogue(kb, fake_research):
    llm = FakeLLM(chat_text=GOOD)
    ca = ChatAgent(kb, llm)
    sess = {"recent": [{"role": "user", "content": "我刚听了 LUX，鼓很特别"},
                       {"role": "assistant", "content": "那我们先从鼓聊起。"}]}
    ca._compose_llm("它的制作有什么讲究？", LUX, {"same_artist": [], "same_scene": [],
                                                  "same_era": []}, RESEARCH, None,
                    topic="production", sess=sess)
    payload = llm.seen[-1]
    assert "【资料卡】" in payload and "Pitchfork" in payload and "8.6" in payload
    assert "【最近对话】" in payload and "鼓很特别" in payload
    assert "【这轮话题】" in payload and "制作" in payload
    assert "没取到" not in payload and "对不上号" not in payload
    assert "八步" not in payload and "第 1 段" not in payload


def test_empty_research_is_blank_marker_in_prompt(kb):
    llm = FakeLLM(chat_text="这张是西语前卫流行。")
    ca = ChatAgent(kb, llm)
    empty = {"identity": {"title": "LUX"}, "tracks": [], "reviews": [], "backgrounds": [],
             "sources": [], "missing": ["reviews"]}
    ca._compose_llm("聊聊 Rosalía 的 LUX", LUX, {"same_artist": [], "same_scene": [],
                                                  "same_era": []}, empty, None,
                    topic="overview", sess={})
    payload = llm.seen[-1]
    assert "【资料卡】\n身份：《LUX》" in payload
    assert "【最近对话】\n（无）" in payload
    assert "没取到" not in payload


# ---------- 3. 话题判断 ----------

@pytest.mark.parametrize("text, topic", [
    ("聊聊 Rosalía 的 LUX", "overview"),
    ("这张的制作有什么讲究？", "production"),
    ("它的叙事是什么？", "narrative"),
    ("第二首和曲目顺序怎么排的", "track"),
    ("这张的创作背景和受谁影响", "background"),
    ("我更喜欢后半张的处理", "followup"),
])
def test_topic_from_natural_language(kb, text, topic):
    assert ChatAgent(kb, None)._topic(text) == topic


# ---------- 4. 聊专辑：无固定计划、不强制提问、不强制扩写 ----------

def test_album_chat_is_topic_based_without_fixed_plan(kb, fake_research, fake_identity):
    llm = FakeLLM(chat_text=GOOD)
    r = ChatAgent(kb, llm).album_chat("这张的制作有什么讲究？", {}, {})
    assert "plan" not in r.data
    assert r.data["topic"] == "production"
    assert r.data["facts"]["title"] == "LUX"
    # 资料卡来源进了 trace
    assert any(t.get("tool") == "research" for t in r.trace)
    assert "没取到" not in r.text


def test_album_chat_does_not_force_question(kb, fake_research, fake_identity):
    no_q = "《LUX》是 Rosalía 2025 年的专辑。\n\n弦乐、合唱铺底，鼓退到后面。"
    r = ChatAgent(kb, FakeLLM(chat_text=no_q)).album_chat("聊聊 Rosalía 的 LUX", {}, {})
    assert r.text.rstrip().endswith("。"), "2.1 不再强制在结尾补问句"
    assert "问题" not in r.text


def test_album_chat_does_not_force_expansion(kb, fake_research, fake_identity):
    short = "鼓很稳，人声被混响裹住。"
    llm = FakeLLM(chat_text=short)
    r = ChatAgent(kb, llm).album_chat("聊聊 Rosalía 的 LUX", {}, {})
    assert len(llm.seen) == 1, "不应再调用第二次模型做扩写/自查"
    assert r.text == short


def test_album_chat_has_no_self_check_or_length_methods():
    for gone in ("_self_check", "_ensure_length", "_ensure_question"):
        assert not hasattr(ChatAgent, gone), f"{gone} 属于 2.0 旧链路，已删除"


def test_prompt_is_conversational_not_eight_steps():
    sys = chatmod.prompts.ALBUM_CHAT_SYSTEM
    assert "八步" not in sys and "确认专辑与艺人" not in sys
    assert "最近对话" in sys and "资料卡" in sys


# ---------- 5. 资料不足时不自述 ----------

@pytest.mark.parametrize("bad", [
    "至于影响关系这块我把握不足，就不硬说了。",
    "这张之后的影响现在谈还太早。",
    "这块没材料，跳过。",
    "不确定，先略过。",
])
def test_capability_hedges_are_scrubbed(bad):
    out = ChatAgent._scrub("鼓很稳。" + bad + "你更吃哪一段？")
    assert bad not in out
    assert "鼓很稳。" in out and out.rstrip().endswith("？")


def test_music_words_are_not_over_scrubbed():
    text = "鼓在第二拍跳过后半截，落得很稳。"
    assert ChatAgent._scrub(text) == text


# ---------- 6. 库内专辑不外探乐评，外部来源仍可走资料层 ----------

def test_in_library_chat_skips_external_reviews(kb, fake_identity, monkeypatch):
    seen = {}

    def _collect(kb_, target, focus="overview", **kw):
        seen.update(kw)
        return {"identity": {"title": "Kid A", "artist": "Radiohead", "year": 2000},
                "tracks": [], "reviews": [], "backgrounds": [], "sources": [], "missing": []}

    monkeypatch.setattr(research_mod, "collect", _collect)
    seed = {**LUX, "title": "Kid A", "artist": "Radiohead", "in_library": True, "album_id": 1,
            "year": 2000}
    monkeypatch.setattr(chatmod.identity, "resolve", lambda *a, **k: seed)
    ChatAgent(kb, FakeLLM(chat_text="这张你写过。")).album_chat("聊聊《Kid A》", {}, {})
    assert seen.get("include_reviews") is False
