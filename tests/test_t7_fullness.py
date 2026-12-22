"""回答长度与来源（2.1）：篇幅跟着问题走，不强制扩写，不强制每轮报分数。

旧版为了防止"太简略"加了 `_ensure_length(floor=560)`、五段结构、`_self_check` 与
强制补 Pitchfork 分数；2.1 改为话题式对话后这些都撤掉了。这里守住新的口径：
1. 没有强制扩写/强制提问/强制补分；
2. 有来源的分数能留在回答里，没来源的分数仍被规则闸门删掉（不因放宽而丢防线）。
"""
from src.agent import chat_agent as chatmod
from src.agent.chat_agent import ChatAgent


def test_forced_length_machinery_is_removed():
    for gone in ("_ensure_length", "_ensure_editorial", "_self_check", "_ensure_question"):
        assert not hasattr(ChatAgent, gone), f"{gone} 已随 2.0 模板链路删除"


def test_prompt_allows_length_to_follow_question():
    sys = chatmod.prompts.ALBUM_CHAT_SYSTEM
    assert "篇幅跟着问题走" in sys
    assert "80-220" in sys and "300-600" in sys
    assert "八步" not in sys


def test_short_answer_is_returned_as_is():
    txt = "鼓很稳，人声靠后。"
    assert ChatAgent._scrub(txt) == txt


def test_sourced_score_survives_fact_guard():
    research = {"reviews": [{"source": "Pitchfork", "source_url": "https://pitchfork.com/x",
                             "content": "Pitchfork 评分 8.6。Best New Music.",
                             "payload": {"score": "8.6", "bnm": True}}]}
    ed = ChatAgent._research_as_editorial(research)
    assert "8.6" in ChatAgent._fact_guard("Pitchfork 给了 8.6 分。", ed)


def test_unsourced_score_is_still_dropped():
    research = {"reviews": [{"source": "Pitchfork", "source_url": "https://pitchfork.com/x",
                             "content": "Pitchfork 评分 8.6。", "payload": {"score": "8.6"}}]}
    ed = ChatAgent._research_as_editorial(research)
    assert "9.1" not in ChatAgent._fact_guard("Pitchfork 给了 9.1 分。", ed)


def test_no_editorial_as_editorial_is_none():
    assert ChatAgent._research_as_editorial({"reviews": []}) is None
