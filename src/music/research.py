"""Album Research：聊专辑之前，先把这张唱片的资料收齐并**带来源落盘**。

产物不是"给模型一段背景"，而是一份可追溯的资料卡：
    identity（身份/类型/流派/厂牌）
    tracklist（曲目表与时长）
    review（Pitchfork / RYM 的评价与分数）
    background（采访/制作背景，可选）

每条资料都记录 source / source_url / retrieved_at / confidence，写入 album_research 表缓存；
同一张专辑（entity_key）在 TTL 内直接读缓存，不重复抓，也能在来源失效后回溯。
"""
from __future__ import annotations

import concurrent.futures
import logging
import time

from .. import config
from albumdb import store as core
from albumdb.util import fold, norm_title
from .providers import build_providers

_log = logging.getLogger(__name__)

_DETAIL_PREF = ("discogs", "spotify", "itunes")


def entity_key(title: str, artist: str | None = None) -> str:
    return f"{fold(artist) or '?'}|{norm_title(title) or fold(title) or '?'}"


def _fmt_duration(ms: int | None) -> str:
    if not ms:
        return ""
    s = int(round(ms / 1000))
    return f"{s // 60}:{s % 60:02d}"


def _track_text(tracks: list[dict]) -> str:
    lines = []
    for t in tracks[:40]:
        d = _fmt_duration(t.get("duration_ms"))
        lines.append(f"{t.get('disc', 1)}-{t.get('position')}. {t.get('title')}" +
                     (f" ({d})" if d else ""))
    return "\n".join(lines)


def _pick_provider(providers, source: str):
    return next((p for p in providers if p.name == source and p.available()), None)


def collect(kb, target: dict, focus: str = "overview", *, providers=None,
            editorial_fn=None, use_web: bool = True, refresh: bool = False,
            include_reviews: bool = True, timeout: float = 12.0) -> dict:
    """收集一张专辑的资料。target 至少要有 title / artist；有 album_id 会读写曲目表。"""
    title = (target.get("title") or "").strip()
    artist = (target.get("artist") or "").strip()
    key = entity_key(title, artist)
    ttl = config.RESOLVER["cache_ttl_days"]

    cached_rows = []
    if kb is not None and not refresh:
        try:
            cached_rows = core.load_research(kb.conn, key, max_age_days=ttl)
        except Exception:
            _log.warning("读资料缓存失败 key=%s", key, exc_info=True)
            cached_rows = []
        marker = next((r for r in cached_rows if r["kind"] == "marker"), None)
        if marker:
            return _assemble(key, target, cached_rows, cached=True)

    provs = providers if providers is not None else (
        build_providers(kb.music.mb) if kb is not None else build_providers(None))
    srcs = {(s.get("source"), s.get("external_id")) for s in (target.get("sources") or [])}
    album_id = target.get("album_id")
    started = time.time()

    # ---- 并行：曲目表 + 乐评 + 背景资料 ----
    def fetch_tracks():
        if kb is not None and album_id:
            existing = core.get_tracks(kb.conn, album_id)
            if existing:
                return {"tracks": existing, "source": existing[0].get("source") or "library",
                        "url": None, "detail": {}}
        for name in _DETAIL_PREF:
            for (s, ext) in srcs:
                if s != name or not ext:
                    continue
                p = _pick_provider(provs, name)
                if not p:
                    continue
                try:
                    got = p.album(ext) or {}
                except Exception:
                    _log.warning("抓曲目失败 provider=%s id=%s", name, ext, exc_info=True)
                    continue
                tracks = got.get("tracks") or []
                cand = got.get("candidate")
                url = getattr(cand, "url", None) if cand else None
                if tracks:
                    return {"tracks": tracks, "source": name, "url": url,
                            "detail": cand.to_dict() if cand else {}}
        return {"tracks": [], "source": None, "url": None, "detail": {}}

    def fetch_reviews():
        if not include_reviews:
            return None
        fn = editorial_fn
        if fn is None:
            # infrastructure 层提供乐评抓取；不再反向依赖 agent 包（G5 依赖反转）
            from src.infrastructure.providers.editorial import editorial as fn
        try:
            return fn(title, artist or None)
        except Exception:
            _log.warning("抓外部乐评失败 title=%s artist=%s", title, artist, exc_info=True)
            return None

    def fetch_background():
        if not use_web or not config.TAVILY_API_KEY or focus not in ("background", "production"):
            return None
        try:
            from src.infrastructure.providers.editorial import _tavily
            q = f'"{artist}" "{title}" album interview production background'
            got = _tavily(q, [], depth="basic", must=[title])
            return got
        except Exception:
            _log.warning("抓背景资料失败 title=%s", title, exc_info=True)
            return None

    results: dict[str, object] = {}
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=3)
    try:
        futs = {"tracks": ex.submit(fetch_tracks),
                "reviews": ex.submit(fetch_reviews),
                "background": ex.submit(fetch_background)}
        done, pending = concurrent.futures.wait(futs.values(), timeout=timeout)
        for k, fut in futs.items():
            if fut in done:
                try:
                    results[k] = fut.result()
                except Exception:
                    _log.warning("资料并行任务 %s 失败", k, exc_info=True)
                    results[k] = None
            else:
                results[k] = None
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    items: list[dict] = []
    now = core.now()
    src_names = sorted({s for s, _ in srcs if s} |
                       ({results["tracks"].get("source")}
                        if results.get("tracks") and results["tracks"].get("source") else set()))
    # ---- identity ----
    ident = {"title": title, "artist": artist, "year": target.get("year"),
             "type": target.get("type") or "", "genres": target.get("genres") or [],
             "label": target.get("label") or "", "sources": sorted(src_names)}
    ident_text = f"《{title}》{('— ' + artist) if artist else ''}"
    if target.get("year"):
        ident_text += f"（{target['year']}）"
    if target.get("type"):
        ident_text += f" · {target['type']}"
    if target.get("genres"):
        ident_text += " · 流派：" + "、".join(target["genres"][:4])
    if target.get("label"):
        ident_text += f" · 厂牌：{target['label']}"
    items.append({"kind": "identity", "content": ident_text, "source": ",".join(src_names) or "none",
                  "source_url": None, "confidence": 1.0 if target.get("year") else 0.8,
                  "retrieved_at": now, "payload": ident})

    # ---- tracklist ----
    tr = results.get("tracks") or {}
    tracks = tr.get("tracks") or []
    if tracks and kb is not None and album_id:
        try:
            core.save_tracks(kb.conn, album_id, tracks, tr.get("source") or "resolver")
        except Exception:
            _log.warning("保存曲目表失败 album=%s", album_id, exc_info=True)
    items.append({"kind": "tracklist", "content": _track_text(tracks) if tracks else None,
                  "source": tr.get("source") or "none", "source_url": tr.get("url"),
                  "confidence": 1.0 if tracks else 0.0, "retrieved_at": now,
                  "payload": {"tracks": tracks, "detail": tr.get("detail") or {}}})

    # ---- reviews ----
    ed = results.get("reviews")
    hits = (ed or {}).get("hits") or []
    for h in hits:
        items.append({"kind": "review", "content": (h.get("summary") or "")[:1400],
                      "source": h.get("site") or "editorial", "source_url": h.get("url"),
                      "confidence": 0.9 if h.get("score") else 0.8, "retrieved_at": now,
                      "payload": {"score": h.get("score"), "bnm": bool(h.get("bnm")),
                                  "year": h.get("year"),
                                  "excerpts": (h.get("excerpts") or [])[:2]}})

    # ---- background（Tavily，可选）----
    bg = results.get("background")
    if bg:
        for src in (bg.get("sources") or [])[:3]:
            items.append({"kind": "background", "content": (bg.get("summary") or "")[:900],
                          "source": "tavily", "source_url": src.get("url"),
                          "confidence": 0.55, "retrieved_at": now, "payload": {}})

    # 补齐 years：目录没给年份、但乐评页有日期时采用（有来源）
    if not target.get("year"):
        y = next((h.get("year") for h in hits if h.get("year")), None)
        if y:
            target["year"] = y
            ident["year"] = y

    if kb is not None:
        try:
            for it in items:
                core.add_research(kb.conn, key, album_id, it["kind"], it.get("content"),
                                  it.get("source"), it.get("source_url"), it.get("confidence"),
                                  it.get("payload"))
            core.add_research(kb.conn, key, album_id, "marker", None, "marker", None, 1.0,
                              {"elapsed_ms": int((time.time() - started) * 1000),
                               "sources_queried": src_names, "review_hit": bool(hits)})
        except Exception:
            _log.warning("资料卡落盘失败 key=%s", key, exc_info=True)

    all_items = items + [{"kind": "marker", "content": None, "source": "marker",
                          "source_url": None, "confidence": 1.0, "retrieved_at": now,
                          "payload": {"review_hit": bool(hits)}}]
    return _assemble(key, target, all_items, cached=False)


