"""推荐引擎（Phase 6）：多源候选收集 / 目录校验 / 纯确定性排序。

依赖方向：本包属 domain 层，可被 src.agent 引用，但绝不 import src.agent。
"""
from .candidates import collect_local_candidates
from .ranker import rank
from .verifier import verify_candidates

__all__ = ["collect_local_candidates", "rank", "verify_candidates"]
