"""上下文接续事故回归（2026-12-23 用户报告）。

场景 A（解析修复后单轮直达）：「我要给sufjan的Illinois 4.7分，<长评语>」
—— 修复 parse_query 后规则路径即可正确落库（评分 + 维度 + 评语）。

场景 B（多候选确认接续）：「我要给Illinois 4.7分，<长评语>」→ 多候选 →
用户回序号。事故行为：把 "2" 当成评价内容，评分与原话评语全部丢失。
预期：pending.source_text 恢复原话参与评价抽取；新消息带新评分时以新消息为准。
"""
import pytest

from conftest import cand
from src.agent.ingest_agent import IngestAgent
from src.knowledge_base.knowledge_base import KnowledgeBase
from src.music.providers import Provider

ORIG = ("我要给sufjan的Illinois 4.7分，非常感性的专辑，弦乐、钢琴、和声都非常美，"
        "给人一种舒心的感觉，歌词也非常人文")
ORIG_NOARTIST = ("我要给Illinois 4.7分，非常感性的专辑，弦乐、钢琴、和声都非常美，"
                 "给人一种舒心的感觉，歌词也非常人文")


class TitleOnlyProvider(Provider):
    """按标题宽匹配（不按艺人过滤）——模拟真实 provider：同名不同艺人全部返回。"""

    name = "itunes"

    def __init__(self, candidates):
        self.candidates = list(candidates)

    def available(self):
        return True

    def search(self, title, artist=None, limit=10):
        from albumdb.util import fold
        ft = fold(title)
        return [c for c in self.candidates
                if ft in fold(c.title) or fold(c.title) in ft][:limit]

    def album(self, external_id):
        for c in self.candidates:
            if str(c.external_id) == str(external_id):
                return {"candidate": c, "tracks": []}
        return None


@pytest.fixture()
def kb(tmp_path):
    return KnowledgeBase(str(tmp_path / "ctx.db"))


def _two_illinois(fake_catalog):
    fake_catalog(TitleOnlyProvider([
        cand("itunes", "it-ill-1", "Illinois", "Brett Eldredge", 2015),
        cand("itunes", "it-ill-2", "Illinois", "Sufjan Stevens", 2005),
    ]))


def test_single_turn_ingest_with_artist(kb, fake_catalog):
    """解析修复：带艺人名的口语录入单轮直达，评分与评语不丢。"""
    _two_illinois(fake_catalog)
    r = IngestAgent(kb, None).run(ORIG, {}, None, {})
    assert (r.data or {}).get("pending", {}).get("kind") is None, \
        "带明确艺人名时不应再要求确认"
    assert r.data.get("stars") == 4.7, f"评分丢失: {r.data.get('stars')!r}"
    assert "弦乐" in (r.data.get("receipt") or {}).get("body", "")
    row = kb.conn.execute(
        "SELECT rating, body FROM review ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None and abs(row["rating"] - 4.7) < 1e-6
    assert "弦乐" in row["body"]


def test_resolver_pick_restores_original_rating_and_comment(kb, fake_catalog):
    _two_illinois(fake_catalog)
    ag = IngestAgent(kb, None)

    r1 = ag.run(ORIG_NOARTIST, {}, None, {})
    assert r1.data.get("pending", {}).get("kind") == "resolver_pick"
    assert r1.data["pending"].get("source_text") == ORIG_NOARTIST

    r2 = ag.run("2", {}, r1.data["pending"], {})
    stars = r2.data.get("stars")
    assert stars == 4.7, f"确认轮丢失评分：stars={stars!r}（应为 4.7）"
    body = (r2.data.get("receipt") or {}).get("body") or ""
    assert "弦乐" in body, f"确认轮丢失原话评语：body={body!r}"
    row = kb.conn.execute(
        "SELECT rating, body FROM review ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None and abs(row["rating"] - 4.7) < 1e-6
    assert "弦乐" in row["body"]


def test_new_score_in_followup_wins_over_original(kb, fake_catalog):
    _two_illinois(fake_catalog)
    ag = IngestAgent(kb, None)
    r1 = ag.run(ORIG_NOARTIST, {}, None, {})
    r2 = ag.run("2，改主意了，给 4.9 分", {}, r1.data["pending"], {})
    assert r2.data.get("stars") == 4.9, "新消息的评分必须覆盖原话（用户改口优先）"


def test_extra_comment_in_followup_appended(kb, fake_catalog):
    _two_illinois(fake_catalog)
    ag = IngestAgent(kb, None)
    r1 = ag.run(ORIG_NOARTIST, {}, None, {})
    r2 = ag.run("2 弦乐真的绝", {}, r1.data["pending"], {})
    assert r2.data.get("stars") == 4.7
    body = (r2.data.get("receipt") or {}).get("body") or ""
    assert "弦乐" in body and "绝" in body, "原话与新追加的评语都不能丢"
