"""聊专辑组稿（离线规则 + 资料卡文本拼装）。

从 ChatAgent 拆出（2.2）：只做字符串拼装，不碰网络/数据库；LLM 组稿仍留在 ChatAgent。
"""
from __future__ import annotations

import logging

from albumdb import store as core

_log = logging.getLogger(__name__)


def research_block(research: dict | None) -> str:
    """资料卡只列真的取到的条目，每条带来源；取不到就是（无），不喂给模型'没取到'。"""
    if not research:
        return "（无）"
    lines: list[str] = []
    ident = research.get("identity") or {}
    if ident:
        bits = [f"《{ident.get('title') or '?'}》"]
        if ident.get("artist"):
            bits.append("— " + ident["artist"])
        meta = []
        if ident.get("year"):
            meta.append(str(ident["year"]))
        if ident.get("type"):
            meta.append(str(ident["type"]))
        if ident.get("genres"):
            meta.append("流派：" + "、".join(ident["genres"][:4]))
        if ident.get("label"):
            meta.append("厂牌：" + str(ident["label"]))
        if ident.get("sources"):
            src_names = [s if isinstance(s, str) else (s.get("source") or "")
                         for s in ident["sources"][:4]]
            meta.append("来源：" + "/".join(x for x in src_names if x))
        if meta:
            bits.append("（" + " · ".join(meta) + "）")
        lines.append("身份：" + "".join(bits))
    tracks = research.get("tracks") or []
    tr_lines = [f"{t.get('disc', 1)}-{t.get('position')}. {t.get('title')}"
                + (f"（{int(t['duration_ms']) // 60000}:{int(t['duration_ms']) // 1000 % 60:02d}）"
                   if t.get("duration_ms") else "")
                for t in tracks[:30]]
    if tr_lines:
        src = next((s for s in (research.get("sources") or []) if s.get("title")), None)
        head = "曲目表"
        if src:
            head += f"（来源 {src.get('title')} {src.get('url') or ''}）"
        lines.append(head + "：\n" + "\n".join(tr_lines))
    for r in (research.get("reviews") or [])[:4]:
        payload = r.get("payload") or {}
        score = payload.get("score")
        head = f"乐评 {r.get('source') or 'editorial'}"
        if r.get("source_url"):
            head += f"（{r['source_url']}）"
        if score:
            head += f" 评分 {score}" + ("，Best New Music" if payload.get("bnm") else "")
        content = (r.get("content") or "").strip()
        if content:
            lines.append(head + "：" + content[:900])
    for b in (research.get("backgrounds") or [])[:3]:
        head = f"背景 {b.get('source') or 'web'}"
        if b.get("source_url"):
            head += f"（{b['source_url']}）"
        content = (b.get("content") or "").strip()
        if content:
            lines.append(head + "：" + content[:600])
    return "\n".join(lines) if lines else "（无）"

def research_as_editorial(research: dict | None) -> dict | None:
    hits = []
    for r in (research or {}).get("reviews") or []:
        payload = r.get("payload") or {}
        hits.append({"site": r.get("source") or "review", "url": r.get("source_url") or "",
                     "summary": r.get("content") or "", "excerpts": [],
                     "score": payload.get("score"), "bnm": payload.get("bnm")})
    return {"hits": hits} if hits else None

def recent_dialogue(kb, sess: dict | None) -> str:
    """取最近几轮对话（内存优先，其次 SQLite conversation_turn）。"""
    sess = sess or {}
    recent = sess.get("recent") or []
    if not recent and sess.get("session_id"):
        try:
            recent = core.recent_turns(kb.conn, sess["session_id"], limit=8)
        except Exception:
            _log.warning("读最近对话失败 session=%s", sess.get("session_id"), exc_info=True)
            recent = []
    lines = []
    for m in recent[-8:]:
        role = "用户" if m.get("role") == "user" else "你"
        content = (m.get("content") or "").strip().replace("\n", " ")[:280]
        if content:
            lines.append(f"{role}：{content}")
    return "\n".join(lines) if lines else "（无）"

def common_block(common: dict) -> str:
    lines = []
    for key, label in (("same_artist", "同艺人"), ("same_scene", "同场景"), ("same_era", "同年代")):
        for x in common.get(key) or []:
            star = f"★{x['stars']:g}" if x.get("stars") is not None else "未评分"
            quote = f"，他写过“{x['body']}”" if x.get("body") else ""
            lines.append(f"- [{label}] 《{x['title']}》{x.get('artist') or ''}"
                         f"（{x.get('year') or '年份未知'}）{star}{quote}")
    return "\n".join(lines) if lines else "（无）"

def editorial_block(ed: dict | None, in_library: bool = False) -> str:
    """兼容旧调用：把 editorial 结果转成资料卡文本；没有就是（无）。"""
    if not ed:
        return "（无）"
    parts = []
    for h in ed.get("hits") or []:
        parts.append(f"{h.get('site')}（{h.get('url')}）：{(h.get('summary') or '')[:700]}")
        for e in (h.get("excerpts") or [])[:1]:
            parts.append("  原文片段：" + e[:420])
    return "\n".join(parts) if parts else "（无）"

def compose_rule(seed: dict, common: dict, research: dict | None,
                  my: dict | None, topic: str = "overview") -> str:
    """离线拼装：只报有来源的事实与已有原话，不编听感，不套模板。"""
    head = (f"《{seed['title']}》{seed.get('artist') or '艺人未知'}"
            f"（{seed.get('year') or '年代未知'}）。")
    if seed.get("scene"):
        head += "坐标：" + "／".join(seed["scene"][:3]) + "。"
    paras = [head]
    block = research_block(research)
    if block and block != "（无）":
        paras.append(block)
    if my:
        paras.append(f"你给过它 "
                     f"{'★' + format(my['stars'], 'g') if my.get('stars') is not None else '分'}"
                     f"：“{my.get('body') or ''}”")
    cb = common_block(common)
    if cb != "（无）":
        paras.append("你库里能对上的是：\n" + cb)
    paras.append("这次没接模型，讲不了更多听感；资料卡里有的都摆在上面了。")
    return "\n\n".join(paras)

def compose_compare_rule(sides: list[dict]) -> str:
    lines = ["这次没接模型，先把两张的已有事实并排摆出来：", ""]
    for s in sides:
        seed = s["seed"]
        head = (f"《{seed['title']}》{seed.get('artist') or ''}"
                f"（{seed.get('year') or '年代未知'}）")
        bits = [head]
        if s.get("my"):
            m = s["my"]
            bits.append(f"你评 {('★' + format(m['stars'], 'g')) if m.get('stars') is not None else '未打分'}"
                        + (f"：“{m.get('body')}”" if m.get("body") else ""))
        revs = s["research"].get("reviews") or []
        if revs:
            bits.append(f"有 {len(revs)} 条外部乐评（来源见资料卡）")
        lines.append("；".join(bits))
    return "\n".join(lines)

def compose_artist_rule(name: str, mine: list[dict]) -> str:
    head = f"{name}。"
    if mine:
        head += "你库里有：" + "；".join(
            f"《{m['title']}》"
            f"{('★' + format(m['stars'], 'g')) if m.get('stars') is not None else '未打分'}"
            for m in mine) + "。"
    else:
        head += "你还没记过他们的唱片。"
    return head + "\n\n（当前没有接模型，只能报库里的记录，讲不了他们的来路。）"
