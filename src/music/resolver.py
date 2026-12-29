"""Music Resolver：专辑识别的唯一入口（Sonic Atlas 2.0）

它回答的只有一件事：用户这句话说的是哪一个音乐实体？并且要能说出"凭什么"。
设计要点（来自架构审查）：
1. **不让 LLM 猜实体**：输入解析是确定性的（书名号、`艺人 的 标题`、前缀剥离）；
   实体是否存在、艺人是谁、年份是多少，只由外部目录（或本地库）的事实决定。
2. **不出唯一答案就交人确认**：四种状态 matched / multiple_matches / partial_match / not_found。
3. **证据打分可解释**：标题相似度、艺人匹配方式（精确/包含/缩写/词重叠）、
   类型（Album 优先于 EP/Single/Live）、多源一致性、年份线索，各自有明确分值。
4. **不绑死 MusicBrainz**：providers 可替换；结果把各家 external_id 一起带回去，
   由上层写入 album_external_id 映射，内部 album.id 才是唯一身份。
"""
from __future__ import annotations

import concurrent.futures
import difflib
import logging
import re
import time

from .. import config
from albumdb import store as core
from albumdb.util import fold, norm_title
from .providers import Candidate, build_providers, classify_type
from . import entity_match as em

_log = logging.getLogger(__name__)

_PREFIX = re.compile(
    r"^(?:我们|咱们|你|来)?\s*(?:聊一聊|聊一下|聊聊|谈谈|谈一谈|说说|讲一讲|讲讲|讲一下|"
    r"介绍一下|介绍|关于|我想听|想听|听一听|听听|听一下|评一下|评价一下|说说看)\s*")
# 录入口语前缀：「我要给 X 的 Y 打 4 分」「我想给《Z》评分」——给/打分动词不是艺人名
_INGEST_PREFIX = re.compile(r"^\s*(?:我|咱|帮你|帮我)?\s*(?:想|要|准备|打算)?\s*(?:给|评|打分给)\s*")
# 评分尾巴：「4.7分，<整段评语>」「打 4 分」——分数及之后的评语都不属于标题
_SCORE_TAIL = re.compile(r"\s*(?:打(?:个)?)?\s*\d+(?:\.\d+)?\s*(?:分|星)\s*[：:，,。]?\s*.*$", re.S)
_SUFFIX = re.compile(r"(?:这张专辑|这张唱片|这一张|这一盘|这张|那专辑|吧|呢|啊|吗)+\s*$")
_QUOTED = re.compile(r"[《「『\"“]([^》」』\"”]{1,80})[》」』\"”]")
_POINTER = re.compile(r"(这张|那张|这一?盘|那盘|它|上一张|刚才那张|前面那张)")
_ALBUM_WORDS = re.compile(r"(这张专辑|那张专辑|这张唱片|这张|专辑|唱片)$")
_YEAR_HINT = re.compile(r"((?:19|20)\d{2})\s*年")
_TRAILING_DIRTY = " ，,。？、;；:："
# 「和 X 的《Y》类似的」：「和/跟/像」是连接词，「类似的/一样的/风格的」是场景词，都不是艺人
_REL_HEAD = re.compile(r"^(?:和|跟|与|像|类似|差不多|好像|还是|比起|相比|更像)\s*")
_REL_TAIL = re.compile(r"(?:(?:同路子|同路|路子|路数|同类|一挂|类似|差不多|一样|这样|那样|这种|那种|"
                       r"类型|风格|感觉|味道)的?|专辑|唱片|音乐|歌)+$")
# 「推荐一个和…」「找几张和…」：请求动词和数量词不是艺人名
_ASK_PREFIX = re.compile(
    r"^(?:(?:(?:请|麻烦|帮我|给我|能不能|可不可以|能|可以|我想|想听|我要)\s*)*"
    r"(?:推荐|找|来|挑|选|搜|查|听|聊|介绍|讲)(?:一?下)?(?:几张|一个|一些|一点|点|张|个)?\s*)")
# 「X 里面的 Y」：用户点的是专辑 X，顺带提了曲目 Y——识别目标仍是专辑
_INSIDE = re.compile(
    r"^(?:([^，。！？?的]{1,40})的)?\s*([^，。！？?的]{1,60}?)\s*里[面头]?\s*的?\s*([^，。！？?]{1,60})$")


def _clean_rest(s: str) -> str:
    t = _REL_HEAD.sub("", (s or "").strip())
    return _REL_TAIL.sub("", t).strip(_TRAILING_DIRTY)


def _clean_artist(s: str) -> str:
    """艺人侧清理：去掉年份前缀与连接/场景词；纯年份不算艺人。"""
    t = _clean_rest(re.sub(r"^(?:19|20)\d{2}\s*年?\s*", "", _clean(s)).strip())
    if not t or re.fullmatch(r"(?:19|20)\d{2}\s*年?", t):
        return ""
    return t


