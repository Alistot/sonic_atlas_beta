"""专辑领域：目录写入、去重、查询、外部 ID、曲目、别名、资料。

从 store.py 逐字搬迁；store.py 重导出以保持既有 import 路径。
"""
from __future__ import annotations

import json
import re
import sqlite3

from ..util import canon_genre, lang_display, norm_key, norm_title
from ..uow import _commit_if_standalone, unit_of_work
from .connection import now
from ._common import _effective_review_sql

# ---------------------------------------------------------------- 写入

def find_duplicate(conn, title: str, artist_display: str | None) -> sqlite3.Row | None:
    tn = norm_title(title)
    rows = conn.execute(
        "SELECT * FROM album WHERE title_norm=? ORDER BY id", (tn,)
    ).fetchall()
    if not rows:
        return None
    if not artist_display:
        return rows[0] if len(rows) == 1 else None
    an = norm_key(artist_display)
    for r in rows:
        if norm_key(r["artist_display"] or "") == an:
            return r
    return None


def _upsert_artist(conn, a: dict) -> int:
    if a.get("mb_artist_id"):
        row = conn.execute("SELECT id FROM artist WHERE mb_artist_id=?", (a["mb_artist_id"],)).fetchone()
        if row:
            return row["id"]
    row = conn.execute("SELECT id FROM artist WHERE name_norm=?", (norm_key(a["name"]),)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO artist(mb_artist_id, name, name_norm, sort_name) VALUES (?,?,?,?)",
        (a.get("mb_artist_id"), a["name"], norm_key(a["name"]), a.get("sort_name")),
    )
    return cur.lastrowid


