"""星级解析、维度抽取、标题线索 —— 全部是确定性纯函数，必须逐个钉住。"""
import pytest

from src.knowledge_base.extraction.signals import (clause_polarity, extract_dims,
                                                   extract_relisten, parse_stars)
from src.knowledge_base.extraction.review_extractor import guess_title_hints
from src.knowledge_base.models.review import ReviewDraft


@pytest.mark.parametrize("text,expected", [
    ("4.5星", 4.5), ("五星", 5.0), ("四星半", 4.5), ("给 8 分", 4.0),
    ("8.5/10", 4.3), ("9分/10", 4.5), ("3 分", 3.0), ("满分", 5.0),
    ("3.8/5分", 3.8), ("我给 3.78/5", 3.8), ("4.26 星", 4.3),
    ("这张一般", None), ("听了 Nevermind，9分吧", 4.5),
])
def test_parse_stars(text, expected):
    got, _ = parse_stars(text)
    assert got == expected, f"{text} -> {got}, want {expected}"


def test_parse_stars_never_exceeds_scale():
    for t in ["11分", "10星", "100分"]:
        v, _ = parse_stars(t)
        assert v is None or 0 <= v <= 5, f"{t} -> {v}"


def test_stars_snap_to_tenth():
    """0.5 步长会把 3.8 截成 4.0，等于改写用户判断；现在必须保到 0.1。"""
    assert ReviewDraft(body="x", stars=4.26).stars == 4.3
    assert ReviewDraft(body="x", stars=3.8).stars == 3.8
    assert ReviewDraft(body="x", stars=4.24).stars == 4.2
    assert ReviewDraft(body="x", stars=4.96).stars == 5.0


def test_dims_polarity():
    d = extract_dims("鼓太顶了，但后半张有点重复，听着疲")
    assert d.get("production", 0) > 0
    assert d.get("coherence", 0) < 0


def test_dim_values_clamped():
    d = ReviewDraft(body="x", dims={"production": 9, "lyrics": -9})
    assert d.dims == {"production": 2, "lyrics": -2}


def test_clause_polarity_negation():
    assert clause_polarity("鼓很爽") > 0
    assert clause_polarity("混音很糊") < 0


def test_relisten():
    assert extract_relisten("愿意再听，但不会常听") is True
    assert extract_relisten("听一次就够了") is False
    assert extract_relisten("还行") is None


def test_title_hints_latin_and_chinese():
    assert "Nevermind" in guess_title_hints("听了 Nevermind 9分吧，鼓很顶")
    hints = guess_title_hints("听了范特西，4.5星，编曲很聪明")
    assert any("范特西" in h for h in hints), hints


def test_title_hints_quoted():
    assert "Kid A" in guess_title_hints("讲讲《Kid A》这张")