class Query:
    __slots__ = ("title", "artist", "year_hint", "type_hint", "raw", "track")

    def __init__(self, title: str, artist: str | None = None, year_hint: int | None = None,
                 type_hint: str | None = None, raw: str = "", track: str | None = None):
        self.title = title
        self.artist = artist
        self.year_hint = year_hint
        self.type_hint = type_hint
        self.raw = raw
        # 用户提到专辑里的歌（"Abbey Road 里面的 Something"）：识别目标仍是专辑，
        # track 只作证据与展示，绝不把单曲当实体（2026-12-29 重构）
        self.track = (track or "").strip() or None

    def to_dict(self) -> dict:
        return {"title": self.title, "artist": self.artist, "year_hint": self.year_hint,
                "type_hint": self.type_hint, "raw": self.raw, "track": self.track}


def _clean(s: str) -> str:
    t = (s or "").strip(_TRAILING_DIRTY)
    t = _ALBUM_WORDS.sub("", t).strip(_TRAILING_DIRTY)
    return t.strip()


def _type_hint(text: str) -> str | None:
    t = (text or "").lower()
    if re.search(r"\bep\b|小专辑|迷你专辑", t):
        return "EP"
    if re.search(r"\bsingle\b|单曲", t):
        return "Single"
    if re.search(r"\blive\b|现场专辑|现场盘", t):
        return "Live"
    return None


def parse_query(text: str) -> Query | None:
    """把一句话解析成 (title, artist?, year_hint?, type_hint?)。只做文本切分，不猜知识。"""
    raw = (text or "").strip()
    if not raw:
        return None
    t = raw
    # 评分尾巴先截断：分数与其后的整段评语（2026-12-23 事故）不属于标题；
    # 评分本身由 ReviewExtractor 从原文抽取，这里只管 title/artist
    t = _SCORE_TAIL.sub("", t).strip(_TRAILING_DIRTY)
    for _ in range(3):
        nt = _PREFIX.sub("", t).strip()
        nt = _ASK_PREFIX.sub("", nt).strip()
        nt = _INGEST_PREFIX.sub("", nt).strip()
        if nt == t:
            break
        t = nt
    t = _SUFFIX.sub("", t).strip()
    year_m = _YEAR_HINT.search(raw)
    year_hint = int(year_m.group(1)) if year_m else None
    th = _type_hint(raw)
    # 类型词已经提取为 type_hint，就不该再留在标题里（"Creep EP" → "Creep"），
    # 否则拿整串去目录检索反而降低标题相似度
    if th == "EP":
        t = re.sub(r"[\s\-]*(?:\bep\b|小专辑|迷你专辑)$", "", t, flags=re.I).strip()
    elif th == "Single":
        t = re.sub(r"[\s\-]*(?:\bsingle\b|单曲)$", "", t, flags=re.I).strip()
    elif th == "Live":
        t = re.sub(r"[\s\-]*(?:\blive\b|现场专辑|现场盘)$", "", t, flags=re.I).strip()

    quoted = _clean(_QUOTED.search(t).group(1)) if _QUOTED.search(t) else ""
    if quoted:
        # 书名号里是标题；剩下的部分里找 "某某的"，尾部找「里面的 Y」曲目线索
        rest = _clean_rest(_QUOTED.sub(" ", t))
        artist, track = "", None
        m_in = re.search(r"里[面头]?\s*的?\s*([^，。！？?]{1,60})\s*$", rest)
        if m_in:
            track = m_in.group(1).strip() or None
            rest = _clean_rest(rest[:m_in.start()])
        m = re.search(r"([^，。！？?]{1,40}?)\s*的\s*$", rest)
        if m:
            artist = _clean_artist(m.group(1))
        elif re.search(r"^\s*的\s*", rest):
            pass
        else:
            # 也可能写成「《LUX》Rosalía」「《LUX》- Rosalía」「《LUX》- Rosalía 打」
            m2 = re.match(r"^\s*[-—–]?\s*([A-Za-z\u00C0-\u024F][\w\u00C0-\u024F .'&\-]{1,40})", rest)
            if m2 and not re.search(r"(这张|那张|专辑|吧|呢|吗)", rest):
                artist = m2.group(1).strip()
        return Query(quoted, artist or None, year_hint, th, raw, track=track)

    # 没有书名号：先试「X 里面的 Y」（识别目标 = 专辑 X，Y 是曲目线索）
    body = _REL_HEAD.sub("", t.strip(_TRAILING_DIRTY)).strip()
    if not body:
        return None
    mi = _INSIDE.match(body)
    if mi and mi.group(2) and mi.group(3):
        artist = _clean_artist(mi.group(1)) if mi.group(1) else None
        title = _clean_rest(_clean(mi.group(2))) or _clean(mi.group(2))
        if title and len(title) <= 80:
            return Query(title, artist or None, year_hint, th, raw, track=mi.group(3).strip())
    m = re.match(r"^(.{1,40}?)\s*的\s*(.{1,80})$", body)
    artist, title = (None, body)
    if m:
        left, right = m.group(1).strip(), m.group(2).strip()
        # 「这张的」「他的」不是艺人名
        if left and left not in ("这", "那", "它", "他", "她", "刚才", "上一张") \
                and not _POINTER.fullmatch(left):
            left = _clean_artist(left)
            right = _clean_rest(right) or right
            artist, title = (left or None), right if right else _clean(right)
    title = _clean_rest(_clean(title)) or _clean(title)
    if not title or len(title) > 80:
        return None
    return Query(title, artist or None, year_hint, th, raw)


