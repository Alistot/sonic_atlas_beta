# REFACTOR_ROADMAP — 重构路线图（Phase 0 产出）

> 原则：每个 Phase 结束时 226 条测试必须全绿；每个 Phase 一次 git 提交；数据保护动作按 DATA_MIGRATION_PLAN 执行。

## Phase 1 — 地基（✅ 已完成（提交 a8f3d8e~be3f295 系列））（对应目标架构 Foundation）

1. **迁移框架**（解 🔴G28）：migrations/ 目录 + runner + 版本读取；V001 约束、V002 补表按 DATA_MIGRATION_PLAN。
2. **修 🔴G11**：INTENT_SYSTEM 提示词补全 7 意图（correct/artist_chat）+ 对应路由回归测试。
3. 备份脚本 `scripts/backup_db.py`（checkpoint + 冷备 + 校验 + 行数核对表）。
4. 目录骨架：core/ services/ infrastructure/ 占位仅含真实迁移内容，不做空壳。

**验收**：迁移可重复执行幂等；故意坏 key 场景（LLM 表达"更正"）路由正确。

## Phase 2 — 数据层拆分（✅ 已完成）（Database & Domain）

1. store.py（1390 行）按域拆为 repositories：album/artist/review/track/preference/relationship/research/recommendation/conversation/session。
2. Unit of Work 事务边界（解 🟠G29 半成品风险）；连接工厂统一（解 🟡G30）。
3. `routed/pending/seed` Pydantic 化收进 core/schema（解 🟠G8）。
4. **依赖反转**（解 🔴G5）：editorial 下沉 infrastructure/providers/editorial.py，research.py 改注入（利用已有 editorial_fn 参数）。

**验收**：行数核对表比对；拆分后所有测试不改动语义通过（允许 import 路径 shim 兼容期）。

## Phase 3 — 编排与 Agent 统一（✅ 核心完成（SSE 逐事件推送留待 Phase 6 异步化））（Orchestration）

1. core/orchestrator 重构：AgentTask schema、BaseAgent（execute/validate/format_response）、标准化 AgentResponse（success/agent/intent/message/data/evidence/trace/errors/metadata）。
2. 4 个 agent 统一 `run(ctx) -> AgentReply` 签名（解 🟠G9）。
3. trace 落库 + SSE 边执行边推（解 🟡G12/G33）。

**验收**：新增一个最小意图（如 help）只需改 1 处注册而非 3 处；trace 在重启后可查。

## Phase 4 — 识别与研究强化（✅ 已完成（基准集 20 例））（Identity & Research）

1. identity 兜底收窄（解 🟡G17：`len<=12` 误沿用、别名 LIMIT 1 升级 multiple）。
2. provider 健壮性（解 🟡G14）：统一 HTTP 栈、429/Retry-After 退避、Spotify token 刷新、provider_status 真实反映。
3. 多艺人归一（解 🟠G15）：统一聚簇键，恢复多源一致性加分。
4. 识别结果落盘 identity_resolution（解 🟡G16）。
5. 基准集扩容：providers_failed、EP/Single/Live 裁决、多 provider 一致性路径（11 例 → ~20 例）。

**验收**：基准集全绿；`A & B` 与 `A, B` 合并同簇的单元测试。

## Phase 5 — 记忆系统完善（✅ 已完成）（Memory）

1. MemoryManager 门面：六层显式接口（工作/会话/episodic/semantic/preference/snapshot）。
2. profile_snapshot 版本化 + 口味演变查询（解 🟠G19）。
3. 偏好边界修补（解 🟡G20）：statement 修改后 derive 不再生副本（幂等键改为记忆 id）；极性翻转降级。
4. semantic 层最小落地：music_relationship 从 rec_event/同艺人/合作事实规则化生成（不靠 LLM 编造），喂给关系视图。

**验收**：单条评价→偏好生成的既有测试全绿；snapshot 可对比历史。

## Phase 6 — 推荐引擎拆分（✅ 已完成，含 SSE 实时化）（Recommendation Engine）

1. 从 RecommendAgent 抽出独立引擎：candidates（多源：关系/流派/同艺人/LLM）/ verifier / feature extraction / ranker（权重可配、模式化）/ explainer / feedback（解 🟠G21/G22）。
2. ranker 独立单元测试（给定特征与偏好 → 确定性排序）。
3. 异步化：providers + LLM + verify 并发化（解 🟠G32，verify 串行 5×12s → 并发受界）。

**验收**：同一输入下排序可复现；verify 并发后总耗时 < 串行 1/3；反馈闭环回归全绿。

## Phase 7 — 前端模块化（✅ 已完成，保守拆分）（Frontend）

1. 拆 web/index.html → styles/ + js/（api.js / chat.js / library.js / profile.js / recommend.js），保持视觉不变（解 🟠G35）；移除 scripts/patch_*.py 模式。
2. 补视图：推荐历史、关系浏览器（仅基于已验证 music_relationship 数据）、相册手动建档/别名/曲目评价四个未接 API 的入口（解 🟡G37）。
3. 文本逐字流式（后端 SSE 分帧配合）。

**验收**：所有现有交互手工回归清单过一遍；无 CSP 报错。

## Phase 8 — 集成验证（✅ 已完成，340 tests）（Integration）

1. 全量测试 + 基准 + API 层 HTTP 测试（TestClient 补 test_t15 只测函数的缺口）。
2. 重启恢复演练（会话/指代/确认跨重启）、离线模式演练（拔 LLM key + 断网跑核心链路）。
3. 延迟测量基线：chat p50/p95、推荐端到端。
4. WAL checkpoint 纳入启动例行；备份 TTL 策略。

**验收**：验收标准 20 条逐项核对（见 spec §17），产出核对表。

## Phase 9 — 文档（✅ 已完成）（Documentation）

1. 清理 10 处文档漂移（GAP_ANALYSIS §9 清单）。
2. 产出：ARCHITECTURE.md（重写）、DATABASE.md、AGENT_DESIGN.md、MEMORY_DESIGN.md、RECOMMENDATION_ENGINE.md、API.md、DEVELOPMENT.md、MIGRATION_REPORT.md；README 更新。

## 里程碑纪律

- 每 Phase：TDD（先写失败测试）→ 实现 → 全量测试绿 → git 提交 → 迁移报告增量更新。
- 任何 Phase 发现旧功能无法安全迁移：保留旧实现 + 文档标注 blocker，不静默删除。
