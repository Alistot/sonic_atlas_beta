"""录入 Agent：口语 → 统一身份识别（Music Resolver）→ 入库 → 结构化评价 → 回执。

2.1 起录入不再自己走一套 MusicBrainz 检索：
- 与聊专辑、推荐共用 `identity.resolve`（本地库 + 多源目录 + 四状态）；
- matched 才落库；multiple_matches / partial_match 交用户确认；not_found 请用户补信息或手动建档；
- 有 MusicBrainz ID 走 MB 全量入库；没有 MB ID（只有 iTunes/Discogs 等）走 `upsert_local_album`
  建本地实体并挂外部 ID 映射。
"""
from __future__ import annotations

import logging
import re
import time

from .base import AgentContext, AgentResponse
from albumdb import store as core
from ..knowledge_base.extraction.review_extractor import ReviewExtractor
from ..knowledge_base.knowledge_base import KnowledgeBase
from ..knowledge_base.models.preference import AgentReply
from ..music.resolver import MusicResolver, Query, candidate_to_seed
from . import identity, tools

_log = logging.getLogger(__name__)

_SEL_RE = re.compile(r"^\s*(?:第)?\s*(\d+)\s*(?:个|张|条|号)?\s*$")
_AFFIRM = re.compile(r"^\s*(是|对|确认|确定|好|好的|行|可以|嗯|创建|建吧|就是这张|没错)\s*[。.!！]?\s*$")
_MANUAL = re.compile(r"(手动建档|手动录入|手动创建|手动添加|自己建档|手动建|手动加)")
_SCORE_HINT = re.compile(r"\d+(?:\.\d+)?\s*(?:分|星)")


def parse_selection(text: str) -> int | None:
    m = _SEL_RE.match(text or "")
    return int(m.group(1)) if m else None