# ---------- 证据打分 ----------

def _title_sim(a: str, b: str) -> float:
    fa, fb = fold(a), fold(b)
    if not fa or not fb:
        return 0.0
    if fa == fb:
        return 1.0
    if fa in fb or fb in fa:
        return min(0.97, 0.88 + 0.09 * min(len(fa), len(fb)) / max(len(fa), len(fb)))
    return difflib.SequenceMatcher(None, fa, fb).ratio()


def _artist_match(hint: str | None, cand_artist: str) -> tuple[float, str]:
    """返回 (匹配度 0..1, 方式)。方式决定能否自动匹配：token 重叠不算确认。"""
    if not hint:
        return 0.0, "none"
    h, c = fold(hint), fold(cand_artist)
    if not h:
        return 0.0, "none"
    if not c:
        return 0.0, "missing"
    if h == c:
        return 1.0, "exact"
    if h in c or c in h:
        # 太短的子串容易误配（"a" in everything），要求至少 3 个字符
        if min(len(h), len(c)) >= 3:
            return 0.95, "contains"
    hx = re.sub(r"[^a-z0-9]", "", h)
    words = re.findall(r"[a-z0-9]+", c)
    if 1 < len(hx) <= 8:
        for i in range(len(words)):
            if hx == "".join(w[0] for w in words[i:]):
                return 0.90, "acronym"
    ht = set(h.split())
    ct = set(c.split())
    if ht and ct and (ht & ct):
        return 0.75, "token"
    return 0.0, "mismatch"


# 跨 provider 多艺人连接符归一（G15）：MB joinphrase "A & B"、Spotify "A, B"、
# Discogs "A / B" 必须折叠成同一个 key，否则同一实体拆簇、多源一致性加分丢失
_SPLIT_ARTIST = re.compile(
    r"\s*(?:,|/|&|、|;|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bwith\b)\s*", re.I)


def _artist_key(artist: str | None) -> str:
    """聚簇键用的艺人归一：按连接符拆开、折叠、排序、合并。"""
    parts = sorted({p for p in (fold(x) for x in _SPLIT_ARTIST.split(artist or "")) if p})
    return "|".join(parts)


def _score_cluster(cluster: dict, q: Query) -> dict:
    """给一个候选簇算分。返回新 dict（含 evidence / missing / rejected_reason）。"""
    sim = max((_title_sim(q.title, t) for t in cluster["titles"]), default=0.0)
    if sim < config.RESOLVER["title_ratio_min"]:
        return {**cluster, "score": 0.0, "rejected_reason": "title"}
    artist_best = (0.0, "none")
    for a in cluster["artists"]:
        r = _artist_match(q.artist, a)
        if r[0] > artist_best[0]:
            artist_best = r
    is_album = cluster["type"] == "Album"
    type_pts = 0.10 if (q.type_hint is None and is_album) else (
        0.10 if (q.type_hint and cluster["type"] == q.type_hint) else
        0.05 if cluster["type"] == "EP" else 0.03 if cluster["type"] == "Single" else 0.02)
    title_pts = 0.40 * sim
    artist_pts = 0.35 * artist_best[0]
    n_src = len(cluster.get("_source_set") or cluster["sources"])
    agree_pts = min(0.20, 0.10 * (n_src - 1))
    year_pts = 0.0
    if q.year_hint:
        if q.year_hint in cluster["years"]:
            year_pts = 0.10
        elif cluster["years"] and all(abs(y - q.year_hint) <= 1 for y in cluster["years"]):
            year_pts = 0.05
    raw_pts = 0.03 if (cluster.get("raw_best") or 0) >= 95 else 0.0
    max_pts = 0.40 + (0.35 if q.artist else 0.0) + 0.10 + 0.20 + (0.10 if q.year_hint else 0.0) + 0.03
    raw_total = title_pts + artist_pts + type_pts + agree_pts + year_pts + raw_pts
    score = min(1.0, raw_total / max_pts) if max_pts else 0.0

    missing = []
    if not cluster["artist"]:
        missing.append("artist")
    if not cluster["years"]:
        missing.append("year")

    rejected = None
    kind = artist_best[1]
    if q.artist:
        # 艺人对不上就绝不能自动匹配；token 重叠只是疑似，也不能自动确认
        if kind in ("mismatch", "missing") or artist_best[0] == 0:
            rejected = "artist"
        elif kind == "token":
            score = min(score, 0.70)
    elif sim < 0.90:
        rejected = "title"
    if rejected is None and sim < 0.90 and kind not in ("exact", "contains", "acronym"):
        # 标题也不是近似精确 → 不能自动认
        score = min(score, 0.70)

    return {**cluster, "score": round(score, 4),
            "evidence": {"title_sim": round(sim, 3),
                         "artist_match": kind,
                         "artist_sim": artist_best[0],
                         "type": cluster["type"],
                         "sources": sorted(cluster["_source_set"]),
                         "year_hint_matched": bool(year_pts > 0),
                         "missing": missing},
            "missing": missing, "rejected_reason": rejected}


