"""外部音乐目录 Provider：统一“按名字找实体、按外部 ID 取详情”的接口。

设计原则（Sonic Atlas 2.0）：
- 任何一家数据库都不是唯一真相。MusicBrainz 是规范化实体源；iTunes 是免密钥的商业目录兜底；
  Discogs / Spotify 配了密钥才启用。哪一家能确认就用哪一家，多家一致则置信度更高。
- provider 只负责**从外部目录取事实**，不做决策，也不调用 LLM。
- 所有解析都返回统一的 Candidate，调用方不关心来源差异。
"""
from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from .. import config
from albumdb.util import fold, norm_title, release_year

TIMEOUT = 8.0
UA = "SonicAtlas/0.4 ( personal music library; https://localhost )"
RATE_LIMIT_MAX_WAIT = 2.0        # Retry-After 上限，防长阻塞
RATE_LIMIT_DEFAULT_WAIT = 0.5    # 无 Retry-After 头时的默认等待


class ProviderError(RuntimeError):
    pass


class ProviderHTTPError(ProviderError):
    """带状态码的 ProviderError（仍是 ProviderError，调用方语义不变）。"""

    def __init__(self, message: str, status_code: int = 0,
                 headers: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers or {}


def _retry_after_seconds(headers: dict | None) -> float:
    """读 Retry-After 头（仅数字秒），压到上限；缺失/非法用短默认值。"""
    raw = ""
    if headers:
        raw = str(headers.get("Retry-After") or headers.get("retry-after") or "")
    if raw.strip().isdigit():
        return min(float(raw.strip()), RATE_LIMIT_MAX_WAIT)
    return RATE_LIMIT_DEFAULT_WAIT


def http_get_json(url: str, params: dict | None = None,
                  headers: dict | None = None, timeout: float = TIMEOUT) -> Any:
    """GET → JSON。测试里替换这个函数即可模拟任意 provider。

    遇 429 时读 Retry-After（上限 RATE_LIMIT_MAX_WAIT 秒）等待后重试一次；
    重试仍 429 → 按 ProviderHTTPError（ProviderError 子类）失败。
    """
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    try:
        r = httpx.get(url, params=params, headers=h, timeout=timeout, follow_redirects=True)
        if r.status_code == 429:
            time.sleep(_retry_after_seconds(r.headers))
            r = httpx.get(url, params=params, headers=h, timeout=timeout,
                          follow_redirects=True)
    except httpx.HTTPError as e:
        raise ProviderError(f"网络错误：{e}") from e
    if r.status_code >= 400:
        raise ProviderHTTPError(f"HTTP {r.status_code}", status_code=r.status_code,
                                headers=dict(r.headers))
    try:
        return r.json()
    except ValueError as e:
        raise ProviderError("响应不是 JSON") from e


def http_post_form(url: str, data: dict, headers: dict | None = None,
                   timeout: float = TIMEOUT) -> Any:
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    try:
        r = httpx.post(url, data=data, headers=h, timeout=timeout)
    except httpx.HTTPError as e:
        raise ProviderError(f"网络错误：{e}") from e
    if r.status_code >= 400:
        raise ProviderError(f"HTTP {r.status_code}")
    return r.json()


@dataclass
class Candidate:
    source: str
    external_id: str
    title: str
    artist: str = ""
    date: str | None = None
    year: int | None = None
    type: str = "Album"                 # Album / EP / Single / Live / Compilation / Unknown
    secondary_types: list[str] = field(default_factory=list)
    track_count: int | None = None
    genres: list[str] = field(default_factory=list)
    label: str = ""
    url: str = ""
    disambiguation: str = ""
    raw_score: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Candidate":
        allowed = {f for f in cls.__dataclass_fields__}          # type: ignore[attr-defined]
        return cls(**{k: v for k, v in (d or {}).items() if k in allowed})


# ---------- 类型归一 ----------

def classify_type(name: str = "", raw_type: str = "", secondary: list[str] | None = None,
                  track_count: int | None = None) -> tuple[str, list[str]]:
    """把各家五花八门的类型归一成 Album / EP / Single / Live / Compilation。"""
    sec = [str(x) for x in (secondary or []) if x]
    nm = (name or "").lower()
    rt = (raw_type or "").lower()
    sec_l = {s.lower() for s in sec}
    if "live" in sec_l or re.search(r"\b(live|unplugged|concert)\b", nm) or rt == "live":
        return "Live", sec
    if "compilation" in sec_l or re.search(r"\b(greatest hits|best of|compilation|anthology)\b", nm) \
            or rt == "compilation":
        return "Compilation", sec
    if "ep" in sec_l or rt == "ep" or re.search(r"(?:^|\s)[-–—]\s*ep$|\bep$", nm):
        return "EP", sec
    if "single" in sec_l or rt == "single" or re.search(r"(?:^|\s)[-–—]\s*single$", nm):
        return "Single", sec
    if rt == "album" or "album" in sec_l:
        return "Album", sec
    if track_count and track_count <= 3:
        return "Single", sec
    return (rt.title() if rt in ("album", "ep", "single", "live", "compilation") else "Album"), sec


class Provider:
    name = "base"

    def available(self) -> bool:
        return True

    def search(self, title: str, artist: str | None = None, limit: int = 10) -> list[Candidate]:
        raise NotImplementedError

    def album(self, external_id: str) -> dict | None:
        """{"candidate": Candidate, "tracks": [{disc, position, title, duration_ms}]}"""
        return None


# ---------- MusicBrainz ----------

class MusicBrainzProvider(Provider):
    name = "musicbrainz"

    def __init__(self, mb):
        self.mb = mb

    def available(self) -> bool:
        return self.mb is not None

    def search(self, title: str, artist: str | None = None, limit: int = 10) -> list[Candidate]:
        rows = self.mb.search(title, artist, limit=limit)
        out = []
        for r in rows:
            typ, sec = classify_type(r.get("title") or "", r.get("primary_type") or "",
                                     r.get("secondary_types") or [])
            out.append(Candidate(
                source="musicbrainz", external_id=r.get("mb_rg_id") or "",
                title=r.get("title") or "", artist=(r.get("artist") or "").strip(),
                date=r.get("first_release_date"), year=release_year(r.get("first_release_date")),
                type=typ, secondary_types=sec,
                disambiguation=r.get("disambiguation") or "",
                url=f"https://musicbrainz.org/release-group/{r.get('mb_rg_id')}",
                raw_score=float(r["match_score"]) if r.get("match_score") is not None else None))
        return out


# ---------- iTunes（免密钥，作为第二来源与曲目源） ----------

class ITunesProvider(Provider):
    name = "itunes"
    SEARCH = "https://itunes.apple.com/search"
    LOOKUP = "https://itunes.apple.com/lookup"

    def available(self) -> bool:
        return True

    def _cand(self, r: dict) -> Candidate | None:
        if r.get("wrapperType") != "collection" and r.get("collectionType") != "Album":
            return None
        cid = r.get("collectionId")
        name = r.get("collectionName") or r.get("trackName") or ""
        if not cid or not name:
            return None
        date = (r.get("releaseDate") or "")[:10] or None
        tc = r.get("trackCount")
        typ, sec = classify_type(name, r.get("collectionType") or "", [], tc)
        genre = r.get("primaryGenreName") or ""
        return Candidate(
            source="itunes", external_id=str(cid), title=name,
            artist=(r.get("artistName") or "").strip(), date=date, year=release_year(date),
            type=typ, secondary_types=sec, track_count=int(tc) if tc else None,
            genres=[genre] if genre else [], url=r.get("collectionViewUrl") or "",
            raw_score=None)

    def search(self, title: str, artist: str | None = None, limit: int = 10) -> list[Candidate]:
        term = " ".join(x for x in (title, artist) if x).strip()
        data = http_get_json(self.SEARCH, {
            "term": term, "entity": "album", "limit": min(limit, 20), "media": "music"})
        out = []
        for r in (data.get("results") or []):
            c = self._cand(r)
            if c:
                out.append(c)
        return out

    def album(self, external_id: str) -> dict | None:
        data = http_get_json(self.LOOKUP, {
            "id": external_id, "entity": "song", "limit": 200})
        rows = data.get("results") or []
        cand, tracks = None, []
        for r in rows:
            if r.get("wrapperType") == "collection" or r.get("collectionType") == "Album":
                if str(r.get("collectionId")) == str(external_id):
                    cand = self._cand(r)
            elif r.get("wrapperType") == "track":
                if str(r.get("collectionId")) != str(external_id):
                    continue
                tracks.append({
                    "disc": int(r.get("discNumber") or 1),
                    "position": int(r.get("trackNumber") or len(tracks) + 1),
                    "title": r.get("trackName") or "",
                    "duration_ms": int(r.get("trackTimeMillis") or 0) or None,
                    "external_id": str(r.get("trackId") or ""),
                })
        if not cand:
            return None
        tracks.sort(key=lambda t: (t["disc"], t["position"]))
        return {"candidate": cand, "tracks": tracks}


# ---------- Discogs（需要 token；有 token 才启用） ----------

class DiscogsProvider(Provider):
    name = "discogs"
    SEARCH = "https://api.discogs.com/database/search"
    RELEASE = "https://api.discogs.com/releases/{id}"

    def __init__(self, token: str | None = None):
        self.token = token if token is not None else config.DISCOGS_TOKEN

    def available(self) -> bool:
        return bool(self.token)

    def _type_from_formats(self, formats: list | None, name: str = "") -> tuple[str, list[str]]:
        desc = []
        for f in formats or []:
            if isinstance(f, dict):
                desc += [str(x) for x in (f.get("descriptions") or [])]
                desc.append(str(f.get("name") or ""))
        return classify_type(name, "", desc)

    def search(self, title: str, artist: str | None = None, limit: int = 10) -> list[Candidate]:
        params = {"type": "release", "title": title, "token": self.token,
                  "per_page": min(limit, 25)}
        if artist:
            params["artist"] = artist
        data = http_get_json(self.SEARCH, params)
        out = []
        for r in (data.get("results") or []):
            full = r.get("title") or ""
            # Discogs 的 title 是 "Artist - Title"
            art, _, ttl = full.partition(" - ")
            if not ttl:
                ttl, art = full, ""
            typ, sec = self._type_from_formats(r.get("format") or [], ttl)
            rid = r.get("id")
            if not rid:
                continue
            out.append(Candidate(
                source="discogs", external_id=str(rid), title=ttl.strip(), artist=art.strip(),
                year=int(r["year"]) if str(r.get("year") or "").isdigit() else None,
                date=str(r["year"]) if r.get("year") else None, type=typ, secondary_types=sec,
                genres=[x for x in (r.get("genre") or r.get("style") or []) if x][:4],
                label=",".join(r.get("label") or [])[:80],
                url=f"https://www.discogs.com/release/{rid}", raw_score=None))
        return out

    def album(self, external_id: str) -> dict | None:
        data = http_get_json(self.RELEASE.format(id=external_id), {"token": self.token})
        title = data.get("title") or ""
        artists = data.get("artists") or []
        artist = " / ".join(a.get("name", "") for a in artists if isinstance(a, dict))
        typ, sec = self._type_from_formats(data.get("formats") or [], title)
        cand = Candidate(
            source="discogs", external_id=str(external_id), title=title, artist=artist,
            year=int(data["year"]) if str(data.get("year") or "").isdigit() else None,
            date=str(data["year"]) if data.get("year") else None, type=typ, secondary_types=sec,
            genres=[x for x in (data.get("genres") or []) + (data.get("styles") or []) if x][:5],
            label=",".join(x.get("name", "") for x in (data.get("labels") or [])
                           if isinstance(x, dict))[:80],
            url=f"https://www.discogs.com/release/{external_id}")
        tracks = []
        for i, t in enumerate(data.get("tracklist") or [], 1):
            if t.get("type_") != "track" or not t.get("title"):
                continue
            pos = t.get("position") or ""
            pos_n = int(pos) if str(pos).isdigit() else i
            tracks.append({"disc": 1, "position": pos_n, "title": t["title"],
                           "duration_ms": _parse_duration(t.get("duration"))})
        return {"candidate": cand, "tracks": tracks}


def _parse_duration(s: str | None) -> int | None:
    if not s:
        return None
    parts = [p for p in str(s).split(":") if p.isdigit()]
    if not parts:
        return None
    ms = 0
    for p in parts:
        ms = ms * 60 + int(p)
    return ms * 1000 if ms else None


# ---------- Spotify（需要 client id/secret；有才启用） ----------

class SpotifyProvider(Provider):
    name = "spotify"
    SEARCH = "https://api.spotify.com/v1/search"
    ALBUM = "https://api.spotify.com/v1/albums/{id}"
    TOKEN_URL = "https://accounts.spotify.com/api/token"

    def __init__(self, client_id: str | None = None, client_secret: str | None = None):
        self.client_id = client_id if client_id is not None else config.SPOTIFY_CLIENT_ID
        self.client_secret = client_secret if client_secret is not None else config.SPOTIFY_CLIENT_SECRET
        self._token: str | None = None

    def available(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def _auth(self) -> dict:
        if not self._token:
            data = http_post_form(self.TOKEN_URL, {
                "grant_type": "client_credentials",
                "client_id": self.client_id, "client_secret": self.client_secret})
            self._token = data.get("access_token") or ""
        return {"Authorization": f"Bearer {self._token}"}

    def _get(self, url: str, params: dict | None = None) -> Any:
        """带 401 刷新的 GET：token 失效时清缓存重取一次并重试（只重试一次防循环）。"""
        try:
            return http_get_json(url, params, self._auth())
        except ProviderHTTPError as e:
            if e.status_code != 401:
                raise
            self._token = None
            return http_get_json(url, params, self._auth())

    def _cand(self, r: dict, genres: list[str] | None = None, label: str = "") -> Candidate:
        date = r.get("release_date") or None
        imgs = r.get("images") or []
        artists = r.get("artists") or []
        typ, sec = classify_type(r.get("name") or "", r.get("album_type") or "", [],
                                 r.get("total_tracks"))
        return Candidate(
            source="spotify", external_id=r.get("id") or "", title=r.get("name") or "",
            artist=", ".join(a.get("name", "") for a in artists if isinstance(a, dict)),
            date=date, year=release_year(date), type=typ, secondary_types=sec,
            track_count=r.get("total_tracks"), genres=list(genres or [])[:5], label=label,
            url=((r.get("external_urls") or {}).get("spotify")
                 or (imgs[0].get("url") if imgs else "")),
            raw_score=None)

    def search(self, title: str, artist: str | None = None, limit: int = 10) -> list[Candidate]:
        q = f'album:"{title}"' + (f' artist:"{artist}"' if artist else "")
        data = self._get(self.SEARCH, {"q": q, "type": "album",
                                       "limit": min(limit, 20)})
        return [self._cand(r) for r in
                ((data.get("albums") or {}).get("items") or []) if r.get("id")]

    def album(self, external_id: str) -> dict | None:
        data = self._get(self.ALBUM.format(id=external_id))
        cand = self._cand(data, data.get("genres"), data.get("label") or "")
        tracks = []
        for i, t in enumerate(((data.get("tracks") or {}).get("items") or []), 1):
            tracks.append({"disc": int(t.get("disc_number") or 1),
                           "position": int(t.get("track_number") or i),
                           "title": t.get("name") or "",
                           "duration_ms": t.get("duration_ms"),
                           "external_id": t.get("id") or ""})
        return {"candidate": cand, "tracks": tracks}


# ---------- 注册表 ----------

def build_providers(mb=None) -> list[Provider]:
    """默认启用的来源：MusicBrainz（规范化实体）+ iTunes（免密钥、带曲目）；
    Discogs / Spotify 配了密钥自动加入。"""
    out: list[Provider] = []
    if mb is not None:
        out.append(MusicBrainzProvider(mb))
    out.append(ITunesProvider())
    dg = DiscogsProvider()
    if dg.available():
        out.append(dg)
    sp = SpotifyProvider()
    if sp.available():
        out.append(sp)
    return out


def provider_status(mb_available: bool | None = None) -> dict:
    """外部目录真实可用状态（G14：不再硬编码失真）。

    - discogs / spotify：按密钥是否存在报告，与 build_providers 的启用条件一致；
    - itunes：免密钥兜底，恒 True；
    - musicbrainz：无法判断时（未传 mb_available）保持 True，note 说明口径。
    """
    mb_note = ""
    if mb_available is None:
        mb_ok = True
        mb_note = "musicbrainz 未传入实际可用性，按可用计（口径：进程持有 MBClient 即可用）。"
    else:
        mb_ok = bool(mb_available)
    return {
        "musicbrainz": mb_ok,
        "itunes": True,
        "discogs": bool(config.DISCOGS_TOKEN),
        "spotify": bool(config.SPOTIFY_CLIENT_ID and config.SPOTIFY_CLIENT_SECRET),
        "note": ("MusicBrainz 负责规范化实体，iTunes 作为第二来源并补曲目表；"
                 "Discogs / Spotify 配置密钥后自动启用。任何一家都不单独决定专辑是否存在。"
                 + (" " + mb_note if mb_note else "")),
    }


__all__ = ["Candidate", "Provider", "MusicBrainzProvider", "ITunesProvider",
           "DiscogsProvider", "SpotifyProvider", "build_providers", "provider_status",
           "classify_type", "http_get_json", "http_post_form", "ProviderError",
           "fold", "norm_title"]
