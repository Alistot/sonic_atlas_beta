# ARCHITECTURE_GAP_ANALYSIS — 差距分析（Phase 0）

对照 Sonic Atlas 3.0 目标架构（api/core/agents/domain/services/infrastructure 分层 + 六层记忆 + 独立推荐引擎 + 统一研究层），逐项标注现状与差距。严重度：🔴 阻断 / 🟠 高 / 🟡 中 / ⚪ 低。

## 1. 分层边界

| # | 目标要求 | 现状 | 严重度 |
|---|---|---|---|
| G1 | API 路由不含业务逻辑 | server.py 20 端点约 10 个内嵌校验/聚合/LLM 降级（profile_generate 最重） | 🟠 |
| G2 | Agents 不含 raw SQL | 达标（全部经 store 收口） | ✅ |
| G3 | Repositories 不含 LLM prompt | 达标（prompts.py 独立） | ✅ |
| G4 | Domain 不依赖 FastAPI | 达标 | ✅ |
| G5 | 依赖方向自上而下无环 | **music.research → agent.external 反向 lazy import**（agent↔music 逻辑环，靠延迟导入掩盖）；knowledge_base 门面被绕过直调 store | 🔴 |
| G6 | 外部服务显式接口 | providers.py 接口良好；但 llm.py/external.py 混在 agent 包（应下沉 infrastructure） | 🟡 |
| G7 | 无循环依赖 | 无 import 时环，但有 2 处逻辑环（G5） | 🟠 |

## 2. Agent 编排

| # | 目标要求 | 现状 | 严重度 |
|---|---|---|---|
| G8 | 统一任务 schema | **无形式化 schema**：routed/pending/seed 三套隐式 dict，pending.kind 5 个取值散落 5 个文件 | 🟠 |
| G9 | 统一 Agent 接口 | 4 个 agent 签名各异（run 参数不同）；唯一强类型协议是 AgentReply；orchestrator elif 与签名强耦合 | 🟠 |
| G10 | 意图路由一次且复用 | 达标（route_fn 注入 + routed dict 传递） | ✅ |
| G11 | 意图分类完整性 | **INTENT_SYSTEM 提示词只列 5 意图，LLM 永远路由不到 correct/artist_chat**（白名单 7 意图） | 🔴 |
| G12 | 执行 trace | 有 trace 结构但**不落库、SSE 批量吐出**（非边执行边推）；降级普遍静默（except→warning），不可观测 | 🟡 |

## 3. 身份识别与研究

| # | 目标要求 | 现状 | 严重度 |
|---|---|---|---|
| G13 | 四状态 + 确认机制 | 达标且质量高（阈值/证据打分/闸门完整，基准集 11 例挂进 pytest） | ✅ |
| G14 | 多 provider 健壮性 | 只有 MBClient 有限流/退避/缓存；iTunes/Discogs/Spotify 零重试零限流；**Spotify token 无 401 刷新**；provider_status 硬编码失真 | 🟡 |
| G15 | 跨 provider 归一 | **多艺人连接符不一致**（MB joinphrase / Spotify ", " / Discogs " / "），聚簇键 fold 无法合并 → 多源一致性加分（0.20）实际丢失 | 🟠 |
| G16 | 身份证据落盘 | resolve 顶层结果（candidates/rejected/sources_queried）不持久化；link_external_id 跨专辑冲突被静默吞掉 | 🟡 |
| G17 | identity 兜底 | `len(t)<=12` 即沿用 last_album——裸短标题（如 "LUX"）会被误判为追问；别名 find_by_alias LIMIT 1 静默取首条 | 🟡 |
| G18 | 研究来源归因 | 达标（album_research 逐条 source/url/time/confidence）；但只增不删无限膨胀 | ⚪ |

## 4. 记忆系统

| # | 目标要求 | 现状 | 严重度 |
|---|---|---|---|
| G19 | 六层记忆 | 有 3.5 层：工作/会话（含落盘）/偏好（证据化，质量最高）；episodic 散落在 conversation_turn+rec_event+ingest_log；**semantic（关系/影响）表存在但 music_relationship 0 行、无维护入口**；profile snapshot 无版本化历史（preference_profile 0 行） | 🟠 |
| G20 | 偏好边界 | 达标（explicit 优先、单条不升级、幂等）；但用户改 statement 后 derive 按模板**再生副本冲突**；极性翻转不处理（旧偏好保持 active 陈旧证据） | 🟡 |

## 5. 推荐引擎

| # | 目标要求 | 现状 | 严重度 |
|---|---|---|---|
| G21 | 引擎与 Agent 分离 | **804 行 RecommendAgent 内聚 9 步全部逻辑**（propose/verify/filter/rank/explain/feedback 全在一个类）；排序可用 config.REC_WEIGHTS 配置但不可独立测试复用 | 🟠 |
| G22 | 候选多源 | 实际只有 LLM 单源出候选（虽经 verify 三态校验）；目标要求关系/目录/流派/协作多源 | 🟡 |
| G23 | 反馈学习 | 达标（rec_event + album_stats + ignore_streak + 忽略≠厌恶） | ✅ |

