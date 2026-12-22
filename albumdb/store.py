"""数据访问层：写入、去重、多维检索、统计。

对外只暴露函数，不暴露 SQL 给 agent —— agent 调工具，不直接跑 SQL。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from .util import canon_genre, lang_display, norm_key, norm_title
from .uow import _commit_if_standalone, unit_of_work

_log = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
# 删除前的 JSON 备份目录；指向项目根下 data/deleted，不随启动 cwd 漂移
DELETED_DIR = Path(__file__).resolve().parents[1] / "data" / "deleted"


def _default_db() -> Path:
    """默认库路径：环境变量 > 项目 config（会读 .env）> ~/.albumdb。

    以前只认环境变量，导致脚本里裸调 connect() 会静默打开另一个空库
    （.env 的 ALBUMDB_PATH 没被 dotenv 加载），看起来像「库里没数据」。
    """
    env = os.environ.get("ALBUMDB_PATH")
    if env:
        return Path(env)
    try:
        from src.config import DB_PATH, ROOT  # 内部已 _load_dotenv

        p = Path(DB_PATH)
        # .env 里写的是相对路径（data/albums.db），按项目根解析，避免跟着 cwd 漂
        return p if p.is_absolute() else ROOT / p
    except Exception:
        return Path.home() / ".albumdb" / "albums.db"


DEFAULT_DB = _default_db()


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def connect(path: str | Path | None = None, init: bool = True) -> sqlite3.Connection:
    p = Path(path) if path else DEFAULT_DB
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    if init:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        _ensure_columns(conn)
        conn.commit()
        ensure_fts_index(conn)
        _apply_migrations(conn)
    return conn


def _apply_migrations(conn) -> None:
    """应用版本化迁移（albumdb/migrations/）。

    失败时快速失败并抛出：宁可应用起不来，也不带着未迁移的 schema 运行。
    要跳过迁移检查（如备份核对场景）请用 connect(init=False)。
    """
    try:
        from albumdb.migrations import runner
        runner.apply_pending(conn)
    except Exception as exc:
        raise RuntimeError(
            f"数据库迁移失败（{p}），应用已停止启动。原始错误：{exc}"
        ) from exc


def _ensure_columns(conn) -> None:
    """旧库补列：CREATE TABLE IF NOT EXISTS 不会给已有表加 origin 列。"""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(album)")}
        if cols and "origin" not in cols:
            conn.execute(
                "ALTER TABLE album ADD COLUMN origin TEXT NOT NULL DEFAULT 'musicbrainz'")
    except sqlite3.Error:
        pass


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


def add_review(conn, album_id: int, body: str, *, rating: float | None = None,
               created_at: str | None = None, dims: dict[str, int] | None = None,
               mood: list[str] | None = None, scene: list[str] | None = None,
               would_relisten: bool | None = None, sentiment: float | None = None,
               highlight: str | None = None, complaint: str | None = None,
               confidence: float | None = None, extracted_by: str | None = "agent",
               supersede: bool = False) -> tuple[int, bool]:
    """返回 (review_id, created)。supersede=True 表示用户改口，串链而非覆盖。"""
    ts = created_at or now()
    row = conn.execute(
        "SELECT id FROM review WHERE album_id=? AND body=? AND created_at=?",
        (album_id, body, ts),
    ).fetchone()
    if row:
        return row["id"], False

    supersedes = None
    if supersede:
        cur = conn.execute(
            """SELECT id FROM review r WHERE r.album_id=?
               AND NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id = r.id)
               ORDER BY r.id DESC LIMIT 1""",
            (album_id,),
        ).fetchone()
        supersedes = cur["id"] if cur else None

    cur = conn.execute(
        """INSERT INTO review(album_id, rating, rating_scale, body, created_at, recorded_at,
               supersedes_id, mood_tags, scene_tags, would_relisten, sentiment,
               highlight_quote, complaint_quote, parse_confidence, extracted_by)
           VALUES (?,?,5,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (album_id, rating, body, ts, now(), supersedes,
         json.dumps(mood or [], ensure_ascii=False), json.dumps(scene or [], ensure_ascii=False),
         None if would_relisten is None else int(would_relisten),
         sentiment, highlight, complaint, confidence, extracted_by),
    )
    rid = cur.lastrowid

    for k, v in (dims or {}).items():
        conn.execute(
            "INSERT OR REPLACE INTO review_insight(review_id, dim, polarity, quote) VALUES (?,?,?,?)",
            (rid, k, int(v), None),
        )

    a = conn.execute("SELECT title, artist_display FROM album WHERE id=?", (album_id,)).fetchone()
    conn.execute(
        "INSERT INTO review_fts(rowid, body, album_title, artist_name) VALUES (?,?,?,?)",
        (rid, body, a["title"], a["artist_display"] or ""),
    )
    conn.commit()
    return rid, True


# ---------------------------------------------------------------- 查询

