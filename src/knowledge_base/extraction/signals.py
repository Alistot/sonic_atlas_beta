"""确定性信号抽取：星级、维度、情绪、场景、原话。

全部是纯函数 —— 可单测、可复现，不依赖模型。
LLM 可用时只用来补它抽不出的东西，不覆盖这里的结果。
"""
from __future__ import annotations

import re

CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# ---------- 星级 ----------

_RE_NUM_STAR = re.compile(r"(\d+(?:\.\d+)?)\s*(?:颗)?星")
_RE_NUM_SLASH = re.compile(r"(\d+(?:\.\d+)?)\s*(?:分|星)?\s*[/／]\s*(5|10)(?!\d)")
_RE_NUM_SCORE = re.compile(r"(?:打|给|评|得|评分|打分)?\s*(\d+(?:\.\d+)?)\s*分(?!/)")
# 「评分3.9」「给它打 4.2」这种分数在动词后面、后面不带"分"字的口语。
# 实测踩过：用户说「我给834.194评分3.9」，正则只认「3.9分」，星级抽成 None，
# 然后交给模型猜，模型四舍五入成 4——把一个 3.9 的判断改写成 4。
_RE_SCORE_PREFIX = re.compile(r"(?:评分|打分|给出|给了|给|评|打)\s*(?:了|是|为)?\s*[:：]?\s*(\d+(?:\.\d+)?)")
_RE_CN_STAR = re.compile(r"([一二两三四五六七八九十])\s*颗?星\s*(半)?")
_RE_CN_SCORE = re.compile(r"([一二两三四五六七八九十])\s*分\s*(半)?(?!/)")
_RE_TEN = re.compile(r"(10|十)\s*分制")


def _snap_tenth(v: float) -> float:
    """对齐到 0.1 网格并夹到 [0,5]。round-half-up，避免银行家舍入让 8.5/10 变成 4.2。

    原来对齐 0.5：用户说 3.8 会被截成 4.0，等于改写了用户的判断。5 星制的精度足够到 0.1，
    0.5 网格是当初为了"半星"手感设的，但代价是丢精度，已在实测反馈中撤回。
    """
    v = max(0.0, min(5.0, v))
    return int(v * 10 + 0.5) / 10


# 兼容旧名（测试与外部调用仍可能引用）
_snap_half = _snap_tenth


def parse_stars(text: str) -> tuple[float | None, str | None]:
    """返回 (星级, 证据片段)。5 星制、0.1 步长。

    规则优先级：显式分母 > 星 > 中文星 > 分 > 十分制换算。
    10 分制一律除以 2 再对齐 0.1 网格（8.5 分 → 4.2，而不是 4.0）。
    """
    if not text:
        return None, None
    t = text.replace("／", "/")

    m = _RE_NUM_SLASH.search(t)
    if m:
        v, den = float(m.group(1)), int(m.group(2))
        return _snap_tenth(v / den * 5 if den != 5 else v), m.group(0)

    m = _RE_NUM_STAR.search(t)
    if m:
        v = float(m.group(1))
        return _snap_tenth(v if v <= 5 else v / 2), m.group(0)

    m = _RE_CN_STAR.search(t)
    if m:
        base = CN_NUM[m.group(1)]
        v = base + (0.5 if m.group(2) else 0)
        return _snap_tenth(v if v <= 5 else v / 2), m.group(0)

    m = _RE_NUM_SCORE.search(t)
    if m:
        v = float(m.group(1))
        if v > 5:
            return _snap_tenth(v / 2), m.group(0)
        return _snap_tenth(v), m.group(0)

    # 分数写在动词后面（「评分3.9」「给它打 4.2」），后面没有"分"字。
    # 逐个数扫过去，跳过专辑名里的长数字（834.194 这种），取第一个像分数的。
    for m in _RE_SCORE_PREFIX.finditer(t):
        v = float(m.group(1))
        if 0 < v <= 10:
            return _snap_tenth(v / 2 if v > 5 else v), m.group(0)

    m = _RE_CN_SCORE.search(t)
    if m:
        base = CN_NUM[m.group(1)] + (0.5 if m.group(2) else 0)
        return _snap_tenth(base / 2 if base > 5 else base), m.group(0)

    if "满分" in t:
        return 5.0, "满分"
    return None, None


# ---------- 维度 ----------

DIM_LEXICON: dict[str, list[str]] = {
    "production": ["制作", "录音", "音色", "鼓", "贝斯", "吉他", "脏", "干净", "压缩",
                   "动态", "母带", "lo-fi", "混响", "声场"],
    "mixing": ["混音", "声像", "平衡", "糊", "发闷"],
    "vocals": ["人声", "主唱", "唱", "嗓音", "嗓子", "唱腔", "和声"],
    "lyrics": ["歌词", "词", "写词", "叙事", "文案", "措辞"],
    "energy": ["能量", "炸", "躁", "上头", "氛围", "安静", "吵"],
    "coherence": ["后半张", "整张", "连贯", "重复", "拖", "散", "结构",
                  "完整", "曲线", "虎头蛇尾", "泄气", "整体性", "整体感", "一体", "统一性"],
    "originality": ["创新", "新意", "原创", "新鲜", "老套", "俗", "抄", "像别人"],
    "songwriting": ["旋律", "写作", "写歌", "和声进行", "riff", "hook", "副歌"],
    "arrangement": ["编曲", "编配", "层次", "配器", "弦乐"],
}

