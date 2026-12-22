"""架构加固回归：线程本地连接、FTS 自愈、反馈落库、CLI 恢复/索引入口、遗留抽象清理。"""
import json
import threading
from pathlib import Path

from albumdb import cli
from albumdb import store as core
from albumdb.logging_setup import setup_logging
from src.agent import tools
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.knowledge_base.models.review import ReviewDraft
from src.knowledge_base.retrieval.review_search import search_reviews

ROOT = Path(__file__).resolve().parents[1]


def payload(rg="rg-h1", title="Hardening Album", artist="Test Artist"):
    return {
        "mb_rg_id": rg, "title": title, "title_norm": core.norm_title(title),
        "primary_type": "Album", "secondary_types": [], "first_release_date": "1999-05-01",
        "date_precision": 0, "release_year": 1999, "primary_country": "GB",
        "country_source": "artist", "artist_country": "GB", "countries": ["GB"],
        "primary_language": "eng", "language_confidence": "high", "disambiguation": None,
        "artist_display": artist, "artists": [{"mb_artist_id": "ar-1", "name": artist}],
        "genres": [{"name": "shoegaze", "votes": 10}],
        "rating": {"source": "mb", "score": 4.2, "scale_max": 5.0, "votes_count": 30},
        "editions": [], "metadata_completeness": 100, "payload_hash": "abc",
        "fetched_at": "2026-01-01T00:00:00",
    }


def test_conn_is_thread_local_and_writes_visible_across_threads(tmp_path):
    kb = KnowledgeBase(str(tmp_path / "threads.db"))
    aid, _ = core.upsert_album(kb.conn, payload())
    main_conn = kb.conn

    seen: list[int] = []

    def worker():
        seen.append(id(kb.conn))
        kb.reviews.add(aid, ReviewDraft(stars=4.0, body="线程里写入的评价"))

    t = threading.Thread(target=worker)
    t.start()
    t.join()

    assert seen and seen[0] != id(main_conn), "子线程必须拿到独立连接，不能复用主线程连接"
    assert kb.conn is main_conn
    eff = kb.reviews.effective(aid)
    assert eff is not None and eff["rating"] == 4.0
    assert core.review_count(kb.conn, aid) == 1
    kb.close()


def test_fts_drift_is_detected_and_healed_on_next_init(tmp_path):
    db_path = str(tmp_path / "fts.db")
    kb = KnowledgeBase(db_path)
    aid, _ = core.upsert_album(kb.conn, payload(title="Healing Album"))
    rid, _ = kb.reviews.add(aid, ReviewDraft(stars=5.0, body="索引自愈测试原文"))
    kb.conn.execute("DELETE FROM review_fts WHERE rowid=?", (rid,))
    kb.conn.commit()
    st = core.fts_status(kb.conn)
    assert st["ok"] is False and st["missing"] == 1
    kb.close()

    # 新连接初始化时自动重建（等价于进程重启）
    kb2 = KnowledgeBase(db_path)
    st2 = core.fts_status(kb2.conn)
    assert st2["ok"] is True and st2["missing"] == 0 and st2["orphan"] == 0
    rows = search_reviews(kb2.conn, "索引自愈")
    assert rows and rows[0]["review_id"] == rid
    kb2.close()


def test_reset_index_rebuilds_and_reports_status(tmp_path):
    kb = KnowledgeBase(str(tmp_path / "reset.db"))
    aid, _ = core.upsert_album(kb.conn, payload())
    kb.reviews.add(aid, ReviewDraft(stars=4.0, body="重建索引测试"))
    kb.conn.execute("DELETE FROM review_fts")
    kb.conn.commit()
    assert core.fts_status(kb.conn)["ok"] is False
    n = core.reset_index(kb.conn)
    assert n == 1 and core.fts_status(kb.conn)["ok"] is True
    kb.close()


def test_record_feedback_updates_rec_event_and_album_stats(tmp_path):
    kb = KnowledgeBase(str(tmp_path / "fb.db"))
    aid, _ = core.upsert_album(kb.conn, payload())
    eid = kb.log_recommendation(aid, trigger="recommend", rank=1, score=0.7,
                                breakdown={"x": 0.7}, reason="测试", mb_rg_id="rg-h1")
    assert eid > 0
    updated = core.record_feedback(kb.conn, aid, None, "accepted", "很准")
    assert updated is True
    ev = kb.conn.execute("SELECT user_action, feedback_note FROM rec_event WHERE id=?",
                         (eid,)).fetchone()
    assert ev["user_action"] == "accepted" and ev["feedback_note"] == "很准"
    st = core.album_stats_row(kb.conn, aid)
    assert st["accept_count"] == 1 and st["reject_count"] == 0
    kb.close()