def _effective_review_sql() -> str:
    return """
    (SELECT r.album_id, r.rating, r.body, r.created_at, r.id AS review_id
       FROM review r
      WHERE NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id = r.id)
      GROUP BY r.album_id
     HAVING r.id = MAX(r.id)
    ) eff
    """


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


def query_reviews(conn, *, text=None, genre=None, star_min=None, star_max=None,
                  dim=None, polarity=None, since=None, until=None,
                  would_relisten=None, album_id=None, limit=20) -> list[dict]:
    sql = "SELECT v.* FROM v_review v"
    p: list = []
    if text:
        sql += " JOIN review_fts f ON f.rowid = v.review_id"
    sql += " WHERE 1=1"
    if text:
        sql += " AND f.body LIKE ?"
        p.append(f"%{text}%")
    if genre:
        sql += " AND EXISTS (SELECT 1 FROM album_genre ag JOIN genre g ON g.id=ag.genre_id WHERE ag.album_id=v.album_id AND g.name=?)"
        p.append(canon_genre(genre))
    if star_min is not None:
        sql += " AND v.rating >= ?"; p.append(float(star_min))
    if star_max is not None:
        sql += " AND v.rating <= ?"; p.append(float(star_max))
    if dim:
        sql += """ AND EXISTS (SELECT 1 FROM review_insight i WHERE i.review_id=v.review_id AND i.dim=?
                               AND (? IS NULL OR i.polarity = ?))"""
        p += [dim, polarity, polarity]
    if since:
        sql += " AND v.created_at >= ?"; p.append(since)
    if until:
        sql += " AND v.created_at <= ?"; p.append(until)
    if would_relisten is not None:
        sql += " AND v.would_relisten = ?"; p.append(int(would_relisten))
    if album_id:
        sql += " AND v.album_id = ?"; p.append(int(album_id))
    sql += " ORDER BY v.created_at DESC LIMIT ?"
    p.append(int(limit))
    out = []
    for r in conn.execute(sql, p).fetchall():
        out.append({
            "review_id": r["review_id"], "album_id": r["album_id"],
            "title": r["title"], "artist": r["artist_display"], "year": r["release_year"],
            "genres": [g.strip() for g in (r["genres"] or "").split(",") if g.strip()],
            "stars": r["rating"], "body": r["body"], "created_at": r["created_at"],
            "sentiment": r["sentiment"],
            "mood_tags": json.loads(r["mood_tags"] or "[]"),
            "would_relisten": None if r["would_relisten"] is None else bool(r["would_relisten"]),
            "dims": r["dims"],
            "display": f"《{r['title']}》{r['artist_display'] or ''} ★{r['rating']:g} — {r['body']}"
                       .replace("★None", "未评分"),
        })
    return out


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


def stats(conn) -> dict:
    q = lambda s, p=(): conn.execute(s, p).fetchone()[0]
    total = q("SELECT COUNT(*) FROM album")
    with_review = q("SELECT COUNT(DISTINCT album_id) FROM review")
    # 均分只算"生效"的判断（改口链上最新那条），不把旧观点也算进去
    eff_cte = _effective_review_sql()
    stars = conn.execute(
        f"""SELECT eff.rating, COUNT(*) c FROM {eff_cte} WHERE eff.rating IS NOT NULL
            GROUP BY eff.rating ORDER BY eff.rating""").fetchall()
    genre = conn.execute(
        """SELECT g.name, COUNT(*) c, ROUND(AVG(eff.rating),2) avg_stars
           FROM album_genre ag JOIN genre g ON g.id=ag.genre_id
           LEFT JOIN (SELECT album_id, MAX(id) rid FROM review
                       WHERE id NOT IN (SELECT supersedes_id FROM review WHERE supersedes_id IS NOT NULL)
                       GROUP BY album_id) e ON e.album_id=ag.album_id
           LEFT JOIN review eff ON eff.id=e.rid
           GROUP BY g.name ORDER BY c DESC, avg_stars DESC LIMIT 15""").fetchall()
    decade = conn.execute(
        """SELECT (release_year/10)*10 d, COUNT(*) c FROM album WHERE release_year IS NOT NULL
           GROUP BY d ORDER BY d""").fetchall()
    country = conn.execute(
        "SELECT primary_country c, COUNT(*) n FROM album WHERE primary_country IS NOT NULL GROUP BY c ORDER BY n DESC LIMIT 10").fetchall()
    lang = conn.execute(
        "SELECT primary_language l, COUNT(*) n FROM album GROUP BY l ORDER BY n DESC").fetchall()
    return {
        "albums": total,
        "albums_with_review": with_review,
        "reviews": q("SELECT COUNT(*) FROM review"),
        "avg_stars": round(q(f"SELECT AVG(eff.rating) FROM {eff_cte} WHERE eff.rating IS NOT NULL") or 0, 2),
        "mb_rating_coverage": q("""SELECT ROUND(100.0*COUNT(*)/(SELECT COUNT(*) FROM album),1)
                                   FROM rating WHERE source='mb'"""),
        "language_unknown_pct": q("""SELECT ROUND(100.0*SUM(primary_language='unknown')/COUNT(*),1) FROM album"""),
        "stars_hist": {str(r["rating"]): r["c"] for r in stars},
        "top_genres": [{"genre": r["name"], "albums": r["c"], "avg_stars": r["avg_stars"]} for r in genre],
        "by_decade": [{"decade": f"{r['d']}s", "albums": r["c"]} for r in decade],
        "top_countries": [{"country": r["c"], "albums": r["n"]} for r in country],
        "languages": [{"language": lang_display(r["l"]), "albums": r["n"]} for r in lang],
    }


