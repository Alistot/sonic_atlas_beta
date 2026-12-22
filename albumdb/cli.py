"""AlbumDB CLI —— agent 唯一入口。

所有命令都支持 --json，返回结构固定，agent 可直接消费。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import store
from .logging_setup import setup_logging
from .mb import MBClient, MBError, now
from .util import canon_genre, lang_display


def out(obj, as_json: bool, human: str | None = None) -> None:
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(human if human is not None else json.dumps(obj, ensure_ascii=False, indent=2))


def stars_str(v) -> str:
    if v is None:
        return "—"
    full = int(v)
    half = 1 if (v - full) >= 0.5 else 0
    return "★" * full + ("☆" if half else "") + f" {v:g}"


# ---------------------------------------------------------------- 子命令

def cmd_mb_search(args, conn):
    mb = MBClient(conn, verbose=not args.json)
    rows = mb.search(args.query, args.artist, args.limit)
    if args.json:
        out(rows, True)
        return
    if not rows:
        print("没有匹配的专辑。")
        return
    print(f"找到 {len(rows)} 个候选（按匹配度）：\n")
    for i, r in enumerate(rows, 1):
        sec = f"/{'/'.join(r['secondary_types'])}" if r["secondary_types"] else ""
        print(f"[{i}] {r['title']} — {r['artist']}  ({r['first_release_date'] or '日期未知'} · "
              f"{r['primary_type']}{sec})  match={r['match_score']}  {r['mb_rg_id']}")
        if r.get("disambiguation"):
            print(f"    注：{r['disambiguation']}")
    print("\n确认是哪一个后用：albumdb add --rgid <id>")


def cmd_add(args, conn):
    mb = MBClient(conn, verbose=not args.json)
    rgid = args.rgid

    if not rgid:
        cands = mb.search(args.title, args.artist, limit=8)
        if not cands:
            out({"error": "not_found", "query": args.title}, args.json,
                "MusicBrainz 没搜到，换个写法或直接 --rgid 指定。")
            return 2
        # 唯一且高置信才自动落库，否则必须人来点头
        if len(cands) == 1 and cands[0]["match_score"] >= 95:
            rgid = cands[0]["mb_rg_id"]
        else:
            top = [c for c in cands if c["match_score"] >= 80][:5] or cands[:5]
            if args.json:
                out({"need_disambiguation": True, "candidates": top}, True)
                return 2
            print(f"「{args.title}」有 {len(top)} 个候选，需要你确认是哪一个：\n")
            for i, c in enumerate(top, 1):
                sec = f"/{'/'.join(c['secondary_types'])}" if c["secondary_types"] else ""
                print(f"  [{i}] {c['title']} — {c['artist']} ({c['first_release_date'] or '日期未知'} · "
                      f"{c['primary_type']}{sec})  match={c['match_score']}")
                if c.get("disambiguation"):
                    print(f"      注：{c['disambiguation']}")
            print("\n用 --rgid <musicbrainz id> 指定，或把序号告诉我。")
            return 2

    payload = mb.build_payload(rgid, max_releases=args.max_releases)
    aid, created = store.upsert_album(conn, payload)
    res = {
        "album_id": aid, "created": created, "title": payload["title"],
        "artist": payload["artist_display"], "year": payload["release_year"],
        "country": payload["primary_country"], "language": payload["primary_language"],
        "language_display": lang_display(payload["primary_language"]),
        "genres": [(g["name"], g["votes"]) for g in payload["genres"]],
        "mb_score": payload["rating"]["score"] if payload["rating"] else None,
        "mb_votes": payload["rating"]["votes_count"] if payload["rating"] else None,
        "editions": len(payload["editions"]),
        "completeness": payload["metadata_completeness"],
    }
    if args.json:
        out(res, True)
        return 0
    tag = "新增" if created else "已存在，元数据已刷新"
    g = "、".join(f"{n}({v})" for n, v in res["genres"][:4]) or "流派未知"
    print(f"✓ {tag}  #{aid}  {res['title']} — {res['artist']}")
    print(f"  {res['year'] or '年份未知'} · {res['country'] or '国家或地区未知'} · "
          f"{res['language_display']} · {g}")
    print(f"  MB 评分 {res['mb_score'] or '无'}/{5}（{res['mb_votes'] or 0} 票）· "
          f"{res['editions']} 个版本 · 完整度 {res['completeness']}%")
    return 0


def cmd_review(args, conn):
    album_id = args.album
    if not album_id and args.title:
        rows = store.query_albums(conn, text=args.title, artist=args.artist, limit=5)
        exact = [r for r in rows if r["title"].lower() == args.title.lower()]
        pick = exact[0] if len(exact) == 1 else (rows[0] if len(rows) == 1 else None)
        if pick:
            album_id = pick["id"]
        elif args.auto_add:
            mb = MBClient(conn, verbose=False)
            cands = mb.search(args.title, args.artist, limit=5)
            good = [c for c in cands if c["match_score"] >= 90]
            if len(good) == 1:
                aid, _ = store.upsert_album(conn, mb.build_payload(good[0]["mb_rg_id"]))
                album_id = aid
            else:
                out({"error": "need_disambiguation", "candidates": cands[:5]}, args.json)
                return 2
        else:
            out({"error": "album_not_found", "hint": "先 add，或加 --auto-add",
                 "candidates": [r["display"] for r in rows]}, args.json,
                "库里没这张。先 add 一下，或者用 --auto-add 让我自己抓。")
            return 2

    dims = {}
    for d in args.dim or []:
        if ":" in d:
            k, v = d.split(":", 1)
            dims[canon_genre(k)] = int(v)
        else:
            dims[canon_genre(d)] = 1

    rid, created = store.add_review(
        conn, album_id, args.body, rating=args.stars,
        created_at=args.when, dims=dims,
        mood=[x for x in (args.mood or "").split(",") if x],
        scene=[x for x in (args.scene or "").split(",") if x],
        would_relisten=args.relisten, sentiment=args.sentiment,
        highlight=args.highlight, complaint=args.complaint,
        confidence=args.confidence, supersede=args.supersede,
    )
    prof = store.album_profile(conn, album_id)
    res = {"review_id": rid, "album_id": album_id, "created": created,
           "stars": args.stars, "album": prof["display"], "dims": dims,
           "superseded": args.supersede}
    if args.json:
        out(res, True)
        return 0
    print(("✓ 已记录评价" if created else "· 这条评价已在库里") +
          f"  《{prof['title']}》{prof['artist'] or ''}")
    if args.supersede:
        print("  （已作为新的判断版本串到旧评价后面，旧的保留）")
    return 0


def cmd_query(args, conn):
    rows = store.query_albums(
        conn, text=args.text, genre=args.genre, artist=args.artist,
        year_from=args.year_from, year_to=args.year_to, country=args.country,
        language=args.language, ptype=args.ptype, secondary=args.secondary,
        star_min=args.star_min, star_max=args.star_max, mb_min=args.mb_min, mb_max=args.mb_max,
        since=args.since, until=args.until, has_review=args.has_review,
        limit=args.limit, order=args.order,
    )
    if args.json:
        out({"count": len(rows), "results": rows}, True)
        return 0
    if not rows:
        print("没有符合条件的专辑。")
        return 0
    print(f"{len(rows)} 张：\n")
    for r in rows:
        print(f"#{r['id']:>3}  {r['display']}")
        if r["latest_review"]:
            print(f"       “{r['latest_review'][:70]}”")
    return 0


def cmd_reviews(args, conn):
    rows = store.query_reviews(
        conn, text=args.text, genre=args.genre, star_min=args.star_min, star_max=args.star_max,
        dim=args.dim, polarity=args.polarity, since=args.since, until=args.until,
        would_relisten=args.relisten, album_id=args.album, limit=args.limit)
    if args.json:
        out({"count": len(rows), "results": rows}, True)
        return 0
    if not rows:
        print("没有匹配的评价。")
        return 0
    print(f"{len(rows)} 条评价：\n")
    for r in rows:
        g = "/".join(r["genres"][:2])
        print(f"{r['created_at'][:10]}  {stars_str(r['stars'])}  《{r['title']}》{r['artist'] or ''} ({g})")
        print(f"    {r['body']}")
        if r["dims"]:
            print(f"    维度：{r['dims']}")
    return 0


def cmd_show(args, conn):
    p = store.album_profile(conn, args.album)
    if not p:
        out({"error": "not_found"}, args.json, "没有这个 id。")
        return 2
    if args.json:
        out(p, True)
        return 0
    print(f"《{p['title']}》  {p['artist']}")
    print(f"  #{p['id']}  {p['year'] or '年份未知'} · {p['type']}"
          f"{'/' + '/'.join(p['secondary_types']) if p['secondary_types'] else ''}"
          f" · {p['country'] or '国家或地区未知'} · {p['language_display']}")
    print(f"  流派：{'、'.join(p['genres']) or '未知'}")
    print(f"  你的评分：{stars_str(p['stars'])}   MB：{p['mb_score'] or '无'}/5"
          f"（{p['mb_votes'] or 0} 票）")
    print(f"  版本 {len(p['editions'])} 个：")
    for e in p["editions"]:
        c = "/".join(json.loads(e["country_codes"] or "[]")) or "?"
        print(f"    - {e['release_date'] or '日期未知'} {c} {e['format'] or ''} {e['label'] or ''}")
    print(f"  评价 {len(p['reviews'])} 条：")
    for r in p["reviews"]:
        print(f"    [{r['created_at'][:10]}] {stars_str(r['stars'])} {r['body']}")
    return 0


def cmd_stats(args, conn):
    s = store.stats(conn)
    if args.json:
        out(s, True)
        return 0
    print(f"专辑 {s['albums']} 张（有评价 {s['albums_with_review']}）· 评价 {s['reviews']} 条 · "
          f"平均 {s['avg_stars']} 星")
    print(f"MB 评分覆盖 {s['mb_rating_coverage']}% · 语言未知 {s['language_unknown_pct']}%\n")
    print("流派分布：")
    for g in s["top_genres"]:
        print(f"  {g['genre']:<22} {g['albums']:>3} 张   均分 {g['avg_stars'] if g['avg_stars'] else '—'}")
    if s["by_decade"]:
        print("\n年代：" + "  ".join(f"{d['decade']}={d['albums']}" for d in s["by_decade"]))
    if s["top_countries"]:
        print("国家或地区：" + "  ".join(f"{c['country']}={c['albums']}" for c in s["top_countries"]))
    print("语言：" + "  ".join(f"{c['language']}={c['albums']}" for c in s["languages"]))
    return 0


def cmd_export(args, conn):
    s = store.stats(conn)
    rows = store.query_albums(conn, limit=10000, order="rating")
    lines = ["# 我的专辑库", "",
             f"- 专辑 {s['albums']} 张，评价 {s['reviews']} 条，均分 {s['avg_stars']} 星",
             "", "| 专辑 | 艺人 | 年份 | 流派 | 我的评分 | MB |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['title']} | {r['artist'] or ''} | {r['year'] or ''} | "
                     f"{'/'.join(r['genres'][:2])} | {r['stars'] or ''} | {r['mb_score'] or ''} |")
    text = "\n".join(lines)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已写到 {args.out}")
    else:
        print(text)
    return 0


def cmd_restore(args, conn):
    """从 delete_album 的 JSON 备份还原一张专辑。"""
    path = Path(args.backup)
    if not path.exists():
        out({"error": "backup_not_found", "path": str(path)}, args.json,
            f"备份文件不存在：{path}")
        return 2
    try:
        aid = store.restore_album(conn, path)
    except Exception as e:  # 备份损坏/表结构不符：给出可读错误而不是 traceback
        out({"error": "restore_failed", "detail": f"{type(e).__name__}: {e}"}, args.json,
            f"还原失败：{type(e).__name__}: {e}")
        return 2
    res = {"restored_album_id": aid, "backup": str(path)}
    out(res, args.json, f"✓ 已从 {path.name} 还原，专辑 id={aid}")
    return 0


def cmd_reset_index(args, conn):
    """按 review 全量重建 FTS 索引（修复索引漂移 / 旁路写入后的自愈入口）。"""
    n = store.reset_index(conn)
    out({"ok": True, "indexed": n}, args.json, f"✓ 已重建 review_fts，共 {n} 条")
    return 0


def cmd_fts_status(args, conn):
    st = store.fts_status(conn)
    human = (f"review {st['reviews']} 条 · 已索引 {st['indexed']} 条 · "
             f"缺行 {st['missing']} · 孤儿 {st['orphan']} → "
             f"{'一致' if st['ok'] else '不一致（可执行 reset-index）'}")
    out(st, args.json, human)
    return 0 if st["ok"] else 1


# ---------------------------------------------------------------- 入口

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="albumdb", description="个人专辑库（agent 专用）")
    p.add_argument("--db", help="数据库路径")
    p.add_argument("--json", action="store_true", help="结构化输出，供 agent 消费")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(func=fn)
        return sp

    s = add("mb-search", cmd_mb_search, "在 MusicBrainz 搜专辑（只查不写）")
    s.add_argument("query")
    s.add_argument("--artist")
    s.add_argument("--limit", type=int, default=6)

    s = add("add", cmd_add, "把专辑落库（抓 MusicBrainz）")
    s.add_argument("title", nargs="?")
    s.add_argument("--artist")
    s.add_argument("--rgid", help="直接用 MusicBrainz release-group id")
    s.add_argument("--max-releases", type=int, default=4, help="抓几个版本明细（越少越快）")

    s = add("review", cmd_review, "记录一条评价")
    s.add_argument("--album", type=int)
    s.add_argument("--title")
    s.add_argument("--artist")
    s.add_argument("--stars", type=float, help="0-5，0.5 步长")
    s.add_argument("--body", required=True)
    s.add_argument("--when", help="评价时间，默认现在")
    s.add_argument("--dim", action="append", help="维度，如 production:2 或 coherence:-1")
    s.add_argument("--mood")
    s.add_argument("--scene")
    s.add_argument("--sentiment", type=float)
    s.add_argument("--relisten", action="store_true", default=None)
    s.add_argument("--no-relisten", dest="relisten", action="store_false")
    s.add_argument("--highlight")
    s.add_argument("--complaint")
    s.add_argument("--confidence", type=float)
    s.add_argument("--supersede", action="store_true", help="改口：串到旧评价后面")
    s.add_argument("--auto-add", action="store_true", help="库里没有就先抓")

    s = add("query", cmd_query, "按条件查专辑")
    s.add_argument("--text")
    s.add_argument("--genre")
    s.add_argument("--artist")
    s.add_argument("--year-from", type=int)
    s.add_argument("--year-to", type=int)
    s.add_argument("--country")
    s.add_argument("--language")
    s.add_argument("--ptype", help="Album/EP/Single/Broadcast")
    s.add_argument("--secondary", help="Live/Compilation/Soundtrack/Remix")
    s.add_argument("--star-min", type=float)
    s.add_argument("--star-max", type=float)
    s.add_argument("--mb-min", type=float)
    s.add_argument("--mb-max", type=float)
    s.add_argument("--since")
    s.add_argument("--until")
    s.add_argument("--has-review", dest="has_review", action="store_true", default=None)
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--order", default="recent",
                   choices=["recent", "rating", "year", "title", "mb"])

    s = add("reviews", cmd_reviews, "按条件查评价原文")
    s.add_argument("--text")
    s.add_argument("--genre")
    s.add_argument("--star-min", type=float)
    s.add_argument("--star-max", type=float)
    s.add_argument("--dim")
    s.add_argument("--polarity", type=int)
    s.add_argument("--since")
    s.add_argument("--until")
    s.add_argument("--relisten", action="store_true", default=None)
    s.add_argument("--album", type=int)
    s.add_argument("--limit", type=int, default=20)

    s = add("show", cmd_show, "看一张专辑的完整档案")
    s.add_argument("album", type=int)

    add("stats", cmd_stats, "库的整体统计")
    s = add("export", cmd_export, "导出 Markdown")
    s.add_argument("--out")

    s = add("restore", cmd_restore, "从 data/deleted/ 的 JSON 备份还原专辑")
    s.add_argument("backup", help="delete_album 生成的备份 JSON 路径")

    add("reset-index", cmd_reset_index, "重建评价全文索引 review_fts")
    add("fts-status", cmd_fts_status, "检查 review_fts 与 review 是否一致")
    return p


def main(argv=None) -> int:
    setup_logging()
    args = build_parser().parse_args(argv)
    conn = store.connect(args.db)
    try:
        return args.func(args, conn) or 0
    except MBError as e:
        print(f"MusicBrainz 出错：{e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