def test_cli_fts_status_reset_index_and_restore(tmp_path, capsys):
    db_path = str(tmp_path / "cli.db")
    backup_dir = tmp_path / "deleted"
    kb = KnowledgeBase(db_path)
    aid, _ = core.upsert_album(kb.conn, payload(title="CLI Album"))
    kb.reviews.add(aid, ReviewDraft(stars=3.5, body="CLI 恢复测试"))
    kb.conn.execute("DELETE FROM review_fts")
    kb.conn.commit()

    # CLI 连接初始化即自愈：fts-status 看到的是已重建的一致索引
    code = cli.main(["--db", db_path, "--json", "fts-status"])
    status = json.loads(capsys.readouterr().out)
    assert code == 0 and status["ok"] is True

    code = cli.main(["--db", db_path, "--json", "reset-index"])
    reset = json.loads(capsys.readouterr().out)
    assert code == 0 and reset["indexed"] == 1

    # 直接对未初始化的连接查状态：不一致时应返回 1，提示可执行 reset-index
    import argparse
    raw = core.connect(db_path, init=False)
    raw.execute("DELETE FROM review_fts")
    raw.commit()
    code = cli.cmd_fts_status(argparse.Namespace(json=True), raw)
    status = json.loads(capsys.readouterr().out)
    assert code == 1 and status["ok"] is False
    raw.close()

    backup = core.delete_album(kb.conn, aid, backup_dir=backup_dir)
    assert not core.album_exists(kb.conn, aid)
    kb.close()

    code = cli.main(["--db", db_path, "--json", "restore", str(backup)])
    restored = json.loads(capsys.readouterr().out)
    assert code == 0 and restored["restored_album_id"] >= 1
    kb2 = KnowledgeBase(db_path)
    assert core.album_exists(kb2.conn, restored["restored_album_id"])
    assert core.fts_status(kb2.conn)["ok"] is True
    kb2.close()


def test_dead_abstractions_removed_and_tools_catalog_is_static():
    assert not (ROOT / "src/agent/scoring.py").exists()
    assert not (ROOT / "src/knowledge_base/analysis/tag_manager.py").exists()
    assert not (ROOT / "src/knowledge_base/repositories/preference_repository.py").exists()
    assert not hasattr(tools, "REGISTRY") and not hasattr(tools, "call")
    names = [t["name"] for t in tools.describe_tools()]
    assert "web_research" in names and "review_search" in names


def test_logging_setup_is_idempotent(tmp_path):
    setup_logging()
    setup_logging()
    import logging
    root = logging.getLogger()
    handlers = [h for h in root.handlers if h.__class__.__name__ == "RotatingFileHandler"]
    assert len(handlers) <= 1


def test_health_review_delete_preview_and_feedback_routes(tmp_path, monkeypatch):
    """路由层改走 store 后：health 带 fts、删除预检 409、反馈回写仍正确。"""
    import src.server as srv
    from src.orchestrator import Orchestrator

    kb = KnowledgeBase(str(tmp_path / "api.db"))
    monkeypatch.setattr(srv, "kb", kb)
    monkeypatch.setattr(srv, "orchestrator", Orchestrator(kb, None))
    aid, _ = core.upsert_album(kb.conn, payload(title="API Album"))

    h = srv.health()
    assert h["ok"] and h["fts"]["ok"] is True and "log_file" in h
    assert any(t["name"] == "web_research" for t in h["tools"])

    rid, _ = kb.reviews.add(aid, ReviewDraft(stars=4.0, body="接口预检测试"))
    listed = srv.reviews(limit=10)["reviews"]
    assert len(listed) == 1 and listed[0]["is_effective"] is True

    resp = srv.review_delete(rid, srv.ReviewDeleteIn(confirm=False))
    assert resp.status_code == 409
    body = json.loads(resp.body)
    assert body["need_confirm"] and body["title"] == "API Album"

    resp2 = srv.album_delete(aid, srv.DeleteIn(confirm=False))
    assert resp2.status_code == 409
    body2 = json.loads(resp2.body)
    assert body2["reviews"] == 1 and body2["title"] == "API Album"

    kb.log_recommendation(aid, trigger="recommend", rank=1, score=0.6,
                          breakdown={"x": 0.6}, reason="接口测试", mb_rg_id="rg-h1")
    fb = srv.feedback(srv.FeedbackIn(album_id=aid, action="ignored", note="skip"))
    assert fb["ok"] and fb["updated_event"] is True
    assert core.album_stats_row(kb.conn, aid)["ignore_count"] == 1
    assert core.album_stats_row(kb.conn, aid)["ignore_streak"] == 1
    kb.close()