# ---------------------------------------------------------------- 更正与删除（agent 侧）

def latest_review(conn, album_id: int) -> sqlite3.Row | None:
    """当前生效的那条评价（链尾）。"""
    return conn.execute(
        """SELECT r.* FROM review r
           WHERE r.album_id=?
             AND NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id = r.id)
           ORDER BY r.id DESC LIMIT 1""",
        (album_id,),
    ).fetchone()


def amend_review(conn, album_id: int, overrides: dict, *,
                 base_review_id: int | None = None) -> tuple[int, int]:
    """在旧评价之上生成新版本，不覆盖历史。

    overrides 支持的键：rating / body / dims / mood / scene / would_relisten /
    sentiment / highlight / complaint / confidence。
    约定：
      - 只改传入的字段，其余沿用基底评价（这样"只改评分"不会把原话弄丢）。
      - `rating` 显式传 None 表示清空评分（用于"我撤销这个评分"）。
      - `dims` 传 dict 时**整体替换**该版本的维度信号；传 {"coherence": 0} 表示删掉该维度。
    返回 (新评价 id, 基底评价 id)。
    """
    base = (conn.execute("SELECT * FROM review WHERE id=?", (base_review_id,)).fetchone()
            if base_review_id else latest_review(conn, album_id))
    if base is None:
        raise ValueError(f"album {album_id} 没有任何评价可更正")

    def pick(key: str, default):
        return overrides[key] if key in overrides else default

    old_dims = {r["dim"]: r["polarity"] for r in conn.execute(
        "SELECT dim, polarity FROM review_insight WHERE review_id=?", (base["id"],))}
    if "dims" in overrides:
        dims = {k: int(v) for k, v in (overrides["dims"] or {}).items() if int(v) != 0}
    else:
        dims = old_dims

    # 评价时间 = 这次判断发生的时间。沿用旧时间会撞 (album_id, body, created_at) 唯一约束，
    # 而且"改口发生在什么时候"本身就该记下来，所以用微秒精度避免同秒二次更正互相顶掉。
    ts = datetime.now().astimezone().isoformat(timespec="microseconds")
    cur = conn.execute(
        """INSERT INTO review(album_id, rating, rating_scale, body, created_at, recorded_at,
               supersedes_id, mood_tags, scene_tags, would_relisten, sentiment,
               highlight_quote, complaint_quote, parse_confidence, extracted_by)
           VALUES (?,?,5,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (album_id,
         pick("rating", base["rating"]),
         pick("body", base["body"]),
         ts, ts, base["id"],
         json.dumps(pick("mood", json.loads(base["mood_tags"] or "[]")), ensure_ascii=False),
         json.dumps(pick("scene", json.loads(base["scene_tags"] or "[]")), ensure_ascii=False),
         pick("would_relisten", base["would_relisten"]),
         pick("sentiment", base["sentiment"]),
         pick("highlight", base["highlight_quote"]),
         pick("complaint", base["complaint_quote"]),
         pick("confidence", base["parse_confidence"]),
         "agent-amend"),
    )
    new_id = cur.lastrowid

    for k, v in dims.items():
        conn.execute(
            "INSERT OR REPLACE INTO review_insight(review_id, dim, polarity, quote) VALUES (?,?,?,?)",
            (new_id, k, int(v), None))

    a = conn.execute("SELECT title, artist_display FROM album WHERE id=?", (album_id,)).fetchone()
    conn.execute(
        "INSERT INTO review_fts(rowid, body, album_title, artist_name) VALUES (?,?,?,?)",
        (new_id, pick("body", base["body"]), a["title"], a["artist_display"] or ""))
    conn.commit()
    return new_id, base["id"]


def delete_album(conn, album_id: int, *, backup_dir: str | Path | None = None) -> Path:
    """删除专辑及其全部派生数据，删前把整张专辑（含评价与维度）存成 JSON 备份。

    硬删而不是软删：真删了却还在某个查询里冒出来，比删不掉更难查。备份是为了能一键还原。
    """
    album = conn.execute("SELECT * FROM album WHERE id=?", (album_id,)).fetchone()
    if album is None:
        raise ValueError(f"album {album_id} 不存在")
    reviews = [dict(r) for r in conn.execute("SELECT * FROM review WHERE album_id=?", (album_id,))]
    insights = [dict(r) for r in conn.execute(
        """SELECT i.* FROM review_insight i JOIN review r ON r.id=i.review_id
           WHERE r.album_id=?""", (album_id,))]

    # 反射出所有带 album_id 的表，逐表快照 —— 硬编码表名一定会漏（上一版就漏了
    # album_artist / edition / rating / album_stats），漏了就等于"能删不能还原"。
    related: dict[str, list[dict]] = {}
    for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        if tbl.startswith("sqlite_") or tbl in ("album", "review", "review_fts"):
            continue
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({tbl})")]
        if "album_id" not in cols:
            continue
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM {tbl} WHERE album_id=?", (album_id,))]
        if rows:
            related[tbl] = rows

    d = Path(backup_dir) if backup_dir is not None else DELETED_DIR
    d.mkdir(parents=True, exist_ok=True)
    stamp = now().replace(":", "").replace("-", "")[:15]
    path = d / f"album-{album_id}-{stamp}.json"
    path.write_text(json.dumps(
        {"album": dict(album), "reviews": reviews, "insights": insights,
         "related": related, "deleted_at": now()}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8")

    rid_list = [r["id"] for r in reviews]
    if rid_list:
        conn.executemany("DELETE FROM review_fts WHERE rowid=?", [(i,) for i in rid_list])
    conn.execute("DELETE FROM album WHERE id=?", (album_id,))
    conn.commit()
    return path


def delete_review(conn, review_id: int, *, backup_dir: str | Path | None = None) -> dict:
    """删除单条评价版本，删前落 JSON 备份。

    改口链要保住：如果被删的是链中段，把它的直接后继接到它的前驱上（重新缝合），
    这样"删掉某次改口"不会把后面的版本一并弄丢。
    删除的是链尾时，前一条自动变回当前生效评价；删的是唯一一条，这张专辑回到未评分。
    返回 {"backup": 备份路径, "album_id": 所属专辑, "new_effective_id": 现在生效的评价 id 或 None}。
    """
    row = conn.execute("SELECT * FROM review WHERE id=?", (review_id,)).fetchone()
    if row is None:
        raise ValueError(f"review {review_id} 不存在")
    album_id = row["album_id"]
    insights = [dict(x) for x in conn.execute(
        "SELECT * FROM review_insight WHERE review_id=?", (review_id,))]
    children = [dict(x) for x in conn.execute(
        "SELECT id FROM review WHERE supersedes_id=?", (review_id,))]

    d = Path(backup_dir) if backup_dir is not None else DELETED_DIR
    d.mkdir(parents=True, exist_ok=True)
    stamp = now().replace(":", "").replace("-", "")[:15]
    path = d / f"review-{review_id}-{stamp}.json"
    path.write_text(json.dumps(
        {"review": dict(row), "insights": insights, "relinked_children": children,
         "deleted_at": now()}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8")

    # 先重新缝合子链，再删本体；否则外键会拦住删除
    conn.execute("UPDATE review SET supersedes_id=? WHERE supersedes_id=?",
                 (row["supersedes_id"], review_id))
    conn.execute("DELETE FROM review_insight WHERE review_id=?", (review_id,))
    conn.execute("DELETE FROM review_fts WHERE rowid=?", (review_id,))
    conn.execute("DELETE FROM review WHERE id=?", (review_id,))
    conn.commit()
    eff = latest_review(conn, album_id)
    return {"backup": str(path), "album_id": album_id,
            "new_effective_id": eff["id"] if eff else None}


def restore_album(conn, backup_path: str | Path) -> int:
    """从 delete_album 的 JSON 备份还原一张专辑（含评价、维度、流派等关联行）。

    以备份里的原 id 还原；若该 id 已被占用则改用新 id，并把评价的 album_id 一并改过去。
    返回实际使用的 album_id。
    """
    data = json.loads(Path(backup_path).read_text(encoding="utf-8"))
    album = data["album"]
    taken = conn.execute("SELECT 1 FROM album WHERE id=?", (album["id"],)).fetchone()
    new_id = album["id"] if not taken else (
        conn.execute("SELECT MAX(id)+1 FROM album").fetchone()[0] or 1)
    album = dict(album, id=new_id)

    cols = [c[1] for c in conn.execute("PRAGMA table_info(album)")]
    keys = [k for k in album if k in cols]
    conn.execute(
        f"INSERT INTO album({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
        [album[k] for k in keys])

    for row in data.get("related", {}).get("album_genre", []):
        conn.execute("INSERT OR IGNORE INTO album_genre(album_id, genre_id, vote_count) VALUES (?,?,?)",
                     (new_id, row["genre_id"], row.get("vote_count") or 0))
    for tbl, rows in (data.get("related") or {}).items():
        if tbl == "album_genre":
            continue
        tcols = [c[1] for c in conn.execute(f"PRAGMA table_info({tbl})")]
        for row in rows:
            row = dict(row, album_id=new_id)
            ks = [k for k in row if k in tcols]
            conn.execute(f"INSERT OR REPLACE INTO {tbl}({','.join(ks)}) "
                         f"VALUES ({','.join('?' * len(ks))})", [row[k] for k in ks])

    rid_map = {}
    for rv in data.get("reviews") or []:
        rv = dict(rv, album_id=new_id)
        rid_map[rv["id"]] = rv["id"]
        rcols = [c[1] for c in conn.execute("PRAGMA table_info(review)")]
        ks = [k for k in rv if k in rcols]
        conn.execute(f"INSERT OR REPLACE INTO review({','.join(ks)}) "
                     f"VALUES ({','.join('?' * len(ks))})", [rv[k] for k in ks])
    for ins in data.get("insights") or []:
        conn.execute("INSERT OR REPLACE INTO review_insight(review_id, dim, polarity, quote) "
                     "VALUES (?,?,?,?)", (ins["review_id"], ins["dim"], ins["polarity"], ins.get("quote")))

    a = conn.execute("SELECT title, artist_display FROM album WHERE id=?", (new_id,)).fetchone()
    for rv in data.get("reviews") or []:
        conn.execute("INSERT OR REPLACE INTO review_fts(rowid, body, album_title, artist_name) "
                     "VALUES (?,?,?,?)", (rv["id"], rv.get("body") or "", a["title"], a["artist_display"] or ""))
    conn.commit()
    return new_id


# ============ Sonic Atlas 2.0：外部 ID / 曲目 / 资料 / 对话 ============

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


def add_turn(conn, session_id: str, role: str, content: str, intent: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO conversation_turn(session_id, role, content, intent, created_at) VALUES (?,?,?,?,?)",
        (session_id, role, (content or "")[:2000], intent, now()))
    conn.commit()
    return cur.lastrowid


def recent_turns(conn, session_id: str, limit: int = 12) -> list[dict]:
    rows = conn.execute(
        """SELECT role, content, intent, created_at FROM conversation_turn
            WHERE session_id=? ORDER BY id DESC LIMIT ?""", (session_id, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def set_session_state(conn, session_id: str, key: str, value) -> None:
    """把跨轮上下文（last_album / pending）按 session 落盘，进程重启后还能接上。"""
    if not session_id or not key:
        return
    payload = json.dumps(value, ensure_ascii=False)
    conn.execute(
        """INSERT INTO session_state(session_id, key, value, updated_at)
           VALUES (?,?,?,?)
           ON CONFLICT(session_id, key) DO UPDATE SET
               value = excluded.value, updated_at = excluded.updated_at""",
        (session_id, key, payload, now()))
    conn.commit()


def get_session_state(conn, session_id: str, key: str | None = None):
    """读会话上下文。给 key 返回该值（缺省 None）；不给 key 返回整包 dict。"""
    if not session_id:
        return None if key else {}
    try:
        if key:
            row = conn.execute(
                "SELECT value FROM session_state WHERE session_id=? AND key=?",
                (session_id, key)).fetchone()
            return json.loads(row["value"]) if row else None
        rows = conn.execute(
            "SELECT key, value FROM session_state WHERE session_id=?", (session_id,)).fetchall()
        out = {}
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value"])
            except (TypeError, ValueError):
                continue
        return out
    except sqlite3.Error:
        return None if key else {}


# ============ Sonic Atlas 2.1：别名 / 偏好记忆 / 音乐关系 / 曲目评价 ============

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


def add_preference_memory(conn, statement: str, *, kind: str = "taste",
                          polarity: int = 1, basis: str = "inferred",
                          confidence: float | None = None,
                          evidence: list[int] | None = None,
                          status: str = "active") -> tuple[int, bool]:
    """新增/合并一条长期偏好。inferred 需要 >=2 条证据，否则不写入。

    返回 (id, created)。同类同句已存在时只更新证据并集与置信度，不改 basis。
    """
    st = (statement or "").strip()
    if not st:
        raise ValueError("偏好内容不能为空")
    kind = kind if kind in ("taste", "aversion", "exploration") else "taste"
    ev = sorted({int(x) for x in (evidence or []) if str(x).isdigit() or isinstance(x, int)})
    if basis == "inferred" and len(ev) < 2:
        raise ValueError("推断偏好至少需要 2 条评价作为证据；单次对话不能升级为长期偏好")
    if confidence is None:
        confidence = min(0.95, 0.45 + 0.1 * len(ev)) if basis == "inferred" else 0.8
    ts = now()
    existing = conn.execute(
        "SELECT * FROM preference_memory WHERE user_id='local' AND kind=? AND statement=?",
        (kind, st)).fetchone()
    if existing:
        old_ev = []
        try:
            old_ev = json.loads(existing["evidence_review_ids"] or "[]")
        except ValueError:
            old_ev = []
        merged = sorted(set(old_ev) | set(ev))
        # 明确的用户表达优先于推断；其余不覆盖已有内容
        new_basis = "explicit" if "explicit" in (existing["basis"], basis) else "inferred"
        conn.execute(
            """UPDATE preference_memory SET evidence_review_ids=?, confidence=MAX(confidence,?),
                   basis=?, polarity=?, status=?, updated_at=? WHERE id=?""",
            (json.dumps(merged), float(confidence), new_basis, int(polarity),
             "active" if status == "active" else existing["status"], ts, existing["id"]))
        conn.commit()
        return existing["id"], False
    cur = conn.execute(
        """INSERT INTO preference_memory(user_id, statement, kind, polarity, basis, confidence,
               evidence_review_ids, status, created_at, updated_at)
           VALUES ('local',?,?,?,?,?,?,?,?,?)""",
        (st, kind, int(polarity), basis, float(confidence), json.dumps(ev), status, ts, ts))
    conn.commit()
    return cur.lastrowid, True


def _fmt_pref(r: sqlite3.Row) -> dict:
    d = dict(r)
    try:
        d["evidence_review_ids"] = json.loads(d.get("evidence_review_ids") or "[]")
    except ValueError:
        d["evidence_review_ids"] = []
    return d


def list_preference_memories(conn, *, status: str | None = None,
                             include_dismissed: bool = False) -> list[dict]:
    sql = "SELECT * FROM preference_memory WHERE user_id='local'"
    args: list = []
    if status:
        sql += " AND status=?"
        args.append(status)
    elif not include_dismissed:
        sql += " AND status='active'"
    sql += " ORDER BY polarity DESC, confidence DESC, id"
    return [_fmt_pref(r) for r in conn.execute(sql, args)]


def update_preference_memory(conn, memory_id: int, **fields) -> dict | None:
    """修改偏好：statement / kind / polarity / status / confidence。"""
    row = conn.execute("SELECT * FROM preference_memory WHERE id=?", (memory_id,)).fetchone()
    if not row:
        return None
    sets, args = [], []
    for k in ("statement", "kind", "polarity", "status", "confidence", "basis"):
        if k in fields and fields[k] is not None:
            sets.append(f"{k}=?")
            args.append(fields[k])
    if not sets:
        return _fmt_pref(row)
    sets.append("updated_at=?")
    args += [now(), memory_id]
    conn.execute(f"UPDATE preference_memory SET {', '.join(sets)} WHERE id=?", args)
    conn.commit()
    return _fmt_pref(conn.execute("SELECT * FROM preference_memory WHERE id=?", (memory_id,)).fetchone())


def delete_preference_memory(conn, memory_id: int) -> bool:
    cur = conn.execute("DELETE FROM preference_memory WHERE id=?", (memory_id,))
    conn.commit()
    return cur.rowcount > 0


def add_relationship(conn, source_entity: str, target_entity: str,
                     relationship_type: str, *, source: str | None = None,
                     source_url: str | None = None, confidence: float | None = None) -> int:
    """记录一条音乐关系（成员、影响、同场景、制作等），重复写入只补来源。"""
    se, te, rt = (source_entity or "").strip(), (target_entity or "").strip(), \
        (relationship_type or "").strip()
    if not se or not te or not rt:
        raise ValueError("关系的起点、终点与类型都不能为空")
    conn.execute(
        """INSERT INTO music_relationship(source_entity, target_entity, relationship_type,
               source, source_url, confidence, created_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(source_entity, target_entity, relationship_type) DO UPDATE SET
               source = COALESCE(excluded.source, music_relationship.source),
               source_url = COALESCE(excluded.source_url, music_relationship.source_url),
               confidence = COALESCE(excluded.confidence, music_relationship.confidence)""",
        (se, te, rt, source, source_url, confidence, now()))
    conn.commit()
    r = conn.execute(
        """SELECT id FROM music_relationship WHERE source_entity=? AND target_entity=?
               AND relationship_type=?""", (se, te, rt)).fetchone()
    return r["id"]


def get_relationships(conn, entity: str | None = None,
                      relationship_type: str | None = None) -> list[dict]:
    sql = "SELECT * FROM music_relationship"
    args: list = []
    if relationship_type:
        sql += " WHERE relationship_type=?"
        args.append(relationship_type)
    sql += " ORDER BY id"
    rows = [dict(r) for r in conn.execute(sql, args)]
    if entity:
        key = norm_key(entity)
        rows = [r for r in rows if key and (
            norm_key(r["source_entity"]) == key or norm_key(r["target_entity"]) == key)]
    return rows


def add_track_review(conn, album_id: int, track_title: str, body: str, *,
                     rating: float | None = None, track_id: int | None = None,
                     created_at: str | None = None) -> int:
    cur = conn.execute(
        """INSERT INTO track_review(album_id, track_id, track_title, rating, body, created_at)
           VALUES (?,?,?,?,?,?)""",
        (album_id, track_id, (track_title or "").strip(), rating, body, created_at or now()))
    conn.commit()
    return cur.lastrowid


def list_track_reviews(conn, album_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM track_review WHERE album_id=? ORDER BY id", (album_id,))]


# ============ 数据访问收口 / 观测 / FTS 自愈（2.2 架构整理） ============
# 以下函数把原先散落在 server.py / agent / export / analysis 里的 SQL 收回到这一层，
# 上层只调函数、不拼 SQL；也便于测试与后续换存储。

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


def review_count(conn, album_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM review WHERE album_id=?", (album_id,)).fetchone()[0]


def album_delete_preview(conn, album_id: int) -> dict | None:
    """删专辑二次确认前要展示的信息：标题 + 会被连带删除的评价条数。"""
    row = conn.execute("SELECT title FROM album WHERE id=?", (album_id,)).fetchone()
    if not row:
        return None
    return {"title": row["title"], "reviews": review_count(conn, album_id)}


def list_review_versions(conn, limit: int = 300) -> list[dict]:
    """评价管理列表：所有评价版本，带专辑信息与是否当前生效。"""
    rows = conn.execute(
        """SELECT r.id AS review_id, r.album_id, a.title AS album_title,
                  a.artist_display AS artist, a.release_year AS year,
                  r.rating AS stars, r.body, r.created_at, r.recorded_at,
                  r.supersedes_id,
                  CASE WHEN EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id = r.id)
                       THEN 0 ELSE 1 END AS is_effective
             FROM review r JOIN album a ON a.id = r.album_id
            ORDER BY r.created_at DESC, r.id DESC LIMIT ?""", (max(1, limit),)).fetchall()
    return [{
        "review_id": r["review_id"], "album_id": r["album_id"],
        "album_title": r["album_title"], "artist": r["artist"] or "",
        "year": r["year"], "stars": r["stars"], "body": r["body"],
        "created_at": r["created_at"], "recorded_at": r["recorded_at"],
        "supersedes_id": r["supersedes_id"], "is_effective": bool(r["is_effective"]),
    } for r in rows]


def review_brief(conn, review_id: int) -> dict | None:
    row = conn.execute(
        """SELECT r.id, r.album_id, r.rating, r.body, r.created_at,
                  a.title AS album_title
             FROM review r JOIN album a ON a.id = r.album_id WHERE r.id=?""",
        (review_id,)).fetchone()
    if not row:
        return None
    return {"id": row["id"], "album_id": row["album_id"], "rating": row["rating"],
            "body": row["body"], "created_at": row["created_at"],
            "title": row["album_title"]}


def record_feedback(conn, album_id: int | None, mb_rg_id: str | None, action: str,
                    note: str | None = None) -> bool:
    """采纳/忽略回写：更新最近一次 rec_event，并同步物化统计。返回是否命中过 rec_event。"""
    ts = now()
    row = conn.execute(
        """SELECT id FROM rec_event
            WHERE (album_id = ? AND ? IS NOT NULL) OR (mb_rg_id = ? AND ? IS NOT NULL)
            ORDER BY id DESC LIMIT 1""",
        (album_id, album_id, mb_rg_id, mb_rg_id)).fetchone()
    if row:
        conn.execute(
            "UPDATE rec_event SET user_action=?, action_at=?, feedback_note=? WHERE id=?",
            (action, ts, note, row["id"]))
    if album_id is not None:
        col = {"accepted": "accept_count", "rejected": "reject_count",
               "ignored": "ignore_count"}[action]
        streak = "0" if action != "ignored" else "ignore_streak + 1"
        conn.execute(
            f"""INSERT INTO album_stats(album_id, {col}, ignore_streak, updated_at)
                VALUES (?,1,{1 if action == 'ignored' else 0},?)
                ON CONFLICT(album_id) DO UPDATE SET
                    {col} = {col} + 1,
                    ignore_streak = {streak},
                    updated_at = excluded.updated_at""", (album_id, ts))
    conn.commit()
    return bool(row)


def album_mb_rg_id(conn, album_id: int) -> str | None:
    r = conn.execute("SELECT mb_rg_id FROM album WHERE id=?", (album_id,)).fetchone()
    return r["mb_rg_id"] if r else None


def set_album_mb_rg_id_if_missing(conn, album_id: int, mb_rg_id: str) -> None:
    conn.execute("UPDATE album SET mb_rg_id=COALESCE(mb_rg_id, ?) WHERE id=?",
                 (mb_rg_id, album_id))
    conn.commit()


def review_dims(conn, review_id: int) -> dict:
    return {r["dim"]: r["polarity"] for r in conn.execute(
        "SELECT dim, polarity FROM review_insight WHERE review_id=?", (review_id,))}


def find_album_id_by_longest_title(conn, text: str) -> int | None:
    """把整句与库内标题做包含式匹配，返回命中的最长标题所属专辑 id。"""
    low = (text or "").lower()
    best, best_len = None, 0
    for r in conn.execute("SELECT id, title FROM album"):
        t = (r["title"] or "").lower()
        if len(t) >= 3 and t in low and len(t) > best_len:
            best, best_len = r["id"], len(t)
    return best


def effective_insight_rows(conn) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT i.dim, i.polarity, r.id AS review_id, r.album_id, r.rating,
                  a.release_year, a.title
             FROM review_insight i
             JOIN review r ON r.id = i.review_id
             JOIN album a ON a.id = r.album_id
            WHERE NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id = r.id)"""
    ).fetchall()


