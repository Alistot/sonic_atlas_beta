"""外部取件门面（兼容层）。

实现已迁至 src/infrastructure/providers/editorial.py（架构审计 G5：
领域层 music.research 依赖乐评抓取，留驻 agent 包会形成 领域层→Agent层
反向依赖）。本文件仅为既有 import 路径（src.server、tests、chat_agent）
保留稳定入口，请勿在此新增逻辑。
"""
from __future__ import annotations

from src.infrastructure.providers.editorial import (  # noqa: F401
    EDITORIAL_SITES,
    TIMEOUT,
    UA,
    _json_field,
    _pitchfork,
    _rym,
    _slug,
    _tavily,
    _url_ok,
    editorial,
    provider_status,
)

__all__ = ["editorial", "provider_status", "_tavily", "_url_ok",
           "EDITORIAL_SITES", "TIMEOUT", "UA"]
