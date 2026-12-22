"""专辑仓储：封装 albumdb.store + MusicBrainz 抓取，对上层只暴露领域对象。"""
from __future__ import annotations

import threading

from albumdb import store as core
from albumdb.mb import MBClient
from albumdb.util import canon_genre, fold, norm_title

from ..models.music import AlbumCard, AlbumDraft


class MusicRepository:
    def __init__(self, kb):
        self.kb = kb
        self._local = threading.local()

    @property
    def conn(self):
        return self.kb.conn

    @property
    def mb(self) -> MBClient:
        """每线程一个 MBClient：连接与限流状态都不跨线程共享。"""
        mb = getattr(self._local, "mb", None)
        if mb is None:
            mb = MBClient(self.conn)
            self._local.mb = mb
        return mb

    # ---- 外部检索 ----
    def search_mb(self, title: str, artist: str | None = None, limit: int = 6) -> list[dict]:
        return self.mb.search(title, artist, limit)

    def browse_mb_by_tag(self, tag: str, limit: int = 12) -> list[dict]:
        """按流派标签抓候选（推荐用的库外来源）。"""
        q = f'tag:"{tag}" AND primarytype:Album'
        data = self.mb._http("release-group/", {"query": q, "fmt": "json", "limit": limit})
        out = []
        for rg in data.get("release-groups", []):
            ac = rg.get("artist-credit") or []
            name = "".join((a.get("name", "") + (a.get("joinphrase") or ""))
                           for a in ac if isinstance(a, dict))
            out.append({"mb_rg_id": rg.get("id"), "title": rg.get("title"),
                        "artist": name.strip(), "first_release_date": rg.get("first-release-date"),
                        "match_score": rg.get("score"), "primary_type": rg.get("primary-type")})
        return out

    # ---- 入库 ----
    def ingest(self, rgid: str, max_releases: int = 4) -> tuple[AlbumDraft, int, bool]:
        payload = self.mb.build_payload(rgid, max_releases=max_releases)
        album_id, created = core.upsert_album(self.conn, payload)
        draft = AlbumDraft(
            mb_rg_id=payload.get("mb_rg_id"), title=payload["title"],
            primary_type=payload.get("primary_type"),
            secondary_types=payload.get("secondary_types") or [],
            first_release_date=payload.get("first_release_date"),
            release_year=payload.get("release_year"),
            primary_country=payload.get("primary_country"),
            country_source=payload.get("country_source"),
            artist_country=payload.get("artist_country"),
            primary_language=payload.get("primary_language"),
            language_confidence=payload.get("language_confidence"),
            disambiguation=payload.get("disambiguation"),
            artist_display=payload.get("artist_display"),
            artists=payload.get("artists") or [],
            genres=payload.get("genres") or [],
            mb_score=(payload.get("rating") or {}).get("score"),
            mb_votes=(payload.get("rating") or {}).get("votes_count", 0),
            edition_count=len(payload.get("editions") or []),
            metadata_completeness=payload.get("metadata_completeness") or 0,
        )
        return draft, album_id, created

    # ---- 查询 ----
    def query(self, **kw) -> list[AlbumCard]:
        rows = core.query_albums(self.conn, **kw)
        return [AlbumCard(album_id=r["id"], title=r["title"], artist=r["artist"],
                          year=r["year"], genres=r["genres"], stars=r["stars"],
                          mb_score=r["mb_score"], mb_votes=r["mb_votes"],
                          review_count=r["review_count"], latest_review=r["latest_review"],
                          display=r["display"]) for r in rows]

    def get(self, album_id: int) -> dict | None:
        return core.album_profile(self.conn, album_id)

    def find_in_library(self, title: str, artist: str | None = None) -> dict | None:
        """按标题在本地库找（归一后精确匹配）。

        带 artist 时必须艺人也能对上，否则返回 None——同名不同艺人不是同一张。
        实测踩过：用户聊 Rosalía 的《LUX》，库里有一张 Disappears 的《Lux》，
        只比标题就把锚点错锁到那张后摇上，后面的推荐全跟着错。
        """
        tn = norm_title(title)
        if not tn:
            return None
        rows = self.conn.execute(
            "SELECT id, title, artist_display FROM album WHERE title_norm = ?", (tn,)
        ).fetchall()
        # 标题没命中时查别名表（译名 / 缩写 / 原文标题）
        if not rows:
            hit = core.find_by_alias(self.conn, title)
            if not hit:
                return None
            if artist:
                key = fold(artist)
                name = fold(hit["artist_display"])
                if not (name and key and (key in name or name in key)):
                    return None
            return {"id": hit["id"], "title": hit["title"],
                    "artist_display": hit["artist_display"]}
        if artist:
            key = fold(artist)
            for r in rows:
                name = fold(r["artist_display"])
                if name and key and (key in name or name in key):
                    return dict(r)
            return None
        return dict(rows[0])

    def known_titles(self) -> list[str]:
        return [r["title"] for r in self.conn.execute("SELECT title FROM album")]

    def genre_vocab(self) -> list[str]:
        return [r["name"] for r in self.conn.execute(
            "SELECT name FROM genre ORDER BY name")]

    def canonical(self, name: str) -> str:
        return canon_genre(name)
