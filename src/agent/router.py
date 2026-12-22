"""意图路由：规则在前（快、可解释、离线可用），LLM 可用时只做纠偏与补槽位。"""
from __future__ import annotations

import json
import logging
import re

from ..knowledge_base.extraction import prompts
from ..knowledge_base.extraction.signals import parse_stars

RECOMMEND_KW = ["推荐", "想听", "有什么好", "类似", "像谁", "像 bob", "新的流派", "没听过",
                "换点新的", "来点", "给我找", "介绍点", "discover",
                # 2.2：追着上一张要同类（「找几张和《X》同路子的」）之前掉进了 smalltalk
                "同路", "找几张", "来几张", "挑几张", "类似的", "差不多"]
INGEST_KW = ["听了", "听完", "刚听", "分数", "打分", "评一下", "记录一下", "记一下", "评价"]
LIB_KW = ["我说过", "我评过", "我给过", "我打过分", "我最喜欢", "哪几张", "我库", "我收藏",
          "我评价过", "排一下", "统计"]
CHAT_KW = ["讲讲", "讲一下", "介绍", "背景", "怎么回事", "是谁", "为什么", "值得听",
           "什么风格", "幕后", "关于"]
# 更正/删除：这类话里常带"评价""打分"，不单独识别就会被当成新录入去抓专辑（实测踩过）
CORRECT_KW = ["更正", "纠正", "改一下", "改成", "改到", "改为", "不是嫌弃点", "不是缺点",
              "不是问题", "我说错了", "修正", "撤销", "删掉", "删除", "移除", "去掉这张"]
DELETE_KW = ["删掉", "删除", "移除", "去掉这张"]
ARTIST_KW = ["乐队", "主唱", "歌手", "艺人", "组合", "这个团", "成员", "谁"]
# 问 agent 自己：这些句子带"谁""介绍"，会被 ARTIST_KW/CHAT_KW 抢走，必须先截住
SELF_KW = ["你是谁", "你叫什么", "你能干", "你能做", "你会什么", "你能帮我",
           "自我介绍", "介绍你自己", "介绍一下你自己", "你是干什么", "你是做什么",
           "你有什么功能", "你有什么用", "怎么用你", "你能理解", "认识你"]
LATIN_NAME = re.compile(r"[A-Za-z][A-Za-z0-9 .'&\-]{1,30}")

_ARTIST_PAT = re.compile(r"(?:类似|像|喜欢)\s*([A-Za-z\u4e00-\u9fa5][\w\u4e00-\u9fa5 .'&\-]{1,30})")
_QUESTION = ["哪些", "哪张", "哪几张", "有没有", "还记得", "多少", "几次", "几年"]
_QUESTION_TAIL = re.compile(r"[吗呢]\s*[？?]?\s*$")
_TAIL = re.compile(r"(的专辑|的歌|那种|这类|那样|一样|风格|的)$")
# 「我们来聊聊 X 这张专辑吧」——没有"介绍/讲讲"这类词，但意图明摆着是聊专辑
_CHAT_THIS = re.compile(r"(聊|说|讲|谈)[^。？！?]{0,30}(这张|那一?张|专辑|ep|EP|单曲)")
# 「是2025年McKinley Dixon的EP」——上一句聊错了，这句是改口指另一张
_REFINE = re.compile(r"^(是|其实是|应该是|不对[，,]?是|不是[，,]?是|我说的?是|更正一下?[，,]?是)")
# 「这张 / 那张 / 它」：指代上一张，必须靠会话接，不能当新专辑去搜
_POINTER = re.compile(r"(这张|那张|这一?盘|它)")
# 「聊聊 Rosalía 的 LUX」——没有"专辑"二字，但意图明确是聊这张
_CHAT_ABOUT = re.compile(r"(?:来?聊聊|聊一聊|说说|讲讲|谈一谈|谈谈)\s*([^，。？！?]{1,40})")
# 「你觉得 X 怎么样」——问的是这张唱片，不是查库
_OPINION = re.compile(r"(你觉得|你认为|怎么样|如何|听过吗|值不值得)")
# 「对比/比较 X 和 Y」：走聊专辑的对比分支，需要两张专辑都确认
_COMPARE = re.compile(r"(对比|比较|比一比|PK|pk)")
_NOT_ABOUT = re.compile(r"^(天|吧|这个|那个|这张|那张|这|那|一下|什么|最近)$")


