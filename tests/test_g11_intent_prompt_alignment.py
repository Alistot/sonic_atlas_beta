"""Phase 1 / G11 回归：意图提示词必须与路由白名单对齐。

事故背景：INTENT_SYSTEM 只列出 5 个意图，而 route() 白名单接受 7 个——
LLM 永远不可能把一句话路由到 correct（更正）或 artist_chat（艺人聊天）。
这两个意图全靠 17 个 CORRECT_KW 关键词兜底，用户换个说法表达"更正"
（不含关键词）就会走错分支，且 LLM 救不回来。更正是唯一防误删/误录的
入口，所以提示词对齐是数据安全修复。
"""
import re

from src.agent.router import route
from src.knowledge_base.extraction import prompts

# route() 的白名单（router.py route()），提示词必须一一覆盖
WHITELIST = ("ingest", "album_chat", "artist_chat", "library_query",
             "recommend", "correct", "smalltalk")


def test_intent_prompt_lists_every_whitelisted_intent():
    text = prompts.INTENT_SYSTEM
    for intent in WHITELIST:
        assert re.search(rf"-\s*{intent}\s*[：:]", text), (
            f"INTENT_SYSTEM 缺少意图说明「{intent}」，"
            f"LLM 永远路由不到该意图，只能靠关键词硬编码兜底"
        )


def test_intent_prompt_output_format_covers_all_intents():
    text = prompts.INTENT_SYSTEM
    assert "上述之一" in text or all(i in text for i in WHITELIST)


class _FakeLLM:
    """按预设返回 JSON 的假 LLM（模拟真实模型读到补全后提示词的行为）。"""

    available = True

    def __init__(self, payload):
        self._payload = payload
        self.prompts_seen = []

    def json(self, system, user, **_kw):
        self.prompts_seen.append(system)
        return self._payload


def test_llm_can_route_correction_with_unusual_wording():
    """不含 CORRECT_KW 关键词的更正说法，LLM 应能路由到 correct。

    「我把上张的分改低点」不含任何 CORRECT_KW，规则层只会给出低置信兜底，
    必须靠 LLM 识别为 correct。提示词补全后此路径才可能成立。
    """
    llm = _FakeLLM({"intent": "correct", "confidence": 0.92,
                    "album_hint": "", "artist_hint": "",
                    "query": "把上一张专辑的评分改低"})
    r = route("我把上张的分改低点", llm)
    assert r["intent"] == "correct"
    assert llm.prompts_seen, "route() 未调用 LLM"
    # LLM 看到的提示词里必须有 correct 的定义，否则它不知道这个词
    assert "correct" in llm.prompts_seen[0]


def test_llm_can_route_artist_chat():
    """问乐队主唱这类说法，LLM 也能路由到 artist_chat。"""
    llm = _FakeLLM({"intent": "artist_chat", "confidence": 0.88,
                    "album_hint": "", "artist_hint": "Radiohead",
                    "query": "Radiohead 乐队成员与主唱"})
    r = route("radiohead 主唱是谁", llm)
    assert r["intent"] == "artist_chat"
