# ARCHITECTURE — 系统架构（3.0 重构后）

> 本文件对应 3.0 重构（提交 4a3af33 后）。重构前的现状审计见 `docs/audit/`，重构过程见 `docs/audit/REFACTOR_ROADMAP.md` 与 `docs/audit/MIGRATION_REPORT.md`。

Sonic Atlas 是单机单用户的 AI 音乐档案 + 对话智能系统：FastAPI + SQLite(WAL) + 原生 JS 前端，Python 3.13，端口 8765，绑定 127.0.0.1（本地信任边界，无鉴权）。LLM 走 OpenAI 兼容端点，无 key 时全链路降级为离线规则，不崩、不编造。

## 1. 目标架构总图

```text
            ┌────────────────────────────────────────────────┐
            │  web/  index.html + js/{api,main,chat,         │
            │        library,profile}.js + styles/main.css   │
            │  （无框架无构建，fetch → /api/*，SSE 接收轨迹）   │
            └───────────────────────┬────────────────────────┘
                                    │ HTTP / SSE
            ┌───────────────────────▼────────────────────────┐
            │  api 层：src/server.py                         │
            │  路由 + SSE + 静态托管；chat/trace/tasks 已      │
            │  瘦身为编排委托（部分端点仍内嵌聚合逻辑，见       │
            │  ACCEPTANCE_CHECKLIST #8 🟡）                  │
            └───────────────────────┬────────────────────────┘
                                    │
            ┌───────────────────────▼────────────────────────┐
            │  core 层：src/orchestrator.py + src/core/      │
            │  AgentTask 生成 · 分派表（无 elif 链）· pending  │
            │  状态机 · 会话串行化（RLock）· trace 落库        │
            │  schemas.py：RoutedIntent / PendingState /     │
            │  IdentitySeed（Pydantic，边界校验）             │
            └───────────────────────┬────────────────────────┘
                                    │ AgentContext → BaseAgent.run(ctx)
            ┌───────────────────────▼────────────────────────┐
            │  agents 层：src/agent/                         │
            │  base.py 统一接口（AgentContext/AgentResponse/  │
            │  BaseAgent）· router（7 意图，规则优先+LLM 纠偏） │
            │  ingest / chat / correct / recommend 四 agent  │
            │  identity（Resolver 适配）· gates/compose/tools │
            └──────┬──────────────────┬──────────────────────┘
                   │                  │
     ┌─────────────▼──────┐  ┌────────▼───────────────────────┐
     │ domain 层：         │  │ services/domain 能力层：        │
     │ src/music/         │  │ src/knowledge_base/            │
     │ resolver 四状态内核 │  │ 抽取 / 偏好记忆 / 检索(BM25+RAG) │
     │ providers 统一目录  │  │ 画像 / MemoryManager 六层门面   │
     │ research 资料卡     │  │ repositories（自有仓储）        │
     │ recommendation/    │  └────────┬───────────────────────┘
     │ candidates/verify/ │           │
     │ ranker（纯函数）    │           │
     └─────────────┬──────┘  ┌────────▼───────────────────────┐
                   │         │ infrastructure 层：             │
                   │         │ src/infrastructure/providers/  │
                   │         │ editorial.py（Pitchfork/RYM）  │
                   │         └────────┬───────────────────────┘
                   │                  │
            ┌──────▼──────────────────▼───────────────────────┐
            │  数据层：albumdb/（自包含，独立于 src/）           │
            │  store.py 门面 → repositories/*（全部 SQL 收口）  │
            │  uow.py 事务边界 · migrations/ V001-V004         │
            │  schema.sql 唯一建表来源 · mb.py（限流/退避/缓存） │
            └───────────────────────┬────────────────────────┘
                                    │
                    SQLite(WAL) data/albums.db
                    + 外部 Provider（MusicBrainz/iTunes/
                      Discogs/Spotify/Tavily，均可降级）
```

