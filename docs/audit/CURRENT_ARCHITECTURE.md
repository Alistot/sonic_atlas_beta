# CURRENT_ARCHITECTURE — 现状架构审计（Phase 0）

> 审计日期：2026-12-22 · 审计方式：全量源码精读 + 实库核对 + 测试基线实测
> 基线状态：**226 条测试全部通过** · schema v5 · 8 专辑 / 13 评论（含版本链）/ 294 摄入日志 / 225 推荐事件 / 6 偏好记忆

## 1. 系统概览

Sonic Atlas 是单机单用户音乐智能系统：FastAPI + SQLite(WAL) + 单文件原生 JS 前端，Python 3.13 venv，端口 8765，绑定 127.0.0.1，无鉴权（本地信任边界设计）。LLM 走 OpenAI 兼容端点（默认 DeepSeek），无 key 时全链路降级为离线规则。

## 2. 实际模块清单

| 层 | 文件 | 行数 | 职责 |
|---|---|---|---|
| 接入 | `src/server.py` | 403 | 20 条路由 + SSE + 静态挂载（**非薄控制器**，约 10 个端点内嵌业务逻辑） |
| 编排 | `src/orchestrator.py` | 167 | if/elif 确定性分派 + 会话状态机（RLock 串行化 + pending 接续 + 三层记忆落盘） |
| 配置 | `src/config.py` | 72 | .env 解析、RESOLVER 阈值、REC_WEIGHTS 七项权重 |
| Agent | `src/agent/`（14 文件） | ~3800 | router（规则+LLM 纠偏）、4 个业务 agent、identity 适配器、llm 适配器、external 抓取、gates/compose/tools |
| 领域 | `src/music/` | ~1390 | resolver（四状态识别内核）、providers（MB/iTunes/Discogs/Spotify）、research（资料卡）、benchmark |
| 知识库 | `src/knowledge_base/` | ~1000 | 评论抽取（规则+LLM 合并）、偏好分析/记忆、检索（BM25/RAG）、repositories |
| 数据 | `albumdb/` | ~2400 | store.py（1390 行全部 SQL 收口）、mb.py（限流/退避/缓存）、schema.sql（唯一建表来源）、cli.py |
| 前端 | `web/index.html` | 1930 | 单文件三段式（780 CSS + 1000 JS），无框架无构建 |
| 测试 | `tests/`（21 模块） | ~3000 | 226 条，**全部离线可跑**（FakeProvider/SpyLLM 替身，零真实 API 依赖） |

## 3. 核心运行时行为（实测确认）

- **意图路由一次**：`rule_intent()` 约 15 级关键词/正则优先级 → LLM 可用时 `llm.json(INTENT_SYSTEM)` 纠偏但受锁定条件约束（self_ref/compare/refine/显式星级等规则优先）。
- **识别四状态真实可用**：matched（score≥0.68 + strong_identity + 领先 margin≥0.10）/ partial_match / multiple_matches / not_found；歧义必须人确认（pending=resolver_pick）。
- **评价 append-only**：改口走 `supersedes_id` 链，旧评价永不覆盖；删除有 JSON 备份 + 链中段缝合；评分 0–5、0.1 网格 round-half-up（有真实事故回归测试钉住）。
- **偏好证据门禁**：inferred 偏好 <2 条证据在存储层直接 raise；幂等重算（每次 derive 全量重建，证据失效自动 dismissed）。
- **推荐 9 步固定 plan**：种子唯一方向来源（无上下文时停下来问）→ LLM 出候选 → 三态校验（True 保留 / None 降权 0.55 / False 剔除）→ 加权排序 → rec_event 反馈闭环。
- **会话可重启接续**：conversation_turn + session_state 落盘 last_album/pending/confirm_delete。
- **离线可跑**：LLM/Provider 任一不可用均降级，不崩不编造。

## 4. 亮点（必须保留的资产）

1. 事实/判断/行为三层分表 + score/scale_max 成对存储 + score_norm 归一。
2. append-only 评价版本链 + 删除即备份 + preview/confirm 二次确认。
3. 偏好记忆证据化（evidence_review_ids 持久化 + 存储层门禁 + 幂等）。
4. 测试回归网以真实事故为导向（12 处事故注释 + 对应回归测试），完全离线确定性。
5. albumdb 自包含、依赖方向正确，是分层最干净的一块。
6. LLM 层自愈链完整（端点纠正、熔断、推理字段降级、JSON 壳剥除）。

## 5. 已确认的严重问题（详见 GAP_ANALYSIS）

- S1 意图提示词只列 5 意图，LLM 永远路由不到 correct/artist_chat。
- S2 server.py 端点内嵌业务逻辑，REST 全部绕过编排层直连数据层。
- S3 领域层 music.research 反向 lazy import agent.external（逻辑环）；identity 解析路径带写库副作用。
- S4 routed/pending/seed 三套无 schema 的 dict 协议。
- S5 迁移机制实质缺失：schema_meta.version=5 只写不读。
- S6 WAL 未 checkpoint（-wal 4.1MB > 主库）；连接无池化；跨函数组合非原子。
