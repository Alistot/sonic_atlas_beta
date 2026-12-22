"""HTTP 服务：SSE 对话、Excel 下载、健康检查。

Agent 全部在服务端跑；前端只负责说话和展示轨迹。
"""
from __future__ import annotations

import json
import logging
import sys
import traceback
from datetime import datetime
from pathlib import Path

try:
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
    from fastapi.staticfiles import StaticFiles
except ModuleNotFoundError as e:  # 用错解释器时给出可直接执行的下一步，而不是裸 traceback
    sys.stderr.write(
        f"\n启动失败：当前解释器 {sys.executable} 缺少依赖 `{e.name}`。\n"
        f"用项目自带脚本启动即可（会自动挑选/创建可用的解释器）：\n"
        f"    cd {Path(__file__).resolve().parents[1]} && ./run.sh\n"
        f"或手动装到当前解释器：\n"
        f"    {sys.executable} -m pip install -r requirements.txt\n\n"
    )
    raise SystemExit(2)

from pydantic import BaseModel  # noqa: E402

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from albumdb import store as db  # noqa: E402
from albumdb.logging_setup import setup_logging  # noqa: E402
from src import config  # noqa: E402
from src.agent import tools  # noqa: E402
from src.agent.external import provider_status  # noqa: E402
from src.agent.llm import LLMError, get_llm  # noqa: E402
from src.agent.router import route  # noqa: E402
from src.orchestrator import Orchestrator  # noqa: E402
from src.export.excel_export import export_reviews  # noqa: E402
from src.knowledge_base.knowledge_base import KnowledgeBase  # noqa: E402
from src.knowledge_base.analysis import profile_view  # noqa: E402

app = FastAPI(title="Sonic Atlas", version="0.3.0")
LOG_FILE = setup_logging()
log = logging.getLogger("sonic_atlas.server")
kb = KnowledgeBase(config.DB_PATH)
llm = get_llm()

if llm.available and not llm.probe():
    print(f"[LLM] 已配置但不可用 → {llm.last_error}", file=sys.stderr, flush=True)
    print("[LLM] 本体继续以离线规则模式运行，功能不受影响。", file=sys.stderr, flush=True)
elif not llm.available:
    print("[LLM] 未配置 key，离线规则模式。", file=sys.stderr, flush=True)
else:
    print(f"[LLM] 已连通：{llm.model} @ {llm.base_url}", file=sys.stderr, flush=True)
    if llm.endpoint_note:
        print(f"[LLM] 注意：{llm.endpoint_note}", file=sys.stderr, flush=True)

orchestrator = Orchestrator(kb, llm)
SESSIONS: dict[str, dict] = orchestrator.sessions

if config.WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(config.WEB_DIR)), name="static")


class ChatIn(BaseModel):
    message: str
    session_id: str = "default"


def sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def dispatch(message: str, session_id: str, routed: dict | None = None) -> dict:
    """兼容旧调用：实际逻辑在 Orchestrator（Interaction Layer）。"""
    return orchestrator.dispatch(message, session_id, routed)


@app.get("/api/health")
def health():
    counts = db.health_counts(kb.conn)
    return {"ok": True, "llm": llm.describe(), "external": provider_status(),
            "counts": counts, "fts": db.fts_status(kb.conn),
            "log_file": str(LOG_FILE) if LOG_FILE else None,
            "tools": tools.describe_tools()}


@app.post("/api/chat")
def chat(body: ChatIn):
    def gen():
        try:
            routed = route(body.message, llm)
            yield sse({"type": "intent", "intent": routed["intent"],
                       "confidence": routed.get("confidence"),
                       "source": routed.get("source", "rule")})
            result = dispatch(body.message, body.session_id, routed)
            reply = result["reply"]
            task_id = result.get("task_id")
            if task_id:
                # 任务标识先于 trace 事件：前端可凭它查询完整轨迹（/api/tasks/{id}/trace）
                yield sse({"type": "task", "task_id": task_id, "agent": reply.intent})
            for t in reply.trace:
                yield sse(t)
            yield sse({"type": "message", "text": reply.message, "data": reply.data,
                       "intent": reply.intent, "mode": llm.provider})
            yield sse({"type": "done", "at": datetime.now().isoformat(timespec="seconds")})
        except LLMError as e:
            yield sse({"type": "error", "message": f"模型调用失败：{e}"})
        except Exception as e:  # 兜底：把真实异常回传，不吞
            traceback.print_exc()
            yield sse({"type": "error", "message": f"{type(e).__name__}: {e}"})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/tasks/{task_id}/trace")
