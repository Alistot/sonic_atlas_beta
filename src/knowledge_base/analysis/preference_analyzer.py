"""偏好分析：把明细聚合成可读画像，并给推荐器一个稳定的输入。"""
from __future__ import annotations

from datetime import datetime

from ..models.preference import (DimensionTaste, GenreTaste, PreferenceProfile,
                                 Recommendation)
from ..retrieval import preference_search as pref


class PreferenceAnalyzer:
    def __init__(self, kb):
        self.kb = kb

    @property
    def conn(self):
        return self.kb.conn

    def analyze(self) -> PreferenceProfile:
        c = self.conn
        albums = c.execute("SELECT COUNT(*) FROM album").fetchone()[0]
        reviews = c.execute("SELECT COUNT(*) FROM review").fetchone()[0]
        avg = c.execute(
            """SELECT AVG(eff.rating) FROM (
                   SELECT album_id, MAX(id) rid FROM review
                    WHERE id NOT IN (SELECT supersedes_id FROM review WHERE supersedes_id IS NOT NULL)
                    GROUP BY album_id) e JOIN review eff ON eff.id=e.rid
                WHERE eff.rating IS NOT NULL""").fetchone()[0]

        gs = pref.genre_stats(c)
        dims: list[DimensionTaste] = pref.dim_stats(c)
        rel_total = c.execute(
            "SELECT COUNT(*) FROM review WHERE would_relisten IS NOT NULL").fetchone()[0]
        rel_yes = c.execute(
            "SELECT COUNT(*) FROM review WHERE would_relisten = 1").fetchone()[0]

        drift = []
        for r in c.execute(
                """SELECT substr(created_at,1,4) y, ROUND(AVG(rating),2) avg_s, COUNT(*) n
                     FROM review WHERE rating IS NOT NULL GROUP BY y ORDER BY y"""):
            drift.append({"year": r["y"], "avg_stars": r["avg_s"], "reviews": r["n"]})

        # 决定性流派 / 该避开的流派：按加权分和均分两侧切
        decisive = [GenreTaste(**x) for x in gs if (x["avg_stars"] or 0) >= 4.0][:6]
        avoid = [GenreTaste(**x) for x in gs if (x["avg_stars"] is not None and x["avg_stars"] <= 3.2)][:6]
        if not decisive:
            decisive = [GenreTaste(**x) for x in gs[:3]]

        return PreferenceProfile(
            user_id="local",
            generated_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            albums=albums, reviews=reviews,
            avg_stars=round(avg, 2) if avg else None,
            decisive_genres=decisive, avoid_genres=avoid, dims=dims,
            decades=pref.decades(c),
            countries=pref.distribution(c, "primary_country"),
            languages=pref.distribution(c, "primary_language"),
            would_relisten_rate=(round(rel_yes / rel_total, 2) if rel_total else None),
            complaint_themes=pref.theme_counts(c, "complaint_quote"),
            praise_themes=pref.theme_counts(c, "highlight_quote"),
            taste_drift=drift,
            unseen_genres=pref.unseen_genres(c, gs),
            raw={"genre_stats": gs[:10]},
        )

    def brief(self) -> str:
        """给 prompt 压缩版画像。"""
        p = self.analyze()
        bits = [f"库内 {p.albums} 张、评价 {p.reviews} 条、均分 {p.avg_stars or '—'} 星"]
        if p.decisive_genres:
            bits.append("高偏好：" + "、".join(g.genre for g in p.decisive_genres[:4]))
        if p.avoid_genres:
            bits.append("低偏好：" + "、".join(g.genre for g in p.avoid_genres[:3]))
        if p.dims:
            bits.append("最在意：" + "、".join(f"{d.dim_zh}({d.avg_polarity:+.1f})" for d in p.dims[:3]))
        if p.would_relisten_rate is not None:
            bits.append(f"愿意再听比例 {int(p.would_relisten_rate * 100)}%")
        if p.complaint_themes:
            bits.append("常见抱怨：" + "；".join(p.complaint_themes[:2]))
        return "；".join(bits)
