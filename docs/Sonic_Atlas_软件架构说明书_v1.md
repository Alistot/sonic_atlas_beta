# Sonic Atlas 软件架构设计文档（Software Architecture）

> 文档版本：v1（架构评审基线）
> 编写日期：2026-12-18
> 代码基线：`/Users/xiyancui/WorkBuddy/agent`（无 Git 仓库，按当前工作区文件为准）
> 数据库：`data/albums.db`，schema v5（`schema_meta.version = 5`），实库 29 张表 / 23 个索引 / 1 个视图
> 验证口径：`./.venv/bin/python -m pytest -q --basetemp=/tmp/pytest_sa_arch -p no:cacheprovider` → **225 passed**（18.45s）
>
> 状态标注约定：**【已实现】**代码存在且在主链路被调用；**【部分实现】**代码存在但只覆盖部分场景/未接全；**【预留/未接入】**表、字段或模块存在但主链路不调用；**【待验证】**未在本轮实测确认的行为。

---

## 1. Project Overview

### 1.1 核心目标与使用场景

Sonic Atlas 是一个**单人自用**的「唱片档案 + 对话式听歌搭子」本地应用：用户用自然语言记录对专辑的评分与原话评价、围绕某张专辑/某个艺人聊天、查询自己的历史评价、获取基于口味和种子专辑的推荐，并可更正或删除自己的记录。所有状态落在本地 SQLite，前端是单文件 HTML，后端是 FastAPI + SSE。

典型场景（真实入口 `POST /api/chat`，见 `src/server.py:92`）：

| 场景 | 示例输入 | 路由 intent（`src/agent/router.py:81`） | 主处理者 |
|---|---|---|---|
| 录入评价 | 「听了《Kid A》给 4.5 分，鼓和氛围很好」 | `ingest` | `IngestAgent`（`src/agent/ingest_agent.py`） |
| 更正/删除 | 「《Kid A》改成 3.8 分」「删掉这张」 | `correct` | `CorrectAgent`（`src/agent/correct_agent.py`） |
| 聊专辑/对比 | 「聊聊《LUX》的制作」「对比《A》和《B》」 | `album_chat` | `ChatAgent.album_chat / _try_compare`（`src/agent/chat_agent.py`） |
| 聊艺人 | 「聊聊 Radiohead 这个乐队」 | `artist_chat` | `ChatAgent.artist_chat` |
| 查库 | 「我给过 4 星以上的」「我库里有哪些」 | `library_query` | `ChatAgent.library_query` |
| 推荐 | 「找几张和《Ceres & Calypso…》同路子的」 | `recommend` | `RecommendAgent`（`src/agent/recommend_agent.py`） |
| 兜底/自我介绍 | 「你是谁」 | `smalltalk` | `ChatAgent.smalltalk` |

### 1.2 核心功能模块

- **交互与编排**：FastAPI 服务、SSE 流、意图路由、会话与记忆（`src/server.py`、`src/orchestrator.py`、`src/agent/router.py`）。
- **四个对话 Agent**：录入、更正、推荐、聊天（`src/agent/{ingest,correct,recommend,chat}_agent.py`）。
- **专辑身份识别（Music Resolver + 身份适配器）**：统一把自然语言里的专辑名解析为可审计的候选/匹配结果（`src/music/resolver.py`、`src/agent/identity.py`）。
- **外部目录与资料**：MusicBrainz / iTunes / Discogs / Spotify 提供器、Pitchfork/RYM 乐评抓取、资料卡缓存（`src/music/providers.py`、`src/music/research.py`、`src/agent/external.py`、`albumdb/mb.py`）。
- **数据底座**：SQLite schema v5、数据访问函数、FTS5 检索、偏好分析/记忆、画像视图（`albumdb/schema.sql`、`albumdb/store.py`、`src/knowledge_base/`）。
- **辅助能力**：LLM 适配器（`src/agent/llm.py`）、能力目录（`src/agent/tools.py`）、Excel 导出（`src/export/excel_export.py`）、基准集（`src/music/benchmark.py`）、前端（`web/index.html`）。

### 1.3 系统类型

**单体（Monolith）+ 分层 + 工作流式 Agent 编排（Workflow-based Agent System）**，同时对外提供本地 REST/SSE API 与静态页面。不是自主 ReAct Agent、不是微服务、不是多租户 SaaS。

依据：进程只有一个（`src/server.py` 中 `uvicorn.run`，`src/server.py:456`），所有模块同进程 import；`Orchestrator.dispatch` 用 `if/elif` 按 intent 分派（`src/orchestrator.py:76-90`）；LLM 没有函数调用循环，只在固定节点被调用。

### 1.4 技术栈

| 技术 | 用途 | 依据 |
|---|---|---|
| Python 3（项目 `.venv`） | 全部后端逻辑 | `run.sh`、`.venv/` |
| FastAPI + Uvicorn | HTTP API、SSE 流式响应、静态文件挂载 | `requirements.txt`、`src/server.py:13-16,59-60,456-458` |
| Pydantic v2 | 请求体校验、领域模型 | `src/server.py:63` 等、`src/knowledge_base/models/` |
| httpx | LLM 调用、iTunes/Spotify/Discogs/Tavily、Pitchfork 抓取 | `src/agent/llm.py`、`src/agent/external.py`、`src/music/providers.py` |
| urllib（标准库） | MusicBrainz 客户端请求 | `albumdb/mb.py:76` |
| SQLite（WAL、外键 ON、FTS5 trigram） | 唯一持久化存储 | `albumdb/store.py:45-56`、`albumdb/schema.sql` |
| openpyxl | Excel 导出 | `src/export/excel_export.py` |
| pytest | 自动化测试（225 项） | `tests/`、本轮实跑 |
| 原生 HTML/CSS/JS（无框架、无构建） | 单文件前端，`fetch` + SSE 读取 | `web/index.html`（1930 行） |

---

## 2. High-Level Architecture

### 2.1 整体架构与模式

分层单体（Layered Monolith），自上而下五层：

1. **接入层** `src/server.py`：路由定义、Pydantic 入参、SSE 序列化、静态文件。
2. **编排层** `src/orchestrator.py`：会话状态、pending 接续、意图分派、对话落盘。
3. **Agent 层** `src/agent/*`：路由、身份适配、录入/更正/推荐/聊天、LLM 适配、外部构造。
4. **能力/领域层** `src/music/*`、`src/knowledge_base/*`、`src/export/*`：Resolver、Providers、Research、仓储、分析、检索。
5. **数据层** `albumdb/store.py` + `albumdb/schema.sql`：SQL 读写、版本链、备份、统计。

依赖方向总体向下：`server → orchestrator → agent → (music | knowledge_base) → albumdb.store → sqlite3`。但存在反向/旁路（见 §3.6、§10）：Agent 直接 import `albumdb.store` 写库（如 `ingest_agent.py:14`、`correct_agent.py:17`），`server.py` 的 REST 端点也直接调 `albumdb.store`（如 `src/server.py:137,159,224`），并未全部经过仓储层或工具层。

### 2.2 组件职责与通信

| 组件 | 职责 | 关键文件 | 通信方式 |
|---|---|---|---|
| Web 前端 | 输入、消费 SSE 事件、渲染轨迹/推荐卡/回执/抽屉/画像 | `web/index.html` | `fetch` REST + 读取 `ReadableStream` 解析 `data:` |
| HTTP 服务 | 对外 API、启动探活、健康检查 | `src/server.py` | 同步函数、`StreamingResponse` |
| 编排器 | 唯一控制流；路由只跑一次；pending 优先；会话内存 + `session_state` 落盘 | `src/orchestrator.py` | 进程内方法调用 |
| 路由器 | 规则 15 级左右分支 + LLM 纠偏（带锁定条件） | `src/agent/router.py` | 纯函数 + 可选 LLM JSON |
| 身份适配 | 把文本转为统一 seed（四状态），指代沿用上一张 | `src/agent/identity.py` | 进程内 + Resolver |
| Music Resolver | 本地库优先 + 多源并发检索 + 聚类打分 | `src/music/resolver.py` | 线程池并发外部 HTTP |
| 录入 Agent | 识别→落库→抽取评价→写 review→回执 | `src/agent/ingest_agent.py` | `ReviewExtractor`、`store` |
| 更正 Agent | 定位专辑→amend 新版本 / 二次确认删除 | `src/agent/correct_agent.py` | `store.amend_review / delete_album` |
| 推荐 Agent | 9 步计划：画像→锚点→坐标→候选→核验→过滤→打分→理由→记日志 | `src/agent/recommend_agent.py` | LLM + `MusicResolver.verify_candidate` + `store` |
| 聊天 Agent | 聊专辑/对比/艺人/查库/兜底；话题路由、组稿、事实闸门 | `src/agent/chat_agent.py` | `identity`、`research`、`external`、`llm` |
| 外部资料 | Pitchfork 直抓、RYM 走 Tavily、资料卡缓存 | `src/agent/external.py`、`src/music/research.py` | HTTP + `album_research` 表 |
| LLM 适配 | OpenAI 兼容端点、熔断、重试、JSON 容错 | `src/agent/llm.py` | httpx |
| 知识库门面 | 仓储/检索/分析聚合入口 | `src/knowledge_base/knowledge_base.py` | 进程内 |
| 数据访问 | 全部 SQL、版本链、备份 | `albumdb/store.py` | sqlite3 |

### 2.3 架构图（Mermaid，对应当前代码）

```mermaid
flowchart TB
    subgraph Client["浏览器（单文件前端）"]
        UI["web/index.html<br/>fetch + ReadableStream 解析 SSE"]
    end

    subgraph Access["接入层 src/server.py"]
        API["FastAPI 路由<br/>/api/chat (SSE) · /api/albums · /api/reviews<br/>/api/preferences · /api/profile · /api/feedback<br/>/api/relationships · /api/export.xlsx · /api/health"]
        STATIC["StaticFiles /static + GET /"]
    end

    subgraph Orchestration["编排层 src/orchestrator.py"]
        ORCH["Orchestrator.dispatch(message, session_id, routed)<br/>pending 接续 · 会话内存 · session_state / conversation_turn 落盘"]
    end

    subgraph Agents["Agent 层 src/agent/"]
        ROUTER["router.route<br/>rule_intent + LLM 纠偏"]
        IDENT["identity.resolve<br/>四状态 seed"]
        INGEST["IngestAgent"]
        CORRECT["CorrectAgent"]
        REC["RecommendAgent"]
        CHAT["ChatAgent<br/>album_chat · compare · artist_chat · library_query · smalltalk"]
        LLM["LLM 适配器 llm.py<br/>probe/熔断/重试/JSON 容错"]
        TOOLS["tools.py<br/>REGISTRY(9) + trace"]
        EXT["external.py<br/>Pitchfork / RYM(Tavily)"]
    end

    subgraph Domain["领域 / 能力层"]
        RESOLVER["MusicResolver<br/>本地库 → 多源并发 → 聚类 → 打分 → 四状态"]
        PROVIDERS["providers.py<br/>MusicBrainz / iTunes / Discogs / Spotify"]
        RESEARCH["research.collect<br/>曲目+乐评+背景 → 资料卡缓存"]
        KB["KnowledgeBase 门面<br/>MusicRepository · ReviewRepository · Retriever<br/>PreferenceAnalyzer · profile_view"]
        EXPORT["excel_export"]
    end

    subgraph Data["数据层"]
        STORE["albumdb/store.py<br/>store 函数（SQL 唯一入口之一）"]
        DB[("SQLite data/albums.db<br/>schema v5 · WAL · FK ON · FTS5 trigram")]
        FILES["data/deleted/ JSON 备份<br/>data/exports/*.xlsx"]
    end

    subgraph External["外部世界"]
        LLMEP["OpenAI 兼容 LLM 端点"]
        MB["MusicBrainz WS"]
        ITUNES["iTunes Search API"]
        DG["Discogs API (可选)"]
        SP["Spotify API (可选)"]
        PF["Pitchfork 页面"]
        TAV["Tavily Search (可选)"]
    end

    UI -->|"HTTP JSON / SSE"| API
    API --> ORCH
    API --> STORE
    API --> KB
    API --> EXPORT
    ORCH -->|"routed = route()（调用方已路由则复用）"| ROUTER
    ORCH --> INGEST
    ORCH --> CORRECT
    ORCH --> REC
    ORCH --> CHAT
    INGEST --> IDENT
    REC --> IDENT
    CHAT --> IDENT
    INGEST --> TOOLS
    IDENT --> RESOLVER
    CHAT --> EXT
    CHAT --> RESEARCH
    REC --> LLM
    CHAT --> LLM
    ROUTER --> LLM
    INGEST --> LLM
    CORRECT --> LLM
    LLM --> LLMEP
    RESOLVER --> PROVIDERS
    PROVIDERS --> MB
    PROVIDERS --> ITUNES
    PROVIDERS --> DG
    PROVIDERS --> SP
    EXT --> PF
    EXT --> TAV
    RESEARCH --> EXT
    RESEARCH --> PROVIDERS
    INGEST --> STORE
    CORRECT --> STORE
    REC --> STORE
    CHAT --> STORE
    RESEARCH --> STORE
    INGEST --> KB
    CHAT --> KB
    REC --> KB
    STORE --> DB
    STORE --> FILES
    KB --> DB
    ORCH --> STORE
    STORE --> DB
```