def _assemble(key: str, target: dict, rows: list[dict], *, cached: bool) -> dict:
    items = [r for r in rows if r.get("kind") != "marker"]
    marker = next((r for r in rows if r.get("kind") == "marker"), None)
    ident = next((r.get("payload") for r in items if r.get("kind") == "identity"), None) or {
        "title": target.get("title"), "artist": target.get("artist"),
        "year": target.get("year"), "type": target.get("type"),
        "genres": target.get("genres") or [], "label": target.get("label") or "",
        "sources": []}
    tr = next((r for r in items if r.get("kind") == "tracklist"), None) or {}
    tracks = ((tr.get("payload") or {}).get("tracks") or [])
    reviews = [r for r in items if r.get("kind") == "review"]
    backgrounds = [r for r in items if r.get("kind") == "background"]
    sources, seen = [], set()
    for r in reviews + backgrounds:
        u = r.get("source_url")
        if u and u not in seen:
            seen.add(u)
            sources.append({"title": r.get("source") or "source", "url": u})
    for r in items:
        if r.get("kind") == "tracklist" and r.get("source_url") and r["source_url"] not in seen:
            seen.add(r["source_url"])
            sources.append({"title": r.get("source") or "catalog", "url": r["source_url"]})
    missing = []
    if not ident.get("year"):
        missing.append("year")
    if not ident.get("artist"):
        missing.append("artist")
    if not tracks:
        missing.append("tracklist")
    if not reviews:
        missing.append("reviews")
    return {
        "key": key, "identity": ident, "tracks": tracks,
        "tracklist": tr.get("content") or "",
        "reviews": reviews, "backgrounds": backgrounds, "items": items,
        "sources": sources, "missing": missing, "cached": cached,
        "review_hit": bool(reviews) if marker is None else bool((marker.get("payload") or {}).get("review_hit")),
    }
