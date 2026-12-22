"""推荐候选的目录存在性校验（Phase 6，从 RecommendAgent._verify 抽出）。

三态语义不变（委托 resolver.verify_candidate，不重写校验逻辑）：
  verified=True   → 保留，并用目录事实回填 artist/year/genres/sources；
  verified=None   → 目录不可达，保留但置信度乘 REC_VERIFY.unverified_factor 降权；
  verified=False  → 查无此片，剔除。

并发化（解 G32）：旧实现逐张串行调用 resolver，最坏 5×12s；现在用
ThreadPoolExecutor（≤max_workers 个工作线程）并发校验。相同
(fold title, fold artist, year) 只提交一次任务（调用去重），结果顺序与输入顺序
严格一致。单条超过 per_timeout 秒按"目录不可达"（None）处理，不让一个卡死的
provider 拖垮整批。

不 import src.agent；kb 只用于构造默认 MusicResolver（每线程经 kb.conn 拿到
各自的 sqlite 连接，MusicRepository.mb 也是 thread-local，跨线程安全）。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from albumdb.util import fold

from ... import config
from ..resolver import MusicResolver

_LOCAL_PREFIX = "local:"


def _is_local_source(c: dict) -> bool:
    """库内确定性事实：本地库行（library）与多源收集器产出（local:*）。

    这些候选本来就来自用户自己的数据库，存在性无疑，不需要（也不该）出网校验。
    """
    src = str(c.get("source") or "")
    return src == "library" or src.startswith(_LOCAL_PREFIX)


def _verify_one(resolver, c: dict) -> dict:
    """单条校验：委托 resolver.verify_candidate；异常按"目录不可达"处理。"""
    try:
        return resolver.verify_candidate(c.get("title") or "",
                                         c.get("artist") or "", c.get("year"))
    except Exception as e:                  # 单条失败不影响其他候选
        return {"verified": None, "checked": False, "reason": type(e).__name__}


def verify_candidates(kb, candidates: list[dict], *, max_workers: int = 4,
                      per_timeout: float = 12.0, resolver=None) -> list[dict]:
    """并发校验候选存在性。输入/输出均为 dict（与 LLM 候选形状兼容）。

    输出每条为输入 dict 的浅拷贝，附加：
      verified      True / None / False（False 的候选不出现在返回列表里）
      verify_info   resolver 原始裁决 {"verified", "reason", "checked", "failed"}
      catalog       verified=True 时的目录事实 {"title","artist","year","genres","sources"}
      confidence    按三态调整后的置信度（True 抬到 ≥0.75，None 乘降权系数）
    传 resolver 可注入假目录（测试）；默认 MusicResolver(kb)。
    """
    if not config.REC_VERIFY.get("enabled", True):
        return [dict(c) for c in candidates]

    res = resolver if resolver is not None else MusicResolver(kb)
    workers = max(1, int(max_workers))

    # 先按 (fold title, fold artist, year) 去重提交：同片只查一次目录
    futures: dict[tuple, object] = {}
    key_of: list[tuple | None] = []
    for c in candidates:
        if _is_local_source(c):
            key_of.append(None)             # 本地事实，不走目录
            continue
        key = (fold(c.get("title") or ""), fold(c.get("artist") or ""), c.get("year"))
        key_of.append(key)
        if key not in futures:
            futures[key] = None             # 占位，保证提交顺序稳定
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for key in futures:
            c = next(x for x, k in zip(candidates, key_of) if k == key)
            futures[key] = pool.submit(_verify_one, res, c)

        results: list[dict] = []
        for c, key in zip(candidates, key_of):
            r = dict(c)
            if key is None:
                r.update({"verified": True, "catalog": None,
                          "confidence": float(c.get("confidence") or 0),
                          "verify_info": {"verified": True, "checked": True,
                                          "reason": "library"}})
                results.append(r)
                continue
            try:
                info = futures[key].result(timeout=per_timeout)
            except FutureTimeout:
                info = {"verified": None, "checked": False, "reason": "verify_timeout"}
            except Exception as e:          # 兜底：result 本身抛错也按不可达处理
                info = {"verified": None, "checked": False, "reason": type(e).__name__}
            r["verify_info"] = {k: info.get(k) for k in
                                ("verified", "reason", "checked", "failed")}
            conf = float(c.get("confidence") or 0)
            if info.get("verified") is True:
                r["verified"] = True
                r["catalog"] = {"title": info.get("title"), "artist": info.get("artist"),
                                "year": info.get("year"),
                                "genres": list(info.get("genres") or []),
                                "sources": info.get("sources") or []}
                r["confidence"] = max(conf, 0.75)
            elif info.get("verified") is None:
                r["verified"] = None
                r["catalog"] = None
                r["confidence"] = conf * float(config.REC_VERIFY["unverified_factor"])
            else:
                continue                    # verified=False：查无此片，剔除
            results.append(r)
        return results