**从用户请求到返回的完整流程**（实际代码路径）：

1. 浏览器 `send(text)`（`web/index.html:1131`）→ `POST /api/chat`，请求体 `{message, session_id}`。
2. `server.chat` 的同步生成器内先 `route(body.message, llm)` 发 `intent` 事件（`src/server.py:96-99`），再 `dispatch(..., routed)`，**路由只执行一次**（`src/orchestrator.py:45`）。
3. `Orchestrator.dispatch` 取出/创建 session；若首次进入，从 `session_state` 读回 `last_album` 与 `pending`（`src/orchestrator.py:29-40`）；处理 pending 接续（`resolver_pick` / `album_pick` / `manual_album` / `confirm_delete`，`src/orchestrator.py:47-74`）。
4. 按 intent 实例化对应 Agent 并执行（每个请求新建实例，无跨请求状态，`src/orchestrator.py:76-90`）。
5. Agent 产出 `AgentReply(text, trace, data)`（`src/knowledge_base/models/preference.py:80`）；编排器据 `data` 更新 `pending / last_album_id / last_album / confirm_delete`（`src/orchestrator.py:92-107`），落盘 `session_state` 与两行 `conversation_turn`（`src/orchestrator.py:110-126`）。
6. `server.chat` 逐条发出 `trace` 中的 `tool`/`plan` 事件，最后发 `message` 与 `done`（`src/server.py:102-106`）；异常映射为 `error` 事件（LLMError 专属文案，其余带类型名）。
7. 前端按 `ev.type` 累积 trace 或记录 final message，`addAgent` 渲染并 `refreshStats`。

---

## 3. Core Components & Module Design

### 3.1 `src/server.py` — HTTP 接入层

- **职责**：暴露 REST/SSE 端点、启动探活、静态资源、兼容旧 `dispatch`。
- **关键对象/函数**：
  - `ChatIn(BaseModel)`（`:63`）、`sse(payload)`（`:68`）、`dispatch()` 兼容层（`:72`）。
  - `chat()`（`:92-114`）：`route()` → `dispatch()` → SSE 流；`LLMError` 与其他 `Exception` 两种错误出口。
  - `health()`（`:77-89`）：返回 `llm.describe()`、`external.provider_status()`、`counts`（专辑/评价/生效评价/有评价专辑）、`tools.describe_tools()`，并直接执行 SQL 统计。
  - 多个管理端点直接 `from albumdb import store as db` 调函数（`:137,159,163,183,204,224,228,239,...`）。
- **调用关系**：依赖 `config`、`tools`、`external`、`llm`、`router`、`Orchestrator`、`excel_export`、`KnowledgeBase`、`profile_view`。
- **输入/输出**：JSON → JSONResponse / FileResponse / `StreamingResponse(text/event-stream)`。
- **耦合**：接入层承担了部分业务校验与数据聚合（例如 `/api/albums/{id}` 在路由函数里拼 aliases/tracks/track_reviews/external_ids），与数据层强耦合，非薄控制器。

### 3.2 `src/orchestrator.py` — 编排与会话

- **类** `Orchestrator`（`:20`），`dispatch(message, session_id, routed=None) -> dict`（`:27`）。
- **职责**：
  1. 路由只跑一次（可注入 `route_fn` 供单测）；
  2. pending 状态优先于新路由：候选序号/标题回选（`:48-66`），手动建档与删除确认（`:68-74`）；
  3. 按 intent 分派到四个 Agent（`:76-90`）；
  4. 回写会话：`last_album_id`、`last_album`、`pending`、`confirm_delete`（`:92-107`）；
  5. 持久化：`session_state` 两个 key（`last_album`、`pending`）+ `conversation_turn` 每轮两行（`:110-126`）；
  6. 内存保留 `recent` 最近 12 轮（24 条消息）与 `history` 最近 20 条意图（`:117-131`）。
- **依赖**：四个 Agent、`router.route`、`albumdb.store`。
- **耦合**：编排层直接依赖 store 做会话落盘，且 pending 结构在 Orchestrator、IngestAgent、CorrectAgent、ChatAgent 间以松散 dict 协议耦合（`kind` 取值 `resolver_pick / album_pick / manual_album / confirm_delete / need_title` 分散在多个文件构造与消费，无集中定义）。

### 3.3 `src/agent/router.py` — 意图路由

- **纯函数** `rule_intent(text)`（`:81-156`）：按优先级命中规则——自我询问 `SELF_KW` → 对比句式 → 更正/删除词 → 查库（含星级问句）→ 显式星级→录入 → 推荐词 → 录入词 → 艺人聊天 → 「聊这张」句式 → 改口 `_REFINE` → 指代 `_POINTER` → chat 词 → `_chat_about/_OPINION` → 问句→查库 → 兜底 smalltalk。
- **`route(text, llm)`**（`:159-196`）：无 LLM 直接用规则；有 LLM 时调用 `INTENT_SYSTEM` 拿 JSON，再做**锁定条件**：白名单 7 意图、`self_ref` 锁规则、`refine/compare` 锁规则、高置信 `album_chat` 不被降级 smalltalk、更正词强制 0.9、`artist_chat` 不被拉回、显式星级强制 `ingest`。异常静默退规则。
- **输入/输出**：文本 → `{intent, confidence, album_hint, artist_hint, query, [compare/refine/self_ref/action], [source:"llm"]}`。
- **耦合**：仅依赖 `prompts`、`signals.parse_stars`，无数据库依赖，可单测。

### 3.4 `src/agent/identity.py` — 身份适配器

- **职责**：把一句话变成全链路统一的 `seed`，并规定四状态 `matched / partial_match / multiple_matches / not_found`（`status_of` `:180`、`is_actionable` `:188`）。
- **关键函数**：
  - `_has_new_name(text, slots, last)`（`:41`）：书名号 / 引号 / 「艺人 的 标题」且非指代/追问/推荐询问 → 视为新名字。
  - `_seed_from_last(last)`（`:64`）：沿用上一张（`resolution.from_session = True`）。
  - `attach_library(kb, seed)`（`:73`）：若本地库已有档案，挂 `album_id`、回写 `album_external_id` 与 `album.mb_rg_id`，升级为 `matched`。
  - `resolve(kb, llm, text, slots, sess, providers=None)`（`:121`）：`resolver_choice` 直接成 seed → 指代/追问沿用 `last_album` → 有指代但无上下文返回 `not_found(needs_context)` → `parse_query` → `MusicResolver.resolve` → 组装 seed / placeholder。
  - `rec_key(seed)`（`:193`）：库外推荐项的稳定 key（`llm:artist|title`）。
- **耦合/副作用**：`attach_library` 在“解析”路径里执行写入并 commit（`:89-100`），解析函数带数据库副作用；`resolve` 内实例化 `MusicResolver`。

### 3.5 `src/music/resolver.py` — Music Resolver

- **设计输入对象** `Query`（`:57`），`parse_query`（`:90`）只做文本切分：剥离请求前缀/后缀、书名号、`艺人 的 标题`、年份/类型线索，不猜知识。
- **`MusicResolver.resolve(q)`**（`:449-514`）五步：
  1. `_library(q)`（`:371`）：`kb.music.find_in_library`（归一标题 + 别名，带艺人时必须艺人匹配），命中即 `matched`，`score=1.0`。
  2. `_search_all(title, artist)`（`:412`）：仅可用 Provider，线程池 `max_workers=min(4, len(avail))`，总超时 12s，单家异常记失败不影响其他家。
  3. `_merge(rows)`（`:257`）：按 `(norm_title, fold(artist))` 聚类为实体簇，合并标题/艺人/年份/类型/来源。
  4. `_score_cluster(cluster, q)`（`:185`）：标题相似 0.40、艺人 0.35、类型 0.10、多源一致 ≤0.20、年份 ≤0.10、原始分 0.03，再归一；否决规则：标题 `sim < 0.72` 拒；带艺人时艺人 `mismatch/missing` 拒、`token` 重叠封顶 0.70；无艺人且 `sim < 0.90` 拒。
  5. 阈值判定（`:476-503`）：`match_threshold=0.68`、`partial_threshold=0.50`、`margin=0.10`、`max_candidates=5`（`src/config.py:49-56`）；第一名与第二名差 < margin → `multiple_matches`；缺失字段 → `partial_match`。
- **`verify_candidate`**（`:516-558`）：推荐候选存在性校验，三态 `True / False / None`；先库内，再目录；目录全部失败返回 `None(providers_unavailable)` 而不是 `False`。
- **依赖**：`providers.build_providers`、`albumdb.store`、`config`。
- **状态**：**【已实现】**并被 identity / ingest / chat / recommend 共用；live 外部可用性依网络而定（**【待验证】**本轮未打真实外网）。

### 3.6 `src/agent/ingest_agent.py` — 录入 Agent

- **入口** `run(text, slots, pending, session)`（`:175`）：手动建档分支 → `resolve`（内部调 `identity.resolve` 并在必要时 `_hydrate` 精确补查目录）→ 按 `status` 分支：
  - `multiple_matches / partial_match` → 列出 ≤5 候选，`pending.kind="resolver_pick"`（`_candidates_reply` `:100`）；
  - `not_found` → 有分数时提议手动建档（`manual_album`），否则提示补全；
  - `matched` → `_ensure_album`（`:230`）：库内复用；有 MB ID 调 `tools.tool_album_ingest`；否则 `store.upsert_local_album` 建本地实体并挂所有外部 ID；最后 `_save_review`（`:321`）。
- **保存评价**：`ReviewExtractor.extract`（规则+LLM 合并）→ `kb.reviews.effective` 判断是否已有生效评价且本次有星级 → `supersede` 串链 → `tools.tool_review_save`；保存后触发 `preference_memory.derive`（容错不阻塞）。
- **输出**：文本回执 + 结构化 `receipt`（`_receipt_data` `:360`）+ `album_id/review_id/album/followups`。
- **依赖方向**：`identity`（同层）、`tools`、`review_extractor`、`albumdb.store`（直接）、`preference_memory`（直接）。
- **注意**：`data["album"]` 只截取 4 个流派，供会话 `last_album` 使用。

