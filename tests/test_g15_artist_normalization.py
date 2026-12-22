"""Phase 4 / G15 回归：跨 provider 多艺人归一。

事故背景（架构审计）：MB 用 joinphrase（"A & B"）、Spotify 用 ", "（"A, B"）、
Discogs 用 " / "——聚簇键 fold(artist) 无法合并，同一实体被拆成多簇，
多源一致性加分（0.20）实际丢失，直接削弱置信度模型的核心假设。
"""
from src.music.providers import Candidate
from src.music.resolver import _artist_key, _merge


def _cand(title, artist, source_id):
    return Candidate(
        source="fake", external_id=source_id, title=title, artist=artist,
        type="Album", year=2000,
    )


def test_artist_key_normalizes_separators():
    assert _artist_key("A & B") == _artist_key("A, B")
    assert _artist_key("A / B") == _artist_key("A & B")
    assert _artist_key("A feat. B") == _artist_key("A, B")
    assert _artist_key("A") != _artist_key("A, B")


def test_merge_unifies_multi_artist_formats():
    """MB 的 "A & B" 与 Spotify 的 "A, B" 必须聚成一簇 → 多源一致性生效。"""
    rows = [
        (_cand("Lux", "Rosalía & Chen", "mb-1"), "musicbrainz"),
        (_cand("Lux", "Rosalía, Chen", "sp-1"), "spotify"),
    ]
    clusters = _merge(rows)
    assert len(clusters) == 1, f"多艺人格式差异导致同实体拆簇: {len(clusters)} 簇"
    cl = clusters[0]
    src_names = {s.get("source") if isinstance(s, dict) else s for s in cl["sources"]}
    assert len(src_names) == 2, f"簇内来源数 {len(src_names)}，多源加分失效"


def test_merge_does_not_merge_different_artists():
    """归一只影响连接符，不同艺人绝不合并（同名不同艺人防线不许退化）。"""
    rows = [
        (_cand("Lux", "Rosalía", "mb-1"), "musicbrainz"),
        (_cand("Lux", "另一乐队", "sp-1"), "spotify"),
    ]
    clusters = _merge(rows)
    assert len(clusters) == 2
