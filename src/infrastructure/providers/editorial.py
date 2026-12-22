"""外部乐评/背景资料抓取（infrastructure 层，自 src/agent/external.py 迁入）。

原模块位置：src/agent/external.py（现为其薄门面）。归属 infrastructure 的原因：
这是纯网络 I/O，与 Agent 决策无关；领域层 src/music/research.py 依赖它取乐评，
若留驻 agent 包则形成 领域层→Agent层 反向依赖（架构审计 G5）。

用户的要求很具体：聊一张库里没有的专辑，**先把这两家的评价端上来**，别拿百科和
MusicBrainz 的字段凑数。所以这里只做两件事：

1. Pitchfork：乐评 URL 有稳定规律（/reviews/albums/{artist}-{title}/），直接抓页面，
   从页面里的 `reviewBody` 取正文、从 `musicRating` 取分数。比搜索引擎准，也快。
2. RateYourMusic：站点挡爬虫，走 Tavily 限定域名，并且要求命中 `/release/album/` 的专辑页。

取不到就返回 None，让上层老实说"没取到"——绝不编分数、编引语。
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata

import httpx

from ... import config
from albumdb.util import fold

_log = logging.getLogger(__name__)

TIMEOUT = 9.0
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

EDITORIAL_SITES: list[tuple[str, str]] = [
    ("Pitchfork", "pitchfork.com"),
    ("RateYourMusic", "rateyourmusic.com"),
]


def _slug(s: str) -> str:
    d = unicodedata.normalize("NFKD", s or "")
    d = "".join(ch for ch in d if not unicodedata.combining(ch))
    d = d.lower().replace("&", " and ")
    d = re.sub(r"[^a-z0-9]+", "-", d).strip("-")
    return d


def _json_field(html: str, key: str) -> str:
    """从页面内嵌 JSON 里抠一个字符串字段（Pitchfork 是 Next.js，正文在 reviewBody）。"""
    m = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)"', html)
    if not m:
        return ""
    try:
        return json.loads('"' + m.group(1) + '"')
    except Exception:
        return m.group(1)


def _pitchfork(title: str, artist: str | None) -> dict | None:
    if not artist or not title:
        return None
    url = f"https://pitchfork.com/reviews/albums/{_slug(artist)}-{_slug(title)}/"
    try:
        r = httpx.get(url, headers={"User-Agent": UA}, follow_redirects=True, timeout=8.0)
    except Exception:
        _log.info("Pitchfork 请求失败 %s", url, exc_info=True)
        return None
    if r.status_code != 200:
        return None
    html = r.text

    head = fold(re.search(r"<title>([^<]{0,200})</title>", html).group(1)
                if re.search(r"<title>([^<]{0,200})</title>", html) else "")
    if fold(title) not in head or fold(artist) not in head:
        return None

    body = _json_field(html, "reviewBody").strip()
    desc = ""
    m = re.search(r'name="description" content="([^"]{0,400})"', html)
    if m:
        desc = m.group(1).strip()
    score_m = re.search(r'"musicRating":\{[^}]*?"score":([0-9.]+)', html)
    score = score_m.group(1) if score_m else None
    bnm = bool(re.search(r'"isBestNewMusic":true', html))
    # 乐评页的 datePublished 就是这张的发行/评论年，比让模型猜年份可靠
    y_m = re.search(r'"datePublished"\s*:\s*"(\d{4})', html)
    year = int(y_m.group(1)) if y_m else None

    if not (body or desc):
        return None
    lead = "Pitchfork"
    if score:
        lead += f" 评分 {score}"
    if bnm:
        lead += "（Best New Music）"
    summary = f"{lead}。{desc}" + (f"\n{body[:1200]}" if body else "")
    return {"site": "Pitchfork", "url": url, "score": score, "bnm": bnm, "year": year,
            "summary": summary.strip(), "excerpts": [x for x in (body[:700],) if x]}


def _tavily(query: str, domains: list[str], *, depth: str = "basic",
            must: list[str] | None = None) -> dict | None:
    if not config.TAVILY_API_KEY:
        return None
    body = {"api_key": config.TAVILY_API_KEY, "query": query, "search_depth": depth,
            "max_results": 5, "include_answer": True, "include_domains": domains}
    try:
        with httpx.Client(timeout=TIMEOUT) as c:
            r = c.post("https://api.tavily.com/search", json=body)
        if r.status_code >= 400:
            return None
        d = r.json()
        rows = [x for x in (d.get("results") or []) if isinstance(x, dict)]
        if must:
            keys = [k.casefold() for k in must if k and k.strip()]
            rows = [x for x in rows
                    if any(k in ((x.get("title") or "") + " " + (x.get("content") or "")).casefold()
                           for k in keys)]
            if not rows:
                return None
        summary = (d.get("answer") or "").strip() or " ".join(
            (x.get("content") or "")[:400] for x in rows[:3])
        if not summary:
            return None
        return {"summary": summary[:1800],
                "excerpts": [(x.get("content") or "").strip()[:600]
                             for x in rows[:3] if x.get("content")],
                "sources": [{"title": x.get("title"), "url": x.get("url")}
                            for x in rows[:5] if x.get("url")]}
    except Exception:
        return None


def _url_ok(raw_url: str, title: str, artist: str | None) -> bool:
    """URL 必须是这两家的**专辑页**，且 slug 里同时有标题与艺人。

    实测踩过：Tavily 给了一条 rateyourmusic 的"某用户收藏夹评论页"，
    正文里恰好有 Rosalía 和 Lux，评的却是另一位乌拉圭音乐人的同名唱片。
    """
    raw = (raw_url or "").lower()
    if "pitchfork.com" in raw:
        if "/reviews/albums/" not in raw:
            return False
    elif "rateyourmusic.com" in raw:
        if "/release/album/" not in raw:
            return False
    else:
        return False
    slug = fold(raw.replace("/", " ").replace("-", " ").replace("_", " "))
    need = [fold(title)] + ([fold(artist)] if artist else [])
    return all(n and n in slug for n in need)


def _rym(title: str, artist: str | None) -> dict | None:
    if not config.TAVILY_API_KEY:
        return None
    q = f'"{title}" {artist or ""} rateyourmusic album review'
    got = _tavily(q, ["rateyourmusic.com"], depth="advanced", must=[title])
    if not got:
        return None
    url = next((s.get("url") for s in got.get("sources") or []
                if s.get("url") and _url_ok(s["url"], title, artist)), "")
    if not url:
        return None
    url = re.sub(r"/reviews/\d+/?$", "/", url)
    blob = fold(" ".join([got.get("summary") or ""] + list(got.get("excerpts") or [])))
    if not all(n in blob for n in [fold(title)] + ([fold(artist)] if artist else []) if n):
        return None
    return {"site": "RateYourMusic", "url": url, "summary": got["summary"][:1200],
            "excerpts": got["excerpts"][:2]}


def editorial(title: str, artist: str | None = None) -> dict | None:
    """取 Pitchfork / RYM 的评价。返回 {"hits":[...], "sources":[...]} 或 None。

    先抓 Pitchfork（直连，稳、快），**没命中才去问 RYM**。两家同时打的话，
    每次聊天都要多花一次 Tavily 往返，而大多数情况下 Pitchfork 一击就中。
    """
    title = (title or "").strip()
    if not title:
        return None

    hits: list[dict] = []
    pf = None
    try:
        pf = _pitchfork(title, artist)
    except Exception:
        _log.warning("Pitchfork 解析失败 title=%s", title, exc_info=True)
        pf = None
    if pf:
        hits.append(pf)
    else:
        try:
            rym = _rym(title, artist)
        except Exception:
            _log.warning("RYM 检索失败 title=%s", title, exc_info=True)
            rym = None
        if rym:
            hits.append(rym)
    if not hits:
        return None
    year = next((h.get("year") for h in hits if h.get("year")), None)
    return {"provider": "、".join(h["site"] for h in hits), "hits": hits, "year": year,
            "sources": [{"title": h["site"], "url": h["url"]} for h in hits]}


def provider_status() -> dict:
    return {"tavily": bool(config.TAVILY_API_KEY),
            "editorial": [s for s, _ in EDITORIAL_SITES],
            "note": "聊天只取 Pitchfork（直接抓乐评页）/ RateYourMusic（Tavily 限定域名）；"
                    "取不到就直说，不编造评价"}