依赖方向自上而下单向：`api → core → agents → services/domain → infrastructure → SQLite/Providers`。领域层取乐评经 `infrastructure/providers/editorial`，**禁止反向依赖 agent**（3.0 前的 `music.research → agent.external` 逻辑环已反转，`test_phase6` 有源码扫描断言 ranker/verifier/candidates 不 import agent）。

## 2. 当前目录结构

```text
src/
  server.py                  FastAPI 接入层：20+ 路由 + SSE + 静态托管
  orchestrator.py            编排层：AgentTask 生成、分派表、pending 状态机、
                             会话串行化、task_trace 落盘、stream_dispatch 边执行边推
  config.py                  .env 解析、RESOLVER 阈值、REC_WEIGHTS 七项权重
  core/
    schemas.py               Pydantic 任务 schema：RoutedIntent（7 意图 Literal）、
                             PendingState（5 种 pending.kind）、IdentitySeed（四状态）
  agent/
    base.py                  统一接口：AgentContext / AgentResponse / BaseAgent
                             （validate → execute → format_response 模板）
    router.py                意图路由：约 15 级规则优先 + LLM 纠偏（7 意图白名单）
    llm.py                   OpenAI 兼容客户端（端点自愈、熔断、推理字段降级）
    identity.py              Resolver 适配器：统一 seed + 四状态 + 指代/候选选择
    tools.py                 能力函数 + 静态能力清单 + trace
    ingest_agent.py          录入：四状态分支、候选确认、手动建档、评分落库
    chat_agent.py            聊专辑 / 专辑对比 / 聊艺人 / 查库
    correct_agent.py         更正与删除（改分 / 改信号 / 撤销 / 删除确认）
    recommend_agent.py       推荐 9 步 plan（调用 recommendation/ 引擎）
    chat_gates.py            聊专辑输出闸门（去自述 / 锚定艺人 / 无来源断言过滤）
    chat_compose.py          离线组稿与资料卡文本拼装
    external.py              editorial() 薄门面（实现已下沉 infrastructure）
  music/
    providers.py             外部目录统一接口：MB / iTunes / Discogs / Spotify
    resolver.py              MusicResolver：parse_query → 多源并发 → 簇合并 →
                             证据打分 → 四状态（matched / partial_match /
                             multiple_matches / not_found）
    research.py              资料卡收集（editorial_fn 注入，不反向依赖 agent）
    benchmark.py             识别基准集运行器（20 例，离线桩 / --live）
    recommendation/          推荐引擎（与 Agent 拆分，可独立测试）：
      candidates.py            候选生成
      verifier.py              三态校验（True 保留 / None 降权 0.55 / False 剔除）
      ranker.py                纯函数排序（不查库不调 LLM 不 import agent）
  knowledge_base/
    knowledge_base.py        门面：一个连接、一套仓储、一个检索器
    models/                  music / review / preference 领域模型
    database/                建表 + 连接
    repositories/            music / review 仓储
    extraction/              signals、review_extractor、prompts（规则+LLM 合并抽取）
    retrieval/               review_search（BM25 trigram）、preference_search、rag
    analysis/                preference_analyzer、preference_memory、profile_view、
                             relationship_builder、memory_manager（六层记忆门面）
  infrastructure/
    providers/editorial.py   Pitchfork 直连 → RYM（Tavily）乐评抓取（解 G5 反向依赖）
  export/excel_export.py     三表 Excel 导出

albumdb/                     数据底座（自包含，CLI 可单独使用）
  schema.sql                 唯一建表来源（30+ 张表 + v_review 视图）
  store.py                   兼容门面：显式重导出 repositories 全部公开函数，
                             保持 from albumdb import store 调用点不变
  repositories/              SQL 收口（按域拆分）：
      connection.py            连接管理 / WAL / FTS 自愈 / 迁移挂接
      albums.py reviews.py preferences.py relationships.py
      recommendations.py conversations.py stats.py task_trace.py
      identity_resolution.py profile_snapshots.py
      _common.py               生效评价 SQL 等公共片段
  uow.py                     Unit of Work：最外层 BEGIN/COMMIT，嵌套 SAVEPOINT
  migrations/                V001-V004 + runner.py（版本真读、单事务、前后置校验）
  mb.py                      MusicBrainz 客户端（1 req/s 限流、缓存、退避）
  util.py                    星级、日期精度、语言映射、流派归一
  cli.py                     命令行入口（支持 --json）
  logging_setup.py           结构化日志

web/
  index.html                 155 行骨架（原 1930 行单文件，Phase 7 拆分）
  js/  api.js main.js chat.js library.js profile.js   window.App 契约
  styles/main.css            全部样式

tests/                       39 个测试模块，340+ 条，全部离线（FakeProvider/SpyLLM）
scripts/backup_db.py         WAL checkpoint → 冷备 → integrity 校验 → 行数核对表
album_benchmark.json         专辑识别基准集（20 条用例）
data/albums.db               演示库（data/backups/ 备份、data/deleted/ 删除备份）
```