def _chat_about(text: str) -> bool:
    for m in _CHAT_ABOUT.finditer(text or ""):
        name = (m.group(1) or "").strip(" 的了")
        if len(name) >= 2 and not _NOT_ABOUT.match(name):
            return True
    return False


def _trim_artist(name: str) -> str:
    """"Bob Dylan 的" → "Bob Dylan"：尾部助词会让 MB 检索直接空手而归。"""
    return _TAIL.sub("", (name or "").strip()).strip()


# 「有没有类似的专辑推荐」里"类似"后面跟的是"的专辑推荐"，不是艺人名。
# 不滤掉就会带着 artist_hint="的专辑推荐" 去搜艺人，推荐模式等于没开。
_NOT_ARTIST = re.compile(r"(专辑|推荐|歌|风格|类似|这种|那种|类型|音乐|乐队|的)")
_PLACEHOLDER_TAIL = re.compile(r"(这种|那种|这类|那样|这样|一样)$")


def _artist_or_empty(name: str) -> str:
    n = (name or "").strip()
    for _ in range(3):                       # "张悬 那样的" 要削两层才干净
        stripped = _PLACEHOLDER_TAIL.sub("", _TAIL.sub("", n).strip()).strip()
        if stripped == n:
            break
        n = stripped
    n = re.sub(r"^[的了几些]+", "", n).strip()
    if len(n) < 2 or _NOT_ARTIST.search(n):
        return ""
    return n


def rule_intent(text: str) -> dict:
    t = text or ""
    stars, _ = parse_stars(t)
    has_rec = any(k in t for k in RECOMMEND_KW)
    has_ing = any(k in t for k in INGEST_KW)
    has_lib = any(k in t for k in LIB_KW)
    has_chat = any(k in t for k in CHAT_KW)
    has_q = (any(k in t for k in _QUESTION) or "？" in t or "?" in t
             or bool(_QUESTION_TAIL.search(t)))
    has_correct = any(k in t for k in CORRECT_KW)
    wants_delete = any(k in t for k in DELETE_KW)
    has_artist_word = any(k in t for k in ARTIST_KW)

    # 问"你是谁/你能干什么"——带"谁""介绍"，比艺人/专辑分支更该先命中
    if any(k in t for k in SELF_KW):
        return {"intent": "smalltalk", "confidence": 0.95, "album_hint": "",
                "artist_hint": "", "query": t, "self_ref": True}

    # 专辑对比：两张标题或「X 和 Y」，不能被"推荐/类似"之类的词抢走
    if _COMPARE.search(t) and ("《" in t and t.count("《") >= 2 or
                               re.search(r"(和|与|跟|vs\.?|VS)", t)):
        return {"intent": "album_chat", "confidence": 0.88, "compare": True,
                "album_hint": "", "artist_hint": "", "query": t}

    # 更正/删除优先级最高：它必然带着"评价/打分"字样，晚一步就会走错分支
    if has_correct:
        m = LATIN_NAME.search(t)
        return {"intent": "correct", "confidence": 0.9,
                "action": "delete_album" if wants_delete else "amend",
                "album_hint": "", "artist_hint": (m.group(0).strip() if m else ""), "query": t}

    # 查库优先于"有数字就录入"：问句里的"4 星以上"不是一次新的打分
    if has_lib and not has_rec:
        return {"intent": "library_query", "confidence": 0.85, "album_hint": "", "artist_hint": "", "query": t}
    if has_q and stars is not None and not has_ing and not has_rec:
        return {"intent": "library_query", "confidence": 0.75, "album_hint": "", "artist_hint": "", "query": t}
    # 有明确星级 + 录入语境（或干脆没有问句）→ 录入
    if stars is not None and not has_rec:
        return {"intent": "ingest", "confidence": 0.9, "album_hint": "", "artist_hint": "", "query": t}
    if has_rec:
        m = _ARTIST_PAT.search(t)
        artist = _artist_or_empty(m.group(1)) if m else ""
        return {"intent": "recommend", "confidence": 0.85 if not has_chat else 0.7,
                "album_hint": "", "artist_hint": artist, "query": t}
    if has_ing:
        return {"intent": "ingest", "confidence": 0.75, "album_hint": "", "artist_hint": "", "query": t}
    if has_chat and has_artist_word:
        m = LATIN_NAME.search(t)
        return {"intent": "artist_chat", "confidence": 0.8, "album_hint": "",
                "artist_hint": (m.group(0).strip() if m else ""), "query": t}
    # 聊这张专辑的直白说法：不能落到 smalltalk 去
    if _CHAT_THIS.search(t) and not has_correct:
        return {"intent": "album_chat", "confidence": 0.85, "album_hint": "",
                "artist_hint": "", "query": t}
    # 「是 X 的 EP」这类改口：定位靠会话里的上一张，所以这里只需要进聊专辑分支
    if _REFINE.match(t.strip()) and (LATIN_NAME.search(t) or re.search(r"(19|20)\d{2}", t)):
        return {"intent": "album_chat", "confidence": 0.8, "album_hint": "",
                "artist_hint": "", "query": t, "refine": True}

    # 「这张的制作有什么讲究？」——指代词 + 聊专辑的词，没有专辑名也要进聊专辑分支，
    # 靠会话里的上一张接住；落到 smalltalk 或艺人检索都会答非所问
    if _POINTER.search(t) and not has_rec and not has_correct:
        return {"intent": "album_chat", "confidence": 0.8, "album_hint": "",
                "artist_hint": "", "query": t}
    if has_chat:
        # 说"介绍 XXX"但既没书名号也没艺人词 → 先按专辑走，定位失败时再退到艺人
        return {"intent": "album_chat", "confidence": 0.75, "album_hint": "", "artist_hint": "", "query": t}
    # 「聊聊 Rosalía 的 LUX」「你觉得《LUX》怎么样」：没有"介绍/讲讲"也要进聊专辑
    if not has_correct and not has_rec and (_chat_about(t) or
                                            (_OPINION.search(t)
                                             and (LATIN_NAME.search(t) or "《" in t))):
        return {"intent": "album_chat", "confidence": 0.8, "album_hint": "",
                "artist_hint": "", "query": t}
    if has_q:
        return {"intent": "library_query", "confidence": 0.55, "album_hint": "", "artist_hint": "", "query": t}
    return {"intent": "smalltalk", "confidence": 0.4, "album_hint": "", "artist_hint": "", "query": t}