## 6. LLM 基础设施

| # | 目标要求 | 现状 | 严重度 |
|---|---|---|---|
| G24 | 模型路由 | **单模型，无按任务分模型**（分类/抽取/对话/研究同一模型）；无 fallback 链 | 🟡 |
| G25 | 结构化输出校验 | json() 有壳剥除+重试；但**无 Pydantic 校验层**（各调用点自行断言） | 🟡 |
| G26 | token 统计 | 只有 calls 计数，无 token 用量 | ⚪ |
| G27 | 每请求新建 httpx.Client | 无连接池复用 | ⚪ |

## 7. 数据与可靠性

| # | 目标要求 | 现状 | 严重度 |
|---|---|---|---|
| G28 | 版本化迁移 | **schema_meta.version=5 只写不读**；唯一列级迁移 _ensure_columns 只覆盖 album.origin 且 except:pass 吞错；上次升级靠手工整库快照 | 🔴 |
| G29 | 事务边界 | 单函数单事务（好）；跨函数组合非原子（upsert_local_album 内 save_tracks 独立 commit）；无 Unit of Work | 🟠 |
| G30 | 连接管理 | 无池化；check_same_thread=False + 线程本地连接加固（test_t17 钉住）；ensure_fts_index 每次启动跑 4 个 COUNT | 🟡 |
| G31 | 约束下放 | review.rating 0-5/0.5 步、polarity -2..2、sentiment -1..1 均**无 CHECK 约束**，全靠约定 | 🟡 |
| G32 | 异步 I/O | 全同步（httpx.Client 同步 + urlopen）；推荐链路最坏 3 次 LLM + 5 候选串行 verify（每个最多 12s）全部占请求线程；FastAPI sync def 依赖线程池兜底 | 🟠 |
| G33 | 可观测性 | 结构化日志有（logging_setup）；trace 不落库；无 metrics/请求 ID；SSE trace 非实时 | 🟡 |
| G34 | 备份体系 | 手工备份存在（data/backups）；WAL 未 checkpoint（-wal 4.1MB>主库）；data/ 下 3 个 .db 真相混淆；deleted/ 96 个备份无 TTL | 🟡 |

## 8. 前端

| # | 目标要求 | 现状 | 严重度 |
|---|---|---|---|
| G35 | 模块化 | 单文件 1930 行三段式内联；无构建无拆分；scripts/patch_*.py 用字符串替换改源码的非常规实践 | 🟠 |
| G36 | 流式 | 只有状态/轨迹流式，**文本非逐字流式**（message 事件一次性到达） | 🟡 |
| G37 | 视图完整性 | 对话/曲库/评价/画像/偏好已有；**推荐历史视图、关系浏览器缺失**；POST /api/albums、aliases、track-reviews、relationships 四个 API 前端未接 | 🟡 |
| G38 | 可访问性 | 有 prefers-reduced-motion、esc 全局转义（XSS 纪律好）、响应式三断点 | ✅ |

## 9. 文档一致性（10 处漂移）

1. 架构说明书正文 §3.11/§3.13/§10.2 描述的 Tool/REGISTRY/scoring.py/TagManager/PreferenceRepository **均已删除**，正文未改（附录修正记录承认删除，正文与附录自相矛盾）。
2. 正文行号引用大面积失效（server.py:456 不存在等）。
3. README 目录结构声称 preference 仓储存在（已删）；tests 数量 225（实际 226）。
4. README 2.0 changelog 把已废弃行为（_web_only_chat、五站乐评白名单）留在现状语境。
5. ARCHITECTURE.md / FEATURES.md 未随 2.2 更新，时效性最差。

## 10. 优先修复序列（结论）

1. **🔴 G28 迁移框架**——一切结构演进的前置条件。
2. **🔴 G11 提示词补全 7 意图**——一行改动，防误删误录。
3. **🔴 G5 依赖反转**——editorial 下沉 infrastructure（research.py 已预留 editorial_fn 参数，只差默认值改造）。
4. **🟠 G8/G9 任务 schema + Agent 统一接口**——Pydantic 化 routed/pending/seed，统一 run(ctx)->AgentReply。
5. **🟠 G1 API 业务逻辑下沉 services 层**。
6. **🟠 G21 推荐引擎拆分**——candidate/verify/rank/explain/feedback 独立可测模块。
7. **🟠 G32 异步化**——providers 与 LLM 层改 async + 连接池。
8. 🟡 批次：G14/G15 provider 健壮性、G16/G17 身份缺口、G19 记忆分层、G29/G30/G31 事务与约束、G35/G37 前端模块化与补视图。