## 3. 模块职责矩阵

| 模块 | 职责 | 禁止 |
|---|---|---|
| `src/server.py`（api） | 参数校验、调编排层、SSE 帧、静态托管 | 业务逻辑继续内嵌（遗留端点待下沉）、直连 store（chat/trace/tasks 已委托） |
| `src/orchestrator.py` + `src/core/`（core） | 任务 schema 校验、agent 分派（分派表）、pending 状态机、会话状态落盘、trace 持久化 | raw SQL、LLM prompt |
| `src/agent/*`（agents） | 单一意图的执行策略，统一经 `base.py` 接口；路由复用（每请求只跑一次） | raw SQL（全部经 albumdb/store 收口）、直连 provider |
| `src/music/*`（domain） | 纯领域逻辑：resolver 打分、providers 归一、recommendation 排序 | 反向 import agent、业务之外 I/O |
| `src/knowledge_base/*` | 抽取、偏好分析、检索、画像、六层记忆门面 | 绕过自身仓储直调底层数据 |
| `src/infrastructure/*` | 纯网络 I/O：editorial 抓取 | 业务判断、prompt |
| `albumdb/*` | 全部 SQL、迁移、事务（UoW）、外部目录客户端 | 业务策略、LLM prompt |
| `web/` | 渲染、交互、API 调用（`js/api.js` 统一 fetch） | 业务规则 |

## 4. 依赖规则

1. **依赖方向自上而下，无环**：api → core → agents → services/domain → infrastructure → 数据层。任何 lazy import 提升到模块顶部不得成环（3.0 前的两处逻辑环：`music.research → agent.external`、`knowledge_base 门面被绕过`，已分别用 infrastructure 下沉与仓储收口解决）。
2. **禁止反向依赖 agent**：领域层（src/music、src/knowledge_base、albumdb）不得 import `src/agent`。`test_phase6_recommendation_engine.py` 有源码扫描断言 ranker/verifier/candidates 不 import agent。
3. **Agent 不执行 raw SQL**：全部经 `albumdb.store` 门面收口（验收 #7，源码抽查通过）。
4. **Repositories 不含 LLM prompt**：prompt 集中在 `src/knowledge_base/extraction/prompts.py` 与各 agent。
5. **Domain 不依赖 FastAPI**：src/music、src/knowledge_base 可脱离 Web 层单测。
6. **albumdb 自包含**：仅内部依赖（util），独立于 src/，CLI 可单独使用。

## 5. 关键设计决策

### 5.1 确定性操作 vs LLM 智能

