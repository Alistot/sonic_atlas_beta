"""身份层（适配器）：把用户这句话交给 Music Resolver，产出全链路统一的 seed。

Sonic Atlas 2.0 起，**这里不再让 LLM 猜实体**：
- 解析是确定性的（`parse_query`）；
- 实体是否存在、艺人/年份/类型是什么，只来自外部目录或本地库（含标题别名表）；
- 结果带 `status`：matched / partial_match / multiple_matches / not_found，
  以及 `resolution`（候选、证据、查询过的来源）。
- 2.1 起，上层必须按 `status` 分支：
  matched → 直接用；partial_match → 补信息确认；multiple_matches → 展示候选；
  not_found → 请用户补充信息或手动建档（搜索不到 ≠ 专辑不存在）。
- 指代上一张（这张/它/刚才那张）或没点名的追问，直接沿用会话里的 `last_album`。
"""
from __future__ import annotations

import logging
import re

from albumdb import store as core
from albumdb.util import fold, norm_title
from ..music import entity_match as em
from ..music.resolver import MusicResolver, Query, candidate_to_seed, parse_query

_log = logging.getLogger(__name__)

_POINTER = re.compile(r"(这张|那张|这一?盘|那盘|它|上一张|刚才那张|前面那张)")
_SIMILAR_TO_LAST = re.compile(r"(类似|差不多|这样的|这种|同一路|一样的)")
_QUOTED = re.compile(r"[《「『\"“][^》」』\"”]{1,80}[》」』\"”]")
# 「Rosalía 的 LUX」「The Microphones 的 The Glow, Pt. 2」——明确的"新名字"
_EXPLICIT_PAIR = re.compile(r"^([^，。？！?]{1,40}?)\s*的\s*(\S.*)$")
# 左边不是艺人名：指代 / 人称 / 疑问
_LEFT_STOP = re.compile(r"^(这|那|它|他|她|我|你|谁|刚才|上一张|前面|别的|其他|同样的|类似的)")
# 右边以这些词开头 → 问的是上一张的某个方面，不是新专辑
_FOLLOWUP_HEAD = re.compile(r"^(制作|编曲|录音|混音|音色|叙事|歌词|概念|主题|曲序|曲目|哪首|"
                            r"第[一二三四五六七八九十\d]+首|结构|风格|流派|背景|影响|怎么样|"
                            r"如何|好听|值得|来路|故事|成员|主唱|吉他|鼓|贝斯|弦乐|气场|气质|"
                            r"专辑|唱片|歌|音乐|作品|这类|那种)")
# 左边出现这些词 → 是在提请求/要推荐，不是在报一个新的「艺人 的 标题」
_REC_ASK = re.compile(r"(推荐|来点|来几张|找几张|想听|类似的|差不多|同路|这样的|这种|几张|"
                      r"有没有|有什么|换个|换点)")
# 追问句式：问的是上一张的某个方面，不是重新点名专辑
_FOLLOWUP = re.compile(r"(制作|编曲|录音|混音|音色|叙事|歌词|概念|主题|曲序|曲目|哪首|第[一二三四五六七八九十\d]+首|"
                       r"结构|风格|流派|背景|影响|怎么样|如何|好听|值得|来路|聊聊这个|展开|为什么|怎么)")


def _has_new_name(text: str, slots: dict, last: dict | None = None) -> bool:
    if (slots.get("album_hint") or "").strip():
        return True
    if _QUOTED.search(text or ""):
        return True
    m = _EXPLICIT_PAIR.match((text or "").strip())
    if not m:
        return False
    left, right = m.group(1).strip(), m.group(2).strip()
    if not left or _LEFT_STOP.match(left) or _POINTER.fullmatch(left):
        return False
    if _REC_ASK.search(left):
        # 「推荐一个和 Rosalía 的 LUX 差不多的」里虽然有请求词，但 relation 后面是明确艺人 → 仍算新名字
        rel = re.search(r"(?:和|跟|与|像)\s*([^和跟与像]{1,30})$", left)
        if not (rel and not _REC_ASK.search(rel.group(1)) and not _FOLLOWUP_HEAD.match(right)):
            return False
    if _FOLLOWUP_HEAD.match(right):
        return False
    if last and last.get("title") and norm_title(left) == norm_title(last["title"]):
        return False
    return True


def _seed_from_last(last: dict, source: str = "session") -> dict:
    return {**last, "artist_input": last.get("artist_input") or last.get("artist") or "",
            "title_input": last.get("title_input") or last.get("title") or "",
            "in_library": bool(last.get("album_id")), "source": source,
            "status": last.get("status") or "matched",
            "resolution": {"status": "matched", "from_session": True,
                           "candidates": [], "sources_queried": ["session"]}}