def effective_genre_rows(conn) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT g.name AS genre, r.id AS review_id, r.rating
             FROM review r
             JOIN album a ON a.id = r.album_id
             JOIN album_genre ag ON ag.album_id = a.id
             JOIN genre g ON g.id = ag.genre_id
            WHERE r.rating IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM review x WHERE x.supersedes_id = r.id)"""
    ).fetchall()


def all_review_ids(conn) -> set[int]:
    return {r[0] for r in conn.execute("SELECT id FROM review")}


def feedback_actions(conn, key: str | None, album_id: int | None, limit: int = 20) -> list[str]:
    rows = conn.execute(
        """SELECT user_action FROM rec_event
            WHERE mb_rg_id = ? OR (album_id IS NOT NULL AND album_id = ?)
            ORDER BY id DESC LIMIT ?""", (key, album_id or -1, limit)).fetchall()
    return [r["user_action"] for r in rows]


def album_stats_row(conn, album_id: int) -> dict | None:
    r = conn.execute(
        "SELECT * FROM album_stats WHERE album_id=?", (album_id,)).fetchone()
    return dict(r) if r else None


def artist_best_ratings(conn) -> dict:
    rows = conn.execute(
        """SELECT ar.name, MAX(r.rating) best FROM album_artist aa
             JOIN artist ar ON ar.id=aa.artist_id
             LEFT JOIN review r ON r.album_id=aa.album_id
            GROUP BY ar.name""").fetchall()
    return {r["name"]: r["best"] for r in rows}


def all_genre_names(conn) -> list[str]:
    return [r["name"] for r in conn.execute("SELECT DISTINCT name FROM genre")]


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


def export_review_rows(conn) -> list[sqlite3.Row]:
    """Excel 导出 Sheet2 的数据源：全部评价版本 + 维度信号。"""
    return conn.execute(
        """SELECT r.created_at, a.title, a.artist_display, r.rating, r.body,
                  r.sentiment, r.would_relisten, r.highlight_quote, r.complaint_quote,
                  r.supersedes_id,
                  (SELECT group_concat(i.dim || IFNULL(i.polarity,''), ' / ')
                     FROM review_insight i WHERE i.review_id=r.id) dims
             FROM review r JOIN album a ON a.id=r.album_id
            ORDER BY r.created_at DESC""").fetchall()


def log_recommendation(conn, album_id: int | None, *, trigger: str, rank: int,
                       score: float, breakdown: dict, reason: str,
                       action: str = "shown", mb_rg_id: str | None = None) -> int:
    ts = now()
    cur = conn.execute(
        """INSERT INTO rec_event(album_id, mb_rg_id, recommended_at, trigger, rank, score,
               score_breakdown, reason_text, user_action, action_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (album_id, mb_rg_id, ts, trigger, rank, round(score, 4),
         json.dumps(breakdown, ensure_ascii=False), reason, action, ts))
    if album_id:
        conn.execute(
            """INSERT INTO album_stats(album_id, recommend_count, last_recommended_at,
                   shown_count, updated_at)
               VALUES (?,1,?,1,?)
               ON CONFLICT(album_id) DO UPDATE SET
                   recommend_count = recommend_count + 1,
                   shown_count = shown_count + 1,
                   last_recommended_at = excluded.last_recommended_at,
                   updated_at = excluded.updated_at""", (album_id, ts, ts))
    conn.commit()
    return cur.lastrowid