def get_task_trace(task_id: str):
    """任务执行轨迹查询（Phase 3 / G12：trace 落库后重启仍可查）。"""
    row = db.get_task_trace(kb.conn, task_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"任务 {task_id} 无轨迹记录")
    return {"ok": True, "trace": row}


@app.get("/api/tasks")
def list_task_traces(session_id: str | None = None, limit: int = 50):
    return {"ok": True, "traces": db.recent_task_traces(kb.conn, session_id=session_id,
                                                        limit=min(limit, 200))}


@app.get("/api/export.xlsx")
def export_xlsx():
    try:
        path = export_reviews(kb)
    except Exception as e:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=500)
    return FileResponse(path, filename=Path(path).name,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/albums")
def albums(limit: int = 50):
    return {"ok": True, "albums": [
        c.model_dump() for c in kb.music.query(limit=limit, order="rating")]}


@app.get("/api/albums/{album_id}")
def album_detail(album_id: int):
    """专辑档案：基础事实 + 你的评价版本链 + 维度 + 别名/曲目/曲目评价。"""
    prof = db.album_profile(kb.conn, album_id)
    if not prof:
        return JSONResponse({"ok": False, "error": f"专辑 {album_id} 不存在"}, status_code=404)
    prof = {**prof, "aliases": db.list_aliases(kb.conn, album_id),
            "tracks": db.get_tracks(kb.conn, album_id),
            "track_reviews": db.list_track_reviews(kb.conn, album_id),
            "external_ids": db.external_ids(kb.conn, album_id)}
    return {"ok": True, "album": prof}


class AlbumCreateIn(BaseModel):
    title: str
    artist: str = ""
    year: int | None = None
    genres: list[str] | None = None
    alias: str | None = None


@app.post("/api/albums")
def album_create(body: AlbumCreateIn):
    """手动创建本地专辑实体（不走外部目录），之后可以补外部 ID 与评价。"""
    title, artist = (body.title or "").strip(), (body.artist or "").strip()
    if not title:
        return JSONResponse({"ok": False, "error": "title 不能为空"}, status_code=400)
    aid, created = db.upsert_local_album(kb.conn, {
        "title": title, "artist": artist, "year": body.year, "type": "Album",
        "genres": body.genres or [], "secondary_types": [], "external": [], "tracks": []})
    if body.alias:
        db.add_alias(kb.conn, aid, body.alias, source="user")
    return {"ok": True, "album_id": aid, "created": created,
            "album": db.album_profile(kb.conn, aid)}


class AliasIn(BaseModel):
    alias: str
    source: str = "user"


@app.post("/api/albums/{album_id}/aliases")
def album_alias_add(album_id: int, body: AliasIn):
    if not db.album_exists(kb.conn, album_id):
        return JSONResponse({"ok": False, "error": f"专辑 {album_id} 不存在"}, status_code=404)
    an = db.add_alias(kb.conn, album_id, body.alias, source=body.source)
    if not an:
        return JSONResponse({"ok": False, "error": "alias 不能为空"}, status_code=400)
    return {"ok": True, "aliases": db.list_aliases(kb.conn, album_id)}


class TrackReviewIn(BaseModel):
    track_title: str
    body: str
    rating: float | None = None
    track_id: int | None = None


@app.post("/api/albums/{album_id}/track-reviews")
def track_review_add(album_id: int, body: TrackReviewIn):
    if not db.album_exists(kb.conn, album_id):
        return JSONResponse({"ok": False, "error": f"专辑 {album_id} 不存在"}, status_code=404)
    if not (body.track_title or "").strip() or not (body.body or "").strip():
        return JSONResponse({"ok": False, "error": "track_title 与 body 必填"}, status_code=400)
    rid = db.add_track_review(kb.conn, album_id, body.track_title, body.body,
                              rating=body.rating, track_id=body.track_id)
    return {"ok": True, "track_review_id": rid,
            "track_reviews": db.list_track_reviews(kb.conn, album_id)}


# ---------- 偏好记忆 ----------

class PreferenceIn(BaseModel):
    statement: str
    kind: str = "taste"
    polarity: int = 1
    basis: str = "explicit"
    confidence: float | None = None
    evidence_review_ids: list[int] | None = None


@app.get("/api/preferences")
def preferences(include_dismissed: bool = True, refresh: bool = True):
    """查看长期偏好。默认先按当前评价重算推断项（幂等），再返回全部（含已忽略）。"""
    from src.knowledge_base.analysis import preference_memory as pm
    if refresh:
        try:
            pm.derive(kb.conn)
        except Exception:
            log.warning("重算推断型偏好失败，返回已有记录", exc_info=True)
    return {"ok": True, "memories": db.list_preference_memories(
        kb.conn, include_dismissed=include_dismissed)}


@app.post("/api/preferences")
def preference_add(body: PreferenceIn):
    try:
        mid, created = db.add_preference_memory(
            kb.conn, body.statement, kind=body.kind, polarity=body.polarity,
            basis=body.basis, confidence=body.confidence,
            evidence=body.evidence_review_ids or [])
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"ok": True, "id": mid, "created": created}