NEG_MARKERS = ["不", "没", "差", "烂", "腻", "疲", "重复", "拖", "散", "糊", "吵",
               "泄气", "老套", "俗", "过誉", "失望", "可惜", "缺点", "问题", "太满",
               "堆得", "一般", "平庸", "无聊"]
POS_MARKERS = ["爽", "顶", "神", "牛", "厉害", "离谱", "惊艳", "喜欢", "好听", "完美",
               "聪明", "震撼", "起鸡皮", "上瘾", "耐听", "扎实", "干净", "漂亮", "强",
               "绝", "棒", "舒服", "感动"]

# 否定词修饰正向词时翻转，如"不够爽""不耐听"
NEGATORS = ["不", "没", "不够", "差点", "缺乏"]


def split_clauses(text: str) -> list[str]:
    parts = re.split(r"[。！？；;\n]+", text or "")
    out: list[str] = []
    for p in parts:
        for sub in re.split(r"[，,]", p):
            s = sub.strip()
            if s:
                out.append(s)
    return out


def clause_polarity(clause: str) -> int:
    pos = sum(clause.count(w) for w in POS_MARKERS)
    neg = sum(clause.count(w) for w in NEG_MARKERS)
    # 否定词紧邻正向词 → 该正向词作废
    for ng in NEGATORS:
        for w in POS_MARKERS:
            if ng + w in clause or ng + w[0] in clause:
                pos = max(0, pos - 1)
    if pos > neg:
        return 1
    if neg > pos:
        return -1
    return 0


def extract_dims(text: str) -> dict[str, int]:
    """每个维度取最强的一次提及；同维多次提及时以出现次数加权。"""
    clauses = split_clauses(text)
    hits: dict[str, list[int]] = {}
    for c in clauses:
        pol = clause_polarity(c)
        for dim, words in DIM_LEXICON.items():
            if any(w in c for w in words):
                # 该句没有明确褒贬时，视为提及但中性，不计正负
                hits.setdefault(dim, []).append(pol)
    out: dict[str, int] = {}
    for dim, pols in hits.items():
        score = sum(pols)
        if score == 0 and len(pols) == 1:
            score = 1 if pols[0] == 0 else 0
        if score != 0:
            out[dim] = max(-2, min(2, score))
    return out


def extract_sentiment(text: str) -> float:
    pos = sum(text.count(w) for w in POS_MARKERS)
    neg = sum(text.count(w) for w in NEG_MARKERS)
    if pos + neg == 0:
        return 0.0
    return round((pos - neg) / (pos + neg), 2)


MOOD_LEXICON = {
    "躁": ["躁", "愤怒", "angry", "爆"], "丧": ["丧", "抑郁", "低落"],
    "治愈": ["治愈", "温暖", "温柔"], "梦幻": ["梦", "飘", "朦胧", "迷雾"],
    "怀旧": ["怀旧", "回忆", "小时候", "初中", "当年"], "疏离": ["疏离", "冷", "空"],
    "亢奋": ["亢奋", "上头", "派对"], "平静": ["平静", "安静", "不吵"],
}
SCENE_LEXICON = {
    "深夜": ["深夜", "凌晨", "半夜", "睡前"], "通勤": ["通勤", "地铁", "路上", "上班"],
    "开车": ["开车", "兜风"], "做饭": ["做饭", "厨房"], "跑步": ["跑步", "健身"],
    "工作": ["工作", "写代码", "专注", "学习"], "雨天": ["下雨", "雨天"],
}


def extract_tags(text: str, lexicon: dict[str, list[str]]) -> list[str]:
    return [tag for tag, words in lexicon.items() if any(w in text for w in words)]


def extract_quotes(text: str) -> tuple[str | None, str | None]:
    """挑最正/最负的一句当引文——推荐理由要用用户原话。"""
    clauses = split_clauses(text)
    if not clauses:
        return None, None
    def strength(c: str) -> int:
        return sum(c.count(w) * 2 for w in POS_MARKERS) - sum(c.count(w) for w in NEG_MARKERS)
    ranked = sorted(clauses, key=strength)
    best, worst = ranked[-1], ranked[0]
    return (best if strength(best) > 0 else None,
            worst if strength(worst) < 0 else None)


RE_RELISTEN_POS = ["愿意再听", "还会再听", "再听一", "无限循环", "循环", "常听", "反复听",
                   "不腻", "耐听"]
RE_RELISTEN_NEG = ["不想再听", "不会再听", "听一次就够", "一遍就够", "不会重听"]


def extract_relisten(text: str) -> bool | None:
    if any(w in text for w in RE_RELISTEN_NEG):
        return False
    if any(w in text for w in RE_RELISTEN_POS):
        return True
    return None