class IngestAgent:
    name = "ingest"
    def __init__(self, kb: KnowledgeBase, llm=None):
        self.kb = kb
        self.llm = llm
        self.extractor = ReviewExtractor(llm)

    # ---------- 候选选择 ----------

    @staticmethod
    def _match_choice(text: str, cands: list[dict]) -> dict | None:
        if not cands:
            return None
        idx = parse_selection(text)
        if idx is None:
            # 「2，改主意了给4.9分」「2 弦乐绝美」：序号后跟分隔符/空白/文字
            # 也算选择（2026-12-23 接续事故）——序号必须在候选范围内才生效，
            # 避免把「2005年的…」这类年份开头误当序号
            m = re.match(r"^\s*(?:第)?\s*(\d+)\s*(?=$|[\s，,。：:、])", text or "")
            idx = int(m.group(1)) if m else None
        if idx and 1 <= idx <= len(cands):
            return cands[idx - 1]
        t = (text or "").strip().strip("《》")
        for c in cands:
            if (c.get("title") or "").strip().lower() == t.lower():
                return c
        return None

    # ---------- 身份 ----------

    def resolve(self, text: str, slots: dict, pending: dict | None,
                session: dict | None = None) -> dict:
        """统一身份识别，返回 seed（含 status）。保留旧方法名，返回结构已改为 seed。"""
        slots = dict(slots or {})
        if pending:
            kind = pending.get("kind")
            if kind in ("resolver_pick", "album_pick"):
                chosen = self._match_choice(text, pending.get("candidates") or [])
                if chosen:
                    slots["resolver_choice"] = chosen
                    if pending.get("source_text"):
                        slots["resolver_source_text"] = pending["source_text"]
            elif kind == "manual_album" and _AFFIRM.match((text or "").strip()):
                slots["manual_album"] = pending
        seed = identity.resolve(self.kb, self.llm, text, slots, session)
        # 指代上一张但那一张只是聊过、还没落库/没有外部 ID：按 title+artist 精确找一次实体
        if (identity.status_of(seed) == "matched" and not seed.get("album_id")
                and not seed.get("in_library") and not seed.get("sources")
                and seed.get("title")):
            seed = self._hydrate(seed)
        return seed

    def _hydrate(self, seed: dict) -> dict:
        """给只有 title/artist 的 seed 补一次目录实体信息（精确查，不猜）。"""
        q = Query(seed["title"], seed.get("artist") or None, seed.get("year"), None,
                  f"{seed.get('artist') or ''} {seed['title']}".strip())
        try:
            res = MusicResolver(self.kb, llm=self.llm).resolve(q)
        except Exception:
            return seed
        if res.get("status") in ("matched", "partial_match") and res.get("chosen"):
            out = candidate_to_seed(res["chosen"])
            out["status"] = identity.status_of(seed)   # 指代接续本身就是 matched
            out["resolution"] = res
            return out
        if res.get("status") == "multiple_matches":
            return {**seed, "status": "multiple_matches", "resolution": res}
        if res.get("status") == "partial_match" and res.get("chosen"):
            out = candidate_to_seed(res["chosen"])
            out["status"] = "partial_match"
            out["resolution"] = res
            return out
        return seed

    # ---------- 候选提示 ----------

    @staticmethod
    def _candidates_reply(seed: dict, intent_pending: dict) -> AgentReply:
        cands = [seed["resolution"].get("chosen")] + list(seed["resolution"].get("candidates") or [])
        uniq, seen = [], set()
        for c in cands:
            if not c or not c.get("title"):
                continue
            k = (c.get("title", "").lower(), c.get("artist", "").lower(), c.get("year"))
            if k in seen:
                continue
            seen.add(k)
            uniq.append(c)
        uniq = uniq[:5]
        lines = ["这张我得先跟你确认是哪一张：", ""]
        for i, c in enumerate(uniq, 1):
            meta = " · ".join(x for x in (
                c.get("artist"), str(c.get("year")) if c.get("year") else "",
                c.get("type") or "", f"来源 {len(c.get('sources') or [])} 家" if c.get("sources") else ""
            ) if x)
            lines.append(f"{i}. 《{c['title']}》{('— ' + meta) if meta else ''}")
        lines += ["", "回我序号就行；要新建一张就说「手动建档《标题》- 艺人」。"]
        return AgentReply(
            intent="ingest", text="\n".join(lines),
            data={"pending": {"kind": "resolver_pick", "candidates": uniq,
                              "intent": "ingest", **intent_pending}},
            trace=[tools.trace("resolver", f"待确认 {len(uniq)} 个候选")]
        )

    # ---------- 评语上下文恢复 ----------

    @staticmethod
    def _restore_review_text(text: str, pending: dict | None) -> str:
        """评价上下文恢复（2026-12-23 事故）。

        候选确认 / 手动建档确认 / 补标题接续时，首条消息里的评分与评语随
        pending.source_text 保留——不能让「2」这样的纯选择覆盖掉「给 X 4.7 分，
        弦乐钢琴都非常美」的原话。规则：
        - 新消息自身带评分（X 分/星）→ 以新消息为准（用户改口优先）；
        - 新消息是纯序号/确认词 → 直接用原话；
        - 新消息是「2 弦乐绝美」这类追加评语 → 原话 + 去掉序号后的追加部分。
        """
        if not pending or pending.get("kind") not in (
                "resolver_pick", "album_pick", "manual_album", "need_title"):
            return text
        src = (pending.get("source_text") or "").strip()
        cur = (text or "").strip()
        if not src or not cur or _SCORE_HINT.search(cur):
            return text
        extra = re.sub(r"^\s*(?:第)?\s*\d+\s*(?:个|张|条|号)?\s*[：:，,。]?\s*", "", cur)
        if not extra or _AFFIRM.match(cur):
            return src
        return f"{src}。{extra}"

    # ---------- 手动建档 ----------

    def _manual_create(self, text: str, slots: dict, session: dict | None,
                       trace: list[dict], review_text: str | None = None) -> AgentReply:
        pending = slots.get("manual_album") or {}
        title = (pending.get("title") or "").strip()
        artist = (pending.get("artist") or "").strip()
        body = _MANUAL.sub("", text or "").strip(" ：:，,")
        if not title:
            from ..music.resolver import parse_query
            q = parse_query(body)
            if q:
                title, artist = q.title, (q.artist or artist)
            if not title:
                m = re.search(r"《([^》]+)》", body)
                if m:
                    title = m.group(1).strip()
            if not artist:
                m = re.search(r"(?:[-—–]|艺人|歌手|乐队|by)\s*([^，。；\n]{1,40})", body)
                if m:
                    artist = re.sub(r"[，,。]?\s*\d+(?:\.\d+)?\s*(?:分|星).*$", "",
                                    m.group(1)).strip()
        if not title or not artist:
            return AgentReply(
                intent="ingest", trace=trace,
                text="手动建档至少要「标题 + 艺人」：说「手动建档《专辑》- 艺人」就行。",
                data={"pending": {"kind": "manual_album", "title": title, "artist": artist,
                                  "source_text": text}})
        try:
            aid, created = core.upsert_local_album(self.kb.conn, {
                "title": title, "artist": artist, "year": None, "type": "Album",
                "genres": [], "external": [], "origin_note": "manual"})
        except Exception as e:
            return AgentReply(intent="ingest", trace=trace,
                              text=f"手动建档失败：{type(e).__name__}: {e}")
        trace.append(tools.trace("manual_album", f"《{title}》{artist} {'新建' if created else '已存在'} #{aid}"))
        prof = self.kb.music.get(aid) or {}
        album_meta = {"title": prof.get("title") or title,
                      "artist_display": prof.get("artist") or artist,
                      "release_year": prof.get("year"), "primary_type": prof.get("type") or "Album",
                      "secondary_types": prof.get("secondary_types") or [],
                      "genres": [{"name": g} for g in (prof.get("genres") or [])],
                      "primary_country": prof.get("country"), "primary_language": prof.get("language"),
                      "mb_score": prof.get("mb_score"), "mb_votes": prof.get("mb_votes") or 0}
        return self._save_review(review_text or text, aid, album_meta, created,
                                 trace, t0=time.time())

    # ---------- 主流程 ----------

    def run_task(self, ctx: AgentContext) -> AgentResponse:
        """统一接口（Phase 3 / G9）：编排层只认 run(ctx)。"""
        reply = self.run(ctx.message, ctx.routed, ctx.pending, ctx.sess)
        return AgentResponse(
            success=True, agent=self.name,
            intent=getattr(reply, 'intent', ctx.task.intent) or ctx.task.intent,
            message=reply.text,
            data=reply.data or {},
            trace=reply.trace or [],
            metadata={'evidence': (reply.data or {}).get('evidence')},
        )

    def run(self, text: str, slots: dict, pending: dict | None = None,
            session: dict | None = None) -> AgentReply:
        trace: list[dict] = []
        t0 = time.time()
        slots = dict(slots or {})
        session = session or {}
        review_text = self._restore_review_text(text, pending)

        # 手动建档（显式或确认上一轮提议）
        if pending and pending.get("kind") == "manual_album" and _AFFIRM.match((text or "").strip()):
            slots["manual_album"] = pending
        if slots.get("manual_album") or _MANUAL.search(text or ""):
            return self._manual_create(text, slots, session, trace, review_text)

        seed = self.resolve(text, slots, pending, session)
        status = identity.status_of(seed)
        trace.append(tools.trace(
            "identity",
            f"《{seed.get('title') or '?'}》{seed.get('artist') or ''} → {status}"
            + (f"（{len(seed.get('resolution', {}).get('candidates') or [])} 候选）"
               if status in ("multiple_matches", "partial_match") else ""),
            ms=int((time.time() - t0) * 1000)))

        if status in ("multiple_matches", "partial_match"):
            return self._candidates_reply(seed, {"source_text": text, "mode": status})

        if status == "not_found":
            res = seed.get("resolution") or {}
            if res.get("needs_context"):
                return AgentReply(intent="ingest", trace=trace,
                                  text="还没接上上一张专辑。先把专辑名和艺人告诉我，再记分。")
            title, artist = seed.get("title") or "", seed.get("artist") or ""
            # 有明确名字 + 分数：可能目录里真没有（小众/新发行），提议手动建档，不直接断言不存在
            if title and _SCORE_HINT.search(text or ""):
                return AgentReply(
                    intent="ingest", trace=trace,
                    text=f"目录里没有找到「《{title}》{('— ' + artist) if artist else ''}」的可靠匹配。"
                         "搜不到不等于不存在——要按这个名字手动建档并记下这句评价吗？"
                         "回「是」我就建；或者补一下艺人名/年份我重新找。",
                    data={"pending": {"kind": "manual_album", "title": title,
                                      "artist": artist, "source_text": text}})
            hint = seed.get("title") or text[:20]
            return AgentReply(
                intent="ingest", trace=trace,
                text=f"没认出「{hint}」是哪张专辑。把专辑名和艺人一起说（比如「给《X》— 某某 打 4 分」），"
                     "或者直接说「手动建档《标题》- 艺人」。",
                data={"pending": {"kind": "need_title", "intent": "ingest",
                                  "source_text": text}})

        # matched：库内直接用；库外先落库
        album_id, album_meta, created = self._ensure_album(seed, trace, t0)
        if album_id is None:
            return AgentReply(intent="ingest", trace=trace,
                              text="这张的目录信息没取全，没能入库。稍后再试，或直接「手动建档《标题》- 艺人」。")
        return self._save_review(review_text, album_id, album_meta, created, trace, t0=t0)

    def _ensure_album(self, seed: dict, trace: list[dict], t0: float):
        if seed.get("in_library") and seed.get("album_id"):
            aid = int(seed["album_id"])
            prof = self.kb.music.get(aid) or {}
            meta = {"title": prof.get("title") or seed.get("title"),
                    "artist_display": prof.get("artist") or seed.get("artist"),
                    "release_year": prof.get("year"), "primary_country": prof.get("country"),
                    "primary_language": prof.get("language"),
                    "genres": [{"name": g} for g in (prof.get("genres") or [])],
                    "mb_score": prof.get("mb_score"), "mb_votes": prof.get("mb_votes"),
                    "primary_type": prof.get("type"), "secondary_types": prof.get("secondary_types") or []}
            trace.append(tools.trace("album_ingest",
                                     f"《{meta['title']}》{meta['artist_display']} 库内已有 #{aid}",
                                     ms=int((time.time() - t0) * 1000)))
            return aid, meta, False

        sources = seed.get("sources") or []
        mb_id = next((s.get("external_id") for s in sources
                      if s.get("source") == "musicbrainz" and s.get("external_id")), None)
        draft = None
        aid, created = None, False
        if mb_id:
            try:
                draft, aid, created = tools.tool_album_ingest(self.kb, mb_id)
            except Exception as e:
                trace.append(tools.trace("album_ingest", f"MB 抓取失败（{type(e).__name__}），转本地建档", ok=False))
                draft, aid = None, None
        if aid is None:
            # 没有 MB ID（或 MB 抓取失败）：用 resolver 选中的事实建本地实体，外部 ID 全部挂上
            try:
                aid, created = core.upsert_local_album(self.kb.conn, {
                    "title": seed["title"], "artist": seed.get("artist") or "",
                    "year": seed.get("year"), "date": seed.get("date"),
                    "type": seed.get("type") or "Album",
                    "secondary_types": seed.get("secondary_types") or [],
                    "genres": seed.get("scene") or [],
                    "tracks": seed.get("tracks") or seed.get("tracklist") or [],
                    "external": [{"source": s.get("source"), "external_id": s.get("external_id"),
                                  "url": s.get("url")} for s in sources
                                 if s.get("source") and s.get("external_id")
                                 and s.get("source") != "library"],
                })
            except Exception as e:
                trace.append(tools.trace("local_album", f"本地建档失败：{type(e).__name__}: {e}", ok=False))
                return None, None, False
        # 挂外部 ID（含非 MB 来源）
        for s in sources:
            if s.get("source") and s.get("external_id") and s.get("source") != "library":
                try:
                    core.link_external_id(self.kb.conn, aid, s["source"], s["external_id"],
                                          url=s.get("url"), title=seed["title"],
                                          artist=seed.get("artist"))
                except Exception:
                    _log.warning("挂外部 ID 失败 album=%s source=%s", aid, s.get("source"), exc_info=True)
        try:
            self.kb.conn.commit()
        except Exception:
            _log.warning("本地建档提交失败 album=%s", aid, exc_info=True)

        prof = self.kb.music.get(aid) or {}
        if draft is not None:
            d = draft.model_dump()
            album_meta = {"title": d.get("title"), "artist_display": d.get("artist_display"),
                          "release_year": d.get("release_year"), "primary_country": d.get("primary_country"),
                          "primary_language": d.get("primary_language"),
                          "genres": d.get("genres") or [], "mb_score": d.get("mb_score"),
                          "mb_votes": d.get("mb_votes") or 0, "primary_type": d.get("primary_type"),
                          "secondary_types": d.get("secondary_types") or []}
            trace.append(tools.trace(
                "album_ingest",
                f"《{d.get('title')}》{d.get('artist_display')} {d.get('release_year')} "
                f"{d.get('primary_type')} {'新增' if created else '已存在'}",
                ms=int((time.time() - t0) * 1000)))
        else:
            album_meta = {"title": prof.get("title") or seed["title"],
                          "artist_display": prof.get("artist") or seed.get("artist") or "",
                          "release_year": prof.get("year") or seed.get("year"),
                          "primary_country": prof.get("country"),
                          "primary_language": prof.get("language"),
                          "genres": [{"name": g} for g in (prof.get("genres") or [])],
                          "mb_score": prof.get("mb_score"),
                          "mb_votes": prof.get("mb_votes") or 0,
                          "primary_type": prof.get("type") or seed.get("type"),
                          "secondary_types": prof.get("secondary_types") or []}
            trace.append(tools.trace(
                "local_album",
                f"《{album_meta['title']}》{album_meta['artist_display']} 本地建档"
                f" {'新增' if created else '已存在'} #{aid}",
                ms=int((time.time() - t0) * 1000)))
        return aid, album_meta, created

    def _save_review(self, text: str, album_id: int, album_meta: dict, created: bool,
                     trace: list[dict], t0: float) -> AgentReply:
        review = self.extractor.extract(text)
        supersede = self.kb.reviews.effective(album_id) is not None and review.stars is not None
        rid, r_created = tools.tool_review_save(self.kb, album_id, review, supersede=supersede)
        trace.append(tools.trace("review_save",
                                 f"评价 #{rid} ★{review.stars if review.stars is not None else '未评分'} "
                                 f"维度{len(review.dims)}项 {'串改口链' if supersede else '新记录'}"))
        # 新评价是偏好记忆的证据来源之一；只做轻量重算，不阻塞录入
        try:
            from ..knowledge_base.analysis import preference_memory as pm
            pm.derive(self.kb.conn)
        except Exception:
            _log.warning("录入后重算偏好失败 album=%s", album_id, exc_info=True)
        mb_rg_id = core.album_mb_rg_id(self.kb.conn, album_id)
        prof = self.kb.music.get(album_id) or {}
        return AgentReply(intent="ingest", trace=trace,
                          text=self._receipt(album_meta, review, created, supersede, r_created),
                          data={"album_id": album_id, "review_id": rid, "created": created,
                                "stars": review.stars, "dims": review.dims,
                                "extracted_by": review.extracted_by,
                                "album": {"album_id": album_id,
                                          "title": album_meta.get("title"),
                                          "artist": album_meta.get("artist_display"),
                                          "year": album_meta.get("release_year"),
                                          "rgid": mb_rg_id,
                                          "type": album_meta.get("primary_type"),
                                          "genres": [g["name"] for g in
                                                     (album_meta.get("genres") or [])][:4],
                                          "in_library": True, "status": "matched",
                                          "scene": (prof.get("genres") or [])[:4]},
                                "receipt": self._receipt_data(album_meta, review, created,
                                                              supersede, r_created),
                                "followups": self._followups(album_meta, review)})

    # ---------- 回执 ----------

    @staticmethod
    def _receipt_data(meta: dict, review, created: bool, supersede: bool,
                      r_created: bool) -> dict:
        """给前端渲染的结构化录入回执（纯文本回执仍保留给 API/命令行）。"""
        return {
            "kind": "ingest_receipt",
            "state": "created" if created else "refreshed",
            "title": meta.get("title") or "",
            "artist": meta.get("artist_display") or "",
            "year": meta.get("release_year"),
            "genres": [g["name"] for g in (meta.get("genres") or [])][:4],
            "country": meta.get("primary_country") or "",
            "language": meta.get("primary_language") or "",
            "type": meta.get("primary_type") or "",
            "secondary_types": list(meta.get("secondary_types") or []),
            "mb_score": meta.get("mb_score"),
            "mb_votes": meta.get("mb_votes") or 0,
            "stars": review.stars,
            "dims": dict(review.dims or {}),
            "body": (review.body or "")[:260],
            "complaint": review.complaint or "",
            "supersede": bool(supersede),
            "review_recorded": bool(r_created),
        }

    @staticmethod
    def _followups(meta: dict, review) -> list[str]:
        if review.stars is None and not review.dims:
            return []
        title = meta["title"]
        opts = [f"讲讲《{title}》这张的来路"]
        if review.dims:
            dim = max(review.dims.items(), key=lambda kv: abs(kv[1]))[0]
            label = {"production": "制作", "vocals": "人声", "lyrics": "歌词",
                     "coherence": "整体结构", "arrangement": "编曲",
                     "originality": "原创性", "songwriting": "写作", "mixing": "混音",
                     "energy": "能量"}.get(dim, "听感")
            opts.append(f"聊聊《{title}》的{label}这一面")
        if review.complaint:
            opts.append(f"《{title}》里我嫌的那点，具体卡在哪")
        opts.append(f"找几张和《{title}》同路子的")
        return opts[:3]

    @staticmethod
    def _receipt(meta: dict, review, created: bool, supersede: bool, r_created: bool) -> str:
        g = "、".join(x["name"] for x in (meta.get("genres") or [])[:3]) or "流派未知"
        lang = meta.get("primary_language") or "未知"
        lines = [f"{'已录入' if created else '库里已有，元数据已刷新'}：《{meta['title']}》"
                 f" — {meta.get('artist_display') or '未知艺人'}"]
        meta_bits = [str(meta.get("release_year") or "年份未知"),
                     g, f"{meta.get('primary_country') or '国家或地区未知'}·{lang}"]
        lines.append("　" + " · ".join(meta_bits))
        sec = meta.get("secondary_types") or []
        type_txt = (meta.get("primary_type") or "") + ("/" + "/".join(sec) if sec else "")
        if meta.get("mb_score") is not None and (meta.get("mb_votes") or 0) >= 10:
            lines.append(f"　MusicBrainz {meta['mb_score']:g}/5"
                         f"（{meta.get('mb_votes') or 0} 票）" + (f" · {type_txt}" if type_txt else ""))
        elif type_txt.strip():
            lines.append(f"　{type_txt}")
        if r_created:
            star_txt = f"★{review.stars:g}" if review.stars is not None else "没打星"
            lines.append(f"　你的判断：{star_txt}")
            if review.dims:
                lines.append("　维度：" + "、".join(f"{k}{v:+d}" for k, v in review.dims.items()))
            if review.complaint:
                lines.append(f"　我记下的嫌弃点：“{review.complaint}”")
            if supersede:
                lines.append("　（这条串在旧评价后面，旧观点保留了，以后能看出你改口）")
        else:
            lines.append("　这句评价之前已经记过了，没重复写。")
        return "\n".join(lines)
