"""聊专辑 / 聊艺人 Agent。

这一版的两条硬规则（来自实测）：
1. **聊天不查 MusicBrainz**。不抓 release-group、碟数、曲目、MB 票数与标签。
   同名撞车就是这么来的：用户聊 Rosalía 的《LUX》，库里有 Disappears 的《Lux》，
   按标题一撞，整场对话锚到 2013 年那张后摇上。
2. **外部只取 Pitchfork / RateYourMusic**。聊一张库里没有的专辑时，先把这两家的评价端上来；
   取不到就明说没取到，不编分数、不编引语。
3. 库的作用只剩"共通点"：同艺人、同场景、同年代，以及他自己写过的原话。
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime

from albumdb.util import fold
from ..knowledge_base.extraction import prompts
from ..knowledge_base.knowledge_base import KnowledgeBase
from .base import AgentContext, AgentResponse
from ..knowledge_base.models.preference import AgentReply
from ..knowledge_base.retrieval import preference_search as pref
from . import chat_compose as compose
from . import chat_gates as gates
from . import identity, tools

_log = logging.getLogger(__name__)

_STAR_ABOVE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:分|星)\s*(?:以上|往上|\+)")
_STOP = re.compile(r"(我说过|我评过|我给过|我打过分|我评价过|哪几张|哪些|还记得|我库|库里|"
                   r"总结一下|帮我|告诉我|是什么|的|吗|呢|？|\?)")


# 清点/列表式问法：要的是"库里有哪几张"，不该走全文检索
_LISTING = re.compile(
    r"有哪些|哪些专辑|哪几张|多少张|几张|全部|所有|清单|列表|列一下|都有什么|都有啥|"
    r"盘点|清点|我库里|我的库|我的收藏")


def _clean_keyword(text: str) -> str:
    """刮掉评分、时间、疑问、虚词，留下真正有检索价值的词；只剩虚词就返回空。"""
    t = _STOP.sub(" ", text)
    t = re.sub(r"[\d.]+\s*(?:分|星)\s*(?:以上|往上|\+)?", " ", t)
    t = re.sub(r"(去年|前年|今年|上个?月|上周|最近|听过|听的)", " ", t)
    filler = set("我你他她它的了过有着是在给打评记说这那个些还都也就和与及把被让对从到"
                 "要想想请帮一下哪什怎为什么如何吗呢吧啊很太更最")
    t = "".join(ch for ch in t if ch not in filler)
    t = re.sub(r"[\s，,。？！?、；;：:]+", " ", t).strip()
    return t if len(t) >= 2 else ""


def _date_window(text: str) -> tuple[str | None, str | None]:
    """「去年/前年/今年」→ 时间窗。查库时按评价时间过滤。"""
    year = datetime.now().year
    for word, offset in (("去年", 1), ("前年", 2), ("今年", 0)):
        if word in text:
            y = year - offset
            if offset == 0:
                return f"{y}-01-01", None
            return f"{y}-01-01", f"{y}-12-31"
    return None, None


class ChatAgent:
    name = "chat"
    def __init__(self, kb: KnowledgeBase, llm=None):
        self.kb = kb
        self.llm = llm

    # ---------- 聊这张专辑（2.1：按话题对话，不套固定模板） ----------

    _HINT_PRE = ("我们来聊聊", "我们聊聊", "来聊聊", "聊一聊", "聊一下", "聊聊", "谈一谈",
                 "说说", "说一下", "讲讲", "讲一下", "介绍一下", "介绍", "关于", "这张专辑", "这张")
    _HINT_SUF = ("这张专辑", "这张", "那张", "这首歌", "这盘", "的EP", "的ep", "的专辑", "吧", "呢", "啊")

    @classmethod
    def _clean_hint(cls, h: str) -> str:
        s = (h or "").strip(" 《》「」\"“”'，,。？！?、")
        changed = True
        while changed:
            changed = False
            for p in cls._HINT_PRE:
                if s.startswith(p):
                    s, changed = s[len(p):].strip(), True
            for x in cls._HINT_SUF:
                if s.endswith(x):
                    s, changed = s[:-len(x)].strip(), True
            if s.startswith("是") and len(s) > 2:
                s, changed = s[1:].strip(), True
            for junk in ("年", "月", "日"):
                if s.startswith(junk):
                    s, changed = s[1:].strip(), True
        return s.strip(" 的，,。")

    @staticmethod
    def _looks_like_name(hint: str) -> bool:
        h = (hint or "").strip()
        if len(h) < 2:
            return False
        return not re.search(r"(什么|怎么|为什么|哪|吗|呢|吧|讲究|制作|编曲|概念|叙事|歌词|听感|"
                             r"值得|介绍|讲讲|聊聊|说说|这张|那张)", h)

    # 话题判断：从自然语言里决定这一轮该聊哪一面，不要求用户先选模式
    _TOPIC_RULES = (
        ("track", re.compile(r"(顺序|逐曲|每一?首|哪首|哪几首|曲目|tracklist|按歌|推荐哪首|好听的歌|"
                             r"第[一二三四五六七八九十\d]+首)")),
        ("narrative", re.compile(r"(叙事|故事|概念|讲了什么|讲什么|主题|歌词|剧情|隐喻|"
                                 r"concept|story|narrative)", re.I)),
        ("production", re.compile(r"(制作|编曲|录音|混音|音色|母带|鼓|贝斯|弦乐|音墙|乐器|空间感|"
                                  r"production|arrangement|mixing|sound)", re.I)),
        ("background", re.compile(r"(背景|来路|来历|受谁影响|影响|创作过程|怎么做的|为什么做|采访|"
                                  r"乐队历史|influence|background)", re.I)),
        ("overview", re.compile(r"(聊聊这个|聊一聊|聊聊|介绍一下|介绍|讲讲|讲一下|值不值得听|"
                                r"怎么样|如何|听过吗|是什么来路)")),
    )

    def _topic(self, text: str) -> str:
        t = text or ""
        for name, rx in self._TOPIC_RULES:
            if rx.search(t):
                return name
        return "followup"

    _TOPIC_HINT = {
        "overview": "他只想先整体认识这张：用 2-3 段讲清它是什么声音、什么气质、最值得注意的一点；"
                    "不要逐项报流派/年代/履历，也不要一次把背景与影响全倒出来。",
        "production": "只谈制作这一面：编曲、乐器怎么摆、人声位置、空间与录音质感、混音取舍；"
                      "不要转去讲乐队历史或百科履历。",
        "narrative": "只谈叙事/歌词/概念：主题、歌词与曲序的关系、整张的线索；不要复述制作细节。",
        "track": "聚焦他点名的那首（或曲目里的关键时刻）在整张里的位置与听感；不要逐首过一遍。",
        "background": "谈创作背景、来路、受谁影响、对后来的影响；只用资料卡里有来源的事实。",
        "followup": "接住他上一句判断往下聊：先回应他刚说的点，再补一个新的听感角度；"
                    "不要重复【最近对话】里已经说过的话，也不要重新做一遍整体介绍。",
    }

    # ---------- 身份状态分支 ----------

    @staticmethod
    def _unique_candidates(seed: dict) -> list[dict]:
        res = seed.get("resolution") or {}
        cands = ([res.get("chosen")] if res.get("chosen") else []) + list(res.get("candidates") or [])
        out, seen = [], set()
        for c in cands:
            if not c or not c.get("title"):
                continue
            k = ((c.get("title") or "").lower(), (c.get("artist") or "").lower(), c.get("year"))
            if k in seen:
                continue
            seen.add(k)
            out.append(c)
        return out[:5]

    def _candidate_reply(self, seed: dict, text: str, trace: list[dict],
                         intent: str = "album_chat") -> AgentReply:
        cands = self._unique_candidates(seed)
        status = identity.status_of(seed)
        if status == "partial_match" and cands:
            head = "资料不全，先跟你确认一下是不是这张："
            lines = [head, ""]
            for i, c in enumerate(cands, 1):
                meta = " · ".join(x for x in (
                    c.get("artist"), str(c.get("year")) if c.get("year") else "",
                    c.get("type") or "") if x)
                lines.append(f"{i}. 《{c['title']}》{('— ' + meta) if meta else ''}")
            missing = (cands[0].get("missing") or [])
            if missing:
                zh = {"artist": "艺人", "year": "年份"}
                lines.append("缺：" + "、".join(zh.get(m, m) for m in missing))
            lines += ["", "回「是」或序号我就接着聊；不对就说准确的名字。"]
        else:
            lines = ["这个名字能对上的不止一张，你要聊的是哪张？", ""]
            for i, c in enumerate(cands, 1):
                meta = " · ".join(x for x in (
                    c.get("artist"), str(c.get("year")) if c.get("year") else "",
                    c.get("type") or "") if x)
                lines.append(f"{i}. 《{c['title']}》{('— ' + meta) if meta else ''}")
            lines += ["", "回我序号就行。"]
        trace.append(tools.trace("resolver", f"{status} → {len(cands)} 个候选待确认"))
        return AgentReply(intent=intent, text="\n".join(lines), trace=trace,
                          data={"pending": {"kind": "resolver_pick", "candidates": cands,
                                            "intent": intent, "source_text": text},
                                "resolution_status": status})

    def _not_found_reply(self, seed: dict, text: str, trace: list[dict],
                         intent: str = "album_chat") -> AgentReply:
        res = seed.get("resolution") or {}
        trace.append(tools.trace("resolver", "not_found（未命中任何可靠实体）"))
        if res.get("needs_context"):
            return AgentReply(intent=intent, trace=trace,
                              text="还没接上上一张。先把专辑名（最好带艺人）告诉我，我们再往下聊。")
        q = res.get("query") or {}
        tried = res.get("sources_queried") or []
        failed = res.get("providers_failed") or []
        name = seed.get("title") or q.get("raw") or text[:20]
        if failed and not tried:
            return AgentReply(intent=intent, trace=trace,
                              text=f"音乐目录这会儿没连上，暂时没法确认《{name}》。稍后再试一次，"
                                   "或者把艺人名一起给我。")
        return AgentReply(intent=intent, trace=trace,
                          text=f"音乐目录里没找到《{name}》的可靠匹配——搜不到不等于不存在。"
                               "把艺人名和大概年份一起说（比如「聊聊 X 的《Y》2025 年」）我再找一次；"
                               "也可以说「手动建档《Y》- 艺人」自己建一张。",
                          data={"resolution_status": "not_found",
                                "pending": {"kind": "need_title", "intent": intent,
                                            "source_text": text}})

    # ---------- 资料层 ----------

    def _collect_research(self, seed: dict, topic: str) -> dict:
        """收集带来源的资料卡：身份、曲目、乐评、背景。库内专辑不强制外探乐评。"""
        in_lib = bool(seed.get("in_library"))
        focus = {"production": "production", "background": "background"}.get(topic, "overview")
        target = {"title": seed.get("title") or "", "artist": seed.get("artist") or "",
                  "year": seed.get("year"), "album_id": seed.get("album_id"),
                  "type": seed.get("type"), "genres": seed.get("scene") or [],
                  "label": seed.get("label") or "", "sources": seed.get("sources") or []}
        try:
            from ..music import research as research_mod
            got = research_mod.collect(
                self.kb, target, focus=focus,
                include_reviews=not in_lib,
                use_web=bool(self.kb) and not in_lib,
                editorial_fn=(lambda *a, **k: None) if in_lib else None)
        except Exception as e:
            _log.warning("资料收集失败，降级为空资料卡：%s", e, exc_info=True)
            got = {"identity": target, "tracks": [], "tracklist": "", "reviews": [],
                   "backgrounds": [], "sources": [], "missing": ["research_unavailable"],
                   "cached": False, "error": type(e).__name__}
        if seed.get("year") is None and (got.get("identity") or {}).get("year"):
            seed["year"] = got["identity"]["year"]
        return got

    @staticmethod
    def _research_block(research: dict | None) -> str:
        return compose.research_block(research)

    @staticmethod
    def _research_as_editorial(research: dict | None) -> dict | None:
        return compose.research_as_editorial(research)

    def _recent_dialogue(self, sess: dict | None) -> str:
        return compose.recent_dialogue(self.kb, sess)

    # ---------- 聊专辑入口 ----------

    def album_chat(self, text: str, slots: dict, sess: dict | None = None) -> AgentReply:
        t0 = time.time()
        trace: list[dict] = []
        slots = slots or {}
        sess = sess or {}

        # 专辑对比与聊专辑共用入口，按句式分流
        if slots.get("compare") or self._COMPARE.search(text or ""):
            cmp = self._try_compare(text, slots, sess, trace)
            if cmp is not None:
                return cmp
            return AgentReply(intent="album_chat", trace=trace,
                              text="想比较哪两张？把两张的完整名字一起说，"
                                   "比如「比较一下《In Rainbows》和《A Moon Shaped Pool》」。")

        seed = identity.resolve(self.kb, self.llm, text, slots, sess)
        status = identity.status_of(seed)
        where = "库内 #%s" % seed["album_id"] if seed.get("album_id") else "库外"
        trace.append(tools.trace(
            "identity",
            f"《{seed.get('title') or '?'}》{seed.get('artist') or '艺人待确认'} · {where} → {status}"
            if status == "matched" else
            f"《{seed.get('title') or '?'}》→ {status}",
            ms=int((time.time() - t0) * 1000)))

        if status in ("multiple_matches", "partial_match"):
            return self._candidate_reply(seed, text, trace, "album_chat")
        if status == "not_found":
            # 可能是没点名的新专辑：先看有没有像名字的线索（转艺人）
            hint = self._clean_hint(slots.get("album_hint") or "")
            if not hint and any(k in (text or "") for k in ("乐队", "主唱", "歌手", "艺人", "组合", "成员")):
                from ..knowledge_base.extraction.review_extractor import guess_title_hints
                hint = next((h for h in guess_title_hints(text) if self._looks_like_name(h)), "")
            if hint and self._looks_like_name(hint) and any(
                    k in (text or "") for k in ("乐队", "主唱", "歌手", "艺人", "组合", "成员")):
                return self.artist_chat(text, {"artist_hint": hint})
            return self._not_found_reply(seed, text, trace, "album_chat")

        topic = self._topic(text)
        trace.append(tools.trace("topic", f"本轮话题：{topic}"))

        common = self._library_common(seed)
        trace.append(tools.trace(
            "library_common",
            f"同艺人 {len(common['same_artist'])} / 同场景 {len(common['same_scene'])} / "
            f"同年代 {len(common['same_era'])}"))

        my = None
        if seed.get("album_id"):
            try:
                eff = self.kb.reviews.effective(seed["album_id"]) or {}
            except Exception:
                _log.warning("读库内评价失败 album=%s", seed.get("album_id"), exc_info=True)
                eff = {}
            if eff:
                my = {"stars": eff.get("rating"), "body": (eff.get("body") or "")[:300]}
        # 自带档案里的原话也可作为对话历史的一部分
        research = self._collect_research(seed, topic)
        trace.append(tools.trace(
            "research",
            ("资料卡："
             + "、".join(x for x in (
                 f"曲目 {len(research.get('tracks') or [])}" if research.get("tracks") else "",
                 f"乐评 {len(research.get('reviews') or [])}" if research.get("reviews") else "",
                 f"背景 {len(research.get('backgrounds') or [])}" if research.get("backgrounds") else "",
             ) if x)) if (research.get("tracks") or research.get("reviews") or research.get("backgrounds"))
            else "资料卡无新增（只靠已有档案与判断）",
            ok=True))

        if self.llm and self.llm.available:
            answer = self._compose_llm(text, seed, common, research, my, topic, sess)
        else:
            answer = self._compose_rule(seed, common, research, my, topic)
        answer = self._scrub(answer)
        answer = self._anchor(answer, seed.get("artist") or "")
        answer = self._fact_guard(answer, self._research_as_editorial(research),
                                  my, seed.get("year"))

        facts = {"title": seed["title"], "artist": seed.get("artist") or "",
                 "year": seed.get("year"), "album_id": seed.get("album_id"),
                 "in_library": bool(seed.get("in_library")),
                 "scene": seed.get("scene") or [], "type": seed.get("type")}
        return AgentReply(
            intent="album_chat", text=answer,
            data={"facts": facts,
                  "topic": topic,
                  "research": {"sources": research.get("sources") or [],
                               "missing": research.get("missing") or [],
                               "cached": bool(research.get("cached"))},
                  "common": {k: common[k] for k in ("same_artist", "same_scene", "same_era")},
                  "cited_reviews": [x["album_id"] for x in
                                    common["same_artist"] + common["same_scene"]][:5]},
            trace=trace)

    # ---------- 库内共通点 ----------

    def _library_common(self, seed: dict) -> dict:
        out = {"same_artist": [], "same_scene": [], "same_era": []}
        try:
            cards = self.kb.music.query(limit=200)
        except Exception:
            _log.warning("读库内专辑失败，共通点留空", exc_info=True)
            return out
        aid = seed.get("album_id")
        artist_f = fold(seed.get("artist") or "")
        scene_f = {fold(s) for s in (seed.get("scene") or []) if s}
        year = seed.get("year")

        for c in cards:
            if aid and c.album_id == aid:
                continue
            cf = fold(c.artist or "")
            if artist_f and cf and (artist_f in cf or cf in artist_f):
                out["same_artist"].append(self._brief(c, "同艺人"))
                continue
            if scene_f and {fold(g) for g in (c.genres or [])} & scene_f:
                out["same_scene"].append(self._brief(c, "同场景"))
                continue
            if year and c.year and abs(int(c.year) - int(year)) <= 4:
                out["same_era"].append(self._brief(c, "同年代"))

        for k, cap in (("same_artist", 3), ("same_scene", 2), ("same_era", 2)):
            out[k] = out[k][:cap]
        return out

    def _brief(self, card, why: str) -> dict:
        eff = self.kb.reviews.effective(card.album_id) or {}
        return {"album_id": card.album_id, "title": card.title, "artist": card.artist,
                "year": card.year, "genres": (card.genres or [])[:3],
                "stars": eff.get("rating"), "body": (eff.get("body") or "").strip()[:140],
                "why": why}

    # ---------- 组稿 ----------

    @staticmethod
    def _common_block(common: dict) -> str:
        return compose.common_block(common)

    @staticmethod
    def _editorial_block(ed: dict | None, in_library: bool = False) -> str:
        return compose.editorial_block(ed, in_library=in_library)

    def _compose_llm(self, question: str, seed: dict, common: dict,
                     research: dict | None, my: dict | None,
                     topic: str = "overview", sess: dict | None = None) -> str:
        scene = "／".join(seed.get("scene") or []) or "未标注"
        in_lib = bool(seed.get("in_library"))
        src = "库里你自己的档案" if in_lib else "目录与乐评资料"
        head = (f"《{seed['title']}》{seed.get('artist') or ''}"
                f"（{seed.get('year') or '年代未知'}）· 坐标：{scene} ｜ 来源：{src}")

        user = (f"用户问：{question}\n\n"
                f"【这一张】{head}\n\n"
                f"【资料卡】\n{self._research_block(research)}\n\n"
                f"【库内共通点】\n{self._common_block(common)}")
        if my:
            user += (f"\n\n【他自己对这张写过】"
                     f"{'★' + format(my['stars'], 'g') if my.get('stars') is not None else '未打分'}"
                     f"：“{my.get('body') or ''}”")
        user += f"\n\n【最近对话】\n{self._recent_dialogue(sess)}"
        user += (f"\n\n【这轮话题】{self._TOPIC_HINT.get(topic, self._TOPIC_HINT['followup'])}\n"
                 "【硬约束】只回答当前话题；资料卡没有的具体事实（人名/年份/分数/榜单）一个字都不编；"
                 "不要汇报后台怎么查资料，也不要写“没找到/资料有限”。")

        try:
            return self.llm.chat([{"role": "system", "content": prompts.ALBUM_CHAT_SYSTEM},
                                  {"role": "user", "content": user}],
                                 temperature=0.7, max_tokens=2000).strip()
        except Exception:
            _log.warning("聊专辑模型组稿失败，降级离线规则", exc_info=True)
            return self._compose_rule(seed, common, research, my, topic)

    # 自述式废话 / 套话 / 无来源编造的确定性兜底（与提示词互补）



    @classmethod
    def _fact_guard(cls, text: str, ed: dict | None = None,
                    my: dict | None = None, year: int | None = None) -> str:
        return gates.fact_guard(text, ed, my, year)


    @classmethod
    def _anchor(cls, text: str, artist: str) -> str:
        return gates.anchor(text, artist)

    @classmethod
    def _scrub(cls, text: str) -> str:
        return gates.scrub(text)

    def _compose_rule(self, seed: dict, common: dict, research: dict | None,
                      my: dict | None, topic: str = "overview") -> str:
        return compose.compose_rule(seed, common, research, my, topic)

    # ---------- 专辑对比 ----------

    _COMPARE = re.compile(r"(对比|比较|PK|pk|比一比|放在一起听)")
    _SPLIT2 = re.compile(r"\s*(?:和|与|跟|以及|vs\.?|VS\.?|Vs\.?|、|／|/)\s*")

    def _parse_two_albums(self, text: str) -> tuple[str, str] | None:
        t = (text or "").strip()
        quoted = re.findall(r"《([^》]{1,80})》", t)
        if len(quoted) >= 2:
            return quoted[0].strip(), quoted[1].strip()
        t2 = re.sub(r"^(?:请|帮我|你)?\s*(?:对比|比较|比一比|PK|pk)\s*(?:一下|下)?\s*", "", t)
        t2 = re.sub(r"[？?。!！]\s*$", "", t2).strip()
        parts = self._SPLIT2.split(t2)
        if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
            return parts[0].strip(" ，,的"), parts[1].strip(" ，,的")
        return None

    def _resolve_compare_side(self, hint: str, orig_text: str) -> dict:
        from ..music.resolver import parse_query
        q = parse_query(hint)
        seed = identity.resolve(self.kb, self.llm, f"聊聊 {hint}", {"album_hint": hint}, {})
        if identity.status_of(seed) == "matched" and seed.get("title"):
            return seed
        # 从原句里试着按「艺人 的 专辑」解析
        if q and q.artist and q.title:
            seed2 = identity.resolve(self.kb, self.llm, f"聊聊 {q.artist} 的 {q.title}",
                                     {"album_hint": f"{q.artist} 的 {q.title}"}, {})
            if identity.status_of(seed2) == "matched":
                return seed2
        return {"title": hint, "artist": "", "status": identity.status_of(seed),
                "resolution": seed.get("resolution") or {}, "sources": []}

    def _compare_missing(self, hint: str, seed: dict, other_hint: str,
                         text: str, trace: list[dict]) -> AgentReply:
        cands = self._unique_candidates(seed)
        if cands:
            lines = [f"「{hint}」能对上好几张，先确认是哪张：", ""]
            for i, c in enumerate(cands, 1):
                lines.append(f"{i}. 《{c['title']}》— {c.get('artist') or ''}"
                             f"（{c.get('year') or '年份未知'}）")
            lines += ["", "回我序号就行，确认完接着对比。"]
            pending = {"kind": "resolver_pick", "candidates": cands, "intent": "album_chat",
                       "compare": True, "compare_other": other_hint, "source_text": text}
        else:
            lines = [f"「{hint}」在音乐目录里没找到可靠匹配。对比需要两张都确认，"
                     "把艺人名一起带上再说一次。"]
            pending = None
        trace.append(tools.trace("compare", f"「{hint}」未确认 → {identity.status_of(seed)}"))
        data = {"compare_missing": hint}
        if pending:
            data["pending"] = pending
        return AgentReply(intent="album_chat", text="\n".join(lines), trace=trace, data=data)

    def _try_compare(self, text: str, slots: dict, sess: dict, trace: list[dict]) -> AgentReply | None:
        seeds: list[dict] = []
        chosen = slots.get("resolver_choice")
        other = slots.get("compare_other")
        if slots.get("compare") and chosen and other:
            # 上一轮在候选里挑了一张：这张直接用选择结果，另一张再解析
            from ..music.resolver import candidate_to_seed
            seed = candidate_to_seed(chosen)
            seed["status"] = "matched"
            seed = identity.attach_library(self.kb, seed)
            other_seed = self._resolve_compare_side(other, text)
            if identity.status_of(other_seed) != "matched":
                return self._compare_missing(other, other_seed, seed.get("title") or "", text, trace)
            seeds = [seed, other_seed]
            pair = None
        else:
            pair = self._parse_two_albums(text)
            if not pair:
                return None
            for i, hint in enumerate(pair):
                seed = self._resolve_compare_side(hint, text)
                if identity.status_of(seed) != "matched":
                    return self._compare_missing(hint, seed, pair[1 - i], text, trace)
                seeds.append(seed)
            trace.append(tools.trace("compare", f"《{seeds[0]['title']}》 vs 《{seeds[1]['title']}》"))

        sides = []
        for seed in seeds:
            research = self._collect_research(seed, "overview")
            my = None
            if seed.get("album_id"):
                eff = self.kb.reviews.effective(seed["album_id"]) or {}
                if eff:
                    my = {"stars": eff.get("rating"), "body": (eff.get("body") or "")[:400]}
            sides.append({"seed": seed, "research": research, "my": my})
            trace.append(tools.trace(
                "research", f"《{seed['title']}》资料卡：曲目{len(research.get('tracks') or [])} "
                            f"乐评{len(research.get('reviews') or [])}"))

        if self.llm and self.llm.available:
            answer = self._compose_compare_llm(text, sides)
        else:
            answer = self._compose_compare_rule(sides)
        answer = self._scrub(answer)
        ed = self._research_as_editorial({"reviews": (sides[0]["research"].get("reviews") or [])
                                          + (sides[1]["research"].get("reviews") or [])})
        answer = self._fact_guard(answer, ed, None, None)
        return AgentReply(
            intent="album_chat", text=answer, trace=trace,
            data={"compare": [{"title": s["seed"].get("title"),
                               "artist": s["seed"].get("artist"),
                               "year": s["seed"].get("year"),
                               "album_id": s["seed"].get("album_id"),
                               "in_library": bool(s["seed"].get("in_library"))} for s in sides],
                  "compare_sources": [s["research"].get("sources") or [] for s in sides]})

    def _compose_compare_llm(self, question: str, sides: list[dict]) -> str:
        blocks = []
        for i, s in enumerate(sides, 1):
            seed = s["seed"]
            b = (f"专辑 {i}：《{seed['title']}》{seed.get('artist') or ''}"
                 f"（{seed.get('year') or '年代未知'}）\n"
                 f"资料卡：\n{self._research_block(s['research'])}")
            if s.get("my"):
                m = s["my"]
                b += (f"\n他自己评过："
                      f"{'★' + format(m['stars'], 'g') if m.get('stars') is not None else '未打分'}"
                      f"：“{m.get('body') or ''}”")
            blocks.append(b)
        user = (f"用户问：{question}\n\n" + "\n\n".join(blocks)
                + "\n\n【硬约束】按同一组维度并排比较（制作/编曲/混音空间、人声处理、节奏与结构、"
                  "整体氛围），最后落到他个人的偏好；资料卡没有的事实一个字都不编。")
        try:
            return self.llm.chat([{"role": "system", "content": prompts.ALBUM_COMPARE_SYSTEM},
                                  {"role": "user", "content": user}],
                                 temperature=0.65, max_tokens=1600).strip()
        except Exception:
            _log.warning("对比模型组稿失败，降级离线规则", exc_info=True)
            return self._compose_compare_rule(sides)

    @staticmethod
    def _compose_compare_rule(sides: list[dict]) -> str:
        return compose.compose_compare_rule(sides)

    # ---------------- 艺人 / 乐队 ----------------

    _ART_WORD = re.compile(r"(?:介绍|讲讲|讲一下|说说|聊聊)\s*(?:一下)?\s*(.+?)(?:吧|吗|呢|$)")
    _ART_SUFFIX = re.compile(r"(这个乐队|这支乐队|乐队|这个组合|组合|的主唱|主唱|的成员|成员|"
                             r"是个什么|是什么|这个人|的歌手|歌手|的艺人|艺人)")

    def _artist_name(self, text: str, slots: dict) -> str:
        name = (slots.get("artist_hint") or "").strip()
        if name:
            return self._clean_artist(name)
        m = re.search(r"[A-Za-z\u00C0-\u024F][A-Za-z0-9\u00C0-\u024F .'&\-]{1,30}", text or "")
        if m:
            return self._clean_artist(m.group(0))
        m = self._ART_WORD.search(text or "")
        if m:
            return self._clean_artist(m.group(1))
        return ""

    @classmethod
    def _clean_artist(cls, name: str) -> str:
        n = (name or "").strip(" 《》，,。？！?")
        n = cls._ART_SUFFIX.sub("", n)
        return n.strip(" 的，,")

    def artist_chat(self, text: str, slots: dict) -> AgentReply:
        trace: list[dict] = []
        name = self._artist_name(text, slots)
        if not name:
            return AgentReply(intent="artist_chat", trace=trace,
                              text="想聊哪位艺人？说名字就行，比如「介绍一下 The Smiths」。")

        key = fold(name)
        mine: list[dict] = []
        try:
            cards = self.kb.music.query(limit=200)
        except Exception:
            _log.warning("读库内专辑失败，艺人交集留空", exc_info=True)
            cards = []
        for c in cards:
            cf = fold(c.artist or "")
            if key and cf and (key in cf or cf in key):
                mine.append(self._brief(c, "同艺人"))
        trace.append(tools.trace("library_common",
                                 f"你库里有 {len(mine)} 张 {name} 的唱片"
                                 + ("，其中 " + str(sum(1 for x in mine if x['stars'] is not None))
                                    + " 张打过分" if mine else "")))

        if self.llm and self.llm.available:
            answer = self._compose_artist_llm(text, name, mine)
        else:
            answer = self._compose_artist_rule(name, mine)
        return AgentReply(intent="artist_chat", text=answer, trace=trace,
                          data={"artist": name, "library": mine})

    def _compose_artist_llm(self, question: str, name: str, mine: list[dict]) -> str:
        overlap = "；".join(
            f"《{m['title']}》{('★' + format(m['stars'], 'g')) if m.get('stars') is not None else '未打分'}"
            + (f"，他说“{(m['body'] or '')[:50]}”" if m.get("body") else "")
            for m in mine) or "无"
        user = (f"用户问：{question}\n\n艺人：{name}\n\n"
                f"【库内交集】{overlap}")
        try:
            return self.llm.chat([{"role": "system", "content": prompts.ARTIST_CHAT_SYSTEM},
                                  {"role": "user", "content": user}],
                                 temperature=0.6, max_tokens=1400).strip()
        except Exception:
            _log.warning("聊艺人模型组稿失败，降级离线规则", exc_info=True)
            return self._compose_artist_rule(name, mine)

    @staticmethod
    def _compose_artist_rule(name: str, mine: list[dict]) -> str:
        return compose.compose_artist_rule(name, mine)

    # ---------- 查库 ----------

    def library_query(self, text: str) -> AgentReply:
        from ..knowledge_base.extraction import signals
        from ..knowledge_base.models.review import DIM_ZH

        trace: list[dict] = []
        genre = next((g for g in self.kb.music.genre_vocab()
                      if g and g.lower() in text.lower()), None)
        star_min = None
        m = _STAR_ABOVE.search(text)
        if m:
            v = float(m.group(1))
            star_min = v / 2 if v > 5 else v
        since, until = _date_window(text)
        dims = {k: v for k, v in signals.extract_dims(text).items() if v != 0}
        keyword = _clean_keyword(text)

        # 「我库里有哪些专辑」「一共多少张」——这是要清点，不是检索某句原话。
        if not (genre or star_min or since or dims) and _LISTING.search(text):
            cards = self.kb.music.query(limit=60)
            trace.append(tools.trace("db_query", f"清点全部 → {len(cards)} 张"))
            if not cards:
                return AgentReply(intent="library_query",
                                  text="库还是空的。说一句「听了 X，我给 Y 分」就能开张。",
                                  trace=trace)
            lines = [f"你库里现在有 {len(cards)} 张专辑：", ""]
            for i, c in enumerate(cards, 1):
                star = f"★{c.stars:g}" if c.stars is not None else "未评分"
                meta = " · ".join(x for x in (c.artist, str(c.year) if c.year else "",
                                              "/".join(c.genres[:2])) if x)
                lines.append(f"{i}. 《{c.title}》{meta}　{star}")
            lines += ["", "要看某一张的细节，直接说专辑名；想看全部评价就去「我的专辑库」抽屉，"
                          "或者让我导 Excel。"]
            return AgentReply(intent="library_query", text="\n".join(lines),
                              data={"rows": [c.model_dump() for c in cards]}, trace=trace)

        if not (keyword or genre or star_min or since or dims):
            return AgentReply(intent="library_query",
                              text="想查点什么？比如「我给过 4 星以上的」「我说过后半张不行的」。",
                              trace=trace)

        base = dict(genre=genre, star_min=star_min, since=since, until=until, limit=8)
        rows: list[dict] = []
        how = ""

        # 「后半张不行的」这类问法，本质是查某个维度的负向评价，不是查字符串
        if dims:
            dim, pol = max(dims.items(), key=lambda kv: abs(kv[1]))
            rows = tools.tool_review_search(self.kb, "", dim=dim, polarity=pol, **base)
            how = f"维度 {DIM_ZH.get(dim, dim)}{pol:+d}"
        if not rows and keyword:
            rows = tools.tool_review_search(self.kb, keyword, **base)
            how = f"关键词「{keyword}」"
        if not rows and (genre or star_min or since):
            rows = tools.tool_review_search(self.kb, "", **base)
            how = "仅结构化条件（流派/星级/时间）"

        trace.append(tools.trace("review_search", f"{how or '无条件'} → {len(rows)} 条"))

        if not rows and ("最喜欢" in text or "最高" in text or "最好" in text):
            top = pref.top_rated_albums(self.kb.conn, 6)
            trace.append(tools.trace("db_query", f"改走高分榜，取前 {len(top)} 张"))
            lines = ["你打分最高的几张：", ""]
            for i, r in enumerate(top, 1):
                lines.append(f"{i}. 《{r['title']}》{r['artist_display'] or ''}（{r['release_year'] or ''}）"
                             f"★{r['rating']:g}")
            return AgentReply(intent="library_query", text="\n".join(lines),
                              data={"rows": top}, trace=trace)

        if not rows:
            return AgentReply(intent="library_query",
                              text="库里没检索到相关内容。换个说法，或者先让我把相关专辑录进来。",
                              trace=trace)

        if self.llm and self.llm.available:
            try:
                ctx = self.kb.retriever.context_block(
                    [{"text": f"《{r['title']}》{r['artist'] or ''}（{r['created_at'][:10]}）"
                              f"{r['stars'] if r['stars'] is not None else '未评分'}星：{r['body']}",
                      "citation": f"review#{r['review_id']}", "album_id": r["album_id"],
                      "review_id": r["review_id"], "date": r["created_at"][:10]} for r in rows])
                ans = self.llm.chat([
                    {"role": "system", "content": "你是用户音乐笔记的检索助手。"
                                                  "基于给出的原话回答，不要编造。中文，200字以内，"
                                                  "引用时带上专辑名和日期。"},
                    {"role": "user", "content": f"问题：{text}\n\n{ctx}"}], temperature=0.3)
                return AgentReply(intent="library_query", text=ans.strip(),
                                  data={"rows": rows, "cited_reviews": [r["review_id"] for r in rows]},
                                  trace=trace)
            except Exception:
                _log.warning("查库模型总结失败，降级原文列表", exc_info=True)

        lines = [f"你提到过 {len(rows)} 条：", ""]
        for r in rows[:8]:
            star = f"★{r['stars']:g}" if r["stars"] is not None else "未打星"
            lines.append(f"· {r['created_at'][:10]} {star} 《{r['title']}》{r['artist'] or ''}")
            lines.append(f"　“{r['body']}”")
        return AgentReply(intent="library_query", text="\n".join(lines),
                          data={"rows": rows, "cited_reviews": [r["review_id"] for r in rows]},
                          trace=trace)

    # ---------- 兜底 ----------

    def run_task(self, ctx: AgentContext) -> AgentResponse:
        """统一接口（Phase 3 / G9）：ChatAgent 按意图分派到三个方法。"""
        intent = ctx.task.intent
        if intent == "library_query":
            reply = self.library_query(ctx.message)
        elif intent == "artist_chat":
            reply = self.artist_chat(ctx.message, ctx.routed)
        elif intent == "album_chat":
            reply = self.album_chat(ctx.message, ctx.routed, ctx.sess)
        else:
            reply = self.smalltalk()
        return AgentResponse(
            success=True, agent=self.name,
            intent=getattr(reply, 'intent', intent) or intent,
            message=reply.text,
            data=reply.data or {},
            trace=reply.trace or [],
            metadata={'evidence': (reply.data or {}).get('evidence')},
        )

    def smalltalk(self) -> AgentReply:
        return AgentReply(intent="smalltalk", text=(
            "我是 Sonic Atlas——你这套听歌档案的管家，也是唯一会跟你顶嘴的那个。\n\n"
            "我记住的不只是你给过几分，而是你为什么给这个分：你说《Kid A》\n"
            "“留白控制得离谱”，说《Discovery》“后面泄气”，说《In Rainbows》\n"
            "“后半张发散”。这些原话是硬证据，我会拿它们当推荐的理由，\n"
            "而不是丢一句“因为你喜欢摇滚”。\n\n"
            "聊一张新唱片时，我先把 Pitchfork 或 RateYouMusic 怎么说端给你，\n"
            "再讲我自己的判断；你库里能对上的唱片，我会点名说清是哪一张。\n\n"
            "说错了就说“更正”，我留版本、不覆盖；想删就直说，我会先问你一次。\n"
            "开口吧——一句听完的感受就够。"))