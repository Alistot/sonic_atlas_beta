"""MusicBrainz 查询工具。

工程约束（都是为了不把 IP 玩死 / 不把脏数据写进库）：
  - 1 req/s 硬限流
  - UA 必须带联系方式
  - 429/503 指数退避
  - 全部响应过缓存表 mb_cache（rating/genres 会变，TTL 短）
  - 抓取失败不阻塞录入：返回 partial payload，album 落 draft
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .util import canon_genre, date_precision, norm_title, release_year

WS = "https://musicbrainz.org/ws/2/"
UA = "AlbumDB/0.1 ( mailto:albumdb@example.com )"

DEFAULT_TTL = 7 * 24 * 3600      # 专辑基础信息
VOLATILE_TTL = 24 * 3600         # 社区评分 / 流派票数


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class MBError(RuntimeError):
    pass


class MBClient:
    def __init__(self, conn, min_interval: float = 1.1, max_retries: int = 3, verbose: bool = False):
        self.conn = conn
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.verbose = verbose
        self._last = 0.0

    # ---------- 底层抓取 ----------

    def _log(self, kind, ref, status, detail="", latency=None):
        self.conn.execute(
            "INSERT INTO ingest_log(kind, ref, status, detail, latency_ms, created_at) VALUES (?,?,?,?,?,?)",
            (kind, ref, status, detail, latency, now()),
        )
        self.conn.commit()

    def _http(self, path: str, params: dict) -> dict:
        url = WS + path + "?" + urllib.parse.urlencode(params)
        ttl = VOLATILE_TTL if params.get("inc") and any(
            x in params["inc"] for x in ("ratings", "genres", "tags")
        ) else DEFAULT_TTL

        row = self.conn.execute(
            "SELECT body FROM mb_cache WHERE url=? AND (julianday(?) - julianday(fetched_at)) * 86400 < ttl_seconds",
            (url, now()),
        ).fetchone()
        if row:
            return json.loads(row["body"])

        last_err = None
        for attempt in range(self.max_retries + 1):
            gap = time.time() - self._last
            if gap < self.min_interval:
                time.sleep(self.min_interval - gap)
            self._last = time.time()
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            t0 = time.time()
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    body = resp.read().decode("utf-8")
                latency = int((time.time() - t0) * 1000)
                data = json.loads(body)
                if "error" in data:
                    raise MBError(str(data["error"]))
                self.conn.execute(
                    "INSERT OR REPLACE INTO mb_cache(url, endpoint, body, fetched_at, ttl_seconds) VALUES (?,?,?,?,?)",
                    (url, path, body, now(), ttl),
                )
                self._log("mb_fetch", path, "ok", url, latency)
                return data
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}"
                self._log("mb_fetch", path, "retry", last_err + " " + url, None)
                if e.code in (429, 503, 502, 504) and attempt < self.max_retries:
                    time.sleep(2 ** attempt * 1.5)
                    continue
                break
            except (urllib.error.URLError, MBError, json.JSONDecodeError) as e:
                last_err = str(e)
                self._log("mb_fetch", path, "retry", last_err[:400], None)
                if attempt < self.max_retries:
                    time.sleep(2 ** attempt)
                    continue
                break
        raise MBError(f"MusicBrainz 抓取失败（{last_err}）: {url}")

    # ---------- 工具 1：搜索（用于消歧） ----------

    def search(self, title: str, artist: str | None = None, limit: int = 6) -> list[dict]:
        q = f'releasegroup:"{title}"'
        if artist:
            q += f' AND artist:"{artist}"'
        data = self._http("release-group/", {"query": q, "fmt": "json", "limit": limit})
        out = []
        for rg in data.get("release-groups", []):
            ac = rg.get("artist-credit") or []
            name = "".join(
                (a.get("name", "") + (a.get("joinphrase") or "")) for a in ac if isinstance(a, dict)
            ) or (ac[0]["artist"]["name"] if ac and isinstance(ac[0], dict) else "")
            out.append({
                "mb_rg_id": rg.get("id"),
                "title": rg.get("title"),
                "primary_type": rg.get("primary-type"),
                "secondary_types": rg.get("secondary-types") or [],
                "first_release_date": rg.get("first-release-date"),
                "artist": name.strip(),
                "disambiguation": rg.get("disambiguation"),
                "match_score": rg.get("score"),
                "release_count": rg.get("count"),
            })
        return out

    # ---------- 工具 2：拉专辑全量 ----------

    def fetch_release_group(self, rgid: str) -> dict:
        return self._http(
            f"release-group/{rgid}",
            {"inc": "artists+genres+tags+ratings+releases+artist-credits", "fmt": "json"},
        )

    # ---------- 工具 3：拉版本明细 ----------

    def fetch_release(self, rid: str) -> dict:
        return self._http(f"release/{rid}", {"inc": "media+labels+artist-credits", "fmt": "json"})

    def fetch_artist(self, arid: str) -> dict:
        return self._http(f"artist/{arid}", {"fmt": "json"})

    # ---------- 工具 4：艺人检索（"类似 X" 的推荐要靠它拿流派） ----------

    def search_artist(self, name: str, limit: int = 3) -> list[dict]:
        data = self._http("artist/", {"query": f'artist:"{name}"', "fmt": "json", "limit": limit})
        if not data.get("artists"):
            data = self._http("artist/", {"query": name, "fmt": "json", "limit": limit})
        out = []
        for a in data.get("artists", []):
            out.append({"mb_artist_id": a.get("id"), "name": a.get("name"),
                        "score": a.get("score"), "country": a.get("country"),
                        "disambiguation": a.get("disambiguation"),
                        "type": a.get("type")})
        return out

    def artist_profile(self, name: str) -> dict | None:
        """艺人档案：成员与角色、活跃年代、地区、流派。用于"介绍一下这个乐队/主唱"。"""
        hits = self.search_artist(name, limit=3)
        if not hits:
            return None
        top = hits[0]
        d = self._http(f"artist/{top['mb_artist_id']}",
                       {"inc": "genres+tags+artist-rels+url-rels", "fmt": "json"})
        members = []
        for r in (d.get("relations") or []):
            if r.get("type") != "member of band":
                continue
            a = r.get("artist") or {}
            members.append({"name": a.get("name"), "roles": r.get("attributes") or [],
                            "begin": r.get("begin"), "end": r.get("end"),
                            "ended": bool(r.get("ended"))})
        span = d.get("life-span") or {}
        gs = [g["name"] for g in (d.get("genres") or [])]
        if not gs:
            gs = [t["name"] for t in (d.get("tags") or []) if int(t.get("count") or 0) >= 2]
        return {"mb_artist_id": top["mb_artist_id"], "name": d.get("name") or top["name"],
                "type": d.get("type") or top.get("type"),
                "country": (d.get("area") or {}).get("name") or top.get("country"),
                "begin": span.get("begin"), "end": span.get("end"), "ended": span.get("ended"),
                "disambiguation": d.get("disambiguation") or top.get("disambiguation"),
                "genres": gs[:6], "members": members}

    def artist_genres(self, arid: str, limit: int = 3) -> list[str]:
        a = self._http(f"artist/{arid}", {"inc": "genres+tags", "fmt": "json"})
        gs = [g["name"] for g in (a.get("genres") or [])]
        if not gs:
            gs = [t["name"] for t in (a.get("tags") or []) if int(t.get("count") or 0) >= 2]
        return gs[:limit]

    # ---------- 组装标准化 payload ----------

    def build_payload(self, rgid: str, max_releases: int = 4) -> dict:
        rg = self.fetch_release_group(rgid)

        artists = []
        for ac in rg.get("artist-credit") or []:
            if not isinstance(ac, dict) or "artist" not in ac:
                continue
            a = ac["artist"]
            artists.append({"mb_artist_id": a.get("id"), "name": a.get("name"),
                            "sort_name": a.get("sort-name"), "role": "main",
                            "joinphrase": ac.get("joinphrase") or ""})
        artist_display = "".join(
            (x["name"] + (x.get("joinphrase") or "")) for x in artists
        ).strip()

        # 流派：genres 带票数；没有就退回 tags
        genres = []
        if rg.get("genres"):
            genres = [{"raw": g["name"], "votes": int(g.get("count") or 0)} for g in rg["genres"]]
        elif rg.get("tags"):
            genres = [{"raw": t["name"], "votes": int(t.get("count") or 0)} for t in rg["tags"]]
        # 同义归一并合并票数
        merged: dict[str, dict] = {}
        for g in genres:
            c = canon_genre(g["raw"])
            if not c:
                continue
            slot = merged.setdefault(c, {"name": c, "votes": 0, "aliases": []})
            slot["votes"] += g["votes"]
            if g["raw"].lower() != c:
                slot["aliases"].append(g["raw"])
        genre_list = sorted(merged.values(), key=lambda x: -x["votes"])
        # 长尾 tag 会污染"我的流派偏好"：只有 1 票的 mushroom 类标签直接压掉，
        # 但若整体票数都稀疏（小众专辑），至少保留 3 个，避免流派全空。
        strong = [g for g in genre_list if g["votes"] >= 2][:5]
        if len(strong) < 3:
            for g in genre_list:
                if g not in strong:
                    strong.append(g)
                if len(strong) >= 3:
                    break
        genre_list = strong[:5]

        # 评分：MB 是 0-5 制
        r = rg.get("rating") or {}
        rating = None
        if r.get("value") is not None:
            rating = {
                "source": "mb",
                "score": round(float(r["value"]), 2),
                "scale_max": 5.0,
                "votes_count": int(r.get("votes-count") or 0),
            }

        # 版本：优先 Official，抓明细补 country / language
        embedded = rg.get("releases") or []
        official = [x for x in embedded if (x.get("status") or "Official") == "Official"] or embedded
        official = official[:max_releases]

        editions, countries, langs = [], [], []
        for emb in official:
            try:
                rel = self.fetch_release(emb["id"])
            except MBError:
                editions.append({"mb_release_id": emb["id"], "title": emb.get("title"),
                                 "status": emb.get("status"), "is_primary": 0, "_partial": True})
                continue
            tr = (rel.get("text-representation") or {})
            lang = tr.get("language")
            codes = [c for e in (rel.get("release-events") or []) for c in
                     ((e.get("area") or {}).get("iso-3166-1-codes") or [])]
            if rel.get("country"):
                codes.append(rel["country"])
            codes = sorted(set(codes))
            countries.extend(codes)
            if lang:
                langs.append(lang)
            label_info = (rel.get("label-info") or [{}])
            media = (rel.get("media") or [{}])
            editions.append({
                "mb_release_id": rel.get("id"),
                "title": rel.get("title"),
                "country_codes": codes,
                "release_date": rel.get("date"),
                "date_precision": date_precision(rel.get("date")),
                "status": rel.get("status"),
                "label": (label_info[0].get("label") or {}).get("name") if label_info else None,
                "catalog_number": label_info[0].get("catalog-number") if label_info else None,
                "format": media[0].get("format") if media else None,
                "barcode": rel.get("barcode"),
                "track_count": sum(int(m.get("track-count") or 0) for m in (rel.get("media") or [])),
                "language": lang,
                "script": tr.get("script"),
                "is_primary": 0,
                "_partial": False,
            })

        # 主版本：最早的 Official
        dated = [e for e in editions if e.get("release_date")]
        dated.sort(key=lambda e: (len(e["release_date"]), e["release_date"]))
        if dated:
            dated[0]["is_primary"] = 1

        # 国家：以艺人所属国为准。
        # 版本集合来自抽样（只抓了前几个 release），拿它定"专辑国家"会偏 ——
        # Nevermind 最早那版是 1991-09 澳洲版，直接用会得出 AU。
        artist_country = None
        for a in artists:
            if a.get("mb_artist_id"):
                try:
                    artist_country = (self.fetch_artist(a["mb_artist_id"]) or {}).get("country")
                except MBError:
                    artist_country = None
                break
        edition_countries = sorted(set(countries))
        if artist_country:
            primary_country, country_source = artist_country, "artist"
        elif edition_countries:
            primary_country, country_source = edition_countries[0], "edition"
        else:
            primary_country, country_source = None, "unknown"

        uniq_langs = sorted(set(langs))
        if len(uniq_langs) == 0:
            language, lang_conf = "unknown", "unknown"
        elif len(uniq_langs) == 1:
            language, lang_conf = uniq_langs[0], "high"
        else:
            language, lang_conf = uniq_langs[0], "medium"   # 多语言版本并存，取最先出现的，标中置信

        filled = sum(1 for v in [rg.get("title"), rg.get("first-release-date"),
                                 artist_display or None, genre_list or None,
                                 primary_country, None if language == "unknown" else language, rating]
                     if v)
        return {
            "mb_rg_id": rg.get("id"),
            "title": rg.get("title"),
            "title_norm": norm_title(rg.get("title")),
            "primary_type": rg.get("primary-type"),
            "secondary_types": rg.get("secondary-types") or [],
            "first_release_date": rg.get("first-release-date"),
            "date_precision": date_precision(rg.get("first-release-date")),
            "release_year": release_year(rg.get("first-release-date")),
            "primary_country": primary_country,
            "country_source": country_source,
            "artist_country": artist_country,
            "countries": sorted(set(countries)),
            "primary_language": language,
            "language_confidence": lang_conf,
            "disambiguation": rg.get("disambiguation"),
            "artist_display": artist_display,
            "artists": artists,
            "genres": genre_list,
            "rating": rating,
            "editions": editions,
            "metadata_completeness": int(filled / 7 * 100),
            "payload_hash": hashlib.sha1(
                json.dumps(rg, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()[:16],
            "fetched_at": now(),
        }
