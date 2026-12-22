"""更正 Agent：改评分、改维度信号、重写嫌弃/亮点、撤销、删专辑。

设计取舍：
- 更正一律走「在旧评价之上生成新版本」（store.amend_review），不 UPDATE 原地改。
  这样"我当时怎么说的、后来为什么改口"都还在，评分时间才说得清。
- 删除是硬删，但删前把整张专辑存成 JSON 备份（data/deleted/），可还原。
- 删除必须二次确认：这类操作不可逆，一句话就执行不是谨慎的做法。
"""
from __future__ import annotations

import re

from ..knowledge_base.extraction.review_extractor import guess_title_hints
from ..knowledge_base.extraction.signals import extract_dims, parse_stars
from ..knowledge_base.knowledge_base import KnowledgeBase
from .base import AgentContext, AgentResponse
from ..knowledge_base.models.preference import AgentReply
from albumdb import store as db

# "改成 4.2 / 改为 3.8 分 / 改成 4.2/5"
_SET_STARS = re.compile(r"(?:改|改到|改成|改为|调成|调成|修正为)\s*(?:到|成|为)?\s*"
                        r"(\d+(?:\.\d+)?)\s*(?:分|星|/5)?")
_NEGATION = re.compile(r"(?:不是|不算|并非)\s*(?:缺点|嫌弃点|问题|毛病|短板)")
_ACTUAL = re.compile(r"(?:而是|其实是|反而是)\s*([^，。；\n]{1,24})")
_REVOKE = re.compile(r"(撤销|撤回|删掉这条评价|去掉这条评价)")