### 3.7 `src/agent/correct_agent.py` — 更正与删除 Agent

- **入口** `run`（`:35`）：`_locate` 定位（`:56`，顺序：书名号/槽位 → 整句撞库最长命中 → `session["confirm_delete"]` 确认 → 指代词取 `last_album_id` → 兜底上一张）→ 删除或 `_amend`。
- **`_amend`**（`:142-220`）：基于 `store.latest_review` 读取旧评分/维度，解析「改成 X」「不是缺点」「撤销」；生成 `overrides`，同值不写新版本；调用 `store.amend_review` 生成新版本（append-only），回执保留 `base_id → new_id`。
- **删除**（`:236-256`）：未带 `confirm_delete == album_id` 时只返回提示 + `pending{kind:"confirm_delete"}`；确认后 `store.delete_album`（先备份 JSON 再硬删）。
- **问题点**：`_locate` 中 `confirm_delete` 分支与 `_amend` 中 `noop` 判断各重复出现两份（`:88-106`、`:192-208`），属直接复制代码。

### 3.8 `src/agent/chat_agent.py` — 聊天 Agent（994 行）

- **职责集合**：`album_chat`（话题式聊专辑 + 对比入口）、`_try_compare`、`artist_chat`、`library_query`、`smalltalk`，以及组稿、事实校正、资料卡拼装。单个类承担 5 种意图 + 多套策略。
- **`album_chat`**（`:316-407`）：
  1. 对比句式先入 `_try_compare`；
  2. `identity.resolve` → 非 matched 走候选/未找到回复；
  3. `_topic(text)`（`:113`）按关键词归为 `track/narrative/production/background/overview/followup`；
  4. `_library_common(seed)`（`:411`）在同艺人/同流派/±4 年内找库内共通点，截断 3/2/2 条；
  5. 取自己对该专辑的生效评价 `my`；
  6. `_collect_research`（`:205`）调用 `research.collect`（带缓存）；
  7. 有 LLM → `_compose_llm`，否则 `_compose_rule`（`:630`）；
  8. 三道后处理：`_scrub`（`:610`，去自述废话/清理英文残留）→ `_anchor`（`:604`，修正“在他目录里”）→ `_fact_guard`（`:562`，按句删除无来源的具体断言：数字必须在白名单集合内；`_INVENTED/_IMPACT/_SITE/_RATED` 句直接丢）。
- **对比**（`_parse_two_albums` `:656`、`_try_compare` `:704`）：从「《A》和《B》」或分隔符拆两侧，各自解析成 seed；缺一侧或需确认时写 `pending`（携带 `compare/compare_other`）；两侧齐后走 `ALBUM_COMPARE_SYSTEM` 或规则。
- **`artist_chat`**（`:825`）：解析艺人名，列出库内该艺人作品（`mine`），组合提示词或规则回复。
- **`library_query`**（`:882-980`）：识别流派/星级阈值/时间窗/维度；清点类直接列表；否则 `tools.tool_review_search`（维度→关键词→仅结构化条件）；高分类问题走 `pref.top_rated_albums`；有 LLM 时用 `kb.retriever.context_block` 作为上下文；离线逐条列原话。
- **依赖**：`identity`、`external.editorial`、`research.collect`、`tools`、`albumdb.store`、`kb.music/analyzer/retriever`、`llm`。
- **耦合评价**：类内方法互相依赖实例状态少（多为局部变量），但职责过多、文件近千行，是未来拆分首选。

### 3.9 `src/agent/recommend_agent.py` — 推荐 Agent（802 行）

- **入口 `run`**（`:73-237`）：`identity.resolve` 定锚点（未点名且有推荐词时用库内最高分 `_top_rated_seed`；指代上一张但无上下文则停下来问，不顶替）；构建 `plan`（`_plan` `:241`：固定 9 步 `read_preferences → anchor → fingerprint → propose → verify → filter → score → explain → log`，`steps` 是数据结构，由 `run` 中 `for st in steps: if st.action == ...` 顺序执行，**非模型动态规划**）。
- **关键阶段**：
  - `_propose_raw`（`:381`）：一次 LLM 调用拿坐标 `axes` 与候选；`_as_items`（`:29`）容错各种 JSON 壳。
  - `_verify`（`:318-364`）：对每个库外候选调 `resolver.verify_candidate`；`True` 保留并回填目录事实与 confidence≥0.75；`None` 保留并降权 `unverified_factor=0.55`；`False` 剔除并计数。
  - `_filter`（`:472`）：硬过滤（同艺人、精选/现场等 `_JUNK_RE`、库内重复、轴重合不足 `MIN_AXIS_HITS=2`、把握不足等）。
  - `_rank`（`:575-639`）：按 `REC_WEIGHTS` 7 项加权（`src/config.py:65-73`：sonic 0.28 / taste 0.18 / novelty 0.12 / negative 0.14 / exploration 0.10 / confidence 0.08 / feedback 0.10）；`_feedback_score` 含 `album_stats` 的 reject/ignore 惩罚与 30 天内重复惩罚（`REC_PENALTY`）；排序后**同一艺人最多保留 1 张**（`:631-638`）。
  - `_explain`（`:672`）：LLM 写每张理由/intro，失败或形状不符退回规则 `_rule_reason`。
  - `log`：`kb.log_recommendation` 写 `rec_event`（前 5 张）+ 物化 `album_stats`（`src/knowledge_base/knowledge_base.py:38-60`）。
- **离线降级**：无 LLM 时 `_offline_candidates` 只从库内挑高分并明确“不算推荐”（`:656`）；无候选明确回复。
- **依赖**：`identity`、`MusicResolver`、`llm`、`config`、`kb.analyzer / music`；未直接使用 `tools.REGISTRY`。

### 3.10 `src/agent/llm.py` — LLM 适配器

- **类** `LLM`（`:77`），模块级单例 `get_llm()`（`:285`）。
- **机制**：`_resolve_provider`（无 key / offline → offline）；`available` 受 `auth_failed` 熔断影响（`:113-115`）；`probe()` 启动时 ping（`:125`）；`chat()`（`:140-214`）处理：reasoning 字段不被端点接受时去掉重发、401/403 时按 key 前缀猜正确端点重试（`_KEY_ENDPOINT` `:98`）、空 content 时先关推理重发、再放大 `max_tokens`（≤6000）重发、否则抛 `LLMError`；`_extract_json / _unwrap_json / _is_substantive` 与 `json()`（`:248-279`）处理代码块包裹、空壳重试与预算放大。
- **调用点**：`router.route`、`ReviewExtractor.llm_extract`、`ChatAgent._compose_llm/_compose_compare_llm/_compose_artist_llm/library_query`、`RecommendAgent._propose_raw/_explain`、`profile_view.narrative`。

### 3.11 `src/agent/tools.py` 与 `src/agent/external.py`

- **tools.py**：`Tool` dataclass（`:13`）、9 个 `tool_*` 函数（`:21-60`）、`REGISTRY`（`:63-73`）、`describe_tools()`、`call(name, kb, ...)`（`:80`）、`trace(name, digest, ok, ms)`（`:86`）。
  - 实际使用：`trace` 被广泛用于轨迹；`tool_album_ingest`、`tool_review_save`、`tool_review_search` 有直接调用（`ingest_agent.py:253,325`、`chat_agent.py:929-935`）；`REGISTRY` 仅用于 `/api/health` 展示；**`tools.call` 在当前代码库无调用点**（grep 确认），因此“工具注册表”不是运行时工具执行器。
- **external.py**：`_slug / _pitchfork / _tavily / _url_ok / _rym / editorial`（`:165`）、`provider_status`。Pitchfork 先直抓（页面内嵌 JSON 抠 `reviewBody` 与 `musicRating`），失败才用 Tavily 搜 RYM；`_url_ok` 要求是两家专辑页且 slug 同时含标题与艺人。取不到返回 `None`，不编造。

### 3.12 `src/music/providers.py`、`research.py`、`benchmark.py`

- **providers.py**：`Provider` 抽象 + 4 实现 `MusicBrainzProvider / ITunesProvider / DiscogsProvider / SpotifyProvider`；`build_providers(mb)`（`:360`）默认 MB（若传入）+ iTunes，Discogs/Spotify 有密钥才加入；`Candidate`（`:59`）、`classify_type`、`provider_status`。
- **research.py**：`collect(kb, target, focus, ...)`（`:49-216`）：先查 `album_research` 的 `marker` 缓存（TTL `cache_ttl_days=14`）；未命中则线程池 3 路并发取曲目表（按 Discogs→Spotify→iTunes 优先，已有 `track` 直接复用）、乐评（`external.editorial`）、背景（Tavily，仅 focus 为 background/production 且配了 key）；每条资料带 `source/source_url/confidence/payload` 落表；写 `marker`；答案组装在 `_assemble`（`:219`），输出 `identity/tracks/reviews/sources/missing/cached`。
- **benchmark.py**：`_CatalogProvider` 用 `album_benchmark.json` 离线回放 11 条用例（`run_case/run/main`）；`--live` 时走真实目录（**【待验证】**本轮未跑 live）。

### 3.13 `src/knowledge_base/` 与 `albumdb/`

- **门面** `KnowledgeBase`（`knowledge_base.py:17`）：初始化连接与 `MusicRepository / ReviewRepository / PreferenceRepository / Retriever / PreferenceAnalyzer / TagManager`；`log_recommendation` 写 `rec_event` 与 `album_stats`。
- **数据库初始化** `database/connection.py`：`connect` → `store.connect`；`init_db` 执行整份 `schema.sql`（全部 `IF NOT EXISTS`），`_migrate` 调 `store._ensure_columns` 给旧库补 `album.origin`，并对缺列的关键表（`rec_event` 缺 `mb_rg_id/album_id`）重建；`reset_index` 存在但无调用点。
- **抽取** `extraction/signals.py`（正则/词典确定性信号：`parse_stars`、`extract_dims`、`extract_tags`、`extract_quotes` 等）、`review_extractor.py`（`rule_extract` 与 `llm_extract` 合并，显式星级以规则为准；`guess_title_hints`）、`prompts.py`（10 个提示词常量集中管理）。
- **分析** `analysis/preference_analyzer.py::PreferenceAnalyzer.analyze` 聚合统计；`analysis/preference_memory.py::derive` 按生效评价重算推断型偏好（≥2 条证据），证据失效自动 `dismissed`；`analysis/profile_view.py::collect/summarize/narrative` 生成画像视图，规则综述 + 可选 LLM 叙事；`analysis/tag_manager.py::TagManager` 被实例化但主链路**未调用其方法**。
- **检索** `retrieval/review_search.py`：FTS5 trigram + `bm25()`，查询 <3 字符或 FTS 报错回退 `LIKE`；`retrieval/rag.py::Retriever`：`album_facts`、`retrieve`（评价检索 + 空查询兜底）、`context_block`；`retrieval/preference_search.py`：流派/维度/年代/分布/高分类等统计查询。
- **仓储** `repositories/{music,review,preference}_repository.py`：`MusicRepository` 负责 MB 检索/入库/查询/`find_in_library`（含别名）；`ReviewRepository` 提供 `effective/add/search`；`PreferenceRepository` 仅 `KnowledgeBase.snapshot_profile` 调用，而 `snapshot_profile` 主链路无调用（`preference_profile` 表因此不参与正常请求）。

### 3.14 `albumdb/store.py` 与 `albumdb/cli.py`、`albumdb/mb.py`