def _remember_confirmed_alias(kb, slots: dict, chosen: dict, seed: dict) -> None:
    """用户从候选中确认了实体：把原话里的艺人输入回写为别名（学习闭环）。

    「披头士」→ The Beatles 这类映射由此沉淀，下次同名输入走确定性路径。
    尽力而为：没有原话/没解析出艺人/写法已一致时不写。
    """
    try:
        src = (slots.get("resolver_source_text") or "").strip()
        if not src:
            return
        q = parse_query(src)
        if not q or not q.artist:
            return
        canon = (chosen.get("artist") or seed.get("artist") or "").strip()
        if not canon or fold(q.artist) == fold(canon):
            return
        from albumdb import store as core
        core.save_artist_alias(kb.conn, q.artist, canon, source="user_confirmed")
        kb.conn.commit()
    except Exception:
        _log.warning("确认别名回写失败", exc_info=True)


def attach_library(kb, seed: dict) -> dict:
    """候选若在库里已有档案，挂上 album_id 并把外部 ID 记进映射表； artists 对不上不挂。"""
    if kb is None or not seed.get("title"):
        return seed
    row = kb.music.find_in_library(seed["title"], seed.get("artist") or None)
    if not row:
        return seed
    try:
        prof = kb.music.get(row["id"]) or {}
    except Exception:
        _log.warning("读库内专辑档案 id=%s 失败", row.get("id"), exc_info=True)
        prof = {}
    aid = row["id"]
    for s in seed.get("sources") or []:
        if not s.get("external_id") or s.get("source") == "library":
            continue
        try:
            core.link_external_id(kb.conn, aid, s["source"], s["external_id"],
                                  url=s.get("url"), title=seed["title"], artist=seed.get("artist"))
            if s["source"] == "musicbrainz":
                core.set_album_mb_rg_id_if_missing(kb.conn, aid, s["external_id"])
        except Exception:
            _log.warning("挂外部 ID 失败 album=%s source=%s", aid, s.get("source"), exc_info=True)
    try:
        kb.conn.commit()
    except Exception:
        _log.warning("attach_library 提交失败 album=%s", aid, exc_info=True)
    out = {**seed, "album_id": aid, "in_library": True,
           "year": prof.get("year") or seed.get("year"),
           "scene": (prof.get("genres") or seed.get("scene") or [])[:4],
           "artist": row.get("artist_display") or seed.get("artist") or "",
           "title": row["title"], "status": seed.get("status") or "matched",
           "confidence": 1.0}
    return out


def _placeholder(status: str, q=None, raw: str = "", resolution: dict | None = None) -> dict:
    """未匹配时的占位结果。**上层必须先看 status**，不能只判空就继续。"""
    return {
        "title": getattr(q, "title", "") or "", "artist": getattr(q, "artist", "") or "",
        "artist_input": getattr(q, "artist", "") or "", "title_input": getattr(q, "title", "") or "",
        "year": getattr(q, "year_hint", None) if q is not None else None,
        "album_id": None, "in_library": False, "scene": [],
        "source": "resolver", "confidence": 0.0, "status": status,
        "resolution": resolution or {"status": status, "candidates": [], "query": {"raw": raw}},
    }


def _library_title_hit(kb, text: str) -> bool:
    """裸短标题防线（G17）：短输入在库里命中专辑标题或别名 → 是新专辑请求。

    只做精确归一匹配（find_in_library + find_by_alias），不触网、不做模糊，
    保证判定是确定性的。
    """
    if kb is None:
        return False
    t = (text or "").strip().strip("《》\"“”")
    if not t:
        return False
    try:
        if kb.music.find_in_library(t, None):
            return True
        return core.find_by_alias(kb.conn, t) is not None
    except Exception:
        _log.warning("裸短标题库检查失败 text=%s", t, exc_info=True)
        return False


def _record_resolution(kb, t: str, status: str, seed_or_result: dict,
                       session_id: str | None = None) -> None:
    """识别留痕（G16）：候选/来源/置信度落盘，事后可审计。尽力而为不阻断。"""
    if kb is None or not hasattr(kb, "conn"):
        return  # 基准集/离线场景无库可写，静默跳过
    try:
        from albumdb.repositories.identity_resolution import save_identity_resolution
        res = seed_or_result.get("resolution") or {}
        chosen = res.get("chosen") or (seed_or_result if status == "matched" else None)
        save_identity_resolution(
            kb.conn, user_input=t, status=status,
            entity_type=(chosen or {}).get("entity_type") or seed_or_result.get("entity_type"),
            confidence=float(seed_or_result.get("confidence") or 0.0),
            canonical_entity=chosen or {},
            candidates=res.get("candidates") or [],
            evidence=chosen.get("evidence") if isinstance(chosen, dict) else None,
            source_ids={"queried": res.get("sources_queried") or [],
                        "failed": res.get("providers_failed") or []},
            session_id=session_id)
    except Exception:
        _log.warning("识别留痕失败 input=%s status=%s", t, status, exc_info=True)