def upsert_album(conn, payload: dict) -> tuple[int, bool]:
    """返回 (album_id, created)。已存在则只刷新事实层，绝不动评价。"""
    existing = None
    if payload.get("mb_rg_id"):
        existing = conn.execute("SELECT id FROM album WHERE mb_rg_id=?", (payload["mb_rg_id"],)).fetchone()
    if not existing:
        d = find_duplicate(conn, payload["title"], payload.get("artist_display"))
        if d:
            existing = d
    if existing:
        aid = existing["id"]
        conn.execute(
            """UPDATE album SET mb_rg_id=COALESCE(mb_rg_id, ?), title=?, title_norm=?, primary_type=?,
                   secondary_types=?, first_release_date=COALESCE(?, first_release_date),
                   date_precision=?, release_year=COALESCE(?, release_year),
                   primary_country=COALESCE(?, primary_country), country_source=?,
                   artist_country=COALESCE(?, artist_country), countries=?,
                   primary_language=?, language_confidence=?, disambiguation=?,
                   artist_display=COALESCE(?, artist_display), metadata_completeness=?,
                   mb_fetched_at=?, mb_payload_hash=?, status='confirmed', updated_at=?
               WHERE id=?""",
            (payload.get("mb_rg_id"), payload["title"], payload["title_norm"],
             payload.get("primary_type"), json.dumps(payload.get("secondary_types") or [], ensure_ascii=False),
             payload.get("first_release_date"), payload.get("date_precision"),
             payload.get("release_year"), payload.get("primary_country"),
             payload.get("country_source"), payload.get("artist_country"),
             json.dumps(payload.get("countries") or [], ensure_ascii=False),
             payload.get("primary_language"), payload.get("language_confidence"),
             payload.get("disambiguation"), payload.get("artist_display"),
             payload.get("metadata_completeness") or 0,
             payload.get("fetched_at"), payload.get("payload_hash"), now(), aid),
        )
        created = False
    else:
        cur = conn.execute(
            """INSERT INTO album(user_id, mb_rg_id, title, title_norm, primary_type, secondary_types,
                   first_release_date, date_precision, release_year, primary_country, country_source,
                   artist_country, countries,
                   primary_language, language_confidence, disambiguation, artist_display,
                   status, metadata_completeness, mb_fetched_at, mb_payload_hash, created_at, updated_at)
               VALUES ('local',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'confirmed',?,?,?,?,?)""",
            (payload.get("mb_rg_id"), payload["title"], payload["title_norm"],
             payload.get("primary_type"), json.dumps(payload.get("secondary_types") or [], ensure_ascii=False),
             payload.get("first_release_date"), payload.get("date_precision"),
             payload.get("release_year"), payload.get("primary_country"),
             payload.get("country_source"), payload.get("artist_country"),
             json.dumps(payload.get("countries") or [], ensure_ascii=False),
             payload.get("primary_language"), payload.get("language_confidence"),
             payload.get("disambiguation"), payload.get("artist_display"),
             payload.get("metadata_completeness") or 0,
             payload.get("fetched_at"), payload.get("payload_hash"), now(), now()),
        )
        aid = cur.lastrowid
        created = True

    for pos, a in enumerate(payload.get("artists") or []):
        ar = _upsert_artist(conn, a)
        conn.execute(
            "INSERT OR IGNORE INTO album_artist(album_id, artist_id, role, position) VALUES (?,?,?,?)",
            (aid, ar, a.get("role") or "main", pos),
        )

    gl = payload.get("genres") or []
    conn.execute("DELETE FROM album_genre WHERE album_id=? AND source='mb'", (aid,))
    for i, g in enumerate(gl):
        name = g["name"]
        conn.execute("INSERT OR IGNORE INTO genre(name) VALUES (?)", (name,))
        gid = conn.execute("SELECT id FROM genre WHERE name=?", (name,)).fetchone()["id"]
        conn.execute(
            "INSERT OR REPLACE INTO album_genre(album_id, genre_id, source, vote_count, is_primary) VALUES (?,?,?,?,?)",
            (aid, gid, "mb", int(g.get("votes") or 0), 1 if i == 0 else 0),
        )

    r = payload.get("rating")
    if r and r.get("score") is not None:
        s, mx = float(r["score"]), float(r["scale_max"])
        conn.execute(
            """INSERT OR REPLACE INTO rating(album_id, source, score, scale_max, score_norm,
                   votes_count, confidence, url, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)""",
            (aid, r.get("source", "mb"), s, mx, round(s / mx, 4), int(r.get("votes_count") or 0),
             "low" if int(r.get("votes_count") or 0) < 20 else "high",
             f"https://musicbrainz.org/release-group/{payload.get('mb_rg_id')}", now()),
        )

    for ed in payload.get("editions") or []:
        conn.execute(
            """INSERT OR REPLACE INTO edition(album_id, mb_release_id, title, country_codes, release_date,
                   date_precision, status, label, catalog_number, format, barcode, track_count,
                   language, script, is_primary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (aid, ed.get("mb_release_id"), ed.get("title"),
             json.dumps(ed.get("country_codes") or [], ensure_ascii=False),
             ed.get("release_date"), ed.get("date_precision"), ed.get("status"), ed.get("label"),
             ed.get("catalog_number"), ed.get("format"), ed.get("barcode"), ed.get("track_count"),
             ed.get("language"), ed.get("script"), ed.get("is_primary") or 0),
        )

    conn.commit()
    return aid, created


# ---------------------------------------------------------------- 查询

def _fmt_album(conn, r: sqlite3.Row) -> dict:
    genres = [x["name"] for x in conn.execute(
        """SELECT g.name FROM album_genre ag JOIN genre g ON g.id=ag.genre_id
           WHERE ag.album_id=? ORDER BY ag.vote_count DESC, g.name""", (r["id"],))]
    mb = conn.execute(
        "SELECT score, scale_max, votes_count FROM rating WHERE album_id=? AND source='mb'", (r["id"],)
    ).fetchone()
    stars = r["star_rating"] if "star_rating" in r.keys() else None
    parts = [f"{r['title']} — {r['artist_display'] or '未知艺人'}"]
    meta = [str(r["release_year"]) if r["release_year"] else "年份未知",
            "/".join(genres[:2]) if genres else "流派未知",
            lang_display(r["primary_language"])]
    parts.append("(" + " · ".join(meta) + ")")
    if stars is not None:
        parts.append(f"★{stars:g}")
    if mb:
        parts.append(f"MB {mb['score']:g}/{mb['scale_max']:g}"
                     + ("·低票" if mb["votes_count"] < 20 else f"·{mb['votes_count']}票"))
    return {
        "id": r["id"], "title": r["title"], "artist": r["artist_display"],
        "year": r["release_year"], "type": r["primary_type"],
        "secondary_types": json.loads(r["secondary_types"] or "[]"),
        "country": r["primary_country"], "language": r["primary_language"],
        "language_display": lang_display(r["primary_language"]),
        "language_confidence": r["language_confidence"],
        "genres": genres,
        "stars": stars, "rating_scale": 5,
        "mb_score": mb["score"] if mb else None,
        "mb_votes": mb["votes_count"] if mb else None,
        "review_count": r["review_count"] if "review_count" in r.keys() else None,
        "last_reviewed_at": r["last_review_at"] if "last_review_at" in r.keys() else None,
        "latest_review": r["last_body"] if "last_body" in r.keys() else None,
        "display": " ".join(parts),
    }


def query_albums(conn, *, text=None, genre=None, artist=None, year_from=None, year_to=None,
                 country=None, language=None, ptype=None, secondary=None,
                 star_min=None, star_max=None, mb_min=None, mb_max=None,
                 since=None, until=None, has_review=None,
                 limit=20, order="recent") -> list[dict]:
    eff = _effective_review_sql()
    sql = f"""SELECT a.*, eff.rating AS star_rating, eff.body AS last_body, eff.created_at AS last_review_at,
                     (SELECT COUNT(*) FROM review rv WHERE rv.album_id=a.id) AS review_count
              FROM album a LEFT JOIN {eff} ON eff.album_id = a.id
              WHERE 1=1"""
    p: list = []
    if text:
        sql += " AND (a.title LIKE ? OR a.artist_display LIKE ?)"
        p += [f"%{text}%", f"%{text}%"]
    if genre:
        sql += """ AND EXISTS (SELECT 1 FROM album_genre ag JOIN genre g ON g.id=ag.genre_id
                               WHERE ag.album_id=a.id AND g.name=?)"""
        p.append(canon_genre(genre))
    if artist:
        sql += " AND a.artist_display LIKE ?"
        p.append(f"%{artist}%")
    if year_from:
        sql += " AND a.release_year >= ?"; p.append(int(year_from))
    if year_to:
        sql += " AND a.release_year <= ?"; p.append(int(year_to))
    if country:
        sql += " AND a.primary_country = ?"; p.append(country.upper())
    if language:
        sql += " AND a.primary_language = ?"; p.append(language)
    if ptype:
        sql += " AND a.primary_type = ?"; p.append(ptype)
    if secondary:
        sql += " AND a.secondary_types LIKE ?"; p.append(f"%{secondary}%")
    if star_min is not None:
        sql += " AND eff.rating >= ?"; p.append(float(star_min))
    if star_max is not None:
        sql += " AND eff.rating <= ?"; p.append(float(star_max))
    if mb_min is not None:
        sql += " AND (SELECT score FROM rating WHERE album_id=a.id AND source='mb') >= ?"; p.append(float(mb_min))
    if mb_max is not None:
        sql += " AND (SELECT score FROM rating WHERE album_id=a.id AND source='mb') <= ?"; p.append(float(mb_max))
    if since:
        sql += " AND eff.created_at >= ?"; p.append(since)
    if until:
        sql += " AND eff.created_at <= ?"; p.append(until)
    if has_review is True:
        sql += " AND EXISTS (SELECT 1 FROM review rv WHERE rv.album_id=a.id)"
    elif has_review is False:
        sql += " AND NOT EXISTS (SELECT 1 FROM review rv WHERE rv.album_id=a.id)"

    order_sql = {
        "recent": "ORDER BY COALESCE(eff.created_at, a.created_at) DESC",
        "rating": "ORDER BY eff.rating DESC NULLS LAST, a.release_year",
        "year": "ORDER BY a.release_year DESC",
        "title": "ORDER BY a.title COLLATE NOCASE",
        "mb": "ORDER BY (SELECT score FROM rating WHERE album_id=a.id AND source='mb') DESC NULLS LAST",
    }.get(order, "ORDER BY COALESCE(eff.created_at, a.created_at) DESC")
    sql += f" {order_sql} LIMIT ?"
    p.append(int(limit))
    return [_fmt_album(conn, r) for r in conn.execute(sql, p).fetchall()]


def album_profile(conn, album_id: int) -> dict | None:
    a = conn.execute("SELECT * FROM album WHERE id=?", (album_id,)).fetchone()
    if not a:
        return None
    base = _fmt_album(conn, conn.execute(
        f"""SELECT a.*, eff.rating AS star_rating, eff.body AS last_body, eff.created_at AS last_review_at,
                   (SELECT COUNT(*) FROM review r WHERE r.album_id=a.id) AS review_count
            FROM album a LEFT JOIN {_effective_review_sql()} ON eff.album_id = a.id
            WHERE a.id=?""", (album_id,)).fetchone())
    base["artists"] = [dict(x) for x in conn.execute(
        """SELECT ar.name, aa.role FROM album_artist aa JOIN artist ar ON ar.id=aa.artist_id
           WHERE aa.album_id=? ORDER BY aa.position""", (album_id,))]
    base["editions"] = [dict(x) for x in conn.execute(
        """SELECT title, country_codes, release_date, status, label, format, track_count,
                  language, is_primary
           FROM edition WHERE album_id=? ORDER BY is_primary DESC, release_date""", (album_id,))]
    base["reviews"] = []
    superseded = {x["supersedes_id"] for x in conn.execute(
        "SELECT supersedes_id FROM review WHERE album_id=? AND supersedes_id IS NOT NULL",
        (album_id,))}
    for r in conn.execute(
        "SELECT * FROM review WHERE album_id=? ORDER BY created_at DESC, id DESC", (album_id,)):
        ins = {x["dim"]: x["polarity"] for x in conn.execute(
            "SELECT dim, polarity FROM review_insight WHERE review_id=?", (r["id"],))}
        base["reviews"].append({
            "review_id": r["id"], "stars": r["rating"], "body": r["body"],
            "created_at": r["created_at"], "recorded_at": r["recorded_at"], "dims": ins,
            "mood_tags": json.loads(r["mood_tags"] or "[]"),
            "would_relisten": None if r["would_relisten"] is None else bool(r["would_relisten"]),
            "supersedes_id": r["supersedes_id"],
            "is_effective": r["id"] not in superseded,
        })
    base["rec_events"] = [dict(x) for x in conn.execute(
        """SELECT recommended_at, trigger, rank, score, user_action, reason_text
           FROM rec_event WHERE album_id=? ORDER BY recommended_at DESC LIMIT 10""", (album_id,))]
    return base


# ============ Sonic Atlas 2.0：外部 ID / 曲目 / 资料 ============

def link_external_id(conn, album_id: int, source: str, external_id: str,
                     *, url: str | None = None, title: str | None = None,
                     artist: str | None = None) -> None:
    """给内部 album_id 挂一条外部标识。同一 (source, external_id) 只属于一张专辑。"""
    if not source or not external_id:
        return
    conn.execute(
        """INSERT INTO album_external_id(album_id, source, external_id, url, title, artist, fetched_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(album_id, source, external_id) DO UPDATE SET
               url = COALESCE(excluded.url, album_external_id.url),
               title = COALESCE(excluded.title, album_external_id.title),
               artist = COALESCE(excluded.artist, album_external_id.artist),
               fetched_at = excluded.fetched_at""",
        (album_id, source, external_id, url, title, artist, now()))


def find_by_external_id(conn, source: str, external_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT album_id FROM album_external_id WHERE source=? AND external_id=?",
        (source, external_id)).fetchone()


def external_ids(conn, album_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT source, external_id, url, title, artist FROM album_external_id "
        "WHERE album_id=? ORDER BY source", (album_id,))]


def upsert_local_album(conn, payload: dict) -> tuple[int, bool]:
    """从 resolver 候选建立/补齐一张本地专辑（不依赖 MusicBrainz）。

    payload: title, artist, year, date, type, secondary_types, genres, label,
             external=[{source, external_id, url}], tracks=[{disc,position,title,duration_ms,source,external_id}]
    已有同艺人同标题（或同外部 ID）就复用它，只补缺失字段，绝不动评价。

    Phase 2：整组写入包进 Unit of Work —— 专辑/外部ID/艺人/流派/曲目
    要么全部落库，要么全部不落库（此前中途失败会留半成品，见 G29）。
    """
    with unit_of_work(conn):
        return _upsert_local_album_body(conn, payload)


def _upsert_local_album_body(conn, payload: dict) -> tuple[int, bool]:
    srcs = payload.get("external") or []
    existing = None
    for e in srcs:
        r = find_by_external_id(conn, e["source"], e["external_id"])
        if r:
            existing = conn.execute("SELECT * FROM album WHERE id=?", (r["album_id"],)).fetchone()
            if existing:
                break
    mb_id = next((e["external_id"] for e in srcs if e["source"] == "musicbrainz"), None)
    if not existing and mb_id:
        existing = conn.execute("SELECT * FROM album WHERE mb_rg_id=?", (mb_id,)).fetchone()
    if not existing:
        existing = find_duplicate(conn, payload["title"], payload.get("artist"))
    created_at = now()
    if existing:
        aid = existing["id"]
        conn.execute(
            """UPDATE album SET
                   mb_rg_id = COALESCE(mb_rg_id, ?),
                   artist_display = COALESCE(NULLIF(artist_display,''), ?),
                   release_year = COALESCE(release_year, ?),
                   first_release_date = COALESCE(first_release_date, ?),
                   primary_type = COALESCE(NULLIF(primary_type,''), ?),
                   origin = CASE WHEN origin='' THEN 'resolver' ELSE origin END,
                   updated_at = ?
               WHERE id=?""",
            (mb_id, payload.get("artist"), payload.get("year"), payload.get("date"),
             payload.get("type"), created_at, aid))
        created = False
    else:
        cur = conn.execute(
            """INSERT INTO album(user_id, mb_rg_id, title, title_norm, primary_type,
                   secondary_types, first_release_date, date_precision, release_year,
                   artist_display, status, origin, metadata_completeness, created_at, updated_at)
               VALUES ('local',?,?,?,?,?,?,?,?,?,'confirmed','resolver',?,?,?)""",
            (mb_id, payload["title"], norm_title(payload["title"]),
             payload.get("type") or "Album",
             json.dumps(payload.get("secondary_types") or [], ensure_ascii=False),
             payload.get("date"), _date_precision(payload.get("date")),
             payload.get("year"), payload.get("artist"),
             40 if payload.get("year") else 20, created_at, created_at))
        aid = cur.lastrowid
        created = True

    for e in srcs:
        link_external_id(conn, aid, e["source"], e["external_id"],
                         url=e.get("url"), title=payload["title"], artist=payload.get("artist"))

    artists = payload.get("artists") or ([{"name": payload["artist"]}] if payload.get("artist") else [])
    for pos, a in enumerate(artists):
        if not a.get("name"):
            continue
        ar = _upsert_artist(conn, a)
        conn.execute(
            "INSERT OR IGNORE INTO album_artist(album_id, artist_id, role, position) VALUES (?,?,?,?)",
            (aid, ar, a.get("role") or "main", pos))

    gl = payload.get("genres") or []
    if gl:
        conn.execute("DELETE FROM album_genre WHERE album_id=? AND source='resolver'", (aid,))
        for i, raw in enumerate(gl):
            name = raw["name"] if isinstance(raw, dict) else str(raw)
            name = canon_genre(name) or name
            if not name:
                continue
            conn.execute("INSERT OR IGNORE INTO genre(name) VALUES (?)", (name,))
            gid = conn.execute("SELECT id FROM genre WHERE name=?", (name,)).fetchone()["id"]
            conn.execute(
                "INSERT OR IGNORE INTO album_genre(album_id, genre_id, source, vote_count, is_primary) "
                "VALUES (?,?,?,?,?)", (aid, gid, "resolver", 0, 1 if i == 0 else 0))

    if payload.get("tracks"):
        save_tracks(conn, aid, payload["tracks"], payload.get("track_source") or "resolver")
    _commit_if_standalone(conn)   # 独立调用时在此提交；UoW 内交给外层
    return aid, created


def _date_precision(d: str | None) -> int:
    if not d:
        return 3
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        return 0
    if re.fullmatch(r"\d{4}-\d{2}", d):
        return 1
    if re.fullmatch(r"\d{4}", d):
        return 2
    return 3


def save_tracks(conn, album_id: int, tracks: list[dict], source: str = "resolver") -> int:
    """整张替换曲目表（同一来源重复抓不叠加）。"""
    if not tracks:
        return 0
    conn.execute("DELETE FROM track WHERE album_id=?", (album_id,))
    n = 0
    for i, t in enumerate(tracks, 1):
        title = (t.get("title") or "").strip()
        if not title:
            continue
        conn.execute(
            """INSERT OR IGNORE INTO track(album_id, disc, position, title, duration_ms, source, external_id)
               VALUES (?,?,?,?,?,?,?)""",
            (album_id, int(t.get("disc") or 1), int(t.get("position") or i), title,
             t.get("duration_ms"), t.get("source") or source, t.get("external_id")))
        n += 1
    _commit_if_standalone(conn)   # UoW 内不提前提交，交给最外层事务边界
    return n


def get_tracks(conn, album_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT disc, position, title, duration_ms, source FROM track "
        "WHERE album_id=? ORDER BY disc, position", (album_id,))]


def add_research(conn, entity_key: str, album_id: int | None, kind: str,
                 content: str | None, source: str | None, source_url: str | None,
                 confidence: float | None = None, payload: dict | None = None) -> int:
    cur = conn.execute(
        """INSERT INTO album_research(entity_key, album_id, kind, content, source, source_url,
               retrieved_at, confidence, payload) VALUES (?,?,?,?,?,?,?,?,?)""",
        (entity_key, album_id, kind, content, source, source_url, now(), confidence,
         json.dumps(payload, ensure_ascii=False) if payload is not None else None))
    conn.commit()
    return cur.lastrowid


def load_research(conn, entity_key: str, max_age_days: float = 14.0) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM album_research
            WHERE entity_key = ?
              AND (julianday(?) - julianday(retrieved_at)) <= ?
            ORDER BY id DESC""",
        (entity_key, now(), max_age_days)).fetchall()
    out, seen = [], set()
    for r in rows:
        key = (r["kind"], r["source"], r["source_url"])
        if key in seen:
            continue
        seen.add(key)
        d = dict(r)
        try:
            d["payload"] = json.loads(d["payload"]) if d["payload"] else None
        except ValueError:
            d["payload"] = None
        out.append(d)
    return out


# ============ Sonic Atlas 2.1：别名 ============

def add_alias(conn, album_id: int, alias: str, source: str = "user") -> str:
    """给专辑加一个标题别名（译名、缩写、原文）。返回归一后的 alias_norm。"""
    a = (alias or "").strip()
    an = norm_title(a)
    if not a or not an:
        return ""
    conn.execute(
        """INSERT OR IGNORE INTO album_alias(album_id, alias, alias_norm, source, created_at)
           VALUES (?,?,?,?,?)""", (album_id, a, an, source or "user", now()))
    conn.commit()
    return an


def find_by_alias(conn, alias: str) -> sqlite3.Row | None:
    """按别名找专辑行（别名表为空或没命中返回 None）。"""
    an = norm_title(alias)
    if not an:
        return None
    r = conn.execute(
        """SELECT a.* FROM album_alias al JOIN album a ON a.id = al.album_id
            WHERE al.alias_norm = ? ORDER BY al.id LIMIT 1""", (an,)).fetchone()
    return r


def list_aliases(conn, album_id: int) -> list[str]:
    return [r["alias"] for r in conn.execute(
        "SELECT alias FROM album_alias WHERE album_id=? ORDER BY id", (album_id,))]


# ============ 数据访问收口 / 观测 ============

def health_counts(conn) -> dict:
    return {
        "albums": conn.execute("SELECT COUNT(*) FROM album").fetchone()[0],
        "reviews": conn.execute("SELECT COUNT(*) FROM review").fetchone()[0],
        "active_reviews": conn.execute(
            "SELECT COUNT(*) FROM review r WHERE NOT EXISTS "
            "(SELECT 1 FROM review x WHERE x.supersedes_id = r.id)").fetchone()[0],
        "albums_with_review": conn.execute(
            "SELECT COUNT(DISTINCT album_id) FROM review").fetchone()[0],
    }


def album_exists(conn, album_id: int) -> bool:
    return conn.execute("SELECT 1 FROM album WHERE id=?", (album_id,)).fetchone() is not None


def album_mb_rg_id(conn, album_id: int) -> str | None:
    r = conn.execute("SELECT mb_rg_id FROM album WHERE id=?", (album_id,)).fetchone()
    return r["mb_rg_id"] if r else None


def set_album_mb_rg_id_if_missing(conn, album_id: int, mb_rg_id: str) -> None:
    conn.execute("UPDATE album SET mb_rg_id=COALESCE(mb_rg_id, ?) WHERE id=?",
                 (mb_rg_id, album_id))
    conn.commit()


def find_album_id_by_longest_title(conn, text: str) -> int | None:
    """把整句与库内标题做包含式匹配，返回命中的最长标题所属专辑 id。"""
    low = (text or "").lower()
    best, best_len = None, 0
    for r in conn.execute("SELECT id, title FROM album"):
        t = (r["title"] or "").lower()
        if len(t) >= 3 and t in low and len(t) > best_len:
            best, best_len = r["id"], len(t)
    return best


def export_album_rows(conn) -> list[sqlite3.Row]:
    """Excel 导出 Sheet1 的数据源：专辑事实 + 生效评分 + 评价条数/时间。"""
    return conn.execute(
        """SELECT a.id, a.title, a.artist_display, a.release_year, a.primary_type,
                  a.primary_country, a.primary_language,
                  (SELECT score FROM rating WHERE album_id=a.id AND source='mb') mb,
                  (SELECT votes_count FROM rating WHERE album_id=a.id AND source='mb') v,
                  eff.rating stars, eff.created_at last_at,
                  (SELECT COUNT(*) FROM review r WHERE r.album_id=a.id) cnt,
                  (SELECT group_concat(g.name, '/') FROM album_genre ag JOIN genre g ON g.id=ag.genre_id
                    WHERE ag.album_id=a.id) genres
             FROM album a
             LEFT JOIN (SELECT album_id, MAX(id) rid FROM review
                         WHERE id NOT IN (SELECT supersedes_id FROM review WHERE supersedes_id IS NOT NULL)
                         GROUP BY album_id) e ON e.album_id=a.id
             LEFT JOIN review eff ON eff.id=e.rid
            ORDER BY COALESCE(eff.rating,0) DESC, a.release_year""").fetchall()