- `store.py`（1120 行）是所有 SQL 的核心：连接/建库（`connect`）、专辑去重与 upsert（`find_duplicate/upsert_album/upsert_local_album`）、评价写（`add_review`、`amend_review`）、删除与恢复（`delete_album/delete_review/restore_album`）、外部 ID 与别名、曲目与资料缓存、会话状态与偏好记忆、关系与曲目评价、查询与统计（`query_albums/query_reviews/album_profile/stats`）。
- **注意**：`store.py` 注释称“对外只暴露函数，不暴露 SQL 给 agent”，但 `server.py`、`chat_agent.py`、`rag.py`、`preference_search.py`、`preference_memory.py`、`excel_export.py`、`research.py`（经 store）等多个位置直接持有 `kb.conn` 执行 SQL，**SQL 并未真正收口在 store**。
- `mb.py`：`MBClient` 1.1s 限流、429/5xx 指数退避、响应缓存 `mb_cache`、日志 `ingest_log`；`build_payload` 组装专辑事实。
- `cli.py`：命令行子命令入口（369 行）；`__main__.py` 调 `cli.main`。

### 3.15 前端 `web/index.html`

- 单文件包含样式与脚本；`send()` 通过 `fetch` 读流、按 `\n\n` 切 SSE 事件；渲染 `intent/tool/plan/message/error`；`esc()` 对文本做 HTML 转义；抽屉（专辑库、评价管理）、画像面板、偏好管理、反馈（`/api/feedback`）、删除二次确认弹窗（`/api/reviews/{id}/delete`、`/api/albums/{id}/delete`）。
- **接口使用不完整**：前端实际 `fetch` 的路径仅 `/api/chat、/api/feedback、/api/health、/api/albums、/api/preferences、/api/reviews、/api/albums/{id}、/api/profile、/api/profile/generate、/api/reviews/{id}/delete、/api/albums/{id}/delete`（grep `web/index.html:1146-1844`）；`POST /api/albums`、`/aliases`、`/track-reviews`、`/api/relationships` 仅服务端提供，前端未接。

---

## 4. Data Architecture

### 4.1 数据库与选型

- **类型**：嵌入式 SQLite，文件 `data/albums.db`（WAL 模式、`foreign_keys=ON`、`timeout=5.0`，`store.py:48-51`）；实库大小约 2.4 MB（另有 4.2 MB WAL）。
- **选型原因（结合实现）**：单人本地、零运维、事务与 FTS5 足够、易备份（JSON/单文件）；架构中明确“不引入向量库/图数据库”（`schema.sql:365`、`rag.py:4-5`、`README/ARCHITECTURE` 亦声明）。
- **现状统计**（实库 `sqlite_master` + 数据快照，2026-12-18）：**29 表 / 23 索引 / 1 视图（`v_review`）/ schema v5**；当前数据 8 张专辑、13 条评价（仅当前工作区样本）。

### 4.2 Schema 分组与核心关系

| 分组 | 表 | 说明 |
|---|---|---|
| 事实层（事实来自目录/外部） | `album`、`artist`、`album_artist`、`genre`、`genre_alias`*、`album_genre`、`edition`、`rating` | `album.id` 内部主键；`mb_rg_id` 可空部分唯一；`rating` 按 `(album_id, source)` 存 `score/scale_max/score_norm` |
| 判断层（用户观点） | `review`、`review_insight`、`review_fts`（虚表）、`tag`*、`album_tag`*、`track_review`、`preference_memory` | `review.supersedes_id` 版本链；FTS5 trigram 虚表需手工同步 |
| 行为/会话层 | `rec_event`、`album_stats`、`conversation_turn`、`session_state` | `album_stats` 为物化统计；会话状态 JSON |
| 身份/资料层 | `album_external_id`、`album_alias`、`track`、`album_research`、`music_relationship` | 外部 ID 唯一 `(source, external_id)`；资料卡 `entity_key + kind` |
| 元数据/缓存/预留 | `schema_meta`、`mb_cache`、`ingest_log`、`preference_profile`*、`review_vec`* | 带 * 者主链路未使用或仅预留 |

> `*`：`genre_alias`、`tag`/`album_tag`、`preference_profile`、`review_vec` 当前主链路未读写（grep 确认：`genre_alias` 无 SQL 引用；`tag` 仅在未被调用的 `TagManager` 中；`preference_profile` 仅 `snapshot_profile` 使用而该方法无调用；`review_vec` 无写入代码）。属于预留或遗留表。

```mermaid
erDiagram
    album ||--o{ album_artist : "has"
    artist ||--o{ album_artist : "performs"
    album ||--o{ album_genre : "tagged"
    genre ||--o{ album_genre : "classifies"
    album ||--o{ edition : "releases"
    album ||--o{ rating : "rated by source"
    album ||--o{ review : "has versions"
    review ||--o{ review : "supersedes_id"
    review ||--o{ review_insight : "dims"
    review ||--|| review_fts : "rowid=review.id (manual sync)"
    album ||--o{ album_external_id : "external ids"
    album ||--o{ album_alias : "aliases"
    album ||--o{ track : "tracklist"
    album ||--o{ track_review : "track notes"
    album ||--o{ rec_event : "recommendation log"
    album ||--|| album_stats : "materialized stats"
    album ||--o{ album_research : "research cache (album_id nullable)"
    album {
      int id PK
      text mb_rg_id "nullable, partial unique"
      text title_norm
      int release_year
      text primary_type
      text status "confirmed/draft"
      text origin "musicbrainz/resolver/manual"
      text primary_language
      int metadata_completeness
    }
    review {
      int id PK
      int album_id FK
      real rating "nullable, 0.5 step"
      text body
      text created_at "user time / microsecond on amend"
      text recorded_at
      int supersedes_id FK "chain"
      text extracted_by
    }
    album_external_id {
      int album_id FK
      text source
      text external_id
      text url
      text fetched_at
    }
    album_research {
      int id PK
      text entity_key
      int album_id FK
      text kind "identity/tracklist/review/background/marker"
      text source
      text source_url
      real confidence
      text payload
    }
    preference_memory {
      int id PK
      text user_id
      text statement
      text kind "taste/aversion/exploration"
      int polarity
      text basis "explicit/inferred"
      text evidence_review_ids "JSON array"
      text status "active/dismissed"
    }
    rec_event {
      int id PK
      int album_id FK "nullable for out-of-library"
      text mb_rg_id
      int rank
      real score
      text score_breakdown "JSON"
      text user_action
    }
    session_state {
      text session_id PK
      text key PK
      text value "JSON"
    }
```

### 4.3 数据模型与读写流程

- **领域模型（Pydantic）**：`src/knowledge_base/models/preference.py`：`GenreTaste / DimensionTaste / PreferenceProfile / PlanStep / Candidate / Recommendation / AgentReply`；`models/music.py`：`AlbumCard / AlbumDraft`；`models/review.py`：`ReviewDraft / DIM_ZH`。
- **写入流程**：
  - 录入/更正：`store.add_review / amend_review` 在同一事务序列里插入 `review`、`review_insight`、`review_fts` 后 `commit`（`store.py:229-252, 537-566`）。
  - 删除：`delete_album` 先反射所有含 `album_id` 列的表生成 JSON 备份，再 `DELETE FROM album` 触发级联（`store.py:570-610`）；`delete_review` 先缝合 `supersedes_id` 子链再删本体（`:613-648`）。
  - 去重：`find_duplicate` 只按 `title_norm`，无艺人时仅唯一命中才复用（`:72-85`）；`upsert_local_album` 还会按外部 ID 复用（`:734+`）。
  - 偏好记忆：`add_preference_memory` 对 `basis=inferred` 强制 `evidence >= 2`（否则 `ValueError`，`store.py:973+`，由 `server.py:243-244` 映射为 400）。
  - 推荐日志：`log_recommendation` 写 `rec_event` 并 upsert `album_stats`；`/api/feedback` 改最近一条 `rec_event` 的 `user_action` 并更新统计（`server.py:413-445`）。
- **读取流程**：`query_albums/query_reviews` 通过 `_effective_review_sql()`（`NOT EXISTS` 找链尾）取生效评价；`album_profile` 拼基础事实 + 版本链 + 维度 + rec_events；`review_search` 用 FTS5 BM25 先取候选 rowid 再 join `v_review` 应用过滤。
- **缓存**：`mb_cache`（URL 级响应缓存，含 TTL 列，`mb.py:60-86`）；`album_research`（`marker` 行做 TTL 14 天缓存，`research.py:58-66`）；其余无应用层缓存。
- **一致性**：无分布式一致性需求；本地一致性依赖 SQLite 事务 + 外键级联 + 手工维护 FTS。**风险**：`review_fts` 无触发器自动同步，所有写入路径（add/amend/delete/restore）都显式插入/删除 FTS；若漏一条或外部直接改库即索引漂移，而 `reset_index` 没有入口。

### 4.4 冗余、索引与完整性问题

- **物化冗余**：`album_stats` 可由 `rec_event` 重建（注释已声明非唯一真相）；`review_fts` 可由 `review` 重建（但无重建入口）；`preference_profile` 预留快照。
- **索引**：23 个索引覆盖 `album(title_norm/release_year/primary_type+year)`、`review(album_id/created_at/rating)`、`review_insight(dim,polarity)`、`album_external_id(source,external_id) UNIQUE`、`track(album_id,disc,position)`、`album_research(entity_key,kind)`、`conversation_turn(session_id,id)`、`album_alias(alias_norm)`、`session_state` 主键、`preference_memory UNIQUE(user_id,kind,statement)` 等；`album_alias.norm` 与 `album_genre.genre_id` 等查询路径有索引支撑。
- **潜在完整性问题**：
  1. `album.user_id`、`preference_memory.user_id` 存在但其他表无用户列，多用户化需大改；
  2. `album.mb_rg_id` 可空 + 仅部分唯一，去重靠 `title_norm + 艺人` 的启发式，存在同名不同版本/重制版误合并或漏合并可能；
  3. `review` 的 `UNIQUE(album_id, body, created_at)` 与 `amend_review` 微秒时间戳依赖本地时钟；同一句话重复录入依赖该约束；
  4. `delete_album` 反射备份覆盖“有 album_id 列的表”，但 `review_fts` 不含 album_id，只靠显式删除 `rid_list`；`restore_album` 已实现（`store.py:651`）却**无 API/CLI 暴露**，`reset_index`、`genre_alias` 同样无入口；
  5. `session_state` 键值 JSON 无 schema 校验，读取时 `try/except` 静默跳过脏值。

---

## 5. API & Interface Design

### 5.1 对外 HTTP 接口（全部来自 `src/server.py`）

