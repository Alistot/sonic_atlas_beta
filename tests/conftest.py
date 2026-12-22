"""测试公用：可控的假音乐目录 Provider，避免测试依赖外网。"""
from __future__ import annotations

import pytest

from src.music.providers import Candidate, Provider
from src.music.resolver import MusicResolver


class FakeProvider(Provider):
    """按标题/艺人做包含匹配的目录；数据固定，测试可复现。"""

    def __init__(self, name: str, candidates: list[Candidate]):
        self.name = name
        self.candidates = list(candidates)

    def available(self) -> bool:
        return True

    def search(self, title: str, artist: str | None = None, limit: int = 10) -> list[Candidate]:
        from albumdb.util import fold
        ft = fold(title)
        fa = fold(artist or "")
        out = []
        for c in self.candidates:
            ct = fold(c.title)
            if ft and ft not in ct and ct not in ft:
                continue
            if fa:
                ca = fold(c.artist)
                if fa not in ca and ca not in fa:
                    # 支持缩写（BC,NR -> Black Country, New Road）
                    hx = "".join(ch for ch in fa if ch.isalnum())
                    words = [w for w in ca.replace(",", " ").split() if w]
                    acronyms = {"".join(w[0] for w in words[i:]) for i in range(len(words))}
                    if hx not in acronyms:
                        continue
            out.append(c)
        return out[:limit]

    def album(self, external_id: str) -> dict | None:
        for c in self.candidates:
            if str(c.external_id) == str(external_id):
                return {"candidate": c, "tracks": []}
        return None


def cand(source: str, ext: str, title: str, artist: str, year: int | None,
         type_: str = "Album", genres: list[str] | None = None) -> Candidate:
    return Candidate(source=source, external_id=ext, title=title, artist=artist,
                     date=str(year) if year else None, year=year, type=type_,
                     genres=genres or [], url=f"https://example.test/{source}/{ext}")


@pytest.fixture()
def fake_catalog(monkeypatch):
    """返回 set_providers(*providers)，替换 MusicResolver 的目录来源。"""
    state: dict = {"providers": []}

    def _get(self):
        return state["providers"]

    monkeypatch.setattr(MusicResolver, "providers", property(_get))

    def set_providers(*providers):
        state["providers"] = list(providers)
        return state["providers"]

    return set_providers


@pytest.fixture()
def no_catalog(fake_catalog):
    return fake_catalog()


@pytest.fixture(autouse=True)
def isolated_deleted_dir(tmp_path, monkeypatch):
    """删除类测试的 JSON 备份落到各用例的 tmp_path，不污染项目 data/deleted。"""
    from albumdb import store as core
    monkeypatch.setattr(core, "DELETED_DIR", tmp_path / "deleted")
