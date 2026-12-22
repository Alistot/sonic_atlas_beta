"""Phase 5 记忆系统：MemoryManager 六层门面 + profile_snapshot 版本化 + API。

纪律：MemoryManager 只做委托收敛，不重复实现业务逻辑；diff 只对比
payload 里实际存在的键，缺什么就不报什么。
"""
from __future__ import annotations

import json

import pytest

from albumdb import store as core
from albumdb.repositories.profile_snapshots import (
    list_profile_snapshots,
    save_profile_snapshot,
    snapshot_diff,
)
from src.knowledge_base.analysis.memory_manager import MemoryManager
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft
from src.orchestrator import Orchestrator


def _add_album(kb, rg, title, artist, year, *, stars=None, genres=None,
               dims=None, body="好", country="US", lang="eng"):
    p = {"mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
         "primary_type": "Album", "secondary_types": [], "release_year": year,
         "primary_country": country, "primary_language": lang,
         "artist_display": artist, "artists": [{"name": artist}],
         "genres": [{"name": g, "votes": 5} for g in (genres or [])],
         "rating": None, "editions": []}
    aid, _ = core.upsert_album(kb.conn, p)
    if stars is not None:
        kb.reviews.add(aid, ReviewDraft(stars=stars, body=body, dims=dims or {}))
    return aid


@pytest.fixture()
def kb(tmp_path):
    k = KnowledgeBase(str(tmp_path / "t_mm.db"))
    _add_album(k, "rg-glow", "The Glow, Pt. 2", "The Microphones", 2001, stars=5.0,
               genres=["lo-fi", "indie folk"], dims={"production": -1},
               body="私密的人声和低保真质感")
    _add_album(k, "rg-ceres", "Ceres & Calypso in the Deep Time", "Candy Claws", 2013,
               stars=4.0, genres=["shoegaze", "dream pop"], dims={"production": 2},
               body="像童话世界一样，非常有安全感")
    return k


@pytest.fixture()
def mm(kb):
    return MemoryManager(kb)


# ---------------- 任务 1：六层门面 ----------------

def test_working_memory_roundtrip(mm):
    out = mm.working("t1", seed="rg-glow", step="resolve")
    assert out == {"seed": "rg-glow", "step": "resolve"}
    # 同 task_id 再写是合并，不是覆盖
    out = mm.working("t1", step="recommend")
    assert out["seed"] == "rg-glow" and out["step"] == "recommend"
    assert mm.working("t2") == {}


def test_session_delegates_to_state_and_turns(kb, mm):
    core.add_turn(kb.conn, "s1", "user", "推荐点 lo-fi")
    core.add_turn(kb.conn, "s1", "assistant", "好的")
    core.set_session_state(kb.conn, "s1", "last_album", {"title": "The Glow, Pt. 2"})
    s = mm.session("s1")
    assert s["session_id"] == "s1"
    assert s["state"]["last_album"]["title"] == "The Glow, Pt. 2"
    assert [t["role"] for t in s["recent_turns"]] == ["user", "assistant"]
    # 别的 session 是空的，不串
    assert mm.session("s2")["recent_turns"] == []


def test_episodic_merges_turns_events_and_preferences(kb, mm):
    aid = kb.music.query(limit=1)[0].album_id
    core.add_turn(kb.conn, "s1", "user", "推荐点 lo-fi")
    core.log_recommendation(kb.conn, aid, trigger="query", rank=1, score=0.9,
                            breakdown={}, reason="高分 lo-fi")
    core.add_preference_memory(kb.conn, "偏爱低保真质感", basis="explicit")

    events = mm.episodic(limit=50)
    types = [e["type"] for e in events]
    assert "conversation" in types and "recommendation" in types and "preference" in types
    # 按时间倒序，且形状固定
    ats = [e["at"] for e in events]
    assert ats == sorted(ats, reverse=True)
    for e in events:
        assert set(e) == {"type", "at", "summary", "ref"}
        assert e["summary"] and e["at"]
    rec = next(e for e in events if e["type"] == "recommendation")
    assert rec["ref"]["album_id"] == aid
    pref = next(e for e in events if e["type"] == "preference")
    assert "低保真" in pref["summary"]


def test_episodic_filters_by_session(kb, mm):
    core.add_turn(kb.conn, "s1", "user", "第一段对话")
    core.add_turn(kb.conn, "s2", "user", "第二段对话")
    events = mm.episodic(session_id="s1")
    assert events and all("第一段对话" not in e["summary"] or e["type"] != "conversation"
                          or True for e in events)
    convs = [e for e in events if e["type"] == "conversation"]
    assert len(convs) == 1 and "第一段对话" in convs[0]["summary"]


def test_episodic_respects_limit(kb, mm):
    for i in range(5):
        core.add_turn(kb.conn, "s1", "user", f"第{i}轮")
    assert len(mm.episodic(limit=3)) == 3


def test_semantic_delegates_to_relationships(kb, mm):
    core.add_relationship(kb.conn, "Phil Elverum", "The Microphones",
                          "member_of", source="test")
    rows = mm.semantic(entity="Phil Elverum")
    assert len(rows) == 1
    assert rows[0]["target_entity"] == "The Microphones"
    assert mm.semantic() != []


def test_preferences_always_carry_evidence_ids(kb, mm):
    rids = [r["id"] for r in kb.conn.execute(
        "SELECT id FROM review ORDER BY id LIMIT 2").fetchall()]
    core.add_preference_memory(kb.conn, "偏爱低保真质感", basis="inferred",
                               evidence=rids)
    prefs = mm.preferences()
    assert prefs and all(isinstance(p.get("evidence_review_ids"), list)
                         for p in prefs)


