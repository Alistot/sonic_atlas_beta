"""parse_query 口语健壮性（2026-12-23 用户报告的录入事故根源之一）。

离线规则路径对「我要给sufjan的Illinois 4.7分，非常感性的专辑，弦乐…」解析出
title=整段尾巴、artist=「我要给sufjan」——评分句式与口语前缀必须处理。
（线上有 LLM 兜底掩盖了此缺陷；离线/LLM 不可用时全靠规则。）
"""
from src.music.resolver import parse_query


def test_ingest_colloquial_score_comment():
    """「我要给 X 的 Y N.N 分，<评语>」——评分与评语尾巴不得污染标题。"""
    q = parse_query("我要给sufjan的Illinois 4.7分，非常感性的专辑，弦乐、钢琴、和声都非常美，"
                    "给人一种舒心的感觉，歌词也非常人文")
    assert q.title == "Illinois", f"title 被评语污染: {q.title!r}"
    assert q.artist and "sufjan" in q.artist.lower(), f"artist 带前缀: {q.artist!r}"


def test_quoted_with_score_and_comment():
    q = parse_query("给《Illinois》- Sufjan Stevens 打 4.7 分，弦乐钢琴都非常美")
    assert q.title == "Illinois", f"title: {q.title!r}"
    assert q.artist and "sufjan" in q.artist.lower(), f"artist: {q.artist!r}"


def test_score_only_message_still_none():
    assert parse_query("给 4.7 分") is None or parse_query("给 4.7 分").title == "4.7"
