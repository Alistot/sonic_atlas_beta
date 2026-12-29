"""Phase 4 / G16 回归：身份识别结果落盘（identity_resolution 表）。

审计发现：resolve 的 candidates/rejected/sources_queried 只存在于返回
dict，事后无法审计"一次识别当时查了哪些源、看到了哪些候选"。
落盘后每个 not_found / multiple_matches 都可回溯。
"""
import pytest

from albumdb import store as core
from src.agent import identity


@pytest.fixture()
def kb(tmp_path):
    from src.knowledge_base.knowledge_base import KnowledgeBase
    return KnowledgeBase(str(tmp_path / "g16.db"))


def test_not_found_resolution_is_recorded(kb):
    seed = identity.resolve(kb, None, "聊聊《根本不存在的专辑 XYZ》", {}, {})
    assert seed["status"] == "not_found"
    rows = kb.conn.execute(
        "SELECT * FROM identity_resolution ORDER BY id DESC LIMIT 1").fetchall()
    assert rows, "not_found 识别未落盘"
    d = dict(rows[0])
    assert d["status"] == "not_found"
    assert "XYZ" in (d["user_input"] or "")


def test_multiple_matches_records_candidates(kb, monkeypatch):
    class FakeCand:
        def __init__(self, title, artist):
            self.title, self.artist = title, artist
            self.year = 2000
            self.entity_type = "Album"
            self.sources = [{"source": "fake", "external_id": f"{title}-{artist}"}]
            self.raw_score = 0.8
        def to_dict(self):
            return {"title": self.title, "artist": self.artist}

    class FakeProvider:
        name = "fake"
        def search(self, q):
            return [FakeCand("Lux", "A"), FakeCand("Lux", "B")]
        def album(self, cand):
            return None

    class FakeResolver:
        def __init__(self, *a, **k):
            pass
        def resolve(self, q, *, include_rejected=True, context_text=""):
            return {"status": "multiple_matches", "chosen": None,
                    "candidates": [FakeCand("Lux", "A").to_dict(),
                                   FakeCand("Lux", "B").to_dict()],
                    "sources_queried": ["fake"], "providers_failed": [],
                    "query": {"raw": "Lux"}}
    monkeypatch.setattr(identity, "MusicResolver", FakeResolver)

    seed = identity.resolve(kb, None, "聊聊 Lux", {}, {})
    assert seed["status"] == "multiple_matches"
    d = dict(kb.conn.execute(
        "SELECT * FROM identity_resolution ORDER BY id DESC LIMIT 1").fetchone())
    assert d["status"] == "multiple_matches"
    cands = __import__("json").loads(d["candidates"])
    assert len(cands) == 2
    assert d["source_ids"] and "fake" in d["source_ids"]


def test_matched_resolution_recorded_with_confidence(kb):
    from tests.test_g17_identity_fallback import make_album
    make_album(kb, "rg-kida", "Kid A", "Radiohead")
    seed = identity.resolve(kb, None, "聊聊 Radiohead 的 Kid A", {}, {})
    assert seed["status"] == "matched"
    d = dict(kb.conn.execute(
        "SELECT * FROM identity_resolution ORDER BY id DESC LIMIT 1").fetchone())
    assert d["status"] == "matched"
    assert (d["confidence"] or 0) > 0