_EDITION_TITLE = re.compile(
    r"\((?:deluxe|remaster(?:ed)?|expanded|anniversary|bonus|special|collector'?s)[^)]*\)", re.I)


def _prefer_title(a: str, b: str) -> bool:
    """同一实体合并时标题怎么选：不要豪华版/重制版后缀，其次更短的那个。"""
    ae, be = bool(_EDITION_TITLE.search(a or "")), bool(_EDITION_TITLE.search(b or ""))
    if ae != be:
        return not ae
    return len(a or "") < len(b or "")


def _merge(rows: list[tuple[Candidate, str]]) -> list[dict]:
    """把多家来源的候选按 (归一标题, 归一艺人) 聚成实体簇。"""
    clusters: dict[tuple, dict] = {}
    for c, provider in rows:
        if not c.title or not c.external_id:
            continue
        key = (norm_title(c.title) or fold(c.title), _artist_key(c.artist))
        cl = clusters.get(key)
        if cl is None:
            cl = clusters[key] = {
                "title": c.title, "artist": c.artist, "date": c.date, "year": c.year,
                "type": c.type, "secondary_types": list(c.secondary_types),
                "track_count": c.track_count, "genres": list(c.genres),
                "label": c.label, "disambiguation": c.disambiguation,
                "titles": {c.title}, "artists": {c.artist} - {""},
                "years": {c.year} if c.year else set(), "sources": [],
                "raw_best": c.raw_score or 0.0,
                "_items": [],
            }
        if c.title not in cl["titles"]:
            cl["titles"].add(c.title)
            if _prefer_title(c.title, cl["title"]):
                cl["title"] = c.title
        if c.artist and c.artist not in cl["artists"]:
            cl["artists"].add(c.artist)
            if not cl["artist"]:
                cl["artist"] = c.artist
        if c.date and not cl["date"]:
            cl["date"] = c.date
        if c.year:
            cl["years"].add(c.year)
            cl["year"] = cl.get("year") or c.year
        if c.type == "Album" and cl["type"] != "Album":
            cl["type"] = "Album"
        if not cl["label"] and c.label:
            cl["label"] = c.label
        if not cl["genres"] and c.genres:
            cl["genres"] = list(c.genres)[:5]
        if c.track_count and not cl["track_count"]:
            cl["track_count"] = c.track_count
        if c.disambiguation and not cl["disambiguation"]:
            cl["disambiguation"] = c.disambiguation
        cl["raw_best"] = max(cl["raw_best"], c.raw_score or 0.0)
        cl["sources"].append({"source": provider, "external_id": c.external_id,
                              "url": c.url, "title": c.title, "artist": c.artist})
        cl["_items"].append(c.to_dict())
    out = []
    for cl in clusters.values():
        cl["sources"] = sorted({(s["source"], s["external_id"]): s for s in cl["sources"]}.values(),
                               key=lambda s: (s["source"], s["external_id"]))
        cl["source_names"] = sorted({s["source"] for s in cl["sources"]})
        # sources 里的集合名用来打分
        cl["_source_set"] = set(cl["source_names"])
        cl["titles"] = sorted(cl["titles"])
        cl["artists"] = sorted(cl["artists"])
        cl["years"] = sorted(cl["years"])
        if not cl.get("year") and cl["years"]:
            cl["year"] = cl["years"][0]
        out.append(cl)
    return out


