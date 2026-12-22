"""知识库门面：连接管理 + 一套仓储/检索/分析器，上层只依赖这个对象。

连接按线程持有（thread-local）：FastAPI 同步路由/SSE 生成器跑在线程池里，
共享单个 sqlite3.Connection 会出现事务交错；WAL 下每线程一条连接、各写各的 commit，
只初始化一次 schema / 迁移 / FTS 校验。
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from .. import config
from .database.connection import connect, init_db
from .models.preference import PreferenceProfile
from .repositories.music_repository import MusicRepository
from .repositories.review_repository import ReviewRepository
from .retrieval.rag import Retriever
from .analysis.preference_analyzer import PreferenceAnalyzer


class KnowledgeBase:
    def __init__(self, db_path: str | None = None):
        self.db_path = str(db_path or config.DB_PATH)
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._initialized = False
        self._closed = False

        # 触发首条连接与 schema 初始化（原构造时行为一致）
        self.conn

        self.music = MusicRepository(self)
        self.reviews = ReviewRepository(self)
        self.retriever = Retriever(self)
        self.analyzer = PreferenceAnalyzer(self)

    @property
    def conn(self) -> sqlite3.Connection:
        """当前线程的数据库连接；首次使用该线程时创建。"""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        if self._closed:
            raise RuntimeError("KnowledgeBase 已关闭")
        conn = connect(self.db_path, init=False)
        with self._init_lock:
            if not self._initialized:
                init_db(conn)
                self._initialized = True
        with self._conns_lock:
            self._conns.append(conn)
        self._local.conn = conn
        return conn

    def close(self) -> None:
        """关闭所有线程创建的连接（测试/进程退出用）。"""
        self._closed = True
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass
        self._local = threading.local()

    # ---- 画像 ----
    def profile(self) -> PreferenceProfile:
        return self.analyzer.analyze()

    # ---- 推荐日志 ----
    def log_recommendation(self, album_id: int | None, *, trigger: str, rank: int,
                           score: float, breakdown: dict, reason: str,
                           action: str = "shown", mb_rg_id: str | None = None) -> int:
        from albumdb import store as db
        return db.log_recommendation(
            self.conn, album_id, trigger=trigger, rank=rank, score=score,
            breakdown=breakdown, reason=reason, action=action, mb_rg_id=mb_rg_id)
