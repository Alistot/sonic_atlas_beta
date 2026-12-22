"""专辑识别基准集运行器：`album_benchmark.json` 的离线/在线复核。

用法：
    ./.venv/bin/python -m src.music.benchmark            # 离线（固定目录事实，秒级）
    ./.venv/bin/python -m src.music.benchmark --live     # 在线（真实 MusicBrainz/iTunes）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from albumdb.util import fold
from .providers import Candidate
from .resolver import MusicResolver, parse_query

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = ROOT / "album_benchmark.json"


class _CatalogProvider:
    """把 benchmark 里的 catalog 固定事实包装成 Provider（离线跑）。"""

    def __init__(self, rows: list[dict], name: str = "musicbrainz"):
        from .providers import Provider

        class P(Provider):
            pass

        self._p = P()
        self._p.name = name
        self.name = name
        self.rows = rows
        self.calls: list[tuple] = []

    def _to_cand(self, i: int, r: dict) -> Candidate:
        return Candidate(source=r.get("source") or "musicbrainz",
                         external_id=r.get("external_id") or f"bench-{i}",
                         title=r["title"], artist=r.get("artist") or "",
                         year=r.get("year"), date=str(r["year"]) if r.get("year") else None,
                         type=r.get("type") or "Album",
                         genres=r.get("genres") or [],
                         url=f"https://example.test/bench/{i}")

    def _match(self, title: str, artist: str | None) -> list[Candidate]:
        ft, fa = fold(title), fold(artist or "")
        out = []
        for i, r in enumerate(self.rows):
            ct, ca = fold(r["title"]), fold(r.get("artist") or "")
            if ft and ft not in ct and ct not in ft:
                continue
            if fa:
                if fa not in ca and ca not in fa and fa.replace(" ", "") not in ca.replace(" ", ""):
                    # 缩写（BC,NR）
                    hx = "".join(ch for ch in fa if ch.isalnum())
                    words = [w for w in ca.replace(",", " ").split() if w]
                    if hx not in {"".join(w[0] for w in words[k:]) for k in range(len(words))}:
                        continue
            out.append(self._to_cand(i, r))
        return out

    def available(self) -> bool:
        return True

    def search(self, title: str, artist: str | None = None, limit: int = 10) -> list[Candidate]:
        self.calls.append((title, artist))
        return self._match(title, artist)[:limit]

    def album(self, external_id: str) -> dict | None:
        for i, r in enumerate(self.rows):
            c = self._to_cand(i, r)
            if c.external_id == external_id:
                return {"candidate": c, "tracks": []}
        return None


def load_cases(path: Path | str | None = None) -> list[dict]:
    p = Path(path) if path else DEFAULT_PATH
    data = json.loads(p.read_text(encoding="utf-8"))
    return list(data.get("cases") or [])


def _ok(got, expect: dict) -> bool:
    for k, v in expect.items():
        if k == "status_in":
            if got.get("status") not in v:
                return False
        elif k == "needs_context":
            if bool((got.get("resolution") or {}).get("needs_context")) is not bool(v):
                return False
        elif k in ("title", "artist"):
            if fold(got.get(k) or "") != fold(v or ""):
                return False
        else:
            if got.get(k) != v:
                return False
    return True


def run_case(case: dict, *, live: bool = False, kb=None) -> dict:
    mode = case.get("mode", "resolve")
    inp = case.get("input") or ""
    if mode == "parse":
        q = parse_query(inp)
        got = q.to_dict() if q else {}
        ok = _ok(got, case.get("expect") or {})
        return {"id": case["id"], "ok": ok, "got": got, "expect": case.get("expect")}
    providers = None
    if not live:
        providers = [_CatalogProvider(case.get("catalog") or [])] if case.get("catalog") else []
    from ..agent import identity as identity_mod
    seed = identity_mod.resolve(kb, None, inp, {}, case.get("context") or {},
                                providers=providers)
    got = {k: seed.get(k) for k in ("status", "title", "artist", "source")}
    got["resolution"] = {k: (seed.get("resolution") or {}).get(k)
                         for k in ("needs_context", "sources_queried")}
    ok = _ok(got, case.get("expect") or {})
    return {"id": case["id"], "ok": ok, "got": got, "expect": case.get("expect")}


def run(path: Path | str | None = None, *, live: bool = False, kb=None,
        only_live: bool = False) -> list[dict]:
    out = []
    for case in load_cases(path):
        if only_live and not case.get("live"):
            continue
        if live and not case.get("live") and case.get("mode") != "parse":
            continue
        r = run_case(case, live=live, kb=kb)
        if live and not r["ok"]:
            # 外部目录限流（MusicBrainz 1 req/s、偶发 503）时给一次重试
            import time
            time.sleep(1.3)
            r = run_case(case, live=live, kb=kb)
        out.append(r)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sonic Atlas 专辑识别基准集")
    ap.add_argument("--live", action="store_true", help="用真实外部目录复核（慢）")
    ap.add_argument("--path", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    kb = None
    if args.live:
        # 线上跑要给 Resolver 一个库对象，才能带上 MusicBrainz provider；
        # 用临时库，避免基准跑分写进用户自己的数据。
        import os
        import tempfile
        from ..knowledge_base.knowledge_base import KnowledgeBase
        kb = KnowledgeBase(os.path.join(tempfile.mkdtemp(prefix="sa_bench_"), "bench.db"))
    results = run(args.path, live=args.live, kb=kb)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for r in results:
            print(("PASS" if r["ok"] else "FAIL"), r["id"], "" if r["ok"] else f"got={r['got']}")
    passed = sum(1 for r in results if r["ok"])
    print(f"\n{passed}/{len(results)} passed" + ("（live）" if args.live else "（offline）"))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