def _public(cl: dict) -> dict:
    """去掉内部字段，给上层/前端/JSON 用的候选摘要。"""
    out = {
        "title": cl.get("title") or "", "artist": cl.get("artist") or "",
        "year": cl.get("year"), "date": cl.get("date"), "type": cl.get("type"),
        "secondary_types": cl.get("secondary_types") or [],
        "track_count": cl.get("track_count"), "genres": cl.get("genres") or [],
        "label": cl.get("label") or "", "disambiguation": cl.get("disambiguation") or "",
        "sources": cl.get("sources") or [],
        "evidence": cl.get("evidence") or {}, "score": cl.get("score", 0.0),
        "missing": cl.get("missing") or [],
        "confidence": round(cl.get("score", 0.0), 3),
    }
    if cl.get("in_library"):
        out["in_library"] = True
        out["album_id"] = cl.get("album_id")
    return out


def candidate_to_seed(cand: dict) -> dict:
    """把候选摘要转成旧链路沿用的 seed 结构（外加 sources / resolution 信息）。"""
    return {
        "title": cand.get("title") or "", "artist": cand.get("artist") or "",
        "year": cand.get("year"), "album_id": None, "in_library": False,
        "scene": (cand.get("genres") or [])[:4], "source": "resolver",
        "confidence": cand.get("confidence") or 0.0,
        "type": cand.get("type"), "sources": cand.get("sources") or [],
        "date": cand.get("date"), "track_count": cand.get("track_count"),
        "missing": cand.get("missing") or [],
    }


