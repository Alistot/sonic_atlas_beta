"""Phase 2d 回归：routed/pending/seed 的 Pydantic 协议（G8）。

拼错 key / 枚举值必须在边界校验处留痕，而不是行为静默异常。
"""
import logging

import pytest
from pydantic import ValidationError

from src.core.schemas import (
    IdentitySeed,
    PendingState,
    RoutedIntent,
    validate_logged,
)


def test_routed_intent_accepts_all_seven_and_rejects_unknown():
    for intent in ("ingest", "album_chat", "artist_chat", "library_query",
                   "recommend", "correct", "smalltalk"):
        r = RoutedIntent.model_validate({"intent": intent, "confidence": 0.8})
        assert r.intent == intent
    with pytest.raises(ValidationError):
        RoutedIntent.model_validate({"intent": "sing_a_song"})


def test_routed_intent_allows_legacy_extras():
    """存量槽位（refine/compare/resolver_choice）必须原样通过。"""
    r = RoutedIntent.model_validate({
        "intent": "ingest", "confidence": 0.9, "album_hint": "《LUX》",
        "resolver_choice": {"title": "LUX"}, "refine": True,
    })
    assert r.resolver_choice == {"title": "LUX"}
    assert r.refine is True


def test_pending_state_kinds():
    for kind in ("resolver_pick", "album_pick", "manual_album",
                 "confirm_delete", "need_title"):
        p = PendingState.model_validate({"kind": kind})
        assert p.kind == kind
    with pytest.raises(ValidationError):
        PendingState.model_validate({"kind": "mystery_pick"})


def test_identity_seed_statuses():
    for status in ("matched", "partial_match", "multiple_matches", "not_found"):
        s = IdentitySeed.model_validate({"status": status})
        assert s.status == status
    with pytest.raises(ValidationError):
        IdentitySeed.model_validate({"status": "probably"})


def test_validate_logged_returns_none_and_logs(caplog):
    bad = {"kind": "totally_wrong"}
    with caplog.at_level(logging.ERROR):
        out = validate_logged(PendingState, bad, where="test")
    assert out is None
    assert any("任务 schema 校验失败" in r.message for r in caplog.records)


def test_validate_logged_passes_valid_data(caplog):
    out = validate_logged(RoutedIntent, {"intent": "correct", "confidence": 0.95}, where="test")
    assert out is not None and out.intent == "correct"
