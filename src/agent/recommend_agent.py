"""推荐 Agent：种子专辑 → 声音坐标 → 同轴候选 → 硬过滤 → 口味微调。

旧版为什么会推出一堆无关的东西：它把"刚聊的专辑"当成一个 MusicBrainz 标签集合，
再从整库画像里拿主力流派去补方向。一旦锚点认错（Rosalía 的《LUX》认成 Disappears 的《Lux》），
标签就是 post-rock / math rock，候选自然全是那一挂——和用户聊的那张毫无关系。

现在方向只有一个来源：**种子专辑本身**。先让模型拆出它的坐标（语言/场景/制作/人声/律动/年代），
再让它在同一坐标上找真实的唱片；用户的口味只用来排序，不用来定方向，也不再从库里"翻"。
"""
from __future__ import annotations

import logging
import re
import time

from .base import AgentContext, AgentResponse
from albumdb import store as db
from albumdb.util import fold, norm_title
from .. import config
from ..knowledge_base.extraction import prompts
from ..knowledge_base.analysis import preference_memory as pm
from ..knowledge_base.models.preference import (AgentReply, Candidate, PlanStep,
                                                PreferenceProfile, Recommendation)
from ..knowledge_base.retrieval import preference_search as pref
from ..music.recommendation import (collect_local_candidates, rank,
                                    verify_candidates)
from ..music.resolver import MusicResolver
from . import identity, tools

_log = logging.getLogger(__name__)

_LIST_HINT = ("data", "items", "results", "list", "reasons", "candidates", "cards",
              "recommendations", "albums", "output", "array")


def _as_items(data) -> list[dict]:
    """模型给的"数组"经常被塞进各种壳里，全部摊平成一个 item 列表。"""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for k in _LIST_HINT:
        v = data.get(k)
        if isinstance(v, list):
            return [x for x in v if isinstance(x, dict)]
    if data and all(isinstance(v, dict) for v in data.values()):
        rows = list(data.values())
        if any(("reason" in v or "why" in v or "intro" in v or "shared" in v) for v in rows):
            return sorted(rows, key=lambda v: str(v.get("index") or ""))
    if any(k in data for k in ("reason", "why", "intro", "summary")):
        return [data]
    return []