_log = logging.getLogger(__name__)


def route(text: str, llm=None) -> dict:
    base = rule_intent(text)
    if not llm or not llm.available:
        return base
    try:
        data = llm.json(prompts.INTENT_SYSTEM, f"用户说：{text}")
        if not isinstance(data, dict):
            return base
        intent = str(data.get("intent") or "").strip()
        if intent not in ("ingest", "album_chat", "artist_chat", "library_query",
                          "recommend", "correct", "smalltalk"):
            return base
        # 明确的自我询问是规则唯一比 LLM 更靠谱的地方（"你是谁"常被当成问艺人）
        if base.get("self_ref"):
            return base
        # 改口重定位（"是 X 的 EP"）依赖会话里的上一张，LLM 看不到上下文，一律以规则为准
        if base.get("refine") or base.get("compare"):
            return base
        # 规则用句式明确认出"在聊这张专辑"时，不许被降级成 smalltalk
        if base.get("intent") == "album_chat" and (base.get("confidence") or 0) >= 0.85 \
                and intent == "smalltalk":
            intent = "album_chat"
        # 规则抓到明确星级时不被降级成 smalltalk —— LLM 最容易漏这个
        stars, _ = parse_stars(text)
        if any(k in text for k in CORRECT_KW):
            return {**base, "confidence": max(float(data.get("confidence") or 0.7), 0.9)}
        if base.get("intent") == "artist_chat" and intent in ("album_chat", "smalltalk"):
            intent = "artist_chat"      # 问的是乐队/主唱，别被 LLM 拉回"聊某张专辑"
        if stars is not None and intent in ("smalltalk", "album_chat"):
            intent = "ingest"
        return {"intent": intent,
                "confidence": float(data.get("confidence") or 0.7),
                "album_hint": (data.get("album_hint") or "").strip(),
                "artist_hint": (data.get("artist_hint") or "").strip(),
                "query": (data.get("query") or text).strip(),
                "source": "llm"}
    except Exception:
        _log.warning("LLM 路由纠偏失败，回退规则结果", exc_info=True)
        return base