class PreferencePatch(BaseModel):
    statement: str | None = None
    kind: str | None = None
    polarity: int | None = None
    status: str | None = None
    confidence: float | None = None


@app.patch("/api/preferences/{memory_id}")
def preference_patch(memory_id: int, body: PreferencePatch):
    if body.status and body.status not in ("active", "dismissed"):
        return JSONResponse({"ok": False, "error": "status 只允许 active/dismissed"}, status_code=400)
    row = db.update_preference_memory(kb.conn, memory_id, **body.model_dump())
    if not row:
        return JSONResponse({"ok": False, "error": f"偏好 {memory_id} 不存在"}, status_code=404)
    return {"ok": True, "memory": row}


@app.get("/api/profile")
def profile(refresh: bool = True):
    """用户画像：结构化统计 + 规则综述（快，不调模型）。"""
    try:
        return {"ok": True, **profile_view.collect(kb, refresh=refresh)}
    except Exception as e:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=500)


@app.post("/api/profile/generate")
def profile_generate():
    """生成用户画像：有模型时写自然语言版；离线退回规则综述并注明来源。"""
    try:
        data = profile_view.collect(kb, refresh=True)
    except Exception as e:
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=500)
    source, note = "rule", ""
    if llm and llm.available:
        try:
            data["narrative"] = profile_view.narrative(llm, data)
            source = "llm"
        except Exception as e:
            note = f"模型生成失败，已用规则综述（{type(e).__name__}: {e}）"
    else:
        note = "当前是离线规则模式，画像由确定性规则归纳。"
    if "narrative" not in data:
        data["narrative"] = data.get("summary") or ""
    return {"ok": True, **data, "narrative": data["narrative"], "source": source, "note": note}


@app.delete("/api/preferences/{memory_id}")
def preference_delete(memory_id: int):
    if not db.delete_preference_memory(kb.conn, memory_id):
        return JSONResponse({"ok": False, "error": f"偏好 {memory_id} 不存在"}, status_code=404)
    return {"ok": True, "deleted": memory_id}


# ---------- 音乐关系 ----------

class RelationshipIn(BaseModel):
    source_entity: str
    target_entity: str
    relationship_type: str
    source: str | None = None
    source_url: str | None = None
    confidence: float | None = None


@app.get("/api/relationships")
def relationships(entity: str | None = None, relationship_type: str | None = None):
    return {"ok": True, "relationships": db.get_relationships(
        kb.conn, entity=entity, relationship_type=relationship_type)}


@app.post("/api/relationships")
def relationship_add(body: RelationshipIn):
    try:
        rid = db.add_relationship(kb.conn, body.source_entity, body.target_entity,
                                  body.relationship_type, source=body.source,
                                  source_url=body.source_url, confidence=body.confidence)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"ok": True, "id": rid}


class DeleteIn(BaseModel):
    confirm: bool = False


@app.post("/api/albums/{album_id}/delete")
def album_delete(album_id: int, body: DeleteIn):
    """删专辑（含其全部评价）。必须显式 confirm=true，删前自动落 JSON 备份。"""
    preview = db.album_delete_preview(kb.conn, album_id)
    if not preview:
        return JSONResponse({"ok": False, "error": f"专辑 {album_id} 不存在"}, status_code=404)
    if not body.confirm:
        return JSONResponse({"ok": False, "need_confirm": True,
                             "title": preview["title"], "reviews": preview["reviews"]},
                            status_code=409)
    try:
        path = db.delete_album(kb.conn, album_id)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=404)
    return {"ok": True, "backup": str(path)}


@app.get("/api/reviews")
def reviews(limit: int = 300):
    """评价管理列表：所有评价版本，带专辑信息与是否当前生效。"""
    return {"ok": True, "reviews": db.list_review_versions(kb.conn, limit)}


