"""Resolver 流水线、录入统一入口、手动建档、单次路由与基准集。"""
import pytest

from albumdb import store as core
from src.agent import identity
from src.agent.ingest_agent import IngestAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.music.benchmark import run as run_benchmark
from conftest import FakeProvider, cand


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "t11.db"))


def test_benchmark_offline_all_pass():
    results = run_benchmark(live=False)
    bad = [r for r in results if not r["ok"]]
    assert not bad, f"基准集离线用例失败：{bad}"
    assert len(results) >= 10


def test_verify_candidate_true_false_and_unavailable(kb, fake_catalog):
    fake_catalog(FakeProvider("musicbrainz", [
        cand("musicbrainz", "mb-real", "Real Album", "Artist A", 2020, genres=["art pop"]),
    ]))
    from src.music.resolver import MusicResolver
    r = MusicResolver(kb)
    ok = r.verify_candidate("Real Album", "Artist A", 2020)
    assert ok["verified"] is True and ok["checked"] is True
    fake = r.verify_candidate("Made Up Album", "Nobody", 2020)
    assert fake["verified"] is False


def test_verify_candidate_reports_unavailable_not_false(kb, monkeypatch):
    from src.music.resolver import MusicResolver

    class Boom:
        name = "musicbrainz"

        def available(self):
            return True

        def search(self, *a, **k):
            raise RuntimeError("network down")

    r = MusicResolver(kb, providers=[Boom()])
    got = r.verify_candidate("Real Album", "Artist A")
    assert got["verified"] is None and got["reason"] == "providers_unavailable"


def test_ingest_uses_resolver_and_confirms_ambiguous(kb, fake_catalog):
    fake_catalog(FakeProvider("itunes", [
        cand("itunes", "it-lux-1", "Lux", "Disappears", 2013, genres=["post-rock"]),
        cand("itunes", "it-lux-2", "LUX", "Rosalía", 2025, genres=["西语前卫流行"]),
    ]))
    r = IngestAgent(kb, None).run("给《Lux》打 4 分", {}, None, {})
    assert r.data.get("pending", {}).get("kind") == "resolver_pick"
    assert len(r.data["pending"]["candidates"]) >= 2
    assert kb.conn.execute("SELECT COUNT(*) FROM album").fetchone()[0] == 0, \
        "不确定时绝不能自动写入错误实体"
    # 用户回序号 → 走 resolver_choice 落库
    r2 = IngestAgent(kb, None).run("2", {}, r.data["pending"], {})
    row = kb.conn.execute("SELECT title, artist_display, origin FROM album").fetchone()
    assert row is not None and row["artist_display"] == "Rosalía"
    assert r2.data.get("album_id")


def test_ingest_local_album_without_mb_links_external_id(kb, fake_catalog):
    fake_catalog(FakeProvider("itunes", [
        cand("itunes", "it-local", "Local Debut", "Local Artist", 2024, genres=["indie folk"]),
    ]))
    r = IngestAgent(kb, None).run("给《Local Debut》打 4.2 分", {}, None, {})
    assert r.data.get("album_id")
    row = kb.conn.execute("SELECT id, title, artist_display, origin FROM album").fetchone()
    assert row["title"] == "Local Debut" and row["origin"] == "resolver"
    ext = core.external_ids(kb.conn, row["id"])
    assert any(e["source"] == "itunes" and e["external_id"] == "it-local" for e in ext)
    eff = kb.reviews.effective(row["id"])
    assert eff is not None and eff["rating"] == 4.2


def test_ingest_partial_match_asks_confirmation_not_write(kb, fake_catalog):
    fake_catalog(FakeProvider("itunes", [
        cand("itunes", "it-kida", "Kid A", "Radiohead", None, genres=["art rock"]),
    ]))
    r = IngestAgent(kb, None).run("给《Kid A》打 4 分", {}, None, {})
    assert r.data.get("pending", {}).get("kind") == "resolver_pick"
    assert "确认" in r.text or "序号" in r.text
    assert kb.conn.execute("SELECT COUNT(*) FROM album").fetchone()[0] == 0


def test_manual_album_create_and_review(kb, no_catalog):
    r = IngestAgent(kb, None).run("手动建档《Mystery Tape》- Unknown Artist 4.0 分", {}, None, {})
    assert r.data.get("album_id")
    row = kb.conn.execute("SELECT id, title, artist_display FROM album").fetchone()
    assert row["title"] == "Mystery Tape" and row["artist_display"] == "Unknown Artist"
    eff = kb.reviews.effective(row["id"])
    assert eff is not None and eff["rating"] == 4.0


def test_manual_album_requires_title_and_artist(kb, no_catalog):
    r = IngestAgent(kb, None).run("手动建档", {}, None, {})
    assert "标题" in r.text and "艺人" in r.text
    assert kb.conn.execute("SELECT COUNT(*) FROM album").fetchone()[0] == 0


def test_not_found_with_score_offers_manual_not_claims_nonexistent(kb, no_catalog):
    r = IngestAgent(kb, None).run("给《Some Tiny Release》打 3.8 分", {}, None, {})
    assert "搜不到不等于不存在" in r.text
    assert r.data.get("pending", {}).get("kind") == "manual_album"


def test_orchestrator_routes_once_and_persists_turns(kb):
    from src.orchestrator import Orchestrator

    calls = []

    def fake_route(text, llm=None):
        calls.append(text)
        return {"intent": "smalltalk", "confidence": 1.0, "album_hint": "",
                "artist_hint": "", "query": text}

    orch = Orchestrator(kb, None, route_fn=fake_route)
    pre = fake_route("hi")
    calls.clear()
    orch.dispatch("hi", "s1", routed=pre)
    assert calls == [], "传入 routed 时 dispatch 不能再路由一次"
    turns = core.recent_turns(kb.conn, "s1", limit=10)
    assert len(turns) == 2 and turns[0]["role"] == "user" and turns[1]["role"] == "assistant"
    # 不传 routed 时才调用路由
    orch.dispatch("hi again", "s1")
    assert len(calls) == 1


def test_orchestrator_resolver_pick_feeds_choice(kb, no_catalog):
    from src.orchestrator import Orchestrator
    cand_dict = {"title": "LUX", "artist": "Rosalía", "year": 2025, "type": "Album",
                 "genres": ["西语前卫流行"], "sources": [{"source": "itunes",
                                                          "external_id": "it-lux"}],
                 "confidence": 0.9}
    orch = Orchestrator(kb, None)
    orch.sessions["s"] = {"pending": {"kind": "resolver_pick", "candidates": [cand_dict],
                                       "intent": "ingest"},
                          "history": [], "recent": []}
    res = orch.dispatch("1", "s", routed={"intent": "ingest", "confidence": 0.9,
                                          "album_hint": "", "artist_hint": "", "query": "1"})
    assert res["routed"].get("resolver_choice") == cand_dict
    row = kb.conn.execute("SELECT title, artist_display FROM album").fetchone()
    assert row is not None and row["title"] == "LUX"
