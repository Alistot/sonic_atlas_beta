"""偏好检索：从明细现算结构化事实（不走"读一个缓存值"那条路）。"""
from __future__ import annotations

import sqlite3

from albumdb.util import lang_display
from ..models.preference import DimensionTaste, GenreTaste
from ..extraction.signals import DIM_LEXICON

DIM_ZH = {
    "production": "制作/录音", "mixing": "混音", "vocals": "人声", "lyrics": "歌词",
    "energy": "能量", "coherence": "整体连贯性", "originality": "新意",
    "songwriting": "写作/旋律", "arrangement": "编曲",
}

# 库里没有的流派，用于"给我一个没听过的全新流派"这类请求
GENRE_UNIVERSE = [
    "shoegaze", "dream pop", "post-rock", "math rock", "emo", "screamo", "slowcore",
    "krautrock", "post-punk", "no wave", "industrial", "trip-hop", "downtempo",
    "ambient", "drone", "field recording", "modern classical", "minimalism",
    "free jazz", "spiritual jazz", "bossa nova", "afrobeat", "highlife", "dub",
    "dancehall", "grime", "jungle", "footwork", "vaporwave", "city pop", "cantopop",
    "black metal", "doom metal", "sludge", "post-metal", "mathcore", "djent",
    "bluegrass", "americana", "outlaw country", "gospel", "doo-wop", "baroque pop",
    "chamber pop", "noise pop", "twee pop", "hypnagogic pop", "musique concrète",
]


def genre_stats(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT g.name AS genre,
                  COUNT(DISTINCT ag.album_id) AS albums,
                  ROUND(AVG(eff.rating), 2) AS avg_stars,
                  SUM(ag.vote_count) AS votes
             FROM album_genre ag
             JOIN genre g ON g.id = ag.genre_id
             LEFT JOIN (SELECT album_id, MAX(id) rid FROM review
                         WHERE id NOT IN (SELECT supersedes_id FROM review WHERE supersedes_id IS NOT NULL)
                         GROUP BY album_id) e ON e.album_id = ag.album_id
             LEFT JOIN review eff ON eff.id = e.rid
            GROUP BY g.name
            HAVING albums > 0""").fetchall()
    out = []
    for r in rows:
        avg = r["avg_stars"]
        # 加权：评分越高、样本越多越"决定性"；无评分按中性 2.5 折
        weighted = ((avg if avg is not None else 2.5) / 5.0) * (r["albums"] ** 0.5)
        out.append({"genre": r["genre"], "albums": r["albums"], "avg_stars": avg,
                    "weighted": round(weighted, 3), "votes": r["votes"] or 0})
    out.sort(key=lambda x: -x["weighted"])
    return out


def dim_stats(conn: sqlite3.Connection) -> list[DimensionTaste]:
    rows = conn.execute(
        """SELECT dim, COUNT(*) n, ROUND(AVG(polarity), 2) avg_p
             FROM review_insight GROUP BY dim ORDER BY n DESC""").fetchall()
    return [DimensionTaste(dim=r["dim"], dim_zh=DIM_ZH.get(r["dim"], r["dim"]),
                           mentions=r["n"], avg_polarity=r["avg_p"]) for r in rows]


def theme_counts(conn: sqlite3.Connection, field: str, limit: int = 6) -> list[str]:
    if field not in ("complaint_quote", "highlight_quote"):
        raise ValueError("field 只允许 complaint_quote / highlight_quote")
    rows = conn.execute(
        f"SELECT {field} q FROM review WHERE {field} IS NOT NULL AND {field} != ''").fetchall()
    return [r["q"] for r in rows[:limit]]


def quote_sources(conn: sqlite3.Connection, field: str, limit: int = 6) -> list[dict]:
    """原话 + 它出自哪张专辑。

    只给原话不给出处，模型就会把"A 专辑的评价"安到"刚聊的 B 专辑"头上
    （实测：用户从没说过《834.194》留白控制得离谱，那句话是评《Kid A》的）。
    """
    if field not in ("complaint_quote", "highlight_quote"):
        raise ValueError("field 只允许 complaint_quote / highlight_quote")
    rows = conn.execute(
        f"""SELECT r.{field} AS quote, r.album_id, a.title, a.artist_display
              FROM review r JOIN album a ON a.id = r.album_id
             WHERE r.{field} IS NOT NULL AND r.{field} != ''
               AND r.id = (SELECT MAX(id) FROM review r2 WHERE r2.album_id = r.album_id)
             ORDER BY r.id DESC LIMIT ?""", (limit,)).fetchall()
    return [dict(r) for r in rows]


def decades(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        """SELECT (release_year/10)*10 d, COUNT(*) n FROM album
            WHERE release_year IS NOT NULL GROUP BY d ORDER BY d""").fetchall()
    return {f"{r['d']}s": r["n"] for r in rows}


def distribution(conn: sqlite3.Connection, field: str) -> dict[str, int]:
    if field not in ("primary_country", "primary_language"):
        raise ValueError("field 只允许 primary_country / primary_language")
    rows = conn.execute(
        f"SELECT {field} v, COUNT(*) n FROM album WHERE {field} IS NOT NULL "
        "GROUP BY v ORDER BY n DESC").fetchall()
    return {(lang_display(r["v"]) if field == "primary_language" else r["v"]): r["n"] for r in rows}


def unseen_genres(conn: sqlite3.Connection, genre_rows: list[dict], limit: int = 10) -> list[str]:
    have = {g["genre"].lower() for g in genre_rows}
    return [g for g in GENRE_UNIVERSE if g.lower() not in have][:limit]


def top_rated_albums(conn: sqlite3.Connection, k: int = 8) -> list[dict]:
    rows = conn.execute(
        """SELECT a.id, a.title, a.artist_display, a.release_year, eff.rating
             FROM album a
             JOIN (SELECT album_id, MAX(id) rid FROM review
                    WHERE id NOT IN (SELECT supersedes_id FROM review WHERE supersedes_id IS NOT NULL)
                    GROUP BY album_id) e ON e.album_id = a.id
             JOIN review eff ON eff.id = e.rid
            WHERE eff.rating IS NOT NULL ORDER BY eff.rating DESC, a.release_year LIMIT ?""",
        (k,)).fetchall()
    return [dict(r) for r in rows]