class MusicResolver:
    def __init__(self, kb=None, providers=None, llm=None):
        self.kb = kb
        self._providers = providers
        self.llm = llm          # 保留形参只为兼容旧签名；识别实体不使用 LLM

    @property
    def providers(self):
        if self._providers is None:
            mb = None
            if self.kb is not None:
                try:
                    mb = self.kb.music.mb
                except Exception:
                    mb = None
            self._providers = build_providers(mb)
        return self._providers

    # ---------- 本地库 ----------

    def _library(self, q: Query) -> dict | None:
        if self.kb is None:
            return None
        row = self.kb.music.find_in_library(q.title, q.artist or None)
        if not row:
            return None
        try:
            prof = self.kb.music.get(row["id"]) or {}
        except Exception:
            prof = {}
        ext = core.external_ids(self.kb.conn, row["id"]) if getattr(self.kb, "conn", None) else []
        mb_id = None
        try:
            mb_id = core.album_mb_rg_id(self.kb.conn, row["id"])
        except Exception:
            _log.warning("读 album.mb_rg_id 失败 id=%s", row.get("id"), exc_info=True)
        sources = [{"source": e["source"], "external_id": e["external_id"], "url": e.get("url"),
                    "title": row["title"], "artist": row.get("artist_display")} for e in ext]
        if mb_id and not any(s["source"] == "musicbrainz" for s in sources):
            sources.append({"source": "musicbrainz", "external_id": mb_id,
                            "url": f"https://musicbrainz.org/release-group/{mb_id}",
                            "title": row["title"], "artist": row.get("artist_display")})
        sources.append({"source": "library", "external_id": str(row["id"]), "url": None,
                        "title": row["title"], "artist": row.get("artist_display")})
        year = prof.get("year")
        cand = {
            "title": row["title"], "artist": row.get("artist_display") or prof.get("artist") or "",
            "year": year, "date": None, "type": prof.get("type") or "Album",
            "secondary_types": prof.get("secondary_types") or [],
            "track_count": None, "genres": (prof.get("genres") or [])[:5], "label": "",
            "disambiguation": "", "sources": sources,
            "evidence": {"title_sim": 1.0, "artist_match": "library",
                         "sources": ["library"], "score": 1.0},
            "score": 1.0, "missing": [], "confidence": 1.0, "in_library": True,
            "album_id": row["id"],
        }
        return cand

    # ---------- 多策略匹配辅助（2026-12-29 重构） ----------

    def _artist_probes(self, q: Query) -> list[str]:
        """确定性艺人名探测序列：原名 → 内置译名 → 库内别名（学习闭环）。

        只做语言层转换，命中与否仍由目录检索决定；LLM 归一不在这里
        （有网络成本），只在确定性探测全部落空后作为兜底策略。
        """
        a = (q.artist or "").strip()
        if not a:
            return []
        out, seen = [a], {fold(a)}
        for v in (em.builtin_artist_alias(a),):
            if v and fold(v) not in seen:
                out.append(v)
                seen.add(fold(v))
        if self.kb is not None and getattr(self.kb, "conn", None) is not None:
            try:
                from albumdb import store as core
                db_canon = core.find_artist_alias(self.kb.conn, a)
            except Exception:
                db_canon = None
            if db_canon and fold(db_canon) not in seen:
                out.append(db_canon)
                seen.add(fold(db_canon))
        return out

    def _remember_artist_alias(self, alias: str, canonical: str, source: str = "llm") -> None:
        if self.kb is None or not getattr(self.kb, "conn", None):
            return
        if fold(alias) == fold(canonical):
            return
        try:
            from albumdb import store as core
            core.save_artist_alias(self.kb.conn, alias, canonical, source)
            self.kb.conn.commit()
        except Exception:
            _log.warning("艺人别名落库失败 alias=%s → %s", alias, canonical, exc_info=True)

    def _search_round(self, title: str, artist: str | None, q: Query,
                      used: list[str], failed: list[str]
                      ) -> tuple[list[dict], list[dict]]:
        """一轮多源检索 + 聚簇打分。返回 (clusters, valid)。"""
        rows, used_r, failed_r = self._search_all(title, artist)
        for x in used_r:
            if x not in used:
                used.append(x)
        for x in failed_r:
            if x not in failed:
                failed.append(x)
        clusters = [_score_cluster(c, q) for c in _merge(rows)]
        valid = [c for c in clusters if c.get("rejected_reason") is None]
        return clusters, valid

    def _library_fuzzy(self, title: str, limit: int = 4) -> list[dict]:
        """本地库模糊兜底：外部目录全空/全挂时，用 difflib 在库内找近似标题。

        只产出待确认候选（score 封顶），绝不自动匹配——模糊命中不是事实。
        """
        if self.kb is None or not title:
            return []
        try:
            rows = self.kb.conn.execute(
                "SELECT id, title, artist_display FROM album").fetchall()
        except Exception:
            return []
        ft = fold(title)
        if not ft:
            return []
        scored = []
        for r in rows:
            raw_title = r["title"] or ""
            # 截断版本后缀（"(2019 Mix)" 等）再算一次：错拼标题不该被版本名拖低相似度
            rt_bare = fold(re.split(r"[（(]", raw_title)[0])
            rt = fold(raw_title)
            sim = max(difflib.SequenceMatcher(None, ft, rt).ratio(),
                      difflib.SequenceMatcher(None, ft, rt_bare).ratio())
            if sim >= 0.72:      # 与目录层 title_ratio_min 对齐
                scored.append((sim, r))
        scored.sort(key=lambda x: -x[0])
        out = []
        for sim, r in scored[:limit]:
            out.append({
                "title": r["title"], "artist": r["artist_display"] or "",
                "year": None, "date": None, "type": "Album",
                "secondary_types": [], "track_count": None, "genres": [], "label": "",
                "disambiguation": "",
                "sources": [{"source": "library_fuzzy", "external_id": str(r["id"]),
                             "url": None, "title": r["title"],
                             "artist": r["artist_display"] or ""}],
                "evidence": {"title_sim": round(sim, 3), "artist_match": "none",
                             "sources": ["library_fuzzy"], "origin": "library_fuzzy"},
                "score": round(min(0.55, 0.45 * sim + 0.10), 4),
                "missing": [], "confidence": round(min(0.55, 0.45 * sim + 0.10), 3),
                "in_library": True, "album_id": r["id"],
            })
        return out

    def _llm_proposal_candidates(self, context: str, used: list[str], failed: list[str]
                                 ) -> list[dict]:
        """LLM 从原话提议候选实体 → 逐条到目录检索核实。

        只有「目录里真实检索得到、标题贴得上（≥0.85）、艺人也对得上」的提议
        才会成为候选；score 封顶 0.60，一律交用户确认，绝不自动匹配。
        """
        props = em.llm_propose_entities(self.llm, context or "")
        out: list[dict] = []
        for p in props:
            qp = Query(p["title"], p["artist"] or None, p.get("year"), None,
                       em.clean_name(p["title"]))
            rows, used_r, failed_r = self._search_all(p["title"], p["artist"] or None)
            for x in used_r:
                if x not in used:
                    used.append(x)
            for x in failed_r:
                if x not in failed:
                    failed.append(x)
            if not rows:
                continue
            for cl in _merge(rows):
                sc = _score_cluster(cl, qp)
                ev = sc.get("evidence") or {}
                if (sc.get("rejected_reason") is None
                        and ev.get("title_sim", 0) >= 0.85
                        and ev.get("artist_match") in ("exact", "contains", "acronym")):
                    sc["score"] = min(sc.get("score", 0.0), 0.60)
                    sc["evidence"]["origin"] = "llm_proposal"
                    out.append(sc)
                    break
        out.sort(key=lambda c: -c.get("score", 0))
        return out[:5]

    # ---------- 主识别 ----------

    def resolve(self, q: Query, *, include_rejected: bool = True,
                context_text: str = "") -> dict:
        """多策略实体识别（2026-12-29 重构）。

        策略顺序（失败才降级到下一层，绝不一次查不到就断言不存在）：
        S0 本地库精确/别名 → S1 确定性艺人探测（原名/内置译名/库内别名）× 多源检索
        → S2 标题单独再搜 → S3 LLM 归一艺人名再搜（译名/拼写学习闭环）
        → S4 标题强匹配但艺人对不上：降级为待确认候选（不硬拒）
        → S5 LLM 从原话提议候选实体 + 目录核实（描述性输入兜底）
        → S6 本地库模糊兜底（目录不可达时）
        """
        t0 = time.time()
        # S0 本地库精确命中优先（省网络，且这是用户自己的档案）
        lib = self._library(q)
        if lib:
            return {
                "status": "matched", "query": q.to_dict(), "chosen": lib,
                "candidates": [lib], "rejected": [],
                "sources_queried": ["library"], "providers_failed": [],
                "elapsed_ms": int((time.time() - t0) * 1000),
            }

        used: list[str] = []
        failed: list[str] = []
        clusters: list[dict] = []
        valid: list[dict] = []
        catalog_empty = False

        # S1 确定性艺人探测 × 多源检索（无艺人时直接按标题搜）
        any_rows = False
        probes = self._artist_probes(q)
        if probes:
            for probe in probes:
                q_p = Query(q.title, probe, q.year_hint, q.type_hint, q.raw, track=q.track)
                clusters, valid = self._search_round(q.title, probe, q_p, used, failed)
                any_rows = any_rows or bool(clusters)
                if valid:
                    break
        else:
            clusters, valid = self._search_round(q.title, None, q, used, failed)
            any_rows = any_rows or bool(clusters)

        # S2 标题单独再搜（带艺人没结果或全不匹配时）
        if q.artist and not valid:
            clusters, valid = self._search_round(q.title, None, q, used, failed)
            any_rows = any_rows or bool(clusters)

        # S3 LLM 归一艺人名（内置表/库内别名都没接住时才花这次调用）
        if q.artist and not valid:
            norm = em.llm_normalize_artist(self.llm, q.artist)
            if norm and fold(norm) != fold(q.artist):
                q_n = Query(q.title, norm, q.year_hint, q.type_hint, q.raw, track=q.track)
                clusters, valid = self._search_round(q.title, norm, q_n, used, failed)
                any_rows = any_rows or bool(clusters)
                if valid:
                    # 归一只是语言转换：标题不够贴近时不自动认，压到确认档
                    for c in valid:
                        if (c.get("evidence") or {}).get("title_sim", 0) < 0.95:
                            c["score"] = min(c["score"], 0.60)
                    self._remember_artist_alias(q.artist, norm, source="llm")

        # S4 标题强匹配但艺人对不上：不硬拒，降级为待确认候选
        if not valid and q.artist:
            strong = [c for c in clusters
                      if (c.get("rejected_reason") == "artist"
                          and (c.get("evidence") or {}).get("title_sim", 0) >= 0.85)]
            if strong:
                for c in strong:
                    c["evidence"]["artist_match"] = "unverified_artist"
                    c["evidence"]["artist_hint"] = q.artist
                    c["score"] = min(c.get("score") or 0.0, 0.55)
                    c["rejected_reason"] = None
                valid = sorted(strong, key=lambda c: -c["score"])

        # S5 LLM 提议候选 + 目录核实（描述性输入 / 全部字符串策略落空）
        if not valid:
            valid = self._llm_proposal_candidates(context_text or q.raw, used, failed)
            clusters = clusters + valid if valid else clusters

        # S6 本地库模糊兜底：目录全空/全挂，或目录候选全被拒时，
        # 在用户自己的库里找近似标题（score 封顶，只作待确认，绝不自动落库）
        if not valid:
            fuzzy = self._library_fuzzy(q.title)
            if fuzzy:
                valid = fuzzy
                clusters = clusters + fuzzy
                if not used:
                    used.append("library_fuzzy")

        catalog_empty = not any_rows

        valid.sort(key=lambda c: -c["score"])
        rejected = [c for c in clusters
                    if c.get("rejected_reason") is not None
                    and c not in valid]
        rejected.sort(key=lambda c: -c["score"])

        threshold = config.RESOLVER["match_threshold"]
        partial_th = config.RESOLVER["partial_threshold"]
        margin = config.RESOLVER["margin"]
        top_n = config.RESOLVER["max_candidates"]

        status, chosen = "not_found", None
        if valid:
            best = valid[0]
            second = valid[1] if len(valid) > 1 else None
            close = bool(second and best["score"] - second["score"] < margin)
            ev = best["evidence"]
            strong_identity = (ev.get("title_sim", 0) >= 0.90 and
                               (not q.artist or
                                ev.get("artist_match") in ("exact", "contains", "acronym")))
            if best["score"] >= threshold and strong_identity and not close:
                if best["missing"]:
                    status, chosen = "partial_match", best
                else:
                    status, chosen = "matched", best
            elif best["score"] >= partial_th:
                if close:
                    status = "multiple_matches"
                else:
                    status, chosen = "partial_match", best
            elif len(valid) >= 2:
                status = "multiple_matches"
            else:
                status = "not_found"

        return {
            "status": status,
            "query": q.to_dict(),
            "chosen": _public(chosen) if chosen else None,
            "candidates": [_public(c) for c in valid[:top_n]],
            "rejected": [_public(c) for c in rejected[:3]] if include_rejected else [],
            "sources_queried": used,
            "providers_failed": failed,
            "catalog_empty": catalog_empty,
            "elapsed_ms": int((time.time() - t0) * 1000),
        }

    def _search_all(self, title: str, artist: str | None, limit: int = 10
                    ) -> tuple[list[tuple[Candidate, str]], list[str], list[str]]:
        rows: list[tuple[Candidate, str]] = []
        failed: list[str] = []
        used: list[str] = []
        avail = [p for p in self.providers if p.available()]
        if not avail:
            return rows, used, failed

        def run(p):
            try:
                return p.name, p.search(title, artist, limit=limit), None
            except Exception as e:          # 单家失败不影响其他来源
                return p.name, [], str(e)[:120]

        ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(avail)))
        try:
            futs = {ex.submit(run, p): p.name for p in avail}
            done, not_done = concurrent.futures.wait(futs, timeout=12.0)
            for fut in done:
                try:
                    name, got, err = fut.result()
                except Exception as e:
                    failed.append(type(e).__name__)
                    continue
                if err:
                    failed.append(name)
                    continue
                used.append(name)
                for c in got or []:
                    rows.append((c, name))
            for fut in not_done:
                failed.append(futs[fut] or "timeout")
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        return rows, used, failed

    def verify_candidate(self, title: str, artist: str = "", year: int | None = None,
                         type_hint: str | None = None) -> dict:
        """推荐候选的存在性校验：这张专辑在真实目录里到底有没有。

        只有标题与艺人同时在目录里对上（或本地库已有）才算 verified=True；
        候选的艺人/年份/类型以目录事实回填，杜绝 LLM 自己编专辑。
        返回 {"verified": True/False/None, "checked": bool, ...}；None 表示目录全部不可达。
        """
        t = (title or "").strip()
        a = (artist or "").strip()
        if not t:
            return {"verified": False, "checked": False, "reason": "empty_title"}
        q = Query(t, a or None, year, type_hint, f"{a} {t}".strip())
        lib = self._library(q) if a else None
        if lib:
            return {"verified": True, "checked": True, "reason": "library",
                    "title": lib["title"], "artist": lib["artist"], "year": lib.get("year"),
                    "type": lib.get("type"), "genres": lib.get("genres") or [],
                    "sources": lib.get("sources") or [], "album_id": lib.get("album_id"),
                    "score": 1.0}
        rows, used, failed = self._search_all(t, a or None, limit=8)
        if not rows and a:
            rows, used, failed = self._search_all(t, None, limit=8)
        clusters = [_score_cluster(c, q) for c in _merge(rows)]
        valid = sorted([c for c in clusters if c.get("rejected_reason") is None],
                       key=lambda c: -c.get("score", 0))
        checked = bool(used) or (not rows and not failed)
        for c in valid[:1]:
            ev = c.get("evidence") or {}
            kind = ev.get("artist_match")
            strong = (ev.get("title_sim", 0) >= 0.90 and
                      (not a or kind in ("exact", "contains", "acronym")))
            if strong and c.get("score", 0) >= config.RESOLVER["partial_threshold"]:
                return {"verified": True, "checked": True, "reason": "catalog",
                        "title": c["title"], "artist": c["artist"], "year": c.get("year"),
                        "type": c.get("type"), "genres": c.get("genres") or [],
                        "sources": c.get("sources") or [], "score": c.get("score", 0.0)}
        # 目录请求全部失败 → 不知道有没有，不能当成"不存在"
        if not checked and failed:
            return {"verified": None, "checked": False, "reason": "providers_unavailable",
                    "failed": failed}
        return {"verified": False, "checked": True, "reason": "not_in_catalog",
                "failed": failed}

    def resolve_text(self, text: str) -> dict:
        q = parse_query(text)
        if q is None:
            # 解析不出「艺人 的 标题」结构，但像描述性指认（"斑马线封面的那张"）
            # → 把原话交给 LLM 提议层，目录核实后只作待确认候选
            if em.looks_descriptive(text):
                return self.resolve(Query(text, None, None, None, text), context_text=text)
            return {"status": "not_found", "query": {"raw": text or ""}, "chosen": None,
                    "candidates": [], "rejected": [], "sources_queried": [],
                    "providers_failed": [], "elapsed_ms": 0}
        return self.resolve(q, context_text=text)
