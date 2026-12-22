"""领域模型：评价与抽取结果。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

Dim = Literal["production", "lyrics", "vocals", "energy", "coherence",
              "originality", "songwriting", "arrangement", "mixing"]

DIM_ZH = {
    "production": "制作", "lyrics": "歌词", "vocals": "人声", "energy": "能量",
    "coherence": "整体连贯性", "originality": "原创性/新意", "songwriting": "写作/旋律",
    "arrangement": "编曲", "mixing": "混音",
}


class ReviewDraft(BaseModel):
    """评价抽取结果（LLM 或确定性抽取器产出，两种路径同一结构）。"""
    stars: float | None = None
    body: str
    dims: dict[str, int] = Field(default_factory=dict)
    mood: list[str] = Field(default_factory=list)
    scene: list[str] = Field(default_factory=list)
    sentiment: float | None = None
    would_relisten: bool | None = None
    highlight: str | None = None
    complaint: str | None = None
    confidence: float = 0.5
    extracted_by: str = "rule"

    @field_validator("stars")
    @classmethod
    def _snap(cls, v):
        """5 星制、0.1 步长；round-half-up，和 signals._snap_tenth 保持一致。"""
        if v is None:
            return None
        v = max(0.0, min(5.0, float(v)))
        return int(v * 10 + 0.5) / 10

    @field_validator("dims")
    @classmethod
    def _clamp(cls, v):
        return {k: max(-2, min(2, int(x))) for k, x in v.items()}


class ReviewRecord(ReviewDraft):
    review_id: int
    album_id: int
    created_at: str
    supersedes_id: int | None = None


class ResolvedAlbum(BaseModel):
    """消歧结果：唯一命中 / 需要用户点头。"""
    album_id: int | None = None
    title: str | None = None
    artist: str | None = None
    mb_rg_id: str | None = None
    created: bool = False
    candidates: list[dict] = Field(default_factory=list)
    needs_confirm: bool = False
    reason: str = ""
