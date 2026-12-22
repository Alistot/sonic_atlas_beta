"""评价领域：判断写入、改口链、删除/还原、评价检索与观测。

从 store.py 逐字搬迁；store.py 重导出以保持既有 import 路径。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from ..util import canon_genre
from .connection import DELETED_DIR, now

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


# ============ 数据访问收口 / 观测 ============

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


def review_dims(conn, review_id: int) -> dict:
    return {r["dim"]: r["polarity"] for r in conn.execute(
        "SELECT dim, polarity FROM review_insight WHERE review_id=?", (review_id,))}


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


def artist_best_ratings(conn) -> dict:
    rows = conn.execute(
        """SELECT ar.name, MAX(r.rating) best FROM album_artist aa
             JOIN artist ar ON ar.id=aa.artist_id
             LEFT JOIN review r ON r.album_id=aa.album_id
            GROUP BY ar.name""").fetchall()
    return {r["name"]: r["best"] for r in rows}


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
