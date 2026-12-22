"""多源本地候选收集（Phase 6 / G22，从"LLM 单源出候选"解耦）。

只读用户自己的数据库，产出与 LLM 候选兼容的 dict
（title/artist/year/genres/stars/album_id/why + source="local:<来源>"）。
四个确定性来源，按顺序收集、先到先得去重（键 (norm_title, fold artist)）：
  1. local:same_artist    同艺人的其他专辑
  2. local:same_genre     同流派的高评分专辑（种子流派优先，口味主力流派补充线索）
  3. local:relationship   music_relationship 关系两端的专辑（Phase 5 语义记忆层）
  4. local:same_era_genre 同年代 + 同流派

职责边界：这里不做排序（ranker 的事）、不做存在性校验（verifier 的事）、
不调 LLM、不出网——所有查询都落在本地库。
"""
from __future__ import annotations

from albumdb import store as core
from albumdb.util import fold, norm_title


def collect_local_candidates(kb, seed: dict, taste_profile: dict | None = None,
                             *, limit: int = 12) -> list[dict]:
    """从本地库收集确定性候选。kb 只被只读访问；同一输入输出完全一致。"""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    seed_tn = norm_title(seed.get("title") or "")
    seed_fa = fold(seed.get("artist") or "")
    genres: list[str] = []
    for g in (seed.get("scene") or []):
        if g and g not in genres:
            genres.append(g)
    # 口味主力流派也可以当流派线索（仍是确定性查询；只影响找谁，不影响排序）
    for g in ((taste_profile or {}).get("top_genres") or []):
        if g and g not in genres:
            genres.append(g)
    year = seed.get("year")

    def _add(rows, source: str, why: str) -> None:
        for r in rows:
            if not isinstance(r, dict):     # AlbumCard 等领域对象 → dict
                r = r.model_dump()
            title = (r.get("title") or "").strip()
            artist = (r.get("artist") or "").strip()
            tn, fa = norm_title(title), fold(artist)
            if not tn:
                continue
            if tn == seed_tn and fa == seed_fa:
                continue                    # 种子自己不是候选
            key = (tn, fa)
            if key in seen:                 # 先到先得：来源顺序即优先级
                continue
            seen.add(key)
            out.append({"title": title, "artist": artist, "year": r.get("year"),
                        "genres": [g for g in (r.get("genres") or []) if g],
                        "stars": r.get("stars"),
                        "album_id": r.get("id") or r.get("album_id"),
                        "source": source, "why": why})

    # 1) 同艺人其他专辑
    if seed_fa:
        try:
            _add(kb.music.query(artist=seed.get("artist"), limit=6, order="rating"),
                 "local:same_artist", "和种子同一位艺人的另一张")
        except Exception:
            pass                            # 单一来源失败不拖垮其余来源

    # 2) 同流派高评分
    for g in genres[:2]:
        try:
            _add(kb.music.query(genre=g, limit=6, order="rating"),
                 "local:same_genre", f"和种子同属{g}、评价较高的")
        except Exception:
            pass

    # 3) music_relationship 关系两端（实体形如 "album:<id>"，来自 Phase 5 规则化生成）
    if seed.get("album_id"):
        try:
            mine = f"album:{seed['album_id']}"
            for rel in core.get_relationships(kb.conn, entity=mine):
                other = next((e for e in (rel.get("source_entity"),
                                          rel.get("target_entity"))
                              if isinstance(e, str) and e.startswith("album:")
                              and e != mine), None)
                if not other:
                    continue
                prof = kb.music.get(int(other.split(":", 1)[1])) or {}
                if prof:
                    _add([prof], "local:relationship",
                         f"与种子有「{rel.get('relationship_type')}」关系")
        except Exception:
            pass                            # 关系数据缺失不影响其余来源

    # 4) 同年代同流派
    if year and genres:
        try:
            decade_from = int(year) // 10 * 10
            _add(kb.music.query(genre=genres[0], year_from=decade_from,
                                year_to=decade_from + 9, limit=6, order="rating"),
                 "local:same_era_genre", f"和种子同为{decade_from}年代、{genres[0]}")
        except Exception:
            pass

    return out[:max(0, int(limit))]
