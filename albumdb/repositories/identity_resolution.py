"""身份识别留痕仓储（Phase 4 / G16）：resolve 结果落盘，事后可审计。

记录一次识别"当时查了哪些源、看到了哪些候选、给了多少置信度"，
不建索引不参与检索，纯粹是可追溯性资产。
"""
from __future__ import annotations

import json

from .connection import now


def save_identity_resolution(conn, *, user_input: str, status: str,
                             entity_type: str | None = None,
                             confidence: float = 0.0,
                             canonical_entity: dict | None = None,
                             candidates: list | None = None,
                             evidence: list | None = None,
                             source_ids: dict | None = None,
                             session_id: str | None = None) -> None:
    conn.execute(
        """INSERT INTO identity_resolution
           (created_at, session_id, user_input, entity_type, status,
            confidence, canonical_entity, candidates, evidence, source_ids)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (now(), session_id, user_input, entity_type, status, confidence,
         json.dumps(canonical_entity or {}, ensure_ascii=False),
         json.dumps(candidates or [], ensure_ascii=False),
         json.dumps(evidence or [], ensure_ascii=False),
         json.dumps(source_ids or {}, ensure_ascii=False)))
    conn.commit()


def recent_identity_resolutions(conn, *, status: str | None = None,
                                limit: int = 50) -> list[dict]:
    if status:
        rows = conn.execute(
            "SELECT * FROM identity_resolution WHERE status=? ORDER BY id DESC LIMIT ?",
            (status, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM identity_resolution ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("canonical_entity", "candidates", "evidence", "source_ids"):
            d[k] = json.loads(d.get(k) or "null") or ({k: {}}.get(k) if k == "canonical_entity" else [])
        out.append(d)
    return out
