"""全局配置：路径、模型端点、可选密钥。缺密钥不影响启动（自动降级）。"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
EXPORT_DIR = DATA_DIR / "exports"
WEB_DIR = ROOT / "web"


def _load_dotenv(path: Path) -> None:
    """极简 .env 解析（避免额外依赖）。已存在的环境变量优先。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        os.environ.setdefault(k, v)


_load_dotenv(ROOT / ".env")

_db_env = os.environ.get("ALBUMDB_PATH")
# 相对路径按项目根解析：换个目录启动也不会连到另一个空库
DB_PATH = str(Path(_db_env).expanduser() if _db_env and Path(_db_env).expanduser().is_absolute()
              else ROOT / _db_env if _db_env else DATA_DIR / "albums.db")

LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "auto")          # auto / openai / offline
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "deepseek-chat")
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "60"))
# 推理型模型（deepseek-v4 / o 系列）默认把预算全花在 thinking 上：同样的结构化输出，
# 关掉推理 4 秒返回，开着要 30 秒以上且 content 还是空的。默认关，需要深想时再打开。
LLM_THINK = os.environ.get("LLM_THINK", "0") not in ("0", "", "false", "False")

TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "")
# 可选音乐目录：有密钥才启用，没有不影响解析（MusicBrainz + iTunes 免密钥即可工作）
DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN", "")
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")

# 专辑识别（Resolver）阈值：显式列在这里，便于基准集调参与评审
RESOLVER = {
    "match_threshold": 0.68,      # ≥ 此分才自动匹配
    "partial_threshold": 0.50,    # 低于 match 但高于此分：疑似实体、信息不全
    "margin": 0.10,               # 第一名与第二名差距小于此值 → 多候选，交用户确认
    "title_ratio_min": 0.72,      # 标题相似度低于此值直接丢弃该候选
    "max_candidates": 5,          # 交给用户确认的最大候选数
    "cache_ttl_days": 14.0,       # 资料缓存有效期
}

MB_USER_AGENT = os.environ.get("MB_USER_AGENT", "AlbumDB/0.2 ( mailto:albumdb@example.com )")

# 推荐打分权重（2.1 三阶段：声音相似 / 口味契合 / 新鲜度 / 负向偏好 / 跨流派探索 / 反馈）
REC_WEIGHTS = {
    "sonic_similarity": 0.28,   # 与种子专辑的声音坐标重合度
    "taste_compatibility": 0.18,  # 与历史评价、偏好记忆的契合
    "novelty": 0.12,            # 新颖度（没听过的艺人/流派）
    "negative_preference": 0.14,  # 避开明确不喜欢的特征
    "exploration": 0.10,        # 跨流派探索
    "confidence": 0.08,         # 候选自身置信度（含目录校验结果）
    "feedback": 0.10,           # 历史采纳/拒绝/忽略与重复推荐惩罚
}
REC_PENALTY = {"repeat_days": 30, "repeat": 0.45, "ignore_streak": 0.12, "same_artist": 0.25}
# 推荐候选必须经过真实目录校验；网络全不可达时标 unverified 并降权，不冒充已验证
REC_VERIFY = {"enabled": True, "unverified_factor": 0.55, "min_confidence": 0.55}
# 排序模式（Phase 6 ranker）：在 REC_WEIGHTS 上乘倍率再归一化（和恒为 1）。
# balanced 不乘 = 历史主线行为；exploration 多推没听过的路子；production 求稳。
REC_MODE_MULTIPLIERS = {
    "balanced": {},
    "exploration": {"novelty": 2.5, "exploration": 3.0, "taste_compatibility": 0.5},
    "production": {"taste_compatibility": 2.0, "confidence": 1.3,
                   "novelty": 0.3, "exploration": 0.3},
}
