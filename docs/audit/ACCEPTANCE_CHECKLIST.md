# ACCEPTANCE_CHECKLIST — 验收标准核对表（spec §17，Phase 8）

逐条核对 2026-12-22 重构验收标准。证据列指向实际测试/文件/提交。

| # | 验收标准 | 状态 | 证据 |
|---|---|---|---|
| 1 | 现有数据库记录保留 | ✅ | 行数核对表：album 8 / review 13 / review_insight 26 / preference_memory 6 / rec_event 225 全程未减（Phase1c 事故后从备份恢复并逐行比对一致）；迁移前备份 data/backups/phase0-audit-*.db、db-backup-*.db |
| 2 | 现有用户评价保留 | ✅ | 同上；review append-only 链未动 |
| 3 | 评价版本历史保留 | ✅ | supersedes_id 链原样；test_t10 全绿 |
| 4 | 现有核心功能可用 | ✅ | 333 条测试全绿（原 226 条语义全部保留） |
| 5 | 既有测试全过 | ✅ | 基线 226 → 现 333（新增 107 条含回归钉子），零删除 |
| 6 | 无循环依赖 | ✅ | 领域层不再反向依赖 agent（G5 反转：infrastructure/providers/editorial）；repositories→connection/_common 单向；test_phase6 有源码扫描断言 ranker/verifier/candidates 不 import agent |
| 7 | Agents 不执行 raw SQL | ✅ | 全部经 albumdb 收口（源码抽查）；trace/identity 落盘走 repositories |
| 8 | API 处理器不含业务逻辑 | 🟡 部分 | chat/trace/tasks 端点已瘦身为编排委托；albums/{id} 聚合、preferences 校验、profile/generate 降级逻辑仍在端点函数体内（遗留，见 KNOWN_LIMITATIONS） |
| 9 | 意图路由每请求一次 | ✅ | route_fn 注入 + routed 复用；test_t11 routes_once 钉住 |
| 10 | 会话上下文跨重启存活 | ✅ | session_state 三钥匙落盘；test_t16 + test_phase8 restart-check |
| 11 | Resolver 四状态 | ✅ | matched/partial_match/multiple_matches/not_found；基准集 20 例全过 |
| 12 | 歧义需确认 | ✅ | pending=resolver_pick 机制；test_t8/t9/t11 钉住 |
| 13 | 推荐候选经校验 | ✅ | verifier 三态（True/None 降权/False 剔除）+ 并发化 2.5x；test_phase6 |
| 14 | 排序可独立测试 | ✅ | ranker 纯函数（不查库不调 LLM 不 import agent），24 条专项测试 |
| 15 | 记忆含证据 | ✅ | preference_memory.evidence_review_ids + 证据门禁（<2 条 raise）；test_t14 + test_g20 |
| 16 | 研究结果带来源归因 | ✅ | album_research 逐条 source/url/retrieved_at/confidence；external 取不到不编造（既有纪律保留） |
| 17 | 前端通过文档化 API 通信 | ✅ | web/js/api.js 统一 fetch + SSE 解析；test_phase8 HTTP 层覆盖主要端点 |
| 18 | LLM 失败不损坏用户数据 | ✅ | 全链路 try/except 降级 + 离线规则模式；写路径不依赖 LLM 成功；V001 CHECK 约束数据库强制 |
| 19 | 可离线/降级运行 | ✅ | test_phase8 禁 LLM 全流程通过；LLM probe 失败→offline 模式；provider 失败→candidates/providers_failed 如实上报 |
| 20 | 更新技术文档 | 🔄 | Phase 9 产出中（ARCHITECTURE/DATABASE/AGENT_DESIGN/MEMORY_DESIGN/RECOMMENDATION_ENGINE/API/DEVELOPMENT/MIGRATION_REPORT） |

## 延迟基线（离线规则模式，空库，n=60）

- chat smalltalk 端到端 dispatch：**p50 0.2ms / p95 0.4ms**
- 曲库查询（50 条上限）：0.1ms
- 偏好重算（空库）：0.1ms
- 推荐 verify 并发化：5 候选 × 0.3s 模拟延迟：串行 1.52s → 并发 0.61s（2.5x）
- LLM 在线时的耗时由模型端点决定（超时 60s + 重试预算），系统开销占比极小

## 重启恢复演练

- 会话指代（last_album）、待确认候选（pending）、删除确认（confirm_delete）经 session_state 落盘，新 Orchestrator 实例接回 —— test_phase8_integration::test_session_state_survives_new_orchestrator
- trace 跨重启可查（task_trace 表）—— test_phase3::test_trace_survives_reopen

## 离线演练

- 禁用 LLM_API_KEY 后 TestClient 全链路（chat/health/偏好 CRUD/快照）通过 —— test_phase8
- 全部既有测试零真实网络依赖（FakeProvider/SpyLLM）
