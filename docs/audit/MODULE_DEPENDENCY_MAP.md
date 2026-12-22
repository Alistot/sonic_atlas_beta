# MODULE_DEPENDENCY_MAP — 模块依赖图（Phase 0 实测）

## 1. 当前 import 依赖图

```text
                         web/index.html (fetch → /api/*)
                                │
                          src/server.py ──────────────→ albumdb/store（20 端点直连数据层）
                          /      │        │                    ↑
              src/orchestrator.py│  export/excel_export.py     │（lazy, knowledge_base.py:78）
                 │               │        │                    │
                 │               │   src/knowledge_base ─────┘
                 │               │    ├─ knowledge_base.py ──→ database/connection, repositories/*, retrieval/rag, analysis/*
                 │               │    ├─ extraction/* (纯规则+prompts)
                 │               │    └─ repositories/* ──→ albumdb/{store,mb,util}
                 │               │
   ┌─────────────┴───────────────┼──────────────────────────┐
   │        src/agent/*          │                          │
   │  router.py → extraction/prompts                        │
   │  {chat,correct,ingest,recommend}_agent.py              │
   │      ├─→ agent/identity, agent/tools                   │
   │      ├─→ knowledge_base/*                              │
   │      ├─→ albumdb/store                                 │
   │      └─→ music/{resolver,research}(lazy)               │
   │  identity.py ──→ music/resolver                        │
   │  external.py (Pitchfork/Tavily 抓取)                    │
   │  llm.py (OpenAI 兼容 httpx 客户端)                       │
   └────────────────────────────────────────────────────────┘
                          │
                    src/music/*
                     ├─ resolver.py ──→ providers.py ──→ albumdb/util
                     ├─ research.py ──→ providers.py, albumdb/store
                     │      └─(lazy, research.py:110,121)──→ agent/external.py   ★ 反向依赖
                     └─ benchmark.py ──→ resolver

   albumdb/* ──→ 仅内部依赖（util）· 独立于 src/ · 方向正确 ✅
```

## 2. 循环依赖判定

- **无 import 时循环**；但存在 2 处靠 lazy import 掩盖的**逻辑环**：
  - `src/agent/chat_agent.py:217` → `music.research` 与 `src/music/research.py:110,121` → `agent.external`（★ 领域层依赖 Agent 层，方向违反）
  - `src/knowledge_base/knowledge_base.py:78` → `albumdb.store`（门面被 own repositories 绕过）
- 任何 lazy import 提升到模块顶部即成环。

## 3. 目标依赖方向（重构后）

```text
api → core(orchestrator/router/planner/state) → agents → services → domain
                                                   ↓                ↓
                                            infrastructure ←──────┘（repositories/llm/providers/cache/logging）
                                                   ↓
                                            SQLite / 外部 Provider

关键反转：music.research 的乐评抓取改由 infrastructure/providers/editorial 提供，
research.py 已预留 editorial_fn 注入参数（:108），只差默认值改造。
```

## 4. 分层归属调整清单

| 现位置 | 目标位置 | 理由 |
|---|---|---|
| src/agent/llm.py | infrastructure/llm | HTTP 客户端属基础设施 |
| src/agent/external.py | infrastructure/providers/editorial | 网络抓取属基础设施，解 G5 反向依赖 |
| src/agent/router.py + orchestrator.py | core/ | 编排与路由属核心层 |
| src/knowledge_base/models/* | core/domain 或 domain | 强类型协议集中 |
| albumdb/store.py（1390 行） | infrastructure/database/repositories/* | 按域拆分（G29 事务边界一并解决） |
| src/config.py | app/config.py | 集中配置 |
| src/server.py 路由函数体 | services/* + api/routes/* | 解 G1 |

## 5. 模块职责矩阵（重构后）

| 模块 | 职责 | 禁止 |
|---|---|---|
| api/routes | 参数校验、调 services、SSE 帧 | 业务逻辑、直连 store |
| core/orchestrator | 任务 schema、分派、pending 状态机、trace | raw SQL、LLM prompt |
| agents/* | 单一意图的执行策略，统一 run(ctx)->AgentReply | raw SQL、直连 provider |
| services/* | 用例编排（档案生成、删除确认、偏好管理） | SQL 细节 |
| domain/* | 纯逻辑（resolver 打分、排序权重、抽取规则） | I/O、框架依赖 |
| infrastructure/* | SQL、HTTP、缓存、日志 | 业务判断、prompt |
