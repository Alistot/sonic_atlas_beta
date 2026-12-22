"""领域模型：专辑与艺人。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class Artist(BaseModel):
    mb_artist_id: str | None = None
    name: str
    role: str = "main"
    joinphrase: str = ""


class AlbumDraft(BaseModel):
    """MusicBrainz 归一后的专辑载荷（落库前的传输形态）。"""
    mb_rg_id: str | None = None
    title: str
    primary_type: str | None = None
    secondary_types: list[str] = Field(default_factory=list)
    first_release_date: str | None = None
    release_year: int | None = None
    primary_country: str | None = None
    country_source: str | None = None
    artist_country: str | None = None
    primary_language: str | None = None
    language_confidence: str | None = None
    disambiguation: str | None = None
    artist_display: str | None = None
    artists: list[Artist] = Field(default_factory=list)
    genres: list[dict[str, Any]] = Field(default_factory=list)
    mb_score: float | None = None
    mb_votes: int = 0
    edition_count: int = 0
    metadata_completeness: int = 0

    @property
    def type_label(self) -> str:
        sec = "".join(f"/{s}" for s in self.secondary_types)
        return f"{self.primary_type or '未知'}{sec}"


class AlbumCard(BaseModel):
    """查询结果卡片，给 agent 与前端共同消费。"""
    album_id: int
    title: str
    artist: str | None = None
    year: int | None = None
    genres: list[str] = Field(default_factory=list)
    stars: float | None = None
    mb_score: float | None = None
    mb_votes: int | None = None
    review_count: int | None = None
    latest_review: str | None = None
    display: str = ""