class CorrectAgent:
    name = "correct"
    def __init__(self, kb: KnowledgeBase, llm=None) -> None:
        self.kb = kb
        self.llm = llm
        self.notes: list[str] = []

    # ---------------- 入口 ----------------

    def run_task(self, ctx: AgentContext) -> AgentResponse:
        """统一接口（Phase 3 / G9）。"""
        reply = self.run(ctx.message, ctx.routed, ctx.sess)
        return AgentResponse(
            success=True, agent='self.name',
            intent=getattr(reply, 'intent', ctx.task.intent) or ctx.task.intent,
            message=reply.text,
            data=reply.data or {},
            trace=reply.trace or [],
            metadata={'evidence': (reply.data or {}).get('evidence')},
        )

    def run(self, text: str, slots: dict, session: dict | None = None) -> AgentReply:
        session = session or {}
        trace: list[dict] = []

        album_id, album = self._locate(text, slots, session, trace)
        if album_id is None:
            if album and album.get("candidates"):
                return AgentReply(intent="correct", trace=trace,
                                  text="要改哪一张？我不替你猜——回一个序号就行。",
                                  data={"pending": {"kind": "album_pick", "candidates": album["candidates"],
                                                    "reason": "correct"}})
            return AgentReply(intent="correct", trace=trace,
                              text="没认出要改哪张专辑。说专辑名（或直接说“刚才那张”）就行。")

        if slots.get("action") == "delete_album" or self._wants_delete(text):
            return self._delete(album_id, album, session, trace)

        return self._amend(text, album_id, album, trace)

    # ---------------- 定位 ----------------

    def _locate(self, text: str, slots: dict, session: dict, trace: list[dict]):
        """定位要改的专辑。

        顺序刻意是「显式点名 > 上下文指代 > 会话兜底」：
        实测踩过反例——"删掉范特西这张专辑"里带"这张"，若先看指代词，就会删掉上一句
        提到的那张专辑。删错专辑是不可逆事故，显式名字必须优先。
        """
        # 1) 书名号 / 明确给定的槽位
        hint = (slots.get("album_hint") or "").strip()
        if hint:
            row = self.kb.music.find_in_library(hint)
            if row:
                prof = self.kb.music.get(row["id"])
                trace.append({"type": "tool", "tool": "locate",
                              "digest": f"「{hint}」命中《{prof.get('title')}》(id={row['id']})"})
                return row["id"], prof
        m = re.search(r"《([^》]+)》", text)
        if m:
            row = self.kb.music.find_in_library(m.group(1))
            if row:
                prof = self.kb.music.get(row["id"])
                trace.append({"type": "tool", "tool": "locate",
                              "digest": f"《{m.group(1)}》命中库内 (id={row['id']})"})
                return row["id"], prof

        # 2) 用整句撞库内标题（最长命中）：比逐词碎片可靠
        hit = self._scan_library(text)
        if hit:
            trace.append({"type": "tool", "tool": "locate",
                          "digest": f"按标题反查命中《{hit.get('title')}》(id={hit.get('id')})"})
            return hit["id"], hit

        # 2.5) 已有一张待确认删除的专辑，用户回「确认删除」→ 直接锁定它。
        #      这一步不能依赖调用方先塞 last_album_id，否则"确认"两个字会被判成找不到专辑。
        cid = session.get("confirm_delete")
        if cid and re.search(r"(确认|确定|是|删|对)", text):
            row = self.kb.music.get(int(cid))
            if row:
                trace.append({"type": "tool", "tool": "context",
                              "digest": f"确认删除《{row.get('title')}》(id={cid})"})
                return int(cid), row

        # 3) 明确指代（刚才/这张/它）→ 会话上下文
        if re.search(r"(刚才|刚刚|上一张|这张|它|那条|上一条)", text) and session.get("last_album_id"):
            aid = int(session["last_album_id"])
            row = self.kb.music.get(aid)
            if row:
                trace.append({"type": "tool", "tool": "context",
                              "digest": f"按会话上下文取到《{row.get('title')}》(id={aid})"})
                return aid, row

        # 4) 真的没线索 → 退回上一张（"更正评价"这类省略说法）
        if session.get("last_album_id"):
            aid = int(session["last_album_id"])
            row = self.kb.music.get(aid)
            if row:
                trace.append({"type": "tool", "tool": "context",
                              "digest": f"没点名，按上一张处理：《{row.get('title')}》(id={aid})"})
                return aid, row
        return None, None

    def _scan_library(self, text: str) -> dict | None:
        """把用户整句和库内标题做包含式匹配，返回命中的最长标题所属专辑。"""
        aid = db.find_album_id_by_longest_title(self.kb.conn, text)
        return self.kb.music.get(aid) if aid else None

    # ---------------- 更正 ----------------

    def _amend(self, text: str, album_id: int, album: dict, trace: list[dict]) -> AgentReply:
        conn = self.kb.conn
        base = db.latest_review(conn, album_id)
        if base is None:
            return AgentReply(intent="correct", trace=trace,
                              text=f"《{album.get('title')}》还没有评价可改。先说说你的看法，我再记。")

        old_dims = db.review_dims(conn, base["id"])
        overrides: dict = {}
        changes: list[str] = []

        # 1) 改评分
        if _REVOKE.search(text):
            overrides["rating"] = None
            changes.append(f"评分 {_fmt(base['rating'])} → 清空（保留原话）")
        else:
            stars, ev = self._stars_in(text)
            if stars is not None:
                overrides["rating"] = stars
                changes.append(f"评分 {_fmt(base['rating'])} → {stars:g}")

        # 2) 否定嫌弃点 → 清空 complaint，并把对应维度翻正
        dims = dict(old_dims)
        if _NEGATION.search(text):
            negated = (base["complaint_quote"] or "")
            flipped = extract_dims(negated) if negated else {}
            for d in flipped:
                if dims.get(d, 0) < 0:
                    dims[d] = 1
            overrides["complaint"] = None
            changes.append(f"撤销嫌弃点「{negated}」" if negated else "撤销嫌弃点")

            m = _ACTUAL.search(text)
            if m:
                add = extract_dims(m.group(1))
                for d, v in add.items():
                    dims[d] = abs(v) if v else 1
                if add:
                    changes.append("「%s」记为正向：" % m.group(1).strip()
                                   + "、".join(f"{d}+{abs(v)}" for d, v in add.items()))

        if dims != old_dims:
            overrides["dims"] = dims

        if not overrides:
            return AgentReply(intent="correct", trace=trace,
                              text="这句话我没听出要改什么。可以说「评分改成 3.8」、"
                                   "「段落重复不是缺点」、或「撤销这条评价」。")

        # 同值不算一次更正：否则每句"改成 3.6"都往链上塞一条空版本，历史会被噪声淹没
        noop = ("rating" in overrides and overrides["rating"] == base["rating"]
                and "dims" not in overrides and "complaint" not in overrides)
        if noop:
            return AgentReply(intent="correct", trace=trace,
                              text=f"《{album.get('title')}》已经是 ★{_fmt(base['rating'])}，没记新版本。"
                                   f"要真改就说个不同的分。",
                              data={"album_id": album_id, "unchanged": True})

        new_id, base_id = db.amend_review(conn, album_id, overrides, base_review_id=base["id"])
        trace.append({"type": "tool", "tool": "amend_review",
                      "digest": f"基于评价 #{base_id} 生成 #{new_id}；改动：{'；'.join(changes)}"})

        after = db.latest_review(conn, album_id)
        head = f"已更正《{album.get('title')}》——{'；'.join(changes)}。"
        tail = (f"原话保留着，历史也留痕（#{base_id} → #{new_id}），"
                f"以后回看能看出你为什么改口。")
        return AgentReply(intent="correct", text=f"{head}\n{tail}", trace=trace,
                          data={"album_id": album_id, "review_id": new_id, "base_review_id": base_id,
                                "changes": changes, "rating": after["rating"] if after else None})

    def _stars_in(self, text: str) -> tuple[float | None, str | None]:
        """更正语境下的星级：优先"改成 X"，其次通用解析。"""
        m = _SET_STARS.search(text)
        if m:
            v = float(m.group(1))
            v = v / 2 if v > 5 else v
            return int(max(0.0, min(5.0, v)) * 10 + 0.5) / 10, m.group(0)
        return parse_stars(text)

    # ---------------- 删除 ----------------

    def _wants_delete(self, text: str) -> bool:
        return any(k in text for k in ("删掉", "删除", "移除", "去掉这张"))

    def _delete(self, album_id: int, album: dict, session: dict, trace: list[dict]) -> AgentReply:
        conn = self.kb.conn
        n_reviews = db.review_count(conn, album_id)
        if not session.get("confirm_delete") == album_id:
            trace.append({"type": "tool", "tool": "confirm",
                          "digest": f"删除《{album.get('title')}》待确认（会一并删掉 {n_reviews} 条评价）"})
            return AgentReply(
                intent="correct", trace=trace,
                text=(f"要删《{album.get('title')}》这张，会连带 {n_reviews} 条评价一起消失。\n"
                      f"回「确认删除」我就执行；删前会把整张专辑存成 JSON 备份到 data/deleted/。"),
                data={"pending": {"kind": "confirm_delete", "album_id": album_id,
                                  "title": album.get("title")}})

        path = db.delete_album(conn, album_id)
        trace.append({"type": "tool", "tool": "delete_album",
                      "digest": f"已删除 id={album_id}，备份 {path.name}"})
        return AgentReply(intent="correct", trace=trace,
                          text=(f"已删除《{album.get('title')}》及其 {n_reviews} 条评价。\n"
                                f"备份在 {path}，要还原随时说。"),
                          data={"deleted_album": album_id, "backup": str(path)})


def _fmt(v) -> str:
    return "无" if v is None else f"{v:g}"
