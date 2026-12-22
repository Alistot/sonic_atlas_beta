"""共用小工具：标题归一、日期精度、语言映射、流派同义归一。"""
from __future__ import annotations

import re
import unicodedata

# ---------- 文本归一 ----------

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)


def norm_title(s: str | None) -> str:
    """标题归一：用于"疑似已存在"的软唯一键判断，不用于展示。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"\((deluxe|remaster(ed)?|expanded|anniversary|bonus)[^)]*\)", " ", s)
    s = _PUNCT.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def fold(s: str | None) -> str:
    """比较用的折叠：去重音、小写、去标点。Rosalía == rosalia == ROSALIA。

    只用于"这两个名字是不是同一个人/同一样东西"的判断，不用于展示，也不写库。
    """
    if not s:
        return ""
    d = unicodedata.normalize("NFKD", s)
    d = "".join(ch for ch in d if not unicodedata.combining(ch))
    d = d.lower().replace("&", " and ")
    d = _PUNCT.sub(" ", d)
    return re.sub(r"\s+", " ", d).strip()


def norm_key(s: str | None) -> str:
    """流派/别名归一 key：小写、去标点、统一 & -> and、压空格。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s).lower().replace("&", " and ")
    s = re.sub(r"[/_,]+", " ", s)
    s = _PUNCT.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------- 日期 ----------

def date_precision(d: str | None) -> int:
    """0=日 1=月 2=年 3=未知"""
    if not d:
        return 3
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        return 0
    if re.fullmatch(r"\d{4}-\d{2}", d):
        return 1
    if re.fullmatch(r"\d{4}", d):
        return 2
    return 3


def release_year(d: str | None) -> int | None:
    if d and re.match(r"^(\d{4})", d):
        return int(d[:4])
    return None


# ---------- 语言 ----------

LANG_ZH = {
    "eng": "英语", "zho": "中文", "chi": "中文", "cmn": "中文（普通话）", "yue": "中文（粤语）",
    "jpn": "日语", "kor": "韩语", "deu": "德语", "ger": "德语", "fra": "法语", "fre": "法语",
    "spa": "西班牙语", "ita": "意大利语", "rus": "俄语", "por": "葡萄牙语", "nld": "荷兰语",
    "swe": "瑞典语", "nor": "挪威语", "dan": "丹麦语", "isl": "冰岛语", "fin": "芬兰语",
    "pol": "波兰语", "tur": "土耳其语", "ara": "阿拉伯语", "hin": "印地语", "tha": "泰语",
    "vie": "越南语", "ind": "印尼语", "ell": "希腊语", "heb": "希伯来语", "ukr": "乌克兰语",
    "zxx": "无歌词/器乐", "mul": "多语言", "und": "未确定",
}


def lang_display(code: str | None) -> str:
    if not code:
        return "未知"
    return LANG_ZH.get(code.lower(), code)


# ---------- 流派同义归一 ----------
# 种子表：MB 的 tag 体系是同义词大杂烩，不归一就算不准"我的 grunge 偏好"
GENRE_ALIAS = {
    "alternative indie": "alternative rock",
    "alternative": "alternative rock",
    "alt rock": "alternative rock",
    "indie rock": "indie rock",
    "seattle sound": "grunge",
    "grunge rock": "grunge",
    "post grunge": "post-grunge",
    "punk hardcore": "punk rock",
    "hardcore punk": "punk rock",
    "punk": "punk rock",
    "hip hop": "hip-hop",
    "rap": "hip-hop",
    "trip hop": "trip-hop",
    "drum and bass": "drum and bass",
    "dnb": "drum and bass",
    "electronic": "electronic",
    "electronica": "electronic",
    "idm": "electronic",
    "ambient electronic": "ambient",
    "shoegaze": "shoegaze",
    "shoe gaze": "shoegaze",
    "dream pop": "dream pop",
    "post rock": "post-rock",
    "post metal": "post-metal",
    "heavy metal": "metal",
    "black metal": "black metal",
    "death metal": "death metal",
    "thrash metal": "thrash metal",
    "rhythm and blues": "r&b",
    "rnb": "r&b",
    "r and b": "r&b",
    "singer songwriter": "singer-songwriter",
    "folk rock": "folk rock",
    "contemporary folk": "folk",
    "jazz fusion": "jazz",
    "bebop": "jazz",
    "classical": "classical",
    "soundtrack": "soundtrack",
    "film soundtrack": "soundtrack",
    "video game music": "soundtrack",
    "city pop": "city pop",
    "cantopop": "cantopop",
    "mandopop": "mandopop",
    "j pop": "j-pop",
    "k pop": "k-pop",
    "noise rock": "noise rock",
    "experimental rock": "experimental",
}

GENRE_PARENT = {
    "grunge": "rock",
    "alternative rock": "rock",
    "indie rock": "rock",
    "punk rock": "rock",
    "post-rock": "rock",
    "noise rock": "rock",
    "shoegaze": "rock",
    "dream pop": "pop",
    "post-grunge": "rock",
    "metal": "metal",
    "black metal": "metal",
    "death metal": "metal",
    "thrash metal": "metal",
    "post-metal": "metal",
    "hip-hop": "hip-hop",
    "trip-hop": "electronic",
    "drum and bass": "electronic",
    "electronic": "electronic",
    "ambient": "electronic",
    "jazz": "jazz",
    "folk": "folk",
    "folk rock": "folk",
    "singer-songwriter": "folk",
    "r&b": "r&b",
    "soul": "r&b",
    "pop": "pop",
    "city pop": "pop",
    "cantopop": "pop",
    "mandopop": "pop",
    "j-pop": "pop",
    "k-pop": "pop",
    "classical": "classical",
    "soundtrack": "soundtrack",
    "experimental": "experimental",
    "rock": "rock",
    "blues": "blues",
    "blues rock": "rock",
    "classic rock": "rock",
    "hard rock": "rock",
    "psychedelic rock": "rock",
    "progressive rock": "rock",
    "post-punk": "rock",
    "new wave": "rock",
    "emo": "rock",
    "slowcore": "rock",
    "math rock": "rock",
    "krautrock": "rock",
    "noise pop": "rock",
    "soul": "r&b",
    "funk": "r&b",
    "disco": "r&b",
    "country": "folk",
    "americana": "folk",
    "bluegrass": "folk",
    "techno": "electronic",
    "house": "electronic",
    "trance": "electronic",
    "dubstep": "electronic",
    "industrial": "electronic",
    "vaporwave": "electronic",
    "grime": "hip-hop",
    "sludge": "metal",
    "doom metal": "metal",
    "mathcore": "metal",
    "djent": "metal",
    "chamber pop": "pop",
    "baroque pop": "pop",
    "twee pop": "pop",
    "hypnagogic pop": "pop",
}


def canon_genre(name: str | None) -> str:
    k = norm_key(name)
    if not k:
        return ""
    if k in GENRE_ALIAS:
        return GENRE_ALIAS[k]
    k2 = k.replace(" ", "-")
    if k2 in GENRE_ALIAS:
        return GENRE_ALIAS[k2]
    return k