| Method | Path | 请求 | 响应 / 状态 | 备注 |
|---|---|---|---|---|
| GET | `/` | — | `web/index.html` 或 404 JSON | 单页入口 |
| GET | `/static/*` | — | 静态文件 | 仅当 `web/` 存在 |
| GET | `/api/health` | — | `{ok, llm, external, counts, tools}` | 直接 SQL 统计；`tools` 为能力目录描述 |
| POST | `/api/chat` | `{message:str, session_id:str="default"}` | `text/event-stream`；事件 `intent/tool/plan/message/done/error` | 同步生成器；`message` 事件含 `{text,data,intent,mode}` |
| GET | `/api/export.xlsx` | — | xlsx 文件；失败 500 JSON | `excel_export.export_reviews` 生成到 `data/exports/` |
| GET | `/api/albums` | `limit=50` | `{ok, albums:[AlbumCard]}` | 按评分排序（`kb.music.query(order="rating")`） |
| GET | `/api/albums/{album_id}` | — | `{ok, album:{...aliases,tracks,track_reviews,external_ids}}`；404 | 调 `store.album_profile` 等 |
| POST | `/api/albums` | `{title, artist?, year?, genres?, alias?}` | `{ok, album_id, created, album}`；400（空标题） | `upsert_local_album`；前端未接 |
| POST | `/api/albums/{id}/aliases` | `{alias, source="user"}` | `{ok, aliases}`；400/404 | 前端未接 |
| POST | `/api/albums/{id}/track-reviews` | `{track_title, body, rating?, track_id?}` | `{ok, track_review_id, track_reviews}`；400/404 | 前端未接 |
| GET | `/api/preferences` | `include_dismissed=true, refresh=true` | `{ok, memories}` | `refresh` 时先 `preference_memory.derive`（异常吞掉） |
| POST | `/api/preferences` | `{statement, kind, polarity, basis, confidence?, evidence_review_ids?}` | `{ok, id, created}`；400（ValueError） | inferred 需 ≥2 证据 |
| PATCH | `/api/preferences/{id}` | 可部分字段；`status` 限 active/dismissed | `{ok, memory}`；400/404 | |
| DELETE | `/api/preferences/{id}` | — | `{ok, deleted}`；404 | |
| GET | `/api/profile` | `refresh=true` | `{ok, ...画像结构, summary}`；500 | 规则综述，不调模型 |
| POST | `/api/profile/generate` | — | `{ok, ..., narrative, source:"llm"/"rule", note}`；500 | 有模型时写叙事；失败退回规则并注明 |
| GET | `/api/relationships` | `entity?, relationship_type?` | `{ok, relationships}` | 前端未接 |
| POST | `/api/relationships` | `{source_entity, target_entity, relationship_type, source?, source_url?, confidence?}` | `{ok, id}`；400 | 前端未接 |
| POST | `/api/albums/{id}/delete` | `{confirm:bool=false}` | 未确认：409 `{ok:false, need_confirm, title, reviews}`；确认：`{ok, backup}`；404 | 二次确认 |
| GET | `/api/reviews` | `limit=300` | `{ok, reviews:[{review_id, album_id, ..., supersedes_id, is_effective}]}` | 管理列表 |
| POST | `/api/reviews/{id}/delete` | `{confirm:bool=false}` | 未确认 409；确认 `{ok, backup, album_id, new_effective_id}`；404 | 删单版本，重缝合链 |
| POST | `/api/feedback` | `{album_id?, mb_rg_id?, action:accepted/rejected/ignored, note?}` | `{ok, recorded, updated_event}`；400 | 更新最近 `rec_event` 与 `album_stats` |

**请求/响应约定**：成功均 `{ok: true, ...}`；失败用 `JSONResponse({"ok": False, "error": str}, status_code=...)`，无统一错误码表；404/400/409/500 直接语义使用。鉴权无（见 §9）。

### 5.2 前后端通信机制

- 非流式接口：常规 JSON over `fetch`。
- 对话：`POST /api/chat` 返回 `StreamingResponse(media_type="text/event-stream")`，每条 `data: <json>\n\n`；前端 `resp.body.getReader()` 增量解析（`web/index.html:1146-1176`）。
- 没有 WebSocket、没有前端路由、没有 CDN 依赖；样式与脚本内联，静态目录通过 FastAPI `StaticFiles` 挂载。

### 5.3 内部模块接口

- **统一回复协议** `AgentReply`（`models/preference.py:80`）：`intent, text, trace: list[dict], data: dict`；`trace` 元素为 `{type:"tool"/"plan", tool, digest, ok, ms}` 或 plan 事件。
- **统一 seed 协议**（`identity.py`）：`{title, artist, year, album_id, in_library, scene, sources, status, resolution, confidence, ...}`。
- **pending 协议**（dict）：`{kind, candidates?, intent?, album_id?, title?, source_text?, compare?, compare_other?, action?}`。
- **工具协议**：`tools.trace()` 被使用；`REGISTRY/call` 未被运行时使用。
- **异常传播**：底层（`httpx`/`urllib`/SQLite）异常多数在模块内被捕获并降级（LLM → 规则；Provider 单家失败记入 `providers_failed`；外部资料失败返回 `None`；推荐/画像异常降级）；`server.chat` 只对 `LLMError` 与兜底 `Exception` 两类出口做 SSE `error`；数据库唯一/约束类异常在部分端点未捕获（例如 `/api/albums` 重复建库依赖 `find_duplicate` 逻辑而非捕获 `IntegrityError`），可能返回 500。

---

## 6. Core Execution Workflow

以最核心的「自然语言录入一条评价」为例（实际调用链；同链路也是身份识别与版本链的主路径）：

**输入**：「听了 Rosalía 的《LUX》，给 4.2 分，制作很亮但后半张散」

1. `web/index.html::send()` → `POST /api/chat` `{message, session_id}`。
2. `src/server.py::chat` 生成 SSE 流；首事件前 `route(message, llm)`：
   - 规则 `rule_intent` 命中星级 + 录入词 → `intent="ingest"`；有 LLM 时 `llm.json(INTENT_SYSTEM, ...)` 可纠偏，但显式星级强制 ingest（`router.py:187-188`），且显式星级该句会命中 `rule_intent` 的 `stars is not None and not has_rec` 分支（`:118-119`）。
3. 发出 `intent` 事件；调用 `Orchestrator.dispatch(message, session_id, routed)`；`routed` 已给 → 不再路由（`orchestrator.py:45`）。
4. `Orchestrator` 取会话（必要时从 `session_state` 接回 `last_album/pending`），处理 pending（此例无）→ `IngestAgent(kb, llm).run(message, routed, pending, sess)`。
5. `IngestAgent.resolve` → `identity.resolve`：
   - `_has_new_name` 为真；`parse_query` 剥出 `title="LUX"`, `artist="Rosalía"`；
   - `MusicResolver.resolve(q)`：`_library` 未命中（或命中库内则直接 matched）→ `_search_all` 并发查 MB/iTunes（及配置的 Discogs/Spotify）→ `_merge` 聚类 → `_score_cluster` 打分 → 阈值判定 `matched / partial_match / multiple_matches / not_found`；
   - matched：`candidate_to_seed` + `attach_library`（若库中已有同艺人同标题/别名则挂 `album_id`、回写外部 ID 映射）。
6. `matched` → `IngestAgent._ensure_album`：
   - 库内已有：直接取 `album_id` 与档案；
   - 库外且有 MB ID：`tools.tool_album_ingest` → `MusicRepository.ingest` → `MBClient.build_payload`（MB 抓取、缓存、限流）→ `store.upsert_album`；
   - 无 MB ID 或 MB 抓取失败：`store.upsert_local_album` 用 Resolver 给的目录事实建本地实体并挂全部外部 ID。
7. `_save_review`：`ReviewExtractor.extract`（规则抽取星级/维度/情绪，有 LLM 时再 LLM 抽取并合并，显式星级取规则）→ `kb.reviews.effective(album_id)` 判断是否已有生效评价且有星级 → `supersede` → `tools.tool_review_save` → `store.add_review`（写 `review`、`review_insight`、`review_fts`，提交）→ 触发 `preference_memory.derive`（异常忽略）。
8. 返回 `AgentReply(text=回执, data={album_id, review_id, album, receipt, followups}, trace=[identity, album_ingest/local_album, review_save])`。
9. `Orchestrator` 更新 `sess.last_album_id / last_album`，清理 pending；`session_state` 落盘 `last_album/pending`；写两行 `conversation_turn`。
10. `server.chat` 依次发 `tool` 事件 → `message` 事件（含 `data.receipt`）→ `done`。
11. 前端 `addAgent` 渲染，`renderReceipt` 渲染结构化回执，`refreshStats` 刷新计数。

```mermaid
sequenceDiagram
    autonumber
    participant B as 浏览器 index.html
    participant S as server.py /api/chat
    participant R as router.route
    participant O as Orchestrator.dispatch
    participant I as IngestAgent
    participant ID as identity.resolve
    participant MR as MusicResolver
    participant P as Providers (MB/iTunes/...)
    participant EX as ReviewExtractor
    participant DB as SQLite (store.py)

    B->>S: POST /api/chat {message, session_id}
    S->>R: route(message, llm)
    R->>R: rule_intent + 可选 llm.json(INTENT_SYSTEM) + 锁定规则
    R-->>S: routed {intent:"ingest", ...}
    S-->>B: SSE intent
    S->>O: dispatch(message, session_id, routed)
    O->>DB: get_session_state(last_album,pending) (仅首见会话)
    O->>I: run(text, routed, pending, sess)
    I->>ID: resolve(kb,llm,text,slots,sess)
    ID->>MR: resolve(parse_query(text))
    MR->>DB: _library 查本地库/别名
    alt 本地未命中
        MR->>P: _search_all 线程池并发（4 worker, 12s）
        P-->>MR: 候选
        MR->>MR: _merge 聚类 + _score_cluster 打分 + 阈值判定
    end
    MR-->>ID: {status, chosen, candidates, sources}
    ID->>DB: attach_library 挂库内档案/回写外部ID
    ID-->>I: seed {status, title, artist, sources...}
    alt status = matched
        I->>DB: _ensure_album: MB ingest 或 upsert_local_album
        I->>EX: extract(text)（规则 + 可选 LLM）
        I->>DB: add_review → review/review_insight/review_fts
        I->>DB: preference_memory.derive（容错）
        I-->>O: AgentReply(text=回执, data={album_id,receipt,...})
    else status = multiple/partial
        I-->>O: AgentReply(data.pending=resolver_pick)
    else status = not_found
        I-->>O: AgentReply(data.pending=manual_album/need_title)
    end
    O->>DB: set_session_state(last_album,pending) + add_turn ×2
    O-->>S: {intent, routed, reply}
    S-->>B: SSE tool ×N → SSE message {text,data} → SSE done
    B->>B: addAgent / renderReceipt / refreshStats
```

**是否涉及 LLM / Tools / RAG / Memory**（此流程）：

- LLM：路由纠偏（可选）、评价抽取（可选）；无候选时 `_hydrate` 仍不使用 LLM 猜实体。
- Tools：`tool_album_ingest`、`tool_review_save` 直接函数调用（非模型选择）。
- RAG/检索：此链路不检索历史评价；检索仅用于 `library_query`（`review_search` + `retriever.context_block`）。
- Memory：写 `session_state`、`conversation_turn`；`preference_memory` 触发派生；读会话 `last_album/pending`。

其他核心链路的要点（不在上图重复）：
- **聊专辑**：`identity.resolve` → 非 matched 出候选/未找到 → `_topic` → `_library_common` → `research.collect`（缓存命中直接返回，否则并发曲目/乐评/背景并落 `album_research`）→ LLM 或规则组稿 → `_scrub/_anchor/_fact_guard`。终止：单轮返回，无循环。
- **推荐**：`identity.resolve` 定锚点 → 9 步 plan 顺序执行 → `verify_candidate` 三态校验 → `_filter` → `_rank` → `_explain` → `log_recommendation` 写 `rec_event/album_stats`。

---

## 7. AI / Agent Architecture

### 7.1 设计模式

**Workflow-based / Orchestrated Pipeline Agent（工作流式编排，非 ReAct、非自主 Tool-Calling Agent）**。

- 控制权在 Python：意图路由、Agent 分派、推荐 9 步 plan、会话状态机全部是确定性代码；LLM 不决定“下一步调什么工具”，没有 `while` 工具循环、没有停止决策器。
- 每个“Agent”是一次请求内创建的无状态对象（`IngestAgent(kb, llm)` 等，`orchestrator.py:76-90`），仅 `RecommendAgent` 在实例内持有本轮的 `_seed/_axes/_taste` 临时字段。
- LLM 仅在固定节点被调用（列表见 §3.10）；任何 LLM 失败/未配置都会走确定性兜底（离线规则）而不是中断。

