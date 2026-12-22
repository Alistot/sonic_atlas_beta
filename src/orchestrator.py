"""Interaction Layer：意图路由 → Agent 分发 → 会话记忆（内存 + SQLite）。

从 server.py 抽出来，便于单测（不依赖 FastAPI / 真实 LLM / 真实库）：
- 路由只跑一次：调用方传 routed，就不在 dispatch 里再跑一次；
- 待确认候选（resolver_pick / album_pick / manual_album / confirm_delete）在这里接续；
- 同一 session 的请求串行化（每会话一把 RLock），避免线程池并发交错改写 pending；
- 每轮对话写入 conversation_turn，内存保留最近 12 轮；首次加载从 SQLite 接回
  last_album / pending / confirm_delete / 最近对话，进程重启后指代仍成立；
- Phase 3：每次 dispatch 生成 AgentTask（task_id 贯穿日志/SSE），执行轨迹
  落库 task_trace（重启可查，解 G12），标准化响应见 src/agent/base.py。
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime

from .agent.base import AgentContext
from .agent.chat_agent import ChatAgent
from .agent.correct_agent import CorrectAgent
from .agent.ingest_agent import IngestAgent, parse_selection
from .agent.recommend_agent import RecommendAgent
from .agent.router import route
from .core.schemas import AgentTask, PendingState, RoutedIntent, validate_logged
from albumdb import store as db

_log = logging.getLogger(__name__)


class Orchestrator:
    def __init__(self, kb, llm=None, route_fn=None, sessions=None):
        self.kb = kb
        self.llm = llm
        self.route_fn = route_fn or route
        self.sessions: dict[str, dict] = sessions if sessions is not None else {}
        self._locks_guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    def _session_lock(self, session_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._locks[session_id] = lock
            return lock

    def _get_session(self, session_id: str) -> dict:
        sess = self.sessions.get(session_id)
        if sess is not None:
            return sess
        sess = {"pending": None, "history": [], "recent": [], "session_id": session_id}
        # 重启后从 SQLite 接回上一张专辑、待确认候选、删除确认与最近对话
        try:
            saved = db.get_session_state(self.kb.conn, session_id) or {}
            if saved.get("last_album"):
                sess["last_album"] = saved["last_album"]
            if saved.get("pending"):
                sess["pending"] = saved["pending"]
            if saved.get("confirm_delete") is not None:
                sess["confirm_delete"] = saved["confirm_delete"]
            turns = db.recent_turns(self.kb.conn, session_id, limit=24)
            if turns:
                sess["recent"] = [{"role": t["role"], "content": t["content"]} for t in turns]
        except Exception:
            _log.warning("恢复会话 %s 的持久化状态失败，从空白会话开始", session_id, exc_info=True)
        self.sessions[session_id] = sess
        return sess

    def dispatch(self, message: str, session_id: str, routed: dict | None = None,
                 task_out: dict | None = None) -> dict:
        # 同一会话串行执行：pending 状态机与会话字典不是并发安全的
        with self._session_lock(session_id):
            return self._dispatch(message, session_id, routed, task_out)

    def _dispatch(self, message: str, session_id: str, routed: dict | None = None,
                  task_out: dict | None = None) -> dict:
        kb, llm = self.kb, self.llm
        sess = self._get_session(session_id)
        sess["session_id"] = session_id
        pending = sess.get("pending")

        routed = dict(routed) if routed else self.route_fn(message, llm)
        # 边界校验（G8）：routed 协议在此唯一收口；校验失败记 ERROR 不阻断
        validate_logged(RoutedIntent, routed, where="dispatch.routed")
        if sess.get("pending"):
            validate_logged(PendingState, sess["pending"], where="dispatch.pending_loaded")

        # 待确认的候选 + 用户回序号/标题 → 回到原流程
        if pending and pending.get("kind") in ("resolver_pick", "album_pick"):
            cands = pending.get("candidates") or []
            chosen, idx = None, parse_selection(message)
            if idx and 1 <= idx <= len(cands):
                chosen = cands[idx - 1]
            elif cands:
                t = (message or "").strip().strip("《》")
                chosen = next((c for c in cands
                               if (c.get("title") or "").strip().lower() == t.lower()), None)
            if pending.get("reason") == "correct":
                if idx:
                    routed = {**routed, "intent": "correct"}
            elif chosen is not None:
                intent0 = pending.get("intent") or "ingest"
                routed = {**routed, "intent": intent0, "resolver_choice": chosen}
                if pending.get("compare"):
                    routed["compare"] = True
                    if pending.get("compare_other"):
                        routed["compare_other"] = pending["compare_other"]
        # 手动建档确认
        if pending and pending.get("kind") == "manual_album":
            routed = {**routed, "intent": "ingest"}
        # 删除确认：这句话常常只有"确认删除"四个字，必须靠 pending 接住
        if pending and pending.get("kind") == "confirm_delete":
            routed = {**routed, "intent": "correct", "action": "delete_album"}
            if pending.get("album_id"):
                sess["last_album_id"] = pending["album_id"]

        intent = routed["intent"]
        task = AgentTask(
            task_id=uuid.uuid4().hex[:16], session_id=session_id,
            user_input=message, intent=intent, status="running")
        if task_out is not None:
            # 流式场景（stream_dispatch）：task 在 agent 执行前就交给调用方，
            # 调用方据此轮询 task.trace 实现逐事件推送
            task_out["task"] = task
        llm_calls_before = getattr(llm, "calls", 0) if llm else 0
        t0 = time.monotonic()
        # 统一 Agent 接口（G9）：编排层只认 run_task(ctx)，分派表替代 elif 链
        ctx = AgentContext(task=task, message=message, routed=routed,
                           pending=pending, sess=sess, kb=kb, llm=llm)
        if intent == "ingest":
            response = IngestAgent(kb, llm).run_task(ctx)
        elif intent == "correct":
            response = CorrectAgent(kb, llm).run_task(ctx)
        elif intent == "recommend":
            response = RecommendAgent(kb, llm).run_task(ctx)
        else:
            response = ChatAgent(kb, llm).run_task(ctx)
        duration_ms = int((time.monotonic() - t0) * 1000)
        llm_calls = max(0, (getattr(llm, "calls", 0) - llm_calls_before)) if llm else 0

        # trace 落库（G12）：steps/耗时/调用计数持久化，重启可查。
        # 失败只告警不阻断——轨迹观测是尽力而为，不能影响主链路。
        try:
            db.save_task_trace(
                kb.conn, task_id=task.task_id, session_id=session_id,
                agent=response.agent, intent=intent, status="done",
                steps=response.trace or [],
                evidence=response.data.get("evidence") if isinstance(response.data, dict) else None,
                llm_calls=llm_calls, provider_calls=0,
                total_duration_ms=duration_ms)
        except Exception:
            _log.warning("task %s 轨迹落库失败", task.task_id, exc_info=True)

        data = response.data or {}
        new_pending = data.get("pending")
        if new_pending:
            validate_logged(PendingState, new_pending, where="dispatch.pending_new")
            sess["pending"] = new_pending
        elif intent in ("ingest", "correct") and (data.get("album_id") or data.get("deleted_album")):
            sess["pending"] = None
        elif pending and routed.get("resolver_choice") and not data.get("compare_missing"):
            sess["pending"] = None
        if data.get("album_id"):
            sess["last_album_id"] = data["album_id"]
        if intent == "album_chat" and data.get("facts"):
            sess["last_album"] = data["facts"]
        if intent in ("ingest", "correct") and data.get("album"):
            sess["last_album"] = {**data["album"], "rgid": data["album"].get("rgid")}
        if new_pending and new_pending.get("kind") == "confirm_delete":
            sess["confirm_delete"] = new_pending.get("album_id")
        if data.get("deleted_album"):
            sess.pop("confirm_delete", None)

        # 跨轮上下文落盘：last_album / pending / confirm_delete 供进程重启后接续
        try:
            db.set_session_state(kb.conn, session_id, "last_album", sess.get("last_album") or {})
            db.set_session_state(kb.conn, session_id, "pending", sess.get("pending"))
            db.set_session_state(kb.conn, session_id, "confirm_delete",
                                 sess.get("confirm_delete"))
        except Exception:
            _log.warning("会话 %s 状态落盘失败", session_id, exc_info=True)

        # 对话记忆：内存最近 12 轮 + SQLite 落盘
        sess.setdefault("recent", [])
        sess["recent"] = (sess["recent"] + [
            {"role": "user", "content": message},
            {"role": "assistant", "content": response.message},
        ])[-24:]
        try:
            db.add_turn(kb.conn, session_id, "user", message, intent)
            db.add_turn(kb.conn, session_id, "assistant", response.message, response.intent)
        except Exception:
            _log.warning("会话 %s 对话轮次落盘失败", session_id, exc_info=True)

        sess.setdefault("history", []).append({
            "at": datetime.now().isoformat(timespec="seconds"),
            "user": message, "intent": intent})
        sess["history"] = sess["history"][-20:]
        return {"intent": intent, "routed": routed, "reply": response,
                "task_id": task.task_id, "task": task}

    def stream_dispatch(self, message: str, session_id: str,
                        routed: dict | None = None,
                        poll_interval: float = 0.15):
        """流式编排：生成 SSE 事件 dict 序列（Phase 6 / G12 实时化）。

        - intent → task → trace（边执行边推，来自 task.trace 共享列表）→
          message → done；异常产出 {"type": "error"} 事件。
        - 后台线程执行 dispatch（会话锁仍保证同一会话串行）；trace 事件
          依赖 agent 写入 task.trace（目前 RecommendAgent 支持 sink），
          其余 agent 的 trace 在完成后一次性补发，语义不丢。
        """
        routed = dict(routed) if routed else self.route_fn(message, self.llm)
        yield {"type": "intent", "intent": routed.get("intent"),
               "confidence": routed.get("confidence"),
               "source": routed.get("source", "rule")}

        holder: dict = {}
        box: dict = {}
        evt = threading.Event()

        def worker():
            try:
                box["result"] = self.dispatch(message, session_id, routed,
                                              task_out=holder)
            except BaseException as exc:      # 与旧 SSE 兜底语义一致：真实异常回传
                box["error"] = exc
            finally:
                evt.set()

        threading.Thread(target=worker, daemon=True).start()

        emitted = 0
        task_announced = False
        while True:
            task = holder.get("task")
            if task is not None:
                if not task_announced:
                    yield {"type": "task", "task_id": task.task_id,
                           "intent": task.intent}
                    task_announced = True
                tr = task.trace
                while emitted < len(tr):
                    yield tr[emitted]
                    emitted += 1
            if evt.wait(poll_interval):
                break

        # 收尾：task 事件与剩余 trace 一次性补发（快速完成的任务可能在
        # 轮询循环里一次都没被观察到）
        task = holder.get("task")
        if task is not None and not task_announced:
            yield {"type": "task", "task_id": task.task_id, "intent": task.intent}
            task_announced = True
        if task is not None:
            tr = task.trace
            while emitted < len(tr):
                yield tr[emitted]
                emitted += 1

        if "error" in box:
            exc = box["error"]
            yield {"type": "error",
                   "message": f"{type(exc).__name__}: {exc}"}
            return
        result = box["result"]
        response = result["reply"]
        # 非共享 trace 的 agent（chat/ingest/correct）：完成后一次性补发
        if task is None or response.trace is not task.trace:
            for ev in (response.trace or []):
                yield ev
        yield {"type": "message", "text": response.message,
               "data": response.data, "intent": response.intent,
               "mode": getattr(self.llm, "provider", None)}
        yield {"type": "done", "at": datetime.now().isoformat(timespec="seconds")}
