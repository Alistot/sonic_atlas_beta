"""统一日志配置：stderr + 滚动文件（data/logs/sonic_atlas.log）。

幂等：重复调用不会叠加 handler。级别用环境变量 LOG_LEVEL 控制（默认 INFO）。
"""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "data" / "logs"
LOG_FILE = LOG_DIR / "sonic_atlas.log"
_configured = False


def setup_logging(level: str | None = None) -> Path | None:
    """初始化 root logger；返回日志文件路径（写盘失败时返回 None，不影响启动）。"""
    global _configured
    if _configured:
        return LOG_FILE if LOG_FILE.exists() else None
    lvl = (level or os.environ.get("LOG_LEVEL") or "INFO").upper()
    root = logging.getLogger()
    root.setLevel(getattr(logging, lvl, logging.INFO))
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    file_ok = False
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3,
                                 encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
        file_ok = True
    except OSError as e:  # 只读目录等：继续用 stderr，但不阻碍服务启动
        root.warning("日志文件不可写（%s），仅输出到 stderr：%s", LOG_FILE, e)
    _configured = True
    return LOG_FILE if file_ok else None