### 7.2 LLM 职责与 Prompt 组织

- 适配层：`src/agent/llm.py`（无框架，直接 httpx 调 `/chat/completions`；JSON 模式通过 `response_format: json_object`；文本模式直接 `chat()`）。
- 提示词统一集中在 `src/knowledge_base/extraction/prompts.py`：`INTENT_SYSTEM`（路由纠偏）、`EXTRACT_SYSTEM`（评价结构化）、`ALBUM_CHAT_SYSTEM`、`ALBUM_PLAN_HINT`（话题提示）、`REC_CANDIDATE_SYSTEM`、`REC_REASON_SYSTEM`、`FACT_CHECK_SYSTEM`、`ALBUM_COMPARE_SYSTEM`、`ARTIST_CHAT_SYSTEM`、`PROFILE_SUMMARY_SYSTEM`。
- 组稿模式：`ChatAgent._compose_llm` 注入资料卡、最近对话、话题、自己的生效评价与共通点；输出再经 `_scrub/_anchor/_fact_guard` 三道确定性闸门（分数白名单来自资料卡数字 + 我的评分 + 年份），防止模型编造评分/引语。
- 实证约束：`_fact_guard` 是正则+数字白名单，不是语义验证（`chat_agent.py:562-599`）；`FACT_CHECK_SYSTEM` 与 `ALBUM_PLAN_HINT` 在 `prompts.py` 中有定义但当前主链路无引用点（grep 确认 0 处 `prompts.xxx` 调用），事实闸门实际由 `_fact_guard` 与 `_scrub` 承担。

### 7.3 Tool Registry / Executor 的真实状态

- `tools.py` 定义了 `Tool`、`REGISTRY`（9 项）与 `call()`，`/api/health` 会返回 `describe_tools()`；**但 `call()` 无调用者**，Agent 与端点都是直接函数调用（`tools.tool_*` 或 `store.*`）。因此现状是“能力目录 + 统一 trace 约定”，**不是**可被模型调度或动态注册的工具执行器。
- 影响：可解释性强、离线可控；但“工具层”并未真正成为边界，能力调用散落在 `store`、`tools`、`kb.*` 三处（例如推荐 Agent 完全不经过 tools；chat 的 library_query 部分经过 `tool_review_search`，部分直接 `pref.top_rated_albums`）。

### 7.4 Knowledge Base / RAG / Memory 的区别

| 概念 | 本系统实现 | 位置 | 用途 |
|---|---|---|---|
| Knowledge Base（结构化事实库） | SQLite schema v5 全部表 | `albumdb/schema.sql`、`store.py` | 专辑事实、评价、推荐日志等 |
| RAG（检索增强） | FTS5 BM25（`review_search.py`）+ 结构化过滤 + `Retriever.context_block`；无向量检索（`review_vec` 预留） | `src/knowledge_base/retrieval/` | 查库问答时把历史原话作为带 citation 的上下文 |
| 短期对话记忆 | 进程内 `sessions[session_id]["recent"]`（最近 12 轮）+ `conversation_turn` 表（每轮 2 行，`recent_turns` 取最近 8/12 条供聊专辑） | `orchestrator.py:117-126`、`chat_agent.py:296-312`、`store.py:890-903` | 续聊、避免重复 |
| 会话状态记忆 | `sess.last_album / pending / confirm_delete` + `session_state` 表（`last_album`、`pending` 两 key 落盘，首见会话读回） | `orchestrator.py:29-40,110-114`、`store.py:905-942` | 指代“这张/它”跨轮、进程重启接续 |
| 长期偏好记忆 | `preference_memory`（推断型需 ≥2 条证据，证据失效自动 dismissed）+ `preference_analyzer` 统计 | `preference_memory.py`、`store.py:973+` | 推荐排序与画像 |
| 资料卡缓存（类 RAG 外部证据） | `album_research`（`identity/tracklist/review/background` + `marker` TTL 14 天） | `research.py`、`store.py:856-888` | 聊专辑时提供带来源的事实材料 |

### 7.5 Context Management 与 Conversation Management

- 会话以 `session_id` 为键，存于 `server.SESSIONS`（即 `orchestrator.sessions` 的同一 dict，`server.py:57`）；单进程内存 + 关键状态落盘。
- 每轮写两行 `conversation_turn`（user/assistant 及 intent）；聊专辑取 `sess.recent` 最近 8 条，若空则从 `conversation_turn` 读最近 8 条（`chat_agent.py:300-312`）。
- `last_album` 内容因意图不同而不同：录入/更正是 `data.album`（含 rgid/type/genres）；聊专辑是 `data.facts`（title/artist/year/album_id/scene/type）；`attach_library` 可把外部候选升级并写 `album_id`。
- `pending` 在 `Orchestrator` 最前处理（优先于新路由），保证“回序号”“确认删除”这类短回复能回到原流程。

### 7.6 决策流程、异常处理与终止条件

- **决策**：意图（规则+可选 LLM 纠偏）→ 状态（matched 才继续；否则问人）→ 策略（有 LLM 用 LLM 组稿/候选，否则规则；资料缺失标注 `missing`）→ 后处理闸门。
- **异常处理**：LLM 不可用/401 熔断 → `available=False`，全局降级离线；单家 Provider 失败不影响其他家并记 `providers_failed`；外部资料取不到返回 `None`，回复明确“没取到”；推荐核验三态避免把“网络不通”当作“不存在”；缺失内容在 `partial_match` 时要求确认。
- **终止**：每次 `dispatch` 恰好产生一条 `AgentReply`；推荐固定 9 步；研究/检索有超时（`_search_all` 12s、`research` 12s、Pitchfork 8s、Tavily 9s、LLM 60s）；无自主循环，因此不存在无限循环或失控工具调用；请求超时/异常由 SSE `error` 事件收尾。

### 7.7 是否存在“过度 Agent 化”

- **保留为 LLM 节点是合适的**：意图纠偏（弥补规则覆盖）、评价抽取、聊专辑组稿（需自然语言质量）、推荐候选发现（模型列举同轴唱片，随后由确定性 verify/filter/rank 兜底）、推荐/画像文案。
- **不需要 Agent 化的部分（现实已如此）**：实体识别明确不用 LLM 猜，而是 Resolver 确定性流程；推荐 plan 虽叫 `PlanStep`，实际是固定脚本；`Tool`/`REGISTRY`/`call` 目前无模型调度需求，处于“目录+预留”状态；`scoring.py`（`score_candidate/freshness_from_count/novelty_score`）无任何引用，属遗留模块；`RecommendAgent` 与 `ChatAgent` 以类包装无状态流程，可函数化但不能带来行为差异（不是功能缺陷，属结构冗余）。

---

## 8. Infrastructure & Deployment

### 8.1 本地开发与运行

- 解释器：项目 `.venv`（`./.venv/bin/python`）；依赖：`requirements.txt`（fastapi、uvicorn、httpx、pydantic、openpyxl、pytest）。
- 启动脚本 `run.sh`：候选解释器探测（项目 venv → 当前 venv/conda → conda 环境遍历 → `python3`）并验证 `fastapi/uvicorn/pydantic/openpyxl` 可导入，缺失则创建 `.venv` 并安装；用 `lsof -tiTCP:$PORT -sTCP:LISTEN` 检查端口占用；`exec "$PY" -m src.server $PORT`（默认 8765）。
- `src/server.py` 直接运行默认端口 8000（`:458`），`run.sh` 传参覆盖。服务绑定 `127.0.0.1`，单 uvicorn 进程（无 `workers` 参数）。
- 测试：`./.venv/bin/python -m pytest tests -q`（本环境需 `--basetemp` 规避 pytest 临时目录冲突；结果 225 passed）。基准集：`album_benchmark.json` + `src/music/benchmark.py`；离线 11/11 为项目既有口径（本轮未重跑 live）。

### 8.2 Docker / Docker Compose / CI/CD

- 仓库内**没有** `Dockerfile`、`docker-compose.yml`、`.github/` 或其他 CI 配置；无依赖锁定文件（无 `poetry.lock/requirements.lock`）；无部署脚本。属于纯本地单机运行。

### 8.3 配置与环境变量