def fts_status(conn) -> dict:
    """review_fts 与 review 的一致性：缺行 / 孤儿行。"""
    reviews = conn.execute("SELECT COUNT(*) FROM review").fetchone()[0]
    indexed = conn.execute("SELECT COUNT(*) FROM review_fts").fetchone()[0]
    missing = conn.execute(
        "SELECT COUNT(*) FROM review r WHERE NOT EXISTS "
        "(SELECT 1 FROM review_fts f WHERE f.rowid = r.id)").fetchone()[0]
    orphan = conn.execute(
        "SELECT COUNT(*) FROM review_fts f WHERE NOT EXISTS "
        "(SELECT 1 FROM review r WHERE r.id = f.rowid)").fetchone()[0]
    return {"reviews": reviews, "indexed": indexed, "missing": missing,
            "orphan": orphan, "ok": missing == 0 and orphan == 0}


def reset_index(conn) -> int:
    """按 review 全量重建全文索引，返回重建后的条目数。"""
    conn.execute("DELETE FROM review_fts")
    conn.execute("""INSERT INTO review_fts(rowid, body, album_title, artist_name)
                    SELECT r.id, r.body, a.title, COALESCE(a.artist_display,'')
                      FROM review r JOIN album a ON a.id = r.album_id""")
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM review_fts").fetchone()[0]


def ensure_fts_index(conn) -> bool:
    """索引漂移自愈：数量或缺行/孤儿不一致时自动重建。返回是否重建过。"""
    st = fts_status(conn)
    if st["ok"]:
        return False
    n = reset_index(conn)
    _log.warning("review_fts 索引不一致（%s），已重建 %d 条", st, n)
    return True