def resolve(kb, llm, text: str, slots: dict | None = None,
            sess: dict | None = None, *, providers=None) -> dict:
    """返回 seed（含 status / resolution）。调用方必须按 status 分支。"""
    slots = slots or {}
    sess = sess or {}
    last = sess.get("last_album") or {}
    t = (text or "").strip()

    # 用户从多候选中挑了一张（pending 由 server 放进 slots）
    chosen = slots.get("resolver_choice")
    if chosen and chosen.get("title"):
        seed = candidate_to_seed(chosen)
        seed["status"] = "matched"
        seed = attach_library(kb, seed)
        seed.setdefault("resolution", {"status": "matched", "chosen": chosen,
                                       "candidates": [chosen], "sources_queried": []})
        _remember_confirmed_alias(kb, slots, chosen, seed)
        return seed

    has_new = _has_new_name(t, slots, last)
    # 1) 纯指代 / 没点名新专辑的追问 → 沿用上一张
    if last.get("title"):
        if not has_new and (_POINTER.search(t) or _FOLLOWUP.search(t) or len(t) <= 12):
            # G17 收窄：无指代词的裸短标题若命中库内专辑/别名，是新请求不是追问
            if not (_POINTER.search(t) or _FOLLOWUP.search(t)) and \
                    _library_title_hit(kb, t):
                pass  # 落到下面的 resolver 流程
            else:
                return _seed_from_last(last)
        if _SIMILAR_TO_LAST.search(t) and not has_new:
            return _seed_from_last(last)

    # 1.5) 有指代但没有上一张：不能把「这张」当标题去搜，直接要用户补名字；
    #      但描述性指认（"那张斑马线封面的"）仍有识别价值，放行给 resolver
    if _POINTER.search(t) and not has_new and not em.looks_descriptive(t):
        return _placeholder("not_found", None, t, {
            "status": "not_found", "needs_context": True, "candidates": [],
            "sources_queried": [], "query": {"raw": t}})

    # 2) 有标题线索 → 走 Music Resolver；解析不出结构但像描述性指认
    #    （"斑马线封面的那张"）→ 原话交给 LLM 提议层，目录核实后待确认
    q = parse_query(slots.get("album_hint") or t) if slots.get("album_hint") else parse_query(t)
    if q is None:
        if em.looks_descriptive(t):
            resolver = MusicResolver(kb, llm=llm, providers=providers)
            result = resolver.resolve(Query(t, None, None, None, t), context_text=t)
        elif last.get("title"):
            return _seed_from_last(last)
        else:
            return _placeholder("not_found", None, t)
    else:
        resolver = MusicResolver(kb, llm=llm, providers=providers)
        result = resolver.resolve(q, context_text=t)
    status = result["status"]
    if status in ("matched", "partial_match") and result.get("chosen"):
        seed = candidate_to_seed(result["chosen"])
        # 规范化艺人名用于比对与展示，但保留用户输入原文（审计/回溯）
        seed["artist_input"] = (q.artist if q else "") or seed.get("artist") or ""
        seed["title_input"] = (q.title if q else "") or seed.get("title") or ""
        seed["status"] = "partial_match" if status == "partial_match" else "matched"
        seed["resolution"] = {k: result[k] for k in
                              ("status", "chosen", "candidates", "sources_queried",
                               "providers_failed", "query")}
        seed = attach_library(kb, seed)
        # 模糊命中（library_fuzzy）不是事实：即使专辑恰好在库里，也保持待确认，
        # 只有目录/本地库精确核实的候选才允许升级为 matched
        origin = ((seed.get("evidence") or {}).get("origin")
                  or (((seed.get("resolution") or {}).get("chosen") or {})
                      .get("evidence") or {}).get("origin"))
        if seed.get("in_library") and origin != "library_fuzzy":
            seed["status"] = "matched"
        _record_resolution(kb, t, seed["status"], seed,
                           session_id=sess.get("session_id"))
        return seed

    _record_resolution(kb, t, status, _placeholder(status, q, t, result),
                       session_id=sess.get("session_id"))
    return _placeholder(status, q, t, result)


def status_of(seed: dict | None) -> str:
    if not seed:
        return "not_found"
    if seed.get("status"):
        return seed["status"]
    return "matched" if seed.get("title") else "not_found"


def is_actionable(seed: dict | None) -> bool:
    """只有 matched 才允许直接进入下游；partial / multiple / not_found 必须先问人。"""
    return status_of(seed) == "matched" and bool((seed or {}).get("title"))


def rec_key(seed_or_cand: dict) -> str:
    """给库外推荐项一个稳定 key：反馈回写时靠它找回这条 rec_event。"""
    return "llm:" + (fold(seed_or_cand.get("artist")) or "?") + "|" + \
        (norm_title(seed_or_cand.get("title")) or "?")


# 兼容旧名
_attach_library = attach_library
