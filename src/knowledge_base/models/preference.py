"""领域模型：偏好画像、推荐计划与候选。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

IntentKind = Literal["ingest", "album_chat", "artist_chat", "library_query",
                     "recommend", "correct", "smalltalk"]


class GenreTaste(BaseModel):
    genre: str
    albums: int
    avg_stars: float | None = None
    weighted: float = 0.0


class DimensionTaste(BaseModel):
    dim: str
    dim_zh: str
    mentions: int
    avg_polarity: float


class PreferenceProfile(BaseModel):
    user_id: str = "local"
    generated_at: str = ""
    albums: int = 0
    reviews: int = 0
    avg_stars: float | None = None
    decisive_genres: list[GenreTaste] = Field(default_factory=list)
    avoid_genres: list[GenreTaste] = Field(default_factory=list)
    dims: list[DimensionTaste] = Field(default_factory=list)
    decades: dict[str, int] = Field(default_factory=dict)
    countries: dict[str, int] = Field(default_factory=dict)
    languages: dict[str, int] = Field(default_factory=dict)
    would_relisten_rate: float | None = None
    complaint_themes: list[str] = Field(default_factory=list)
    praise_themes: list[str] = Field(default_factory=list)
    taste_drift: list[dict[str, Any]] = Field(default_factory=list)
    unseen_genres: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class PlanStep(BaseModel):
    step: int
    action: str                      # read_preferences / library_candidates / mb_browse / score / explain / log
    detail: str = ""
    status: str = "pending"          # pending / ok / skipped / error
    result_digest: str = ""


class Candidate(BaseModel):
    album_id: int | None = None
    mb_rg_id: str | None = None
    title: str
    artist: str
    year: int | None = None
    genres: list[str] = Field(default_factory=list)
    source: str = "library"          # library / mb
    stars: float | None = None
    mb_score: float | None = None
    mb_votes: int | None = None
    score: float = 0.0
    breakdown: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    intro: str = ""                   # 专辑本身的介绍（是什么、谁做的、像什么），与"为什么推荐给你"分开
    evidence: list[str] = Field(default_factory=list)


class Recommendation(BaseModel):
    title: str
    plan: list[PlanStep] = Field(default_factory=list)
    candidates: list[Candidate] = Field(default_factory=list)
    narrative: str = ""
    mode: str = "offline"


class AgentReply(BaseModel):
    intent: IntentKind
    text: str
    data: dict[str, Any] = Field(default_factory=dict)
    trace: list[dict[str, Any]] = Field(default_factory=list)
