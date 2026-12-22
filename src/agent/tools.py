"""能力层：agent 可调用的原子能力 + UI 轨迹（trace）约定。

设计取舍（2.2 架构整理）：
- 原来这里有 `Tool` 数据类、`REGISTRY` 与 `call()` 执行器，但全库没有任何调用点——
  系统是确定性编排，不是 LLM 自主选工具，保留一个空转的注册表只会让边界看起来
  比实际更强。现在只保留真正被调用的能力函数、静态能力清单（给 /api/health 用）
  与 `trace()`（给前端轨迹用）。
"""
from __future__ import annotations

from typing import Any

from ..knowledge_base.knowledge_base import KnowledgeBase


# ---------- 具体能力 ----------

def tool_mb_search(kb: KnowledgeBase, title: str, artist: str | None = None,
                   limit: int = 6) -> list[dict]:
    return kb.music.search_mb(title, artist, limit)


def tool_mb_browse(kb: KnowledgeBase, tag: str, limit: int = 12) -> list[dict]:
    return kb.music.browse_mb_by_tag(tag, limit)


def tool_album_ingest(kb: KnowledgeBase, rgid: str, max_releases: int = 3):
    return kb.music.ingest(rgid, max_releases=max_releases)


def tool_review_save(kb: KnowledgeBase, album_id: int, draft: Any,
                     *, created_at: str | None = None, supersede: bool = False):
    return kb.reviews.add(album_id, draft, created_at=created_at, supersede=supersede)


def tool_db_query(kb: KnowledgeBase, **filters) -> list[dict]:
    return [c.model_dump() for c in kb.music.query(**filters)]


def tool_review_search(kb: KnowledgeBase, text: str, **filters) -> list[dict]:
    return kb.reviews.search(text=text, **filters)


def tool_preference_profile(kb: KnowledgeBase) -> dict:
    return kb.analyzer.analyze().model_dump()


def tool_web_research(kb: KnowledgeBase, title: str, artist: str | None = None,
                      rgid: str | None = None, focus: str | None = None) -> dict | None:
    """只取 Pitchfork / RateYourMusic。rgid/focus 留着是为了兼容旧调用点，不再使用。"""
    from .external import editorial
    return editorial(title, artist)


def tool_export_excel(kb: KnowledgeBase) -> str:
    from ..export.excel_export import export_reviews
    return export_reviews(kb)


# 能力清单：/api/health 展示用，不参与调度
CAPABILITIES: tuple[dict, ...] = (
    {"name": "mb_search", "description": "在 MusicBrainz 搜专辑候选，用于消歧"},
    {"name": "mb_browse", "description": "按流派标签从 MusicBrainz 抓库外候选"},
    {"name": "album_ingest", "description": "按 release-group id 抓取专辑全量元数据并入库"},
    {"name": "review_save", "description": "把结构化评价写入库（append-only，可串改口链）"},
    {"name": "db_query", "description": "按流派/评分/年代/国家等条件查专辑"},
    {"name": "review_search", "description": "全文检索评价原文"},
    {"name": "preference_profile", "description": "现算用户口味画像"},
    {"name": "web_research", "description": "取 Pitchfork / RateYourMusic 的评价"},
    {"name": "export_excel", "description": "导出已评价专辑为 Excel"},
)


def describe_tools() -> list[dict]:
    return [dict(x) for x in CAPABILITIES]


def trace(name: str, digest: str, *, ok: bool = True, ms: int | None = None) -> dict:
    return {"type": "tool", "tool": name, "digest": digest, "ok": ok, "ms": ms}


__all__ = ["CAPABILITIES", "describe_tools", "trace",
           "tool_mb_search", "tool_mb_browse", "tool_album_ingest", "tool_review_save",
           "tool_db_query", "tool_review_search", "tool_preference_profile",
           "tool_web_research", "tool_export_excel"]
