"""数据访问层：写入、去重、多维检索、统计。

对外只暴露函数，不暴露 SQL 给 agent —— agent 调工具，不直接跑 SQL。

兼容门面：实现按领域拆分到 albumdb/repositories/ 下（connection 连接层 +
各领域模块），这里显式重导出全部公开函数与既有路径依赖的符号，
保证 `from albumdb import store` / `from albumdb.store import X` / `store.foo(...)`
等既有调用点不受影响。
"""
from __future__ import annotations

import sys
from types import ModuleType

from .util import canon_genre, lang_display, norm_key, norm_title
from .uow import _commit_if_standalone, unit_of_work
from .repositories import albums as _albums_mod
from .repositories import conversations as _conversations_mod
from .repositories import connection as _connection_mod
from .repositories import preferences as _preferences_mod
from .repositories import recommendations as _recommendations_mod
from .repositories import relationships as _relationships_mod
from .repositories import reviews as _reviews_mod
from .repositories import stats as _stats_mod
from .repositories.connection import (
    DELETED_DIR,
    DEFAULT_DB,
    SCHEMA_PATH,
    _apply_migrations,
    _default_db,
    _ensure_columns,
    connect,
    ensure_fts_index,
    fts_status,
    now,
    reset_index,
)
from .repositories._common import _effective_review_sql
from .repositories.albums import (
    _date_precision,
    _fmt_album,
    _upsert_artist,
    _upsert_local_album_body,
    add_alias,
    add_research,
    album_exists,
    album_mb_rg_id,
    album_profile,
    export_album_rows,
    external_ids,
    find_album_id_by_longest_title,
    find_by_alias,
    find_by_external_id,
    find_duplicate,
    get_tracks,
    health_counts,
    link_external_id,
    list_aliases,
    load_research,
    query_albums,
    save_tracks,
    set_album_mb_rg_id_if_missing,
    upsert_album,
    upsert_local_album,
)
from .repositories.artist_aliases import (
    artist_alias_hits,
    find_artist_alias,
    save_artist_alias,
)
from .repositories.reviews import (
    add_review,
    add_track_review,
    album_delete_preview,
    all_review_ids,
    amend_review,
    artist_best_ratings,
    delete_album,
    delete_review,
    effective_genre_rows,
    effective_insight_rows,
    export_review_rows,
    latest_review,
    list_review_versions,
    list_track_reviews,
    query_reviews,
    restore_album,
    review_brief,
    review_count,
    review_dims,
)
from .repositories.preferences import (
    _fmt_pref,
    add_preference_memory,
    delete_preference_memory,
    list_preference_memories,
    update_preference_memory,
)
from .repositories.relationships import (
    add_relationship,
    get_relationships,
)
from .repositories.recommendations import (
    album_stats_row,
    feedback_actions,
    log_recommendation,
    record_feedback,
)
from .repositories.conversations import (
    add_turn,
    get_session_state,
    recent_turns,
    set_session_state,
)
from .repositories.stats import (
    all_genre_names,
    stats,
)
from .repositories.task_trace import (
    get_task_trace,
    recent_task_traces,
    save_task_trace,
)


# ---------------------------------------------------------------- 兼容垫片
# 拆分前整个 store 是单一命名空间：外部（tests/conftest.py 的 DELETED_DIR、
# tests/test_uow_atomicity.py 的 save_tracks 等）可 monkeypatch store.X，
# 内部调用点随之改变。拆分后实现住在 repositories/*，为保持该语义，
# 对门面属性的赋值同步回持有同名符号的实现模块。
_REPOS_MODULES = (
    _connection_mod, _albums_mod, _reviews_mod, _preferences_mod,
    _relationships_mod, _recommendations_mod, _conversations_mod, _stats_mod,
    sys.modules["albumdb.repositories.task_trace"],
)


class _StoreFacadeModule(ModuleType):
    def __setattr__(self, name, value):
        for _mod in _REPOS_MODULES:
            if name in vars(_mod):
                setattr(_mod, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _StoreFacadeModule
