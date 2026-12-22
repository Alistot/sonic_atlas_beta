"""Phase 2b 回归：Unit of Work 事务边界。

事故背景（架构审计 G29）：upsert_local_album 内部调用 link_external_id /
save_tracks，它们各自 commit——中途失败（如曲目数据非法）会留下
"专辑已建但曲目缺失"的半成品。本测试钉住：组合写入必须原子。
"""
import pytest

from albumdb import store

PAYLOAD = {
    "title": "UoW Test Album", "artist": "UoW Artist", "year": 2024,
    "type": "Album", "genres": [{"name": "rock", "votes": 3}],
    "external": [{"source": "itunes", "external_id": "uow-1", "url": "https://x/1"}],
    "artists": [{"name": "UoW Artist"}],
    "tracks": [{"disc": 1, "position": 1, "title": "T1"}],
}


@pytest.fixture()
def conn(tmp_path):
    c = store.connect(str(tmp_path / "uow.db"), init=True)
    yield c
    c.close()


def _album_count(conn):
    return conn.execute("SELECT COUNT(*) FROM album").fetchone()[0]


def test_save_tracks_failure_leaves_no_partial_album(conn, monkeypatch):
    """save_tracks 中途炸掉时，专辑/外部ID/艺人/流派一律不落库。"""
    def broken_save_tracks(*a, **k):
        raise ValueError("曲目数据非法（模拟故障）")
    monkeypatch.setattr(store, "save_tracks", broken_save_tracks)

    with pytest.raises(ValueError):
        store.upsert_local_album(conn, PAYLOAD)

    assert _album_count(conn) == 0, "upsert_local_album 半途失败却留下了专辑行（半成品）"
    assert conn.execute("SELECT COUNT(*) FROM album_external_id").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM album_artist").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM album_genre").fetchone()[0] == 0


def test_success_path_still_persists_everything(conn):
    aid, created = store.upsert_local_album(conn, PAYLOAD)
    assert created and aid > 0
    assert conn.execute("SELECT COUNT(*) FROM track WHERE album_id=?", (aid,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM album_external_id").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM album_genre").fetchone()[0] == 1


def test_unit_of_work_available_and_atomic(conn):
    """公开 UoW：多步写入包在一个事务里，异常时全部回滚。"""
    aid, _ = store.upsert_local_album(conn, {**PAYLOAD, "tracks": []})
    with pytest.raises(RuntimeError):
        with store.unit_of_work(conn):
            store.link_external_id(conn, aid, "itunes", "uow-x", title="T", artist="A")
            raise RuntimeError("中途失败")
    n = conn.execute("SELECT COUNT(*) FROM album_external_id WHERE external_id='uow-x'").fetchone()[0]
    assert n == 0, "UoW 内的写入在异常后仍被保留（回滚失败）"