- 配置集中 `src/config.py`，自带极简 `.env` 解析（`_load_dotenv`，已存在环境变量优先）。
- 变量：`LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`LLM_TIMEOUT`、`LLM_THINK`、`TAVILY_API_KEY`、`DISCOGS_TOKEN`、`SPOTIFY_CLIENT_ID/SECRET`、`WIKI_LANG`、`WIKI_ENABLED`（`config.WIKI_ENABLED` 定义但当前代码未见使用点，**【待验证】**/可能遗留）、`MB_USER_AGENT`、`ALBUMDB_PATH`。
- 代码内常量配置：`RESOLVER` 阈值、`REC_WEIGHTS`、`REC_PENALTY`、`REC_VERIFY`、路径 `ROOT/DATA_DIR/EXPORT_DIR/WEB_DIR`。
- `.env` 存在于项目根（值按密钥处理，不在文档中复述）。

### 8.4 日志、监控、错误追踪

- 日志：`server.py` 启动时打印 LLM/端点状态到 stderr；`MBClient._log` 写 `ingest_log` 表（`mb_fetch` 成功/重试）；业务轨迹是每轮 `AgentReply.trace`（仅内存/SSE，不落库）；无统一 logging 模块、无文件日志轮转、无指标（metrics）、无 tracing、无告警。
- 健康检查：`GET /api/health` 提供 llm/外部提供器状态与计数，可作为人工探活；`LLM.probe()` 仅在启动时执行一次。
- 文件产物：`data/deleted/*.json`（删除备份，当前 96 个文件）、`data/exports/*.xlsx`、`data/backup-before-cleanup.db`（历史手工备份）。

---

## 9. Security & Reliability

### 9.1 身份认证与权限

- **无认证、无授权、无用户隔离**：单用户设计，`album.user_id`、`preference_memory.user_id` 固定 `'local'`；服务只监听 `127.0.0.1`；`POST /api/chat` 的 `session_id` 由客户端任意指定，无会话归属校验。
- 风险：本机其他进程或浏览器页面（若无 CSRF 防护）可调用本地写接口；JSON 端点需要预检（降低简单跨站表单风险），但无 token 仍是**本地信任边界**而非安全边界。删除类端点用 `confirm=true` 作为防误触而非防攻击机制。

### 9.2 密钥与敏感信息

- `LLM_API_KEY`、`TAVILY_API_KEY`、`DISCOGS_TOKEN`、`SPOTIFY_*` 存于项目根 `.env` 明文，由 `config._load_dotenv` 读入环境变量；未看到日志打印完整密钥（`llm.describe()` 只输出 provider/model/base_url/note/reason）。`.env` 若共享目录需注意泄露；无密钥轮换/加密存储机制。

### 9.3 输入验证与安全边界

- API 层用 Pydantic 约束类型与默认值；业务校验在函数内（空标题/空别名 400、`status` 白名单、`action` 白名单、`confirm` 二次确认）。
- SQL：绝大多数使用参数绑定；少数 f-string 拼接来自内部常量/白名单（`feedback` 的列名从固定映射取；`delete_album/restore_album` 的列名来自 `PRAGMA table_info` 与 `sqlite_master`；`review_search` 的 `tail` 由内部固定片段组成）。
- 外部内容进入提示词：聊专辑资料卡来自抓取页面，进入 LLM 上下文，存在**提示词注入（prompt injection）**与事实误差风险；缓解手段是 `_fact_guard` 正则闸门与来源标注，但非强安全边界。
- 前端：`esc()` 转义文本/属性（`web/index.html:947`）；外链 URL 直接渲染进 `href`（已 `esc`，但未校验 `http(s)` 协议），若外部来源被污染理论上存在 `javascript:` 链接风险（低概率，来源为外部站点 URL）。

### 9.4 数据备份与恢复

- 删除前自动备份：`delete_album` 全量 JSON（album + reviews + insights + 所有含 `album_id` 表的 related 行）、`delete_review` 备份单条评价及子链关系；备份目录 `data/deleted/`（可配置参数）。
- 恢复：`store.restore_album(conn, backup_path)` 已实现（原 id 被占用时取新 id，并重写关联行与 FTS），**但未暴露 API 或 CLI**，当前只能通过 Python 调用；`data/backup-before-cleanup.db` 是一次性手工整库备份。无自动定时备份、无备份校验/轮转策略。

### 9.5 容错、重试与异常处理

- LLM：启动 probe；401/403 熔断；端点与 key 前缀不匹配自动纠正并记 note；reasoning 参数不被支持时去除重发；空输出先关推理再放大预算重试；JSON 空壳重试与预算放大；统一 `LLMError` 收敛网络异常。
- 外部：MB 1.1s 限流 + 429/5xx 指数退避 + `mb_cache`；Provider 并发隔离失败并记 `providers_failed`；Research 线程池超时 12s 且各取件异常返回 `None`；Pitchfork 直抓失败才尝试 RYM；`verify_candidate` 区分“不存在”和“目录不可达”。
- 降级：无 LLM 时全链路离线规则（录入抽取、聊专辑规则拼装、推荐库内高分明确标注不算推荐、画像规则综述）；缺失资料写入 `missing` 并在回复中明说。
- 已知容错弱点：`session_state`、`conversation_turn` 写入用 `try/except: pass` 静默吞异常；多个 Agent 内部也吞异常并降级，故障可能不被观测（与 §8.4 缺乏日志/监控叠加）。

### 9.6 潜在安全风险汇总

1. 无鉴权 + 本地写 API（含删除）依赖网络隔离；无速率限制。
2. `.env` 明文密钥、无加密与访问控制。
3. 外部网页内容进入提示词（注入/错误信息），正则事实闸门可被绕过；`_url_ok` 只校验域名路径与 slug，不保证页面内容语义正确。
4. 会话内存 dict 无锁；多线程同步端点并发访问同一 `sqlite3.Connection`（`check_same_thread=False`）——SQLite 序列化写入可能抛 `database is locked` 或事务交错（**【待验证】**高并发下的具体表现，本机单用户正常使用未触发）。
5. 前端外链协议未做 `http(s)` 白名单。

---

## 10. Architecture Evaluation

### 10.1 合理的部分

1. **控制流与模型职责清晰**：确定性编排 + LLM 固定节点 + 离线全降级；可解释的 `trace` 与 `intent`；没有把实体识别交给模型猜，避免了此前的“同名专辑锚错整场对话”类事故（Resolver 的 `find_in_library` 明确要求艺人匹配，`music_repository.py:80-112`）。
2. **数据底座纪律明确**：事实/判断/行为分层；评分带 `scale_max/score_norm`；评价 append-only + 版本链；外部 ID 与内部 `album.id` 解耦；删除前备份；来源字段（`source/source_url/confidence/fetched_at`）可追溯。
3. **实体识别可审计**：`MusicResolver` 五步、证据字典、四状态与阈值集中在 `config.RESOLVER`，单测覆盖（`tests/test_album_match.py`、`test_t11_resolver_pipeline.py`）且基准集可离线回归。
4. **推荐可信度设计**：候选必须目录核验（三态）、硬过滤、7 项公开权重、同艺人限一张、反馈闭环（`rec_event` + `album_stats`），LLM 失败有明确“不算推荐”的降级路径。
5. **会话连续性有真实落盘**：`session_state` 两把钥匙 + `conversation_turn`，重启后“这张/回序号”仍可接续（`tests/test_t16_context_and_profile.py` 覆盖）。
6. **工程卫生**：225 项测试通过、schema 全 `IF NOT EXISTS`、迁移有兜底（`_ensure_columns`、缺列重建 `rec_event`）、`run.sh` 自动选解释器/端口冲突提示。

### 10.2 技术债务与不合理设计

| 类别 | 事实（文件位置） | 影响 |
|---|---|---|
| 双轨数据访问，SQL 未收口 | `store.py` 声称“不暴露 SQL 给 agent”，但 `server.py`、`chat_agent.py`、`rag.py`、`preference_search.py`、`preference_memory.py`、`excel_export.py`、`server.py:363,389,423` 等多处直接 `conn.execute` | 一致性/审计/迁移困难；修改 schema 需全库搜索 |
| 能力层三套入口 | `store.*`、`tools.tool_*`、`kb.repo.*` 并行；`tools.call/REGISTRY` 无运行时使用 | 边界模糊，“工具层”名不副实；新人难判断该调哪个 |
| 死代码/遗留模块 | `src/agent/scoring.py` 无引用；`TagManager` 实例化未调用；`PreferenceRepository`/`snapshot_profile` 主链路未用；`reset_index`、`restore_album` 无入口；表 `genre_alias/tag/album_tag/preference_profile/review_vec` 无主链路读写；`config.WIKI_ENABLED`、`prompts.FACT_CHECK_SYSTEM`、`prompts.ALBUM_PLAN_HINT` 有定义无引用 | 增加理解成本，掩盖真实能力边界 |
| 重复实现 | `correct_agent.py` 的 `confirm_delete` 分支重复两份（`:88-106`）、`noop` 判断重复两份（`:192-208`）；`_seed_from_last` 与 `_placeholder` 结构相近；多处“同艺人/同场景/年代”手写查询 | 修改易漏一处，行为漂移 |
| 巨型类 | `ChatAgent` 994 行，含 5 种意图 + 对比 + 组稿 + 闸门；`RecommendAgent` 802 行；`store.py` 1120 行 | 可读性与可测试性下降（虽已有单测但改一处需读大量上下文） |
| 同步阻塞 I/O | `httpx.Client`/`urllib` 同步调用在请求线程内；LLM 默认 60s 超时；Pitchfork 8s、Tavily 9s、Resolver 并发 12s；MB 1.1s 限流 | 单请求延迟高（尤其带 LLM + 外部抓取时）；FastAPI 同步端点占线程池；SSE 不是 token 流，只能拿最终文本 |
| 单连接并发访问 | `server.py:43` 全局 `kb` 一个 `sqlite3.Connection`，`check_same_thread=False`，线程池并发访问；无锁/无事务封装；多处函数内部 `commit` | 并发写有锁冲突/事务交错风险（**【待验证】**压测表现） |
| 内存会话的脆弱性 | `SESSIONS` 进程内 dict；重启只恢复 `last_album/pending`，不恢复 `confirm_delete`/`recent`；多 worker 部署即失效 | 只能单进程运行；删除确认跨重启会丢 |
| 外部抓取脆弱 | Pitchfork 依赖页面内嵌 JSON 正则（`external.py:69-79`）；`_url_ok` 校验规则手工维护 | 站改版即失效；仅返回 `None` 静默降级，无法区分“站改版”和“没这篇” |
| 索引手工维护 | `review_fts` 无触发器；`reset_index` 无入口 | 任何写入旁路或 bug 都导致检索漂移且无自愈 |
| 观测性弱 | 无 logging 框架/文件日志/指标；trace 不落库；多数 `except: pass` | 线上问题难定位（尤其外部/LLM/DB 静默降级） |
| 前端未接全 API | `POST /api/albums、/aliases、/track-reviews、/api/relationships` 无前端调用 | 功能“后端先行”，用户不可达；接口契约无集成测试保护（`test_t15` 覆盖部分 API） |

### 10.3 耦合、重复与过度抽象

- **耦合**：编排层 ↔ pending dict 协议（跨 4 文件隐式约定）；接入层 ↔ store；ChatAgent ↔ 外部资料/LLM/检索/工具全部直接耦合；`KnowledgeBase` 门面被 Agent 使用，但 Agent 也绕过它直接调 store，门面价值被削弱。
- **过度抽象**：`Tool`/`REGISTRY`（无执行器）、`PlanStep`（固定脚本）、`PreferenceRepository`（未用）、`TagManager`（未用）、`BaseModel` 包装的 `AgentReply/Candidate` 有实际支付；`scoring.py` 完全孤立。
- **抽象不足**：pending 状态机散落 if/elif；错误类型除 `LLMError`/`MBError`/`ProviderError` 外基本靠 ValueError/Exception 文本；没有统一的 `Agent` 基类/接口（各 Agent 的 `run` 签名不同：`IngestAgent.run(text, slots, pending, session)`、`CorrectAgent.run(text, slots, session)`、`ChatAgent.artist_chat(text, slots)` 等）。

### 10.4 性能瓶颈

1. **同步外部调用叠加**：routes→LLM 纠偏（可选一次）→Resolver 多源并发（≤12s）→可选 LLM 抽取 →推荐另加 LLM 候选 + 核验（每候选一次目录搜索）+ LLM 理由；单条推荐可能触发 3 次 LLM + 多次目录请求，延迟显著（**【待验证】**实测耗时，文档仅按代码路径判断）。
2. **`_verify` 串行逐候选调 `verify_candidate`**（`recommend_agent.py:326-340`），每个未命中候选触发一次 `_search_all` 并发（最多 8 条、12s 超时），最坏情况耗时成倍增长。
3. **SQLite 单写者** + 手动 `commit` 频繁（每次 MB 抓取/日志/评价写入）；单机数据量小（当前 8 专辑）暂不构成瓶颈，数据量增大后 `album_profile` 多次子查询、`query_albums` 相关子查询、全表 `_scan_library`（`correct_agent.py:127-138` 每次更正扫描全部 album 标题）会线性变慢。
4. **前端无虚拟列表、单文件 1930 行**：`refreshStats`/抽屉加载一次性拉最多 200/500 条；个人规模可接受。

### 10.5 可扩展性与可维护性

- **可扩展性**：单用户本地场景足够；多用户需补 `user_id` 到所有表和查询、鉴权、会话隔离；多进程/多 worker 需外置 session 与连接池；外部源已抽象 `Provider`（易加源），但不能替代存储层扩展。向量/图数据库目前**没有证据需要**（库小、FTS+结构化过滤足够）。
- **可维护性**：单测覆盖较全（225 项含路由/识别/推荐/记忆/API），`config.py` 集中调参，`prompts.py` 集中提示词，schema.sql 单一真相——这是加分项；但死代码、重复代码、巨型类、隐式 dict 协议、缺少日志会把维护成本推高。

### 10.6 当前最值得优先解决的三个问题

1. **并发与数据访问边界**：明确单进程/单 worker 约束并在代码层收口连接使用（线程本地连接或请求级连接 + 明确事务），把散落 SQL 收敛回 store/仓储，消除多线程共享单连接与 `commit` 位置不一的隐患；同时给 `SESSIONS` 加锁或改外置（若长期只单人，至少文档化“仅单 worker”并加启动检查）。
2. **清理死代码与收敛工具/Agent 边界**：删除或明确标注 `scoring.py`、无入口的 `restore_album/reset_index`（至少暴露恢复 CLI/API 并补 FTS 重建入口）、未用表；统一 Agent 调用的能力入口（store 或 tools 二选一），并去掉 `correct_agent` 等重复块；拆分 `ChatAgent` 为“意图处理 + 组稿 + 闸门”三块。
3. **可靠性与可观测性补强**：引入标准 logging（请求、LLM 调用、外部失败、降级、DB 异常）与 trace 落库/轮转；为 FTS 增加一致性校验/自动重建；把 `except: pass` 改为记录；外部源与 LLM 的降级状态在 `/api/health` 与 UI 上可感知；前端未接 API 要么接上要么删除/标注。

---

## 11. Future Architecture Roadmap

### 11.1 短期（不改整体架构即可完成）

- 单进程约束自检（启动时检测 `workers`/多实例）与文档化；SQLite 连接改为每线程/每请求独立或单写者队列；为 `Orchestrator.dispatch` 的会话更新加锁。
- 删除/标注死代码与未用表（`scoring.py`、`TagManager` 调用或移除、`preference_profile`、`review_vec`、`genre_alias` 的保留决策写进 schema 注释）；去除 `correct_agent.py` 重复块。
- 暴露 `restore_album`（CLI 或管理 API）与 `reset_index`（CLI 命令“重建 FTS”），并在 `delete_album` 备份格式上加版本号。
- 统一错误返回（`{ok:false, code, error}`），`except: pass` 至少写入日志；接入 `logging` + 简单文件日志轮转。
- 前端补齐或下架未接 API 的入口；对 `source_url` 做 `http(s)` 协议校验。
- 提高 `_verify` 并发（线程池按候选并发）并做小缓存；把 `research.collect` 的缓存命中/回源结果在 trace 中明确标注（已部分有 `cached`）。

### 11.2 中期（值得重构的模块）

- **拆 `ChatAgent`**：`TopicClassifier`、`ResearchAssembler`、`Composer`（LLM/规则）、`FactGuard` 独立；统一 `Agent` 协议（`run(request: TurnContext) -> AgentReply`）替换各不相同的签名。
- **统一能力入口**：让 `tools.REGISTRY` 成为真正唯一的 Agent→能力调用面（或干脆去掉它、以 store/仓储为唯一入口并删除 `tools.call`），同时把 `server.py` 里的内联 SQL 全部迁回 store/仓储。
- **持久化与路径一致性**：把 `album_research`、`review_fts` 的维护集中；提供 schema 迁移框架（`schema_meta.version` 已有，补“按版本顺序迁移”的正式实现而非仅 `_ensure_columns`/重建特例）。
- **外部源健壮性**：为 Pitchfork/RYM 抓取增加结构化错误分类与熔断/缓存策略；`Provider` 增加统一超时/重试/健康指标；必要时异步化 httpx，把多重外部调用移出请求线程。
- **多用户准备（仅当确有需求）**：如果确定永远单人，则明确删除 `user_id` 的伪多租户设计；否则给所有表补 `user_id`、加认证与查询隔离。

### 11.3 长期（规模扩大后可能需要）

- 若从单人本地走向托管/多用户：迁移到 PostgreSQL（保留 FTS/全文或换 pg_trgm/全文索引），FastAPI 多 worker + 外置会话（Redis/表），任务队列处理 MB 抓取、Research、批量导入。
- 若评价规模上万且语义检索确有收益：再评估 embedding（`review_vec` 已预留表结构），但当前 FTS5 BM25 + 结构化过滤 + 可解释证据更适合个人库；不应在无数据证明时引入向量库。
- 若关系推理成为核心：`music_relationship` 继续用表 + 索引即可；图数据库非必要。
- 不建议：拆微服务、引入通用 ReAct/多 Agent 框架、重写 ORM——当前规模下收益低、复杂度高，且会破坏“确定性编排 + 可解释证据”的主要优势。

### 11.4 明确目前没有必要做的事

- 不引入 Docker/K8s 或 CI/CD 流水线的重型部署（本机脚本已足够；若需要，仅加一条本地 pytest 检查即可）。
- 不做向量数据库/图数据库迁移（数据量小，FTS/表查询已满足且有测试）。
- 不给每个模块套 Agent 自主循环（会削弱当前的可审计、可降级特性）。
- 不重写前端框架或引入构建链（单文件页面当前可维护）。

---

## 附：本次核对依据

- 源码逐文件阅读：`src/server.py`、`src/orchestrator.py`、`src/config.py`、`src/agent/{router,identity,ingest_agent,correct_agent,recommend_agent,chat_agent,llm,tools,external}.py`、`src/music/{resolver,research,providers,benchmark}.py`、`src/knowledge_base/{knowledge_base.py,database/connection.py,extraction/*,analysis/*,retrieval/*,repositories/*,models/*}`、`albumdb/{store.py,schema.sql,mb.py,cli.py,util.py}`、`src/export/excel_export.py`、`web/index.html`（关注 fetch/SSE/渲染片段）。
- 实库校验：`sqlite3` 查询 `sqlite_master` 得 29 table / 23 index / 1 view、`schema_meta.version=5`、当前 8 album / 13 review。
- 交叉验证未使用/未接入项：`grep` 确认 `tools.call`、`scoring`、`TagManager`、`snapshot_profile`、`restore_album`、`reset_index`、`review_vec`、`genre_alias`、`WIKI_ENABLED` 的引用范围。
- 测试：`./.venv/bin/python -m pytest -q --basetemp=/tmp/pytest_sa_arch -p no:cacheprovider` → 225 passed。
- 标记为 **【待验证】** 的事项：真实外部网络下各 Provider/Pitchfork/Tavily/LLM 的实测连通与延迟；多线程并发共享 SQLite 连接的具体故障表现；`album_benchmark.json` live 模式；本轮未进行负载/安全渗透测试。

---

## 附：2026-12-18 技术债与架构问题修正记录

> 针对 §10.2 / §10.3 / §10.6 的落地修正；与正文冲突处以本节为准。新增回归测试 `tests/test_t17_arch_hardening.py`（8 项）。

### 已修正

| 原问题（§10） | 修正内容 | 位置 |
|---|---|---|
| 单连接多线程共享、`SESSIONS` 无锁、重启丢 `confirm_delete` | `KnowledgeBase.conn` 改为线程本地连接（每线程独立连接，schema/迁移/FTS 校验只初始化一次，`close()` 统一关闭）；`MusicRepository.mb` 也按线程持有 `MBClient`；`Orchestrator` 每 session 一把 `RLock` 串行化 dispatch；首次加载从 SQLite 接回 `recent` / `confirm_delete` 并持久化 `confirm_delete`（删除成功后清除） | `src/knowledge_base/knowledge_base.py`、`src/knowledge_base/repositories/music_repository.py`、`src/orchestrator.py` |
| 双轨数据访问、SQL 未收口 | 新增 `albumdb/store.py` 数据访问函数：`health_counts / album_exists / review_count / album_delete_preview / list_review_versions / review_brief / record_feedback / album_mb_rg_id / set_album_mb_rg_id_if_missing / review_dims / find_album_id_by_longest_title / effective_insight_rows / effective_genre_rows / all_review_ids / feedback_actions / album_stats_row / artist_best_ratings / all_genre_names / export_album_rows / export_review_rows / log_recommendation / fts_status / reset_index / ensure_fts_index`。`server.py`、`correct_agent`、`ingest_agent`、`identity`、`resolver`、`recommend_agent`、`chat_agent`（经 store 间接）、`excel_export`、`preference_memory` 的直接 SQL 全部迁入 store；`retrieval/*` 与 `repositories/*` 保留为检索/仓储数据访问层 | `albumdb/store.py`、`src/server.py`、`src/agent/*`、`src/export/excel_export.py`、`src/knowledge_base/analysis/preference_memory.py` |
| 死代码 / 过度抽象 | 删除 `src/agent/scoring.py`、`src/knowledge_base/analysis/tag_manager.py`、`src/knowledge_base/repositories/preference_repository.py`；删除 `KnowledgeBase.snapshot_profile / .preferences / .tags`；`tools.py` 去掉无调用点的 `Tool / REGISTRY / call()`，保留能力函数 + 静态 `CAPABILITIES / describe_tools()` + `trace()`；删除 `config.WIKI_LANG / WIKI_ENABLED`、`prompts.ALBUM_PLAN_HINT / FACT_CHECK_SYSTEM`、`albumdb/cli.py::_in_isolation` | 对应删除/改写文件 |
| 重复实现 | `correct_agent.py` 删除重复的 `confirm_delete` 锁定分支与重复的 `noop` 判断各一份 | `src/agent/correct_agent.py` |
| 巨型类 `ChatAgent`（994 行） | 拆出 `chat_gates.py`（scrub / anchor / fact_guard 与正则，141 行）与 `chat_compose.py`（资料卡/共通点/离线规则组稿，166 行）；`ChatAgent` 保留原方法名做薄委托（兼容测试与调用方），缩至 763 行 | `src/agent/chat_gates.py`、`src/agent/chat_compose.py`、`src/agent/chat_agent.py` |
| 无日志 / 大量 `except: pass` | 新增 `albumdb/logging_setup.py`（stderr + `data/logs/sonic_atlas.log`，5MB×3 滚动，`LOG_LEVEL` 控制，幂等）；server 与 CLI 启动时初始化；orchestrator / server / chat_agent / compose / recommend / ingest / identity / resolver / research / external / router / review_search / preference_memory / profile_view 的静默降级改为带上下文 `warning`（Pitchfork 网络失败为 `info`） | 新增 `albumdb/logging_setup.py` 及上述文件 |
| FTS 索引手工维护、无自愈与入口 | `store.fts_status()`（缺行/孤儿行/数量）、`store.reset_index()`、`store.ensure_fts_index()`；`connection.init_db`、`store.connect(init=True)` 初始化时自动检测并重建（写 warning）；`connection.reset_index` 委托 store；`review_search` 的 `OperationalError` 记日志。CLI 新增 `restore <backup.json>`（还原删专辑备份）、`reset-index`、`fts-status` | `albumdb/store.py`、`src/knowledge_base/database/connection.py`、`albumdb/cli.py`、`web` 无改动 |
| 健康接口不可见 | `GET /api/health` 增加 `fts`（`ok / reviews / indexed / missing / orphan`）与 `log_file`；`tools` 来自静态 `CAPABILITIES` | `src/server.py` |
| 测试污染 `data/deleted` | 备份默认目录改为项目根 `data/deleted`（`store.DELETED_DIR`，不随 cwd 漂移）；`tests/conftest.py` 自动将测试备份重定向到各用例 `tmp_path` | `albumdb/store.py`、`tests/conftest.py` |

### 验证口径

- 全量测试：`./.venv/bin/python -m pytest -q --basetemp=/tmp/pytest_sa_debt13 -p no:cacheprovider` → **226 passed**（基线 225；移除 7 项依赖已删除模块/旧接口的过时测试，新增 `test_t17_arch_hardening.py` 8 项：线程本地连接与跨线程可见、FTS 漂移检测与重启自愈、reset-index、反馈回写、CLI restore/reset-index/fts-status、遗留抽象清理、日志幂等、health/删除预检/反馈路由）。
- 冒烟：`ALBUMDB_PATH` 指向临时库启动 `src.server`，`/api/health` 返回 `counts/llm/external/fts/log_file/tools`；Excel 导出成功。
- 未改 schema 版本与表结构；未改 API 路径/既有返回字段（仅 health 增字段）。

### 仍未处理（边界）

- 同步阻塞 I/O、单进程单 worker 假设、会话主要仍在内存（仅恢复 last_album/pending/confirm_delete/recent）、无鉴权与多用户、前端未接的 4 个 API、外部抓取正则脆弱性、`_verify` 串行逐候选等性能/部署议题未在本次范围内。
- `rag.py` / `preference_search.py` / `review_search.py` 仍保留 SQL（作为检索数据访问层，`store.py` 未接管其查询构造）。