class ReviewDeleteIn(BaseModel):
    confirm: bool = False


@app.post("/api/reviews/{review_id}/delete")
def review_delete(review_id: int, body: ReviewDeleteIn):
    """删单条评价（可只删一次改口，不动专辑本身）。必须 confirm=true，删前落 JSON 备份。"""
    row = db.review_brief(kb.conn, review_id)
    if not row:
        return JSONResponse({"ok": False, "error": f"评价 {review_id} 不存在"}, status_code=404)
    if not body.confirm:
        return JSONResponse({"ok": False, "need_confirm": True, "review_id": row["id"],
                             "album_id": row["album_id"], "title": row["title"],
                             "stars": row["rating"]}, status_code=409)
    try:
        res = db.delete_review(kb.conn, review_id)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=404)
    return {"ok": True, **res}


class FeedbackIn(BaseModel):
    album_id: int | None = None
    mb_rg_id: str | None = None
    action: str = "ignored"          # accepted / rejected / ignored
    note: str | None = None


@app.post("/api/feedback")
def feedback(body: FeedbackIn):
    """采纳/忽略回写：更新最近一次 rec_event，并同步物化统计。"""
    if body.action not in ("accepted", "rejected", "ignored"):
        return JSONResponse({"ok": False, "error": "action 只允许 accepted/rejected/ignored"},
                            status_code=400)
    if body.album_id is None and not body.mb_rg_id:
        return JSONResponse({"ok": False, "error": "缺少 album_id 或 mb_rg_id"}, status_code=400)

    updated = db.record_feedback(kb.conn, body.album_id, body.mb_rg_id,
                                 body.action, body.note)
    return {"ok": True, "recorded": body.action, "updated_event": updated}


# ---------- 记忆系统（Phase 5）：口味画像快照 ----------

from albumdb.repositories.profile_snapshots import (  # noqa: E402
    list_profile_snapshots as _list_profile_snapshots,
    snapshot_diff as _snapshot_diff,
)
from src.knowledge_base.analysis.memory_manager import MemoryManager  # noqa: E402

_memory: MemoryManager | None = None


def _memory_manager() -> MemoryManager:
    """绑定当前 kb 的记忆门面；kb 被替换（测试/重连）时重建，working 层随之刷新。"""
    global _memory
    if _memory is None or _memory.kb is not kb:
        _memory = MemoryManager(kb)
    return _memory


@app.get("/api/memory/snapshots")
def memory_snapshots(limit: int = 100):
    """口味画像快照列表（含完整 payload），按时间倒序。"""
    return {"ok": True, "snapshots": _list_profile_snapshots(
        kb.conn, limit=min(max(1, limit), 500))}


@app.post("/api/memory/snapshot")
def memory_snapshot_create(note: str | None = None):
    """手动生成一份口味画像快照。"""
    res = _memory_manager().snapshot(note=note)
    return {"ok": True, "snapshot_id": res["snapshot_id"],
            "stats": res["profile"].get("stats")}


@app.get("/api/memory/snapshots/{snapshot_id}/diff")
def memory_snapshot_diff(snapshot_id: int, against: int | None = None):
    """两份快照对比（口味演变）。against 缺省取相邻旧快照；快照不足两个时
    返回结构化失败而非 500。"""
    rows = _list_profile_snapshots(kb.conn)
    if against is None:
        idx = next((i for i, r in enumerate(rows) if r["id"] == snapshot_id), None)
        if idx is None:
            return JSONResponse({"ok": False, "reason": f"快照 {snapshot_id} 不存在"},
                                status_code=404)
        if idx + 1 >= len(rows):
            return JSONResponse(
                {"ok": False,
                 "reason": f"快照 {snapshot_id} 是最早的记录，没有更旧的快照可比"},
                status_code=200)
        against = rows[idx + 1]["id"]
    elif not any(r["id"] == against for r in rows):
        return JSONResponse({"ok": False, "reason": f"快照 {against} 不存在"},
                            status_code=404)
    d = _snapshot_diff(kb.conn, against, snapshot_id)
    if not d.get("ok"):
        return JSONResponse(d, status_code=404)
    return {"ok": True, "diff": d}


@app.get("/")
def index():
    f = config.WEB_DIR / "index.html"
    if not f.exists():
        return JSONResponse({"error": "web/index.html 不存在"}, status_code=404)
    return FileResponse(f)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8000)