class RecommendAgent:
    name = "recommend"
    def __init__(self, kb, llm=None, resolver=None):
        self.kb = kb
        self.llm = llm
        self._resolver = resolver          # 测试可注入；默认 MusicResolver(kb)
        self._llm_notes: list[str] = []
        self._lead = ""
        self._axes: list[str] = []
        self._seed: dict = {}
        self._request: str = ""
        self._taste: dict = {}
        self._verified_dropped = 0

    _GENERIC_REQ = re.compile(r"(推荐|来点|找|想听|换点|新的|类似|差不多|有什么|一些|几张|张专辑|下)")
    # 这些词说明用户在指「上一张/刚才那张」；没有会话上下文时不能随便拿最高分顶上
    _REFER_REQ = re.compile(r"(类似的|差不多的|同路的|同路子的|这样的|这种的|一样的|这张|那张|这一张)")
    _QUOTED = re.compile(r"[《「『\"“][^》」』\"”]{1,80}[》」』\"”]")

    def _make_resolver(self):
        if self._resolver is not None:
            return self._resolver
        return MusicResolver(self.kb, llm=self.llm)

    # ---------------- 执行 ----------------

    def run_task(self, ctx: AgentContext) -> AgentResponse:
        """统一接口（Phase 3 / G9）。"""
        reply = self.run(ctx.message, ctx.routed, ctx.sess,
                         trace_sink=ctx.task.trace)
        return AgentResponse(
            success=True, agent='self.name',
            intent=getattr(reply, 'intent', ctx.task.intent) or ctx.task.intent,
            message=reply.text,
            data=reply.data or {},
            trace=reply.trace or [],
            metadata={'evidence': (reply.data or {}).get('evidence')},
        )

    def run(self, text: str, slots: dict, sess: dict | None = None,
            trace_sink: list | None = None) -> AgentReply:
        t0 = time.time()
        # trace_sink（Phase 6）：编排层传入共享列表，9 步 plan 边执行边追加，
        # SSE 据此实现逐事件推送；独立调用时不传，行为不变。
        trace: list[dict] = trace_sink if trace_sink is not None else []
        profile = self.kb.analyzer.analyze()

        seed = identity.resolve(self.kb, self.llm, text, slots, sess)
        status = identity.status_of(seed)
        if status in ("multiple_matches", "partial_match"):
            return self._candidate_reply(seed, text, trace)
        if status != "matched" or not seed.get("title"):
            # 没点名（「给我推荐几张」）→ 用他分最高的一张当种子；
            # 点名了但目录里对不上 → 如实说没找到，不悄悄换成别的专辑
            generic = bool(self._GENERIC_REQ.search(text or "")) and "《" not in (text or "")
            title = seed.get("title") or ""
            referential = bool(self._REFER_REQ.search(text or "")) and not self._QUOTED.search(text or "")
            if referential and (generic or not title):
                # 「推荐类似的」本该沿用上一张；上下文丢了就停下来问，绝不拿最高分那张顶替
                trace.append(tools.trace("anchor", "指代上一张，但当前会话里没有上一张 → 先问清参照"))
                return AgentReply(intent="recommend", trace=trace,
                                  text="想按哪一张来找类似的？把专辑名或艺人一起说，"
                                       "比如「和 Candy Claws 的《Ceres & Calypso in the Deep Time》同路子的」。"
                                       "我刚接过话头，但还没确认你说的「类似的」是哪张。")
            if generic or not title:
                seed = self._top_rated_seed()
                if seed:
                    trace.append(tools.trace("anchor", f"没点名，用你分最高的一张当种子：《{seed['title']}》"
                                                      f"{seed.get('artist') or ''}"))
            else:
                return AgentReply(intent="recommend", trace=trace,
                                  text=f"音乐目录里没找到《{title}》的可靠匹配，没法拿它当参照。"
                                       "把艺人名一起说（比如「和 X 的《Y》类似的」），或者换一张你库里的。")
        if not seed:
            return AgentReply(intent="recommend",
                              text="得先有个参照。说一句「和《X》差不多的」或者「类似 X」，"
                                   "或者先记几张你听过的专辑。",
                              trace=trace)
        self._seed = seed
        self._request = (text or "").strip()
        if (seed.get("resolution") or {}).get("from_session"):
            trace.append(tools.trace("anchor", f"沿用会话里的上一张：《{seed['title']}》"
                                              f"{seed.get('artist') or ''}（不是重新猜的）"))
        self._taste = self._taste_model(profile)

        plan = self._plan(seed, profile)
        steps = [PlanStep(**s) for s in plan["steps"]]
        trace.append({"type": "plan", "goal": plan.get("goal"), "mode": plan.get("mode"),
                      "steps": [s.model_dump() for s in steps], "source": plan.get("source")})

        ctx = self._context(profile)
        have = self.kb.music.known_titles()
        have_norm = {norm_title(t) for t in have if t}
        cands: list[Candidate] = []
        raw: list[Candidate] = []

        for st in steps:
            t = time.time()
            if st.action == "read_preferences":
                st.status = "ok"
                st.result_digest = (f"{profile.albums}张/{profile.reviews}评，均分{profile.avg_stars}；"
                                    f"偏好记忆 {self._taste.get('memories', 0)} 条；只用来排序，不定方向")
                trace.append(tools.trace("preference_profile", st.result_digest,
                                         ms=int((time.time() - t) * 1000)))

            elif st.action == "anchor":
                st.status = "ok"
                st.result_digest = (f"《{seed['title']}》{seed.get('artist') or '艺人未定'}"
                                    f"（{seed.get('year') or '年代未知'}）"
                                    f"· {'库内' if seed.get('in_library') else '库外'}"
                                    f" · 来源 {seed.get('source')}")
                trace.append(tools.trace("anchor", st.result_digest,
                                         ms=int((time.time() - t) * 1000)))

            elif st.action == "fingerprint":
                self._axes = list(seed.get("scene") or [])
                if self.llm and self.llm.available:
                    got = self._propose_raw()
                    raw = got[0]
                    if got[1]:
                        self._axes = got[1]
                st.status = "ok" if self._axes else "skipped"
                st.result_digest = ("坐标：" + "／".join(self._axes[:4])) if self._axes else "未取到坐标"
                trace.append(tools.trace("fingerprint", st.result_digest,
                                         ms=int((time.time() - t) * 1000)))

            elif st.action == "propose":
                if not raw:
                    raw = self._offline_candidates(seed)
                    st.status = "skipped"
                    st.result_digest = f"没有可用模型，退回库内高分 {len(raw)} 张（不算推荐）"
                else:
                    st.status = "ok"
                    st.result_digest = f"同轴候选 {len(raw)} 张"
                # G22 多源：确定性本地候选并入池尾（统一走 verify/rank；
                # 同 (norm_title, fold artist) 去重、LLM 候选优先）。digest 只报 LLM 数。
                raw = self._merge_local_candidates(raw, seed)
                trace.append(tools.trace("propose", st.result_digest, ok=bool(raw),
                                         ms=int((time.time() - t) * 1000)))

            elif st.action == "verify":
                raw, dropped_fake, unverified = self._verify(raw)
                self._verified_dropped = dropped_fake
                st.status = "ok" if raw else "skipped"
                st.result_digest = (f"目录核实：{len(raw)} 张可确认"
                                    + (f"，剔除 {dropped_fake} 张查无此片" if dropped_fake else "")
                                    + (f"，{unverified} 张目录暂不可达（未核验、已降权）" if unverified else ""))
                trace.append(tools.trace("verify", st.result_digest, ok=bool(raw),
                                         ms=int((time.time() - t) * 1000)))

            elif st.action == "filter":
                cands, dropped = self._filter(raw, self._axes, seed, have_norm)
                st.status = "ok" if cands else "error"
                st.result_digest = (f"留下 {len(cands)} 张" +
                                    (f"，丢掉 {dropped} 张（库内/精选/轴不重合/把握不足）"
                                     if dropped else ""))
                trace.append(tools.trace("filter", st.result_digest, ok=bool(cands),
                                         ms=int((time.time() - t) * 1000)))

            elif st.action == "score":
                cands = self._rank(cands, self._axes, seed, profile, ctx)
                st.status = "ok"
                st.result_digest = f"{len(cands)} 张已排序，最高 {cands[0].score:.2f}" if cands else "无候选"
                trace.append({"type": "tool", "tool": "score", "digest": st.result_digest,
                              "ok": bool(cands), "ms": int((time.time() - t) * 1000)})

            elif st.action == "explain":
                cands = self._explain(cands, profile, text, seed)
                st.status = "ok"
                st.result_digest = f"写出 {sum(1 for c in cands if c.reason)} 条理由"
                trace.append({"type": "tool", "tool": "explain", "digest": st.result_digest,
                              "ok": True, "ms": int((time.time() - t) * 1000)})

            elif st.action == "log":
                n = 0
                for i, c in enumerate(cands[:5], 1):
                    try:
                        self.kb.log_recommendation(
                            c.album_id, trigger="recommend", rank=i, score=c.score,
                            breakdown=c.breakdown, reason=c.reason, mb_rg_id=c.mb_rg_id)
                        n += 1
                    except Exception:
                        _log.warning("记录推荐事件失败 album=%s", c.album_id, exc_info=True)
                st.status = "ok"
                st.result_digest = f"记录 {n} 条推荐事件"
                trace.append({"type": "tool", "tool": "rec_log", "digest": st.result_digest,
                              "ok": True, "ms": int((time.time() - t) * 1000)})

        for note in self._llm_notes:
            trace.append({"type": "tool", "tool": "llm", "digest": note})

        if not cands:
            return AgentReply(intent="recommend",
                              text=f"沿着《{seed['title']}》这个坐标，这次没凑出能站的住的几张。"
                                   f"换个说法（点名一张你熟的、或者换个坐标）我再找。",
                              data={"plan": [s.model_dump() for s in steps],
                                    "anchor": {"title": seed["title"], "artist": seed.get("artist")}},
                              trace=trace)

        top = cands[:5]
        rec = Recommendation(title="推荐结果", plan=steps, candidates=top,
                             narrative=self._narrative(top, seed, plan))
        return AgentReply(intent="recommend", text=rec.narrative,
                          data={"plan": [s.model_dump() for s in steps],
                                "candidates": [c.model_dump() for c in top],
                                "mode": plan.get("mode"), "goal": plan.get("goal"),
                                "anchor": {"title": seed["title"], "artist": seed.get("artist"),
                                           "year": seed.get("year"), "axes": self._axes},
                                "llm_notes": self._llm_notes},
                          trace=trace)

    # ---------------- 规划 ----------------

    def _plan(self, seed: dict, profile: PreferenceProfile) -> dict:
        steps = [
            {"step": 1, "action": "read_preferences",
             "detail": "读口味画像与偏好记忆：只用它排序，不用它定方向"},
            {"step": 2, "action": "anchor",
             "detail": "锁定种子专辑：艺人+标题成对，不靠标题撞库"},
            {"step": 3, "action": "fingerprint",
             "detail": "拆这张的声音坐标：语言/场景/制作/人声/律动/年代"},
            {"step": 4, "action": "propose",
             "detail": "在同一坐标上找真实的唱片，不从你库里翻"},
            {"step": 5, "action": "verify",
             "detail": "拿真实音乐目录核实每张候选存在（查无此片剔除）"},
            {"step": 6, "action": "filter",
             "detail": "丢掉库内已有、精选现场、坐标不重合、把握不足、已拒绝的"},
            {"step": 7, "action": "score",
             "detail": "声音相似/口味契合/新鲜度/负向偏好/跨流派探索/反馈 综合排序"},
            {"step": 8, "action": "explain", "detail": "写卡片介绍与推荐理由"},
            {"step": 9, "action": "log", "detail": "记推荐事件，下次不重复"},
        ]
        return {"goal": f"沿着《{seed['title']}》同一个坐标再给几张，不是从你库里翻",
                "mode": "same_coordinate", "steps": steps, "source": "rule"}

    def _candidate_reply(self, seed: dict, text: str, trace: list[dict]) -> AgentReply:
        res = seed.get("resolution") or {}
        cands, seen = [], set()
        for c in ([res.get("chosen")] if res.get("chosen") else []) + list(res.get("candidates") or []):
            if not c or not c.get("title"):
                continue
            k = ((c.get("title") or "").lower(), (c.get("artist") or "").lower(), c.get("year"))
            if k in seen:
                continue
            seen.add(k)
            cands.append(c)
        cands = cands[:5]
        lines = ["要拿哪一张当参照？同名/近似的对得上好几张：", ""]
        for i, c in enumerate(cands, 1):
            meta = " · ".join(x for x in (
                c.get("artist"), str(c.get("year")) if c.get("year") else "",
                c.get("type") or "") if x)
            lines.append(f"{i}. 《{c['title']}》{('— ' + meta) if meta else ''}")
        lines += ["", "回我序号就行。"]
        trace.append(tools.trace("resolver", f"{identity.status_of(seed)} → {len(cands)} 个候选待确认"))
        return AgentReply(intent="recommend", text="\n".join(lines), trace=trace,
                          data={"pending": {"kind": "resolver_pick", "candidates": cands,
                                            "intent": "recommend", "source_text": text}})

    def _taste_model(self, profile: PreferenceProfile) -> dict:
        """阶段一：Taste Modeling —— 把画像与偏好记忆整理成排序输入。"""
        memories: list[dict] = []
        if self.kb is not None:
            try:
                pm.derive(self.kb.conn)
                memories = pm.active(self.kb.conn)
            except Exception:
                _log.warning("读偏好记忆失败，排序输入不含长期偏好", exc_info=True)
                memories = []
        return {
            "pos_dims": [d.dim for d in profile.dims if d.avg_polarity >= 0.4 and d.mentions >= 2],
            "neg_dims": [d.dim for d in profile.dims if d.avg_polarity <= -0.4 and d.mentions >= 2],
            "pos_terms": [m["statement"] for m in memories if (m.get("polarity") or 0) > 0],
            "neg_terms": [m["statement"] for m in memories if (m.get("polarity") or 0) < 0],
            "memories": len(memories),
        }

    def _taste_brief(self) -> str:
        bits = []
        if self._taste.get("pos_terms"):
            bits.append("正向偏好：" + "；".join(self._taste["pos_terms"][:4]))
        if self._taste.get("neg_terms"):
            bits.append("负向偏好（避开）：" + "；".join(self._taste["neg_terms"][:4]))
        if self._taste.get("pos_dims"):
            bits.append("看重的维度：" + "、".join(self._taste["pos_dims"][:4]))
        if self._taste.get("neg_dims"):
            bits.append("在意的短板：" + "、".join(self._taste["neg_dims"][:4]))
        return "；".join(bits) or "暂无（按画像）"

    # ---------------- 候选校验（阶段二：实体验证，委托 recommendation.verifier） ----------------

    def _verify(self, raw: list[Candidate]) -> tuple[list[Candidate], int, int]:
        """拿真实目录逐张核实候选存在。verified=False 剔除；目录不可达标 unverified 并降权。

        Phase 6 委托 src.music.recommendation.verifier.verify_candidates：
        三态语义不变，串行 for 循环换成有界并发（相同 (标题,艺人,年份) 只查一次目录，
        结果顺序与输入一致）。返回 (kept, dropped, unverified) 形状不变。
        """
        if not config.REC_VERIFY.get("enabled", True):
            return raw, 0, 0
        for c in raw:
            c.breakdown.setdefault("llm_confidence", float(c.breakdown.get("confidence") or 0))
        items = [{"_ref": c, "title": c.title, "artist": c.artist, "year": c.year,
                  "source": c.source,
                  "confidence": float(c.breakdown.get("confidence") or 0)}
                 for c in raw]
        results = verify_candidates(self.kb, items, resolver=self._make_resolver())
        kept: list[Candidate] = []
        unverified = 0
        for r in results:
            c: Candidate = r["_ref"]
            if c.source == "library" or c.source.startswith("local:"):
                # 本地确定性事实：存在性无疑，不查目录，只标记（旧 library 分支行为）
                c.breakdown["verified"] = True
                kept.append(c)
                continue
            info = r.get("verify_info") or {}
            c.breakdown["verification"] = {k: info.get(k) for k in
                                           ("verified", "reason", "checked", "failed")}
            if r.get("verified") is True:
                c.breakdown["verified"] = True
                cat = r.get("catalog") or {}
                if cat.get("year"):
                    c.year = cat["year"]
                if cat.get("genres"):
                    c.genres = list(cat["genres"])[:4]
                # 目录事实优先：标题/艺人用目录写法，但保留 LLM 给的 shared/why
                if cat.get("artist"):
                    c.artist = cat["artist"]
                c.breakdown["confidence"] = float(r.get("confidence") or 0)
                c.breakdown["external"] = cat.get("sources") or []
                kept.append(c)
            else:
                # verified=None：目录不可达，保留但已降权
                c.breakdown["verified"] = None
                unverified += 1
                c.breakdown["confidence"] = float(r.get("confidence") or 0)
                kept.append(c)
        # verified=False 的候选被 verifier 剔除，不在 results 里
        dropped = len(raw) - len(results)
        return kept, dropped, unverified

    def _top_rated_seed(self) -> dict | None:
        try:
            cards = self.kb.music.query(limit=20, order="rating")
        except Exception:
            _log.warning("读高分榜选种子失败", exc_info=True)
            return None
        for c in cards:
            if c.stars is not None and c.stars >= 4:
                return {"title": c.title, "artist": c.artist or "", "year": c.year,
                        "album_id": c.album_id, "in_library": True,
                        "scene": (c.genres or [])[:4], "source": "library-top",
                        "confidence": 1.0}
        return None

    # ---------------- 候选 ----------------

    def _propose_raw(self) -> tuple[list[Candidate], list[str]]:
        """一次调用同时拿到坐标与候选：少一次往返，卡片也少等几秒。"""
        payload = (f"种子专辑：《{self._seed['title']}》{self._seed.get('artist') or ''}"
                   f"（{self._seed.get('year') or '年份未知'}）\n"
                   f"已知坐标：{'／'.join(self._seed.get('scene') or []) or '未知'}\n"
                   f"用户库里已有（不要给这些）："
                   f"{'、'.join(self.kb.music.known_titles()[:60]) or '空'}\n"
                   f"用户口味（只影响排序，不影响方向）：{self.kb.analyzer.brief()}\n"
                   f"偏好记忆（负向的供避雷，正向的做探索线索）：{self._taste_brief()}\n"
                   f"用户本轮原话（补充要求当硬约束，尤其指定的流派/氛围/场景；"
                   f"种子专辑不要换）：{self._request[:200] or '无'}")
        try:
            data = self.llm.json(prompts.REC_CANDIDATE_SYSTEM, payload,
                                 temperature=0.55, max_tokens=3200)
        except Exception as e:
            self._llm_notes.append(f"找片失败：{type(e).__name__}: {e}")
            return [], []

        axes: list[str] = []
        if isinstance(data, dict):
            axes = [str(x).strip() for x in (data.get("axes") or []) if str(x).strip()][:6]
            if not axes and isinstance(data.get("seed"), dict):
                axes = [str(x).strip() for x in (data["seed"].get("axes") or []) if str(x).strip()]
        items = _as_items(data)
        if not items:
            self._llm_notes.append(f"候选 JSON 形状不符（{type(data).__name__}），本次不出卡")
            return [], axes

        out: list[Candidate] = []
        for it in items:
            title = str(it.get("title") or "").strip()
            artist = str(it.get("artist") or "").strip()
            if not title or not artist:
                continue
            try:
                year = int(it.get("year")) if it.get("year") else None
            except (TypeError, ValueError):
                year = None
            shared = [str(x).strip() for x in (it.get("shared") or []) if str(x).strip()][:4]
            scene = str(it.get("scene") or "").strip()
            try:
                conf = float(it.get("confidence") or 0)
            except (TypeError, ValueError):
                conf = 0.0
            c = Candidate(title=title, artist=artist, year=year,
                          genres=[g for g in (scene, *shared[:1]) if g],
                          source="llm", mb_rg_id=identity.rec_key({"title": title, "artist": artist}))
            c.breakdown = {"shared": shared, "confidence": conf,
                           "why": str(it.get("why") or "").strip(), "scene": scene}
            out.append(c)
        return out, axes

    def _axis_hits(self, shared: list[str], axes: list[str]) -> int:
        """shared 里的每一条，能不能在 axes 里找到同一条坐标。

        模型两边都是自己写的，通常只差几个字（"西语人声"vs"西语人声主导"），
        所以用折叠后的互相包含来判，不做严格的字符串相等。
        """
        hits = 0
        folded = [fold(a) for a in axes if a]
        for s in shared:
            fs = fold(s)
            if not fs:
                continue
            if any(fs in a or a in fs for a in folded if a):
                hits += 1
        return hits

    _JUNK_RE = re.compile(r"(best of|greatest|collection|anthology|compilation|\blive\b|"
                          r"vol\.?\s*\d|tour|karaoke|tribute|\bhits\b|instrumental|"
                          r"\bcovers?\b|remix|カバー|ベスト|コレクション|\bEP\b|单曲)", re.I)

    @classmethod
    def _junk_release(cls, r: dict) -> bool:
        """MB 时代留下的过滤器，仍在用：精选集/翻唱/拼盘/无日期不是"一张值得听的专辑"。"""
        title = r.get("title") or ""
        artist = (r.get("artist") or "").strip()
        if not artist or re.search(r"various", artist, re.I) or artist.lower() == "va":
            return True
        if cls._JUNK_RE.search(title) or cls._JUNK_RE.search(artist):
            return True
        if not (r.get("first_release_date") or "").strip():
            return True
        return bool({x.lower() for x in (r.get("secondary_types") or [])}
                    & {"compilation", "live", "remix", "soundtrack", "dj-mix", "mixtape"})

    # 坐标至少要**同时押中两条**才算同轴。
    # 只押一条的时候，什么都能挤进来：聊 834.194（日系电子摇滚），
    # 靠一句"电子化制作"就能把 The Midnight 的合成器流行塞进榜单。
    MIN_AXIS_HITS = 2

    def _filter(self, raw: list[Candidate], axes: list[str], seed: dict,
                have_norm: set[str]) -> tuple[list[Candidate], int]:
        seed_title, seed_artist = fold(seed.get("title")), fold(seed.get("artist") or "")
        min_conf = float(config.REC_VERIFY.get("min_confidence", 0.55))
        kept: list[Candidate] = []
        dropped = 0
        seen_titles: set[str] = set()

        def _bad(c: Candidate) -> bool:
            tn = norm_title(c.title)
            if not tn or tn in have_norm or self._JUNK_RE.search(c.title):
                return True
            if tn in seen_titles:
                return True
            if fold(c.title) == seed_title and fold(c.artist) == seed_artist:
                return True
            if c.breakdown.get("verified") is False:
                return True
            conf = float(c.breakdown.get("llm_confidence") or c.breakdown.get("confidence") or 0)
            if conf < min_conf:
                return True
            if self._feedback_score(c) <= 0.1:      # 以前被明确拒绝 / 反复忽略
                return True
            return False

        for c in raw:
            if _bad(c):
                dropped += 1
                continue
            shared = c.breakdown.get("shared") or []
            # local: 候选（G22 多源收集器产出）没有 LLM 的 shared 坐标解释，
            # 不能拿 MIN_AXIS_HITS 去整体误杀；与种子的轴合不合由 ranker 的
            # sonic 项去体现。其余来源仍严格执行"至少同时押中两条坐标"。
            if (axes and shared and not c.source.startswith("local:")
                    and self._axis_hits(shared, axes) < self.MIN_AXIS_HITS):
                dropped += 1
                continue
            seen_titles.add(norm_title(c.title))
            kept.append(c)

        # 严格过滤后一张不剩时，才放宽到"命中一条"（仍不接受查无此片与已拒绝项）
        if not kept:
            for c in raw:
                if c in kept or _bad(c):
                    continue
                shared = c.breakdown.get("shared") or []
                if shared and axes and self._axis_hits(shared, axes) == 0:
                    continue
                seen_titles.add(norm_title(c.title))
                kept.append(c)
        return kept, dropped

    def _feedback_score(self, c: Candidate) -> float:
        """历史反馈：拒绝→不可再推；忽略/重复→降权；采纳→维持。"""
        if self.kb is None:
            return 1.0
        key = c.mb_rg_id or identity.rec_key({"artist": c.artist, "title": c.title})
        try:
            actions = db.feedback_actions(self.kb.conn, key, c.album_id, 20)
        except Exception:
            _log.warning("读推荐反馈失败 key=%s", key, exc_info=True)
            actions = []
        score = 1.0
        if "rejected" in actions[:3]:
            return 0.05
        ignored = sum(1 for a in actions if a == "ignored")
        if ignored:
            score -= min(0.5, 0.12 * ignored)
        if c.album_id and self.kb is not None:
            try:
                st = db.album_stats_row(self.kb.conn, c.album_id)
            except Exception:
                _log.warning("读 album_stats 失败 album=%s", c.album_id, exc_info=True)
                st = None
            if st:
                if (st["reject_count"] or 0) >= 1 and (st["accept_count"] or 0) == 0:
                    return 0.05
                score -= min(0.4, 0.12 * (st["ignore_streak"] or 0))
        return max(0.05, min(1.0, score))

    def _rank(self, cands: list[Candidate], axes: list[str], seed: dict,
              profile: PreferenceProfile, ctx: dict) -> list[Candidate]:
        """委托 src.music.recommendation.ranker.rank（纯确定性排序）。

        查库的部分（反馈分、库内艺人/流派词表、口味画像）在这里整理成纯输入；
        排序、同艺人限 1 张、score_breakdown 都在 ranker 里完成，语义与旧实现一致。
        """
        feedback: dict[str, float] = {}
        items: list[dict] = []
        for i, c in enumerate(cands):
            feedback[c.mb_rg_id or identity.rec_key({"artist": c.artist, "title": c.title})] = \
                self._feedback_score(c)
            d = c.model_dump()
            d["_idx"] = i
            items.append(d)
        taste_profile = {
            "top_genres": sorted({fold(g.genre) for g in profile.decisive_genres[:6] if g.genre}),
            "known_genres": sorted({fold(g) for g in (ctx.get("genres") or set()) if g}),
            "known_artists": sorted({fold(a) for a in (ctx.get("artists") or {}) if a}),
            "pos_terms": [t for t in (self._taste.get("pos_terms") or []) if t],
            "neg_terms": [t for t in (self._taste.get("neg_terms") or []) if t],
            "avoid_genres": sorted({fold(g.genre) for g in profile.avoid_genres[:6] if g.genre}),
        }
        seed_album = {"title": seed.get("title"), "artist": seed.get("artist"),
                      "axes": list(axes or [])}
        ranked = rank(items, weights=config.REC_WEIGHTS, taste_profile=taste_profile,
                      feedback=feedback, mode="balanced", seed_album=seed_album)

        picked: list[Candidate] = []
        for d in ranked:
            c = cands[d["_idx"]]
            sb = d["score_breakdown"]
            c.score = d["score"]
            # score_breakdown 是 JSON 可解释的评分来源；旧 breakdown 键名原样保留（含别名）
            c.breakdown.update({
                "seed_fit": sb["sonic_similarity"]["value"],
                "sonic_similarity": sb["sonic_similarity"]["value"],
                "taste_fit": sb["taste_compatibility"]["value"],
                "taste_compatibility": sb["taste_compatibility"]["value"],
                "novelty": sb["novelty"]["value"],
                "negative_preference": sb["negative_preference"]["value"],
                "negative_hits": sb["negative_hits"],
                "exploration": sb["exploration"]["value"],
                "confidence": sb["confidence"]["value"],
                "feedback": sb["feedback"]["value"],
                "score_breakdown": sb,
            })
            c.evidence = self._evidence(c, profile, seed)
            picked.append(c)
        return picked

    def _context(self, profile: PreferenceProfile) -> dict:
        try:
            artists = db.artist_best_ratings(self.kb.conn)
        except Exception:
            _log.warning("读艺人最高分失败", exc_info=True)
            artists = {}
        try:
            genres = {fold(n) for n in db.all_genre_names(self.kb.conn)}
        except Exception:
            _log.warning("读流派词表失败", exc_info=True)
            genres = set()
        return {"artists": artists, "genres": genres,
                "have_titles": {norm_title(t) for t in self.kb.music.known_titles()}}

    def _offline_candidates(self, seed: dict) -> list[Candidate]:
        """没有模型时的降级：只能从库里挑高分。明确标注"不算推荐"，不装作懂新唱片。"""
        out = []
        for c in self.kb.music.query(limit=40, order="rating"):
            if c.album_id == seed.get("album_id"):
                continue
            if c.stars is None:
                continue
            cand = Candidate(album_id=c.album_id, title=c.title, artist=c.artist or "",
                             year=c.year, genres=c.genres, source="library", stars=c.stars)
            cand.breakdown = {"shared": [], "confidence": 1.0, "why": "库内高分，久未提起"}
            out.append(cand)
        return out[:5]

    def _merge_local_candidates(self, pool: list[Candidate], seed: dict) -> list[Candidate]:
        """G22 多源候选：把 collect_local_candidates 的确定性结果并入池尾。

        去重键 (norm_title, fold artist)：同一张片 LLM 候选优先（保留其 shared/why
        解释），本地来源只补位。这里不做排序（ranker 的事）、不做校验（verifier 的事）。
        注意：「不从库里翻」的过滤纪律不变——本地候选同样要过 _filter 的库内检查，
        它们主要在 LLM 池薄弱时补足信号、并让排序/反馈闭环看到完整候选面。
        """
        try:
            local = collect_local_candidates(self.kb, seed, self._taste)
        except Exception:
            _log.warning("收集本地候选失败，池内只用既有候选", exc_info=True)
            return pool
        seen = {(norm_title(c.title), fold(c.artist)) for c in pool}
        out = list(pool)
        for d in local:
            key = (norm_title(d.get("title") or ""), fold(d.get("artist") or ""))
            if not key[0] or key in seen:
                continue
            seen.add(key)
            out.append(self._local_candidate(d))
        return out

    @staticmethod
    def _local_candidate(d: dict) -> Candidate:
        """本地候选 dict → Candidate（与 LLM 候选同形状；shared 留空）。"""
        genres = [g for g in (d.get("genres") or []) if g]
        c = Candidate(title=d["title"], artist=d.get("artist") or "", year=d.get("year"),
                      genres=genres, source=d.get("source") or "local:unknown",
                      album_id=d.get("album_id"), stars=d.get("stars"))
        c.breakdown = {"shared": [], "confidence": 1.0,
                       "why": d.get("why") or "库内确定性候选",
                       "scene": genres[0] if genres else ""}
        return c

    # ---------------- 理由 ----------------

    def _explain(self, cands: list[Candidate], profile: PreferenceProfile,
                 text: str, seed: dict) -> list[Candidate]:
        top = cands[:5]
        if not top:
            return cands

        if self.llm and self.llm.available:
            try:
                payload = ""
                for i, c in enumerate(top):
                    shared = "、".join(c.breakdown.get("shared") or []) or "—"
                    payload += (f"{i+1}. 《{c.title}》{c.artist}"
                                f"（{c.year or '年份未知'}·{c.breakdown.get('scene') or '场景未知'}）\n"
                                f"   与种子重合：{shared}；初判：{c.breakdown.get('why') or '—'}\n")
                quotes = self._quote_block(profile)
                data = self.llm.json(
                    prompts.REC_REASON_SYSTEM,
                    f"用户说：{text or '给我推荐'}\n"
                    f"种子专辑：《{seed['title']}》{seed.get('artist') or ''}"
                    f"（{seed.get('year') or '年份未知'}）\n"
                    f"种子坐标：{'／'.join(self._axes) or '未知'}\n"
                    f"用户画像：{self.kb.analyzer.brief()}\n"
                    f"用户原话（括号里是这句原话出自哪张专辑）：{quotes}\n候选：\n{payload}",
                    max_tokens=4200)
                items = data if isinstance(data, list) else _as_items(data)
                if not items:
                    self._llm_notes.append(
                        f"理由 JSON 形状不符（{type(data).__name__}: {str(data)[:80]}），已用规则理由")
                if isinstance(data, dict) and data.get("lead"):
                    self._lead = str(data["lead"]).strip()
                for pos, item in enumerate(items):
                    if not isinstance(item, dict):
                        continue
                    try:
                        idx = int(item.get("index") or item.get("i") or item.get("no") or 0) - 1
                    except (TypeError, ValueError):
                        idx = -1
                    if not (0 <= idx < len(top)):
                        if len(items) == len(top):
                            idx = pos
                        else:
                            continue
                    reason = item.get("reason") or item.get("why") or item.get("推荐理由")
                    intro = item.get("intro") or item.get("summary") or item.get("介绍")
                    if reason:
                        top[idx].reason = str(reason)[:110]
                    if intro:
                        top[idx].intro = self._zh_only(str(intro))[:240]
            except Exception as e:
                self._llm_notes.append(f"模型写理由失败，退回规则理由：{type(e).__name__}: {e}")

        for i, c in enumerate(top):
            if not c.reason:
                c.reason = self._rule_reason(c, i, seed)
            if not c.intro:
                c.intro = self._rule_intro(c, None, seed)
            c.evidence = self._evidence(c, profile, seed)
        return cands

    def _quote_block(self, profile: PreferenceProfile) -> str:
        try:
            rows = pref.quote_sources(self.kb.conn, "highlight_quote", limit=4)
            rows += pref.quote_sources(self.kb.conn, "complaint_quote", limit=2)
        except Exception:
            _log.warning("读引用原话失败", exc_info=True)
            rows = []
        bits = [f"“{r['quote']}”（评《{r['title']}》）" for r in rows if r.get("quote")]
        if not bits:
            bits = [f"“{q}”（出处未记录）" for q in profile.praise_themes[:3]]
        return "；".join(bits[:5]) or "无"

    @staticmethod
    def _zh_only(s: str) -> str:
        """推荐卡上不要出现英文摘要。"""
        s = (s or "").strip()
        if not s:
            return ""
        han = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
        if han < max(6, len(s) // 6):
            return ""
        return s

    @staticmethod
    def _rule_intro(c: Candidate, snippet: str | None = None, anchor: dict | None = None) -> str:
        bits = []
        if c.year:
            bits.append(f"{c.year} 年")
        if c.genres:
            bits.append("／".join(c.genres[:2]))
        head = f"{c.artist}" + (" 的 " + "·".join(bits) if bits else "")
        same = bool(anchor and anchor.get("artist")
                    and fold(c.artist) == fold(anchor.get("artist")))
        if same and anchor and anchor.get("title"):
            head += f"，和《{anchor['title']}》是同一位艺人"
        why = (c.breakdown or {}).get("why")
        if why:
            return (head + "。" + why)[:220]
        return head + "。"

    @staticmethod
    def _rule_reason(c: Candidate, idx: int, seed: dict | None = None) -> str:
        shared = "、".join((c.breakdown or {}).get("shared") or []) or "同一条坐标"
        if seed and seed.get("title"):
            return f"和《{seed['title']}》在{shared}上对得上，不是按流派瞎派"[:70]
        return f"和你要的那张在{shared}上对得上"

    @staticmethod
    def _evidence(c: Candidate, profile: PreferenceProfile, seed: dict | None = None) -> list[str]:
        ev = []
        if seed and seed.get("title"):
            shared = "、".join((c.breakdown or {}).get("shared") or [])
            ev.append(f"与《{seed['title']}》重合：{shared or '同场景'}")
        if c.year:
            ev.append(f"{c.year} 年")
        taste = next((x for x in profile.decisive_genres if fold(x.genre) in
                      {fold(g) for g in c.genres}), None)
        if taste:
            ev.append(f"{taste.genre}：{taste.albums} 张，均分 {taste.avg_stars or '—'}")
        return ev

    # ---------------- 叙述 ----------------

    def _narrative(self, top: list[Candidate], seed: dict, plan: dict) -> str:
        if self._lead:
            return self._lead
        axes = "／".join(self._axes[:3]) or "同一路子"
        lines = [f"沿着《{seed['title']}》{seed.get('artist') or ''}的坐标（{axes}），"
                 f"找的都是这一条线上的，共 {len(top)} 张。"]
        for c in top:
            lines.append(f"· 《{c.title}》— {c.artist}"
                         f"（{c.year or '年份未知'}·{c.breakdown.get('scene') or '—'}）：{c.reason}")
        return "\n".join(lines)