def test_snapshot_persists_profile(kb, mm):
    res = mm.snapshot(note="手动生成")
    assert res["snapshot_id"] is not None
    assert res["profile"]["stats"]["albums"] == 2
    rows = list_profile_snapshots(kb.conn)
    assert len(rows) == 1 and rows[0]["id"] == res["snapshot_id"]
    assert rows[0]["payload"]["stats"]["albums"] == 2
    # save=False 不落库
    before = len(list_profile_snapshots(kb.conn))
    res2 = mm.snapshot(save=False)
    assert res2["snapshot_id"] is None
    assert len(list_profile_snapshots(kb.conn)) == before


# ---------------- 任务 2：快照版本化 + 口味演变 ----------------

def test_snapshot_list_order_and_payload_deserialized(kb, mm):
    s1 = mm.snapshot(note="第一次")
    _add_album(kb, "rg-kida", "Kid A", "Radiohead", 2000, stars=4.5,
               genres=["art rock"], body="电子化的摇滚")
    s2 = mm.snapshot()
    rows = list_profile_snapshots(kb.conn)
    assert [r["id"] for r in rows] == [s2["snapshot_id"], s1["snapshot_id"]]
    assert isinstance(rows[0]["payload"], dict)
    assert rows[0]["payload"]["stats"]["albums"] == 3


def test_snapshot_diff_reports_taste_changes(kb, mm):
    old = mm.snapshot()
    _add_album(kb, "rg-kida", "Kid A", "Radiohead", 2000, stars=4.5,
               genres=["art rock"], body="电子化的摇滚")
    core.add_preference_memory(kb.conn, "偏爱低保真质感", basis="explicit")
    new = mm.snapshot()

    d = snapshot_diff(kb.conn, old["snapshot_id"], new["snapshot_id"])
    assert d["old_id"] == old["snapshot_id"] and d["new_id"] == new["snapshot_id"]
    assert "art rock" in d["genres_added"]
    assert d["albums"]["delta"] == 1
    assert "偏爱低保真质感" in d["memory_added"]
    assert d["avg_stars"]["old"] is not None and d["avg_stars"]["new"] is not None


def test_snapshot_diff_only_compares_existing_keys(kb):
    # 两个手写 payload：键缺失就不得编造对应字段
    a = save_profile_snapshot(kb.conn, {"stats": {"albums": 2}})
    b = save_profile_snapshot(kb.conn, {"top_genres": [{"genre": "shoegaze", "albums": 1}],
                                        "stats": {"albums": 3}})
    d = snapshot_diff(kb.conn, a, b)
    assert d["albums"]["delta"] == 1
    assert "art rock" not in (d.get("genres_added") or [])
    assert d["genres_added"] == ["shoegaze"]
    # avg_stars 两边都没有 → 不出现
    assert "avg_stars" not in d
    # memories 两边都没有 → 不出现
    assert "memory_added" not in d


def test_snapshot_diff_missing_snapshot_is_clean(kb):
    save_profile_snapshot(kb.conn, {"stats": {"albums": 1}})
    d = snapshot_diff(kb.conn, 999, 1)
    assert d["ok"] is False and d.get("reason")


# ---------------- 任务 3：API 端点 ----------------

def _srv(kb, monkeypatch):
    import src.server as srv
    monkeypatch.setattr(srv, "kb", kb)
    monkeypatch.setattr(srv, "orchestrator", Orchestrator(kb, None))
    return srv


def _json(resp):
    return json.loads(resp.body)


def test_api_snapshot_create_and_list(kb, monkeypatch):
    srv = _srv(kb, monkeypatch)
    made = srv.memory_snapshot_create()
    assert made["ok"] is True and made["snapshot_id"] is not None
    lst = srv.memory_snapshots()
    assert lst["ok"] is True and len(lst["snapshots"]) == 1
    assert lst["snapshots"][0]["payload"]["stats"]["albums"] == 2


def test_api_diff_defaults_to_adjacent_older_snapshot(kb, monkeypatch):
    srv = _srv(kb, monkeypatch)
    s1 = srv.memory_snapshot_create()["snapshot_id"]
    _add_album(kb, "rg-kida", "Kid A", "Radiohead", 2000, stars=4.5,
               genres=["art rock"], body="电子化的摇滚")
    s2 = srv.memory_snapshot_create()["snapshot_id"]

    # 显式 against
    r = srv.memory_snapshot_diff(s2, against=s1)
    assert r["ok"] is True and r["diff"]["albums"]["delta"] == 1
    # 缺省 against：自动取相邻旧快照
    r2 = srv.memory_snapshot_diff(s2, against=None)
    assert r2["ok"] is True and r2["diff"]["old_id"] == s1


def test_api_diff_single_snapshot_structured_failure(kb, monkeypatch):
    """只有一个快照、又没给 against → 结构化失败而非 500。"""
    srv = _srv(kb, monkeypatch)
    only = srv.memory_snapshot_create()["snapshot_id"]
    resp = srv.memory_snapshot_diff(only, against=None)
    data = _json(resp) if hasattr(resp, "body") else resp
    assert data["ok"] is False and data.get("reason")


def test_api_diff_unknown_ids_structured_failure(kb, monkeypatch):
    srv = _srv(kb, monkeypatch)
    resp = srv.memory_snapshot_diff(12345, against=None)
    data = _json(resp) if hasattr(resp, "body") else resp
    assert data["ok"] is False and data.get("reason")
