"""评价抽取器：确定性信号先跑，LLM 可用时再补齐并覆盖更可靠的字段。"""
from __future__ import annotations

import json
import re

from ..models.review import ReviewDraft
from . import prompts, signals


class ReviewExtractor:
    def __init__(self, llm=None):
        self.llm = llm

    # ---------- 确定性路径 ----------

    def rule_extract(self, text: str) -> ReviewDraft:
        stars, _ = signals.parse_stars(text)
        return ReviewDraft(
            stars=stars,
            body=text.strip(),
            dims=signals.extract_dims(text),
            mood=signals.extract_tags(text, signals.MOOD_LEXICON),
            scene=signals.extract_tags(text, signals.SCENE_LEXICON),
            sentiment=signals.extract_sentiment(text),
            would_relisten=signals.extract_relisten(text),
            highlight=signals.extract_quotes(text)[0],
            complaint=signals.extract_quotes(text)[1],
            confidence=0.55 if stars is not None else 0.4,
            extracted_by="rule",
        )

    # ---------- LLM 路径 ----------

    def llm_extract(self, text: str) -> ReviewDraft | None:
        if not self.llm or not self.llm.available:
            return None
        try:
            data = self.llm.json(prompts.EXTRACT_SYSTEM, f"用户原话：{text}")
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        dims = {}
        for k, v in (data.get("dims") or {}).items():
            k2 = str(k).strip().lower()
            if k2 in signals.DIM_LEXICON and isinstance(v, (int, float)):
                dims[k2] = int(v)
        return ReviewDraft(
            stars=data.get("stars"),
            body=text.strip(),
            dims=dims,
            mood=[str(x)[:12] for x in (data.get("mood") or [])][:3],
            scene=[str(x)[:12] for x in (data.get("scene") or [])][:3],
            sentiment=data.get("sentiment"),
            would_relisten=data.get("would_relisten"),
            highlight=data.get("highlight"),
            complaint=data.get("complaint"),
            confidence=float(data.get("confidence") or 0.75),
            extracted_by="llm",
        )

    # ---------- 合并 ----------

    def extract(self, text: str, *, prefer_llm: bool = True) -> ReviewDraft:
        base = self.rule_extract(text)
        if not prefer_llm:
            return base
        llm_draft = self.llm_extract(text)
        if not llm_draft:
            return base
        # LLM 更容易漏掉显式数字，显式星级以确定性规则为准
        rule_stars, _ = signals.parse_stars(text)
        merged = llm_draft.model_copy(deep=True)
        merged.stars = rule_stars if rule_stars is not None else llm_draft.stars
        merged.dims = {**base.dims, **llm_draft.dims}
        merged.mood = llm_draft.mood or base.mood
        merged.scene = llm_draft.scene or base.scene
        merged.would_relisten = (llm_draft.would_relisten
                                 if llm_draft.would_relisten is not None else base.would_relisten)
        merged.sentiment = llm_draft.sentiment if llm_draft.sentiment is not None else base.sentiment
        merged.highlight = llm_draft.highlight or base.highlight
        merged.complaint = llm_draft.complaint or base.complaint
        merged.extracted_by = "llm+rule"
        merged.confidence = max(base.confidence, llm_draft.confidence)
        return merged


# ---------- 标题线索（给消歧用） ----------

_RE_NUM_TITLE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)+)(?![\d.])")

_FILLER = re.compile(
    r"(听了|听完了|刚听|昨天听|今天听|我听了|想记一下|记一下|评价一下|给|打了|打|分|星|"
    r"这张|那这张|专辑|感觉|觉得|但是|不过|缺点是|优点是|就是|而且|然后|还有|整体|"
    r"记录|帮我|一下|吧|啊|了)")


def guess_title_hints(text: str) -> list[str]:
    """从口语里刮出可能的专辑名：书名号 / 引号 / 英文串 / 数字标题。"""
    hints: list[str] = []
    for m in re.finditer(r"[《「\"“]([^》」\"”]{1,60})[》」\"”]", text):
        hints.append(m.group(1).strip())
    # 「834.194」这类纯数字标题：整句里唯一的带小数点数字就是它，
    # 但要把「评分3.9」这种分数、以及「2019」这种年份排除掉。
    for m in _RE_NUM_TITLE.finditer(text):
        tok = m.group(1)
        tail = text[m.end():m.end() + 3].lstrip()
        head = text[max(0, m.start() - 2):m.start()]
        if re.fullmatch(r"(19|20)\d{2}", tok) or tail.startswith(("分", "星", "年")):
            continue
        # 小数位少的（3.9 / 8.5）更像分数：带着"评分/给/打"的上下文就跳过；
        # 834.194 这种多位小数才是标题，不能被"我给"两个字误杀。
        looks_like_score = tok.split(".")[-1].__len__() <= 1 and float(tok) <= 10
        if looks_like_score and any(c in head for c in "评分给打分"):
            continue
        hints.append(tok)
    for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9'’&.\- ]{1,40}?)\b(?=[，,。！？\s]|$)", text):
        s = m.group(1).strip(" -")
        if len(s) >= 2 and not s.lower() in {"ok", "the", "a"}:
            hints.append(s)
    if not hints:
        stripped = _FILLER.sub(" ", text)
        stripped = re.sub(r"[\d.]+", " ", stripped)
        cand = re.sub(r"\s+", " ", stripped).strip(" ，,。")
        if 1 < len(cand) <= 40:
            hints.append(cand)
    seen, out = set(), []
    for h in hints:
        k = h.lower()
        if k not in seen:
            seen.add(k)
            out.append(h)
    return out
