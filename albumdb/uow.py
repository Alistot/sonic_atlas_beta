"""Unit of Work：把多步写入包进一个事务（Phase 2 / G29）。

背景：store 里各写入函数历史上"单函数即单事务"（末尾 conn.commit()）。
当多个写入函数被组合调用（如 upsert_local_album 内调 link_external_id +
save_tracks）时，中途失败会留下半成品。

方案：
- `unit_of_work(conn)` 上下文管理器：最外层用 BEGIN/COMMIT，嵌套用
  SAVEPOINT，异常时整体回滚。
- 写入函数内部的 commit 统一走 `_commit_if_standalone(conn)`：处于
  UoW 内时不提前提交，把提交权交给最外层 UoW；独立调用时行为不变。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

# 进程内嵌套标记：store 的写入函数通过它判断自己是否在 UoW 里。
# SQLite 连接本身不跨线程共享（store.connect 线程本地），单线程标记即可。
_UOW_DEPTH = 0


def in_uow() -> bool:
    return _UOW_DEPTH > 0


def _commit_if_standalone(conn: sqlite3.Connection) -> None:
    """UoW 内不提交（交给最外层），独立调用时立即提交。"""
    if not in_uow():
        conn.commit()


@contextmanager
def unit_of_work(conn: sqlite3.Connection):
    """事务边界。

    最外层进入：BEGIN IMMEDIATE，正常退出 COMMIT，异常 ROLLBACK。
    嵌套进入：SAVEPOINT，正常退出 RELEASE，异常 ROLLBACK TO + RELEASE。
    """
    global _UOW_DEPTH
    conn.commit()                      # 清掉调用方遗留的半开隐式事务
    outermost = _UOW_DEPTH == 0
    if outermost:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("SAVEPOINT uow_nested")
    _UOW_DEPTH += 1
    try:
        yield conn
    except BaseException:
        if outermost:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO uow_nested")
            conn.execute("RELEASE uow_nested")
        raise
    finally:
        _UOW_DEPTH -= 1
    if outermost:
        conn.commit()
    else:
        conn.execute("RELEASE uow_nested")