- **路由**：规则优先（约 15 级关键词/正则），LLM 只纠偏且受锁定条件约束（self_ref / refine / 显式星级 / 更正删除等规则优先，模型不能改坏安全路径）。
- **识别**：Resolver 四状态是确定性算法（阈值 match 0.68 / margin 0.10，见 `config.RESOLVER`），歧义必须人确认（pending=resolver_pick），绝不自动写库。
- **推荐**：LLM 只出候选；三态校验 + 加权排序（`ranker.py` 纯函数）+ 反馈闭环全是确定性的。种子是唯一方向来源，无上下文时停下来问，不拿最高分顶替。
- **输出闸门**：`chat_gates`（_scrub/_fact_guard/_anchor）确定性删掉无来源断言，不编造。
- **降级**：LLM/Provider 任一不可用均降级为离线规则，不崩不编造（验收 #18/#19，禁 LLM 全流程测试通过）。

### 5.2 数据完整性优先

- 事实/判断/行为三层分表；评分 `score + scale_max` 成对存，跨源聚合只用 `score_norm`。
- 评价 append-only：改口走 `supersedes_id` 链，永不 UPDATE；删除先 JSON 备份，删中段自动缝合版本链。
- 偏好记忆证据化：`basis=inferred` 必须 ≥2 条评价证据，存储层直接 raise；derive 幂等重算。
- 迁移框架：版本真读（applied_migrations）、单事务、前置/后置校验、失败整体回滚（V001 级联事故的完整修复见 `docs/audit/MIGRATION_REPORT.md`）。
- Unit of Work：跨函数写入组合原子化（`albumdb/uow.py`），消除半成品风险。

### 5.3 模块化单体

单进程、单库、单用户，不引入微服务、向量数据库、图数据库。模块边界用分层与依赖规则维持（§4），复杂度匹配单机单用户场景：SQLite WAL 已足够，`music_relationship` 用关系表表达。

## 6. 与 2.x 的差异总结

| 领域 | 2.x | 3.0 |
|---|---|---|
| 数据层 | store.py 1390 行单文件全部 SQL | repositories/ 按域拆分 + store 门面（兼容旧 import 路径与 monkeypatch 语义） |
| 事务 | 单函数单事务，组合调用有半成品风险 | `uow.py` Unit of Work（SAVEPOINT 嵌套） |
| 迁移 | schema_meta.version=5 只写不读 | migrations/ V001-V004 + runner（版本真读、原子事务、前后置校验） |
| 依赖 | music.research 反向 lazy import agent.external（逻辑环） | editorial 下沉 `infrastructure/providers/`，research 经 editorial_fn 注入 |
| 编排 | orchestrator if/elif 与 agent 签名强耦合 | core/schemas.py Pydantic 化 + agent/base.py 统一接口 + 分派表 |
| trace | 有结构但不落库、SSE 批量吐出 | `task_trace` 表落盘（重启可查）+ stream_dispatch 边执行边推 |
| 推荐 | 804 行 RecommendAgent 内聚全部逻辑 | `music/recommendation/` 拆出 candidates/verifier/ranker，ranker 纯函数 24 条专项测试 |
| 偏好边界 | 改 statement 后 derive 再生副本；极性翻转不处理 | V004 origin_key/dismissed_by：幂等键模板化、用户 dismiss 不被复活 |
| 记忆 | 3.5 层，散落 | MemoryManager 六层显式门面 + profile_snapshot 版本化 |
| 识别 | 识别顶层结果不持久化；裸短标题误沿用 | identity_resolution 落盘（V002）；兜底收窄 |
| provider | iTunes/Discogs/Spotify 零重试；Spotify token 无刷新；provider_status 失真 | 429/Retry-After 退避、401 token 刷新、状态如实上报 |
| 前端 | index.html 1930 行单文件 + patch_*.py 字符串替换 | index.html 155 行 + js/ 五模块 + styles/，patch 脚本删除 |
| 测试 | 226 条 | 340+ 条（CI 完全离线），新增迁移/事务/引擎/集成回归钉子 |
