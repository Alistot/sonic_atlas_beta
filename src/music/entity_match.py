"""LLM 辅助实体匹配：语言归一与实体提议，实体事实一律由外部目录核实。

职责边界（沿用架构审查的"不让 LLM 猜实体"原则的 2.1 放宽版）：
- LLM 只做两类**语言层**工作：
  1. 艺人名归一：把「披头士 / 黄老板」等本地化译名转换为目录通用写法；
  2. 实体提议：从描述性输入（"斑马线封面的那张"）用音乐知识猜出候选实体。
- 提议出的实体**必须**回到目录（MusicBrainz/iTunes/…）检索核实，
  核实通过也只能作为**待确认候选**（score 封顶），绝不自动匹配落库。
- 全部函数都有超时（由 LLM 客户端控制）与异常降级：LLM 挂了返回空，
  上层管线继续走确定性策略。
"""
from __future__ import annotations

import logging
import re

from albumdb.util import fold

_log = logging.getLogger(__name__)

# 内置中文译名表：确定性快路径，命中就不花 LLM 调用。
# 只收万人皆知的固定译名，拿不准的不收（宁缺毋滥，错了比没有更糟）。
ARTIST_ALIAS: dict[str, str] = {
    "披头士": "The Beatles", "甲壳虫乐队": "The Beatles", "甲壳虫": "The Beatles",
    "皇后乐队": "Queen",
    "酷玩乐队": "Coldplay",
    "电台司令": "Radiohead", "电台头": "Radiohead",
    "滚石乐队": "The Rolling Stones",
    "老鹰乐队": "Eagles",
    "涅槃乐队": "Nirvana",
    "绿日乐队": "Green Day",
    "林肯公园": "Linkin Park",
    "魔力红": "Maroon 5",
    "鲍勃迪伦": "Bob Dylan",
    "迈克尔杰克逊": "Michael Jackson",
    "麦当娜": "Madonna",
    "泰勒斯威夫特": "Taylor Swift", "霉霉": "Taylor Swift",
    "阿黛尔": "Adele",
    "贾斯汀比伯": "Justin Bieber", "比伯": "Justin Bieber",
    "碧昂丝": "Beyoncé",
    "艾德希兰": "Ed Sheeran", "黄老板": "Ed Sheeran",
    "查理普斯": "Charlie Puth", "断眉": "Charlie Puth",
    "威肯": "The Weeknd", "盆栽": "The Weeknd",
    "Bruno": "Bruno Mars", "火星哥": "Bruno Mars",
    "LadyGaga": "Lady Gaga", "嘎嘎小姐": "Lady Gaga",
    "艾薇儿": "Avril Lavigne",
    "后街男孩": "Backstreet Boys",
    "西城男孩": "Westlife",
    "老烟枪": "The Chainsmokers", "烟鬼组合": "The Chainsmokers",
    "梦龙乐队": "Imagine Dragons",
    "共和时代": "OneRepublic",
    "单向组合": "One Direction",
}

_CJK = re.compile(r"[\u4e00-\u9fff]")

PROPOSE_SYSTEM = (
    "你是音乐目录助手。从用户的原话里识别他可能在说的音乐专辑（整张专辑，不是单曲）。"
    "规则："
    "1. 用户可能用描述、昵称、译名、不完整名字或提到其中歌曲；"
    "2. 用你的音乐知识给出最可能的候选，按可能性排序，最多 5 个；"
    "3. title/artist 用国际音乐目录（MusicBrainz/Spotify）里的通用写法"
    "（通常是拉丁字母原名），year 是首次发行年份；"
    "4. 用户提到专辑里的某首歌时，猜的是收录这首歌的专辑；"
    "5. 没有把握就少给或不给，不要编造。"
    "只输出 JSON：{\"candidates\": [{\"title\": \"...\", \"artist\": \"...\", \"year\": 1969}]}"
)

NORMALIZE_SYSTEM = (
    "把用户给的艺人名转换为该艺人在国际音乐目录（MusicBrainz/Spotify）里通用的写法，"
    "通常是拉丁字母原名。只输出转换后的名字本身，不要解释、不要加引号。"
    "如果它已经是目录通用写法，原样输出。"
)


def clean_name(s: str) -> str:
    """清洗 LLM 输出的名字：去引号书名号、去句尾标点。"""
    return (s or "").strip().strip("《》\"'“”‘’。．.").strip()


def builtin_artist_alias(hint: str) -> str | None:
    """查内置译名表；未命中返回 None。"""
    h = fold(hint)
    if not h:
        return None
    for k, v in ARTIST_ALIAS.items():
        if v and fold(k) == h:
            return v
    return None


def llm_normalize_artist(llm, hint: str) -> str | None:
    """LLM 归一艺人名。可疑输出（空/过长/带中文/带句子标点/原样退回）一律 None。"""
    if llm is None or not getattr(llm, "available", False):
        return None
    if not _CJK.search(hint):
        return None            # 已经是拉丁写法，不值得花一次调用
    try:
        raw = llm.chat(
            [{"role": "system", "content": NORMALIZE_SYSTEM},
             {"role": "user", "content": hint}],
            temperature=0.0, max_tokens=48, think=False)
    except Exception:
        return None
    out = clean_name(raw)
    if not out or len(out) > 60 or "\n" in out:
        return None
    if _CJK.search(out):
        return None            # LLM 原样退回了中文名 → 没帮上忙
    if fold(out) == fold(hint):
        return None
    return out


def llm_propose_entities(llm, context: str) -> list[dict]:
    """从用户原话提议候选专辑实体。返回 [{title, artist, year}]，最多 5 条。

    提议只是线索：上层必须逐条到目录检索核实，核实不过就丢弃。
    """
    if llm is None or not getattr(llm, "available", False):
        return []
    ctx = (context or "").strip()
    if not ctx:
        return []
    try:
        data = llm.json(PROPOSE_SYSTEM, f"用户原话：{ctx[:600]}")
    except Exception:
        _log.debug("实体提议 LLM 调用失败", exc_info=True)
        return []
    if not isinstance(data, dict):
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for c in (data.get("candidates") or [])[:5]:
        if not isinstance(c, dict):
            continue
        title = clean_name(str(c.get("title") or ""))[:80]
        artist = clean_name(str(c.get("artist") or ""))[:60]
        year = c.get("year")
        if not title or not artist:
            continue
        key = (fold(title), fold(artist))
        if key in seen:
            continue
        seen.add(key)
        out.append({"title": title, "artist": artist,
                    "year": year if isinstance(year, int) else None})
    return out


def looks_descriptive(text: str) -> bool:
    """输入是否带有实质性识别线索（而不是「这张」式裸指代追问）。

    裸指代（这张/那张 + 追问）没有识别价值，必须问人；含封面、曲目线索、
    风格类比等实质线索的才值得交给 LLM 提议层。
    """
    t = text or ""
    return bool(re.search(
        r"(封面|里面的|有一首|有首|收录|听起来像|风格很像|很像|特征|出名的|"
        r"经典|代表作|斑马线|黑白|彩色)|的专辑|的那张", t))
