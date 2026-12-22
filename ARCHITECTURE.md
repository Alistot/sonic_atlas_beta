# Sonic Atlas 架构说明（2.2：上下文接续与用户画像）

> 文档基线：2026-12-15；代码根目录 `/Users/xiyancui/WorkBuddy/agent`；运行解释器 `./.venv/bin/python`；数据库 schema v5（`schema_meta.version = 5`）。
> 验证口径：`./.venv/bin/python -m pytest tests -q --basetemp=/tmp/albumpt` → **225 passed / 0 failed**；基准集 `album_benchmark.json` 离线 11/11。
> 本文描述**当前代码真实行为**。2.1 的改动集中在「Resolved 收口 / 对话连续性 / 推荐可信度 / 个人知识库」，逐项见 §2.3 与 §15；§13/§14 保留为 2.0 评审时的原始问题清单（已在 2.1 处理，标注见 §15）。

---

## 1. 定位、边界与非目标

**系统是什么**：单人自用的「专辑档案 + 对话式听歌搭子」。用户用自然语言录入评价（5 星制、0.1 步长）、聊专辑、聊艺人、查库、要推荐、更正/删除；所有状态落本地 SQLite，前端为单文件 HTML，后端 FastAPI + SSE。

**系统不是什么**（评审时请先确认这三条边界）：

1. **不是自主 ReAct Agent**：没有 LLM function-calling 循环。控制流全部由 Python 编排（计划是数据结构，由 `for` 循环逐步执行），LLM 只在固定节点被调用：意图纠偏、聊专辑组稿、扩写、事实自查、推荐候选、推荐理由。`tools.py` 的 `REGISTRY` 是能力目录与轨迹摘要，不是模型可自由调用的工具协议。
2. **不是多用户服务**：单进程、单 worker、无鉴权，`user_id` 固定 `'local'`，会话存进程内存。
3. **不是外部真相的全知检索器**：事实来源按链路分工——录入走 MusicBrainz；聊专辑走 Resolver（库内 + 外部目录）与 Pitchfork/RYM 乐评页；推荐候选由 LLM 提出，当前未做外部存在性校验。

**当前所处阶段**：2.0 重构只完成了「底座」。Resolver / Providers / 新表 / 身份适配器已落地；对话式聊专辑只改了提示词、编排层未改；Research 资料层、对话历史落盘、基准集均未接入主链路。§2.1 给出逐项状态，§13 给出由此产生的风险。

---

## 2. 架构总览

### 2.1 运行时拓扑

```mermaid
flowchart LR
    B["浏览器 web/index.html<br/>单文件 HTML/CSS/JS"] -->|"POST /api/chat (SSE)"| S["FastAPI src/server.py"]
    B -->|"REST: /api/albums · /api/reviews · /api/feedback · /api/export.xlsx"| S
    S --> R["router.route()<br/>规则基线 + LLM 纠偏"]
    S --> D["dispatch() + SESSIONS（进程内存）"]
    D --> I["IngestAgent"]
    D --> C["CorrectAgent"]
    D --> G["RecommendAgent"]
    D --> A["ChatAgent<br/>album_chat / artist_chat / library_query / smalltalk"]
    I --> KB[("SQLite data/albums.db<br/>schema v5")]
    C --> KB
    G --> KB
    A --> KB
    I --> ID["identity.resolve() 适配器"]
    G --> ID
    A --> ID
    ID --> RS["MusicResolver<br/>parse_query + 多源并发 + 证据打分"]
    RS --> LIB["本地库 find_in_library"]
    RS --> PR["Providers: MusicBrainz / iTunes / Discogs* / Spotify*"]
    A --> ED["editorial(): Pitchfork 直连 → RYM 经 Tavily"]
    RS -. "已实现未接入" .-> RE["research.collect()<br/>资料层 + album_research 缓存"]
    I --> LLM["LLM 适配器 src/agent/llm.py"]
    G --> LLM
    A --> LLM
    C -. 可选 LLM 抽取 .-> LLM
    LLM -->|"OpenAI 兼容 /chat/completions"| P["远端模型"]
    RE -.-> KB
```

### 2.2 技术栈与运行假设

| 层 | 实现 |
| --- | --- |
| Web 服务 | FastAPI；`/api/chat` 用 `StreamingResponse` 输出 `text/event-stream` |
| 前端 | 单文件 `web/index.html`（约 1450 行），无构建、无框架，原生 `fetch` 逐行读 SSE |
| 存储 | SQLite（FTS5 `trigram` 全文索引、WAL），无 ORM，原生 SQL；连接在 `albumdb/store.py::connect` |
| LLM | `httpx` 直连任意 OpenAI 兼容端点；未配 key / 认证失败时 `available=False`，各 Agent 走规则降级 |
| 外部数据 | MusicBrainz（录入 + Resolver 来源）、iTunes（Resolver 来源 + 曲目源）、Discogs / Spotify（配密钥才启用）、Pitchfork（直连 HTML 解析）、RateYourMusic（经 Tavily 定位） |
| 测试 | pytest，14 个文件；`--basetemp=/tmp/albumpt`（项目目录内建临时库会触发 WAL disk I/O error） |
| 规模 | `src/ + albumdb/ + web/ + tests/` 合计约 1.1 万行 |

**运行假设**：单进程、单 worker（`uvicorn.run(app, ...)`）；`SESSIONS` 为进程内存字典，重启即丢；本机单人使用，无鉴权、无请求级锁、无总超时。

### 2.3 2.1 落地状态矩阵（评审重点）

| 2.1 议题 | 状态 | 代码证据 |
| --- | --- | --- |
| **P0-1 Resolver 收口**：四个状态真正接入上层 | **已落地** | `identity.status_of / is_actionable`；`chat_agent` / `ingest_agent` / `recommend_agent` 三入口均先看 `status`：matched 直走；partial/multiple 展示候选并写 `pending`（`resolver_pick`）；not_found 请用户补充或手动建档，不把「搜不到」当「不存在」 |
| 标题别名表 | **已落地** | `album_alias` 表；`store.add_alias / find_by_alias / list_aliases`；`music_repository.find_in_library` 标题未命中时查别名；`POST /api/albums/{id}/aliases` |
| 艺人规范化 + 保留用户原文 | **已落地** | seed 同时带 `artist`（目录规范写法）与 `artist_input` / `title_input`（用户原文）；`parse_query` 剥离「和/跟/像…的…类似的」连接词与场景词 |
| 手动创建专辑入口 | **已落地** | `ingest_agent._manual_create`（对话）；`POST /api/albums`（REST，可同时挂别名）；`store.upsert_local_album` 有调用点 |
| 低置信度禁止自动写入 | **已落地** | 仅 `matched` 走写入；partial/multiple 落 `pending` 等确认；`not_found` 且带分数时才提议手动建档 |
| `album_benchmark.json` 基准集 | **已落地** | 11 条用例（parse 3 / resolve 8，含多候选、生僻独立音乐人）；`src/music/benchmark.py` 离线桩 `11/11`，`--live` 需外网 |
| **P0-2 对话记忆三层** | **已落地** | Session Memory（进程内存 `sess["recent"]` 最近 12 轮）、Conversation Summary/Turn（SQLite `conversation_turn`，`db.add_turn / recent_turns`）、User Music Memory（`preference_memory`）；`Orchestrator.dispatch` 每轮落盘，`album_chat` 回灌【最近对话】 |
| Preference Memory | **已落地** | `src/knowledge_base/analysis/preference_memory.py`（`derive / active / positive_terms / negative_terms`）；`inferred` 必须 ≥2 条 `evidence_review_ids`，否则 `add_preference_memory` 抛 `ValueError`；单次对话表述不升级为长期偏好；`/api/preferences` CRUD + refresh |
| **P0-3 重写 Album Chat** | **已落地** | 取消固定八步 / 五段 / `_ensure_length(560)` / `_self_check` / `_ensure_question`（方法已删除）；改为 Topic-based（track / narrative / production / background / overview / followup），`_research_block` 注入资料卡，`_compose_llm` 注入【最近对话】【这轮话题】 |
| **P1-4 推荐三阶段** | **已落地** | Taste Modeling（`_taste_model`：画像 + 偏好记忆）→ Candidate Retrieval（`_propose_raw`）→ 实体验证（`_verify` 调 `MusicResolver.verify_candidate`，False 剔除、None 降权）→ Personalized Ranking（`_rank` 7 项权重，含负向偏好 / 反馈 / 跨流派探索）；`_feedback_score` 接 `rec_event` 与 `album_stats` |
| **P1-5 Music Relationship** | **已落地（SQLite）** | `music_relationship` 表；`store.add_relationship / get_relationships`；`GET/POST /api/relationships`；不引入图数据库 |
| **P1-6 Research 接入** | **已落地** | `album_chat._collect_research` → `research.collect(..., include_reviews=...)`；库内专辑跳过外部乐评；不同来源评分保留原始分数 / 满分制 / 来源 / 抓取时间（`retrieved_at`），不跨源混算 |
| **P2 专辑对比** | **已落地** | `router._COMPARE` → `album_chat(compare=True)`；`_parse_two_albums` / `_try_compare` / `_compose_compare_llm` / `_compose_compare_rule`；对比中某一边多候选时走 `pending`（`compare: True` + `compare_other`）续问 |
| P2 Track-level Review | **表 + API 已落地** | `track_review` 表；`store.add_track_review / list_track_reviews`；`POST /api/albums/{id}/track-reviews`；未做对话入口 |
| P2 其余（Listening History / Album Journey / Artist Discography / Review Visualization / Preference Evolution / Music Timeline） | **未做** | 依赖 `music_relationship`、`track_review`、`preference_memory` 的表已就绪，属后续迭代 |
| 测试基线 | **已修复** | 2.0 遗留的 11 条失败断言已随新接口改写；新增 t11–t15 覆盖 Resolver 流水线 / 对话连续性 / 推荐可信度 / 偏好记忆 / 对比与 API |

---

## 3. 目录与模块职责

```
albumdb/                        数据底座（可脱离 agent 层由 CLI 单独使用）
  schema.sql                    schema v5：事实/判断/行为三层 + 2.0 四张新表
  util.py                       fold / norm_title / canon_genre / release_year / 日期精度 / 语言映射
  mb.py                         MusicBrainz 客户端（1 req/s 限流、mb_cache 缓存、退避）
  store.py                      专辑 upsert、评价追加/改口链、删除与备份、2.0 映射/曲目/资料/对话函数
  cli.py                        CLI（8 个子命令，均支持 --json）

src/
  config.py                     路径、LLM/MB/Tavily/Discogs/Spotify 配置、RESOLVER 阈值、推荐权重
  music/
    providers.py                外部目录统一接口：Candidate、MB/iTunes/Discogs/Spotify、classify_type
    resolver.py                 MusicResolver：parse_query → 库内/多源并发 → 实体簇合并 → 证据打分 → 四状态
    research.py                 research.collect：资料卡（identity/tracklist/review/background）+ album_research 缓存
  knowledge_base/
    models/                     Pydantic 模型：music(AlbumDraft/AlbumCard) / review / preference(PlanStep/AgentReply/...)
    database/connection.py      建表 + 就地迁移（补列、重建 rec_event）+ reset_index
    repositories/               music / review / preference 三个仓储
    extraction/
      signals.py                确定性抽取纯函数：星级对齐、维度极性、情绪/场景/重听意愿
      review_extractor.py       评价抽取（规则优先，LLM 可选补位）+ guess_title_hints
      prompts.py                全部系统提示词（意图 / 抽取 / 聊专辑 / 事实自查 / 推荐 / 聊艺人）
    retrieval/                  review_search(FTS5 BM25) / preference_search / rag
    analysis/                   preference_analyzer（口味画像）、tag_manager
    knowledge_base.py           门面：一个连接 + 仓储 + 检索器 + 画像 + 推荐日志
  agent/
    llm.py                      LLM 适配器（重试、推理开关、JSON 解壳、端点自愈、认证熔断）
    router.py                   意图路由（规则基线 + LLM 纠偏 + 锁定条件）
    identity.py                 身份适配器：把一句话变成统一 seed（Resolver 结果 / 会话沿用）
    tools.py                    9 个工具函数 + REGISTRY + trace 结构
    ingest_agent.py             录入（MB 定位 + 库内优先 + 指代会话接续 + 候选确认）
    correct_agent.py            更正/删除（append-only 版本链、删除二次确认）
    chat_agent.py               聊专辑/聊艺人/查库/闲聊（855 行，最大文件）
    recommend_agent.py          推荐 plan & solve（8 步）
    scoring.py                  旧推荐打分纯函数（当前主路径未调用）
    external.py                 editorial()：Pitchfork 直连 → RYM（Tavily）
  export/excel_export.py        三表 Excel（专辑 / 评价 / 推荐）
  server.py                     FastAPI 路由、SSE、内存会话、dispatch

web/index.html                  对话式前端（单文件）
tests/                          单元/回归测试 14 个文件
run.sh                          启动脚本（自动挑装有依赖的解释器，端口占用预检）
```

---

## 4. 数据模型（`albumdb/schema.sql`，v5）

### 4.1 分层与表

设计原则：**事实 / 判断 / 行为三层分表，互不覆盖**。

| 层 | 表 | 关键字段与约束 |
| --- | --- | --- |
| 事实 | `album` | 一行 = 一个 MusicBrainz release-group（`mb_rg_id` 唯一，可空）；`first_release_date + date_precision`；`primary_country + country_source`；`status=confirmed/draft`；**`origin`**（`musicbrainz` / `resolver` / `manual`，2.0 新增，旧库迁移补列）；`metadata_completeness` |
| 事实 | `artist` / `album_artist` | 艺人与角色（`main/featured/composer`） |
| 事实 | `genre` / `genre_alias` / `album_genre` | 同义归一；`vote_count` 权；`source` 可为 `mb` / `resolver` |
| 事实 | `edition` | MusicBrainz release 级信息（版本、厂牌、格式、地区） |
| 事实 | `rating` | 外部评分（`source=mb`）：`score + scale_max` 成对，`score_norm = score/scale_max`，`votes_count`，`confidence` |
| 判断 | `review` | `rating`（5 星制、**代码实际 0.1 步长**）+ `body` + `created_at`（评价时间）+ `recorded_at`（入库时间）+ `supersedes_id`（改口链）+ 情绪/场景/重听/亮点原话/嫌弃原话 |
| 判断 | `review_insight` | 维度信号：`dim` ∈ production / mixing / vocals / lyrics / energy / coherence / originality / songwriting / arrangement，`polarity` −2..2，`quote` |
| 判断 | `review_fts` | FTS5 虚表，`tokenize='trigram'`，索引 `body, album_title, artist_name` |
| 行为 | `rec_event` | 每次推荐明细：`rank / score / score_breakdown / reason_text / user_action / album_id（可空）/ mb_rg_id` |
| 行为 | `album_stats` | 可由 `rec_event` 重建的物化统计（展示/接受/拒绝/忽略/连续忽略） |
| 审计/缓存 | `mb_cache` / `ingest_log` / `preference_profile` / `review_vec`(预留) | MB 响应缓存、抓取日志、画像快照、向量索引占位 |
| **2.0 新增** | `album_external_id` | `(album_id, source, external_id)` 主键；`(source, external_id)` 唯一；`url/title/artist/fetched_at`。内部 `album.id` 是唯一身份，`mb_rg_id` 只是其中一条外部 ID |
| **2.0 新增** | `track` | `(album_id, disc, position, title)` 唯一；`duration_ms/source/external_id` |
| **2.0 新增** | `album_research` | `entity_key = fold(artist)|norm_title(title)`；`kind` ∈ identity / tracklist / review / background / marker；`content/source/source_url/retrieved_at/confidence/payload` |
| **2.0 新增** | `conversation_turn` | `session_id / role / content / intent / created_at`；索引 `(session_id, id)` |

### 4.2 必须保持的不变量

1. 专辑 = MusicBrainz release-group；版本 = release。禁止按 release 建专辑。（2.0 起允许「目录未收录」的本地实体，但 `origin` 必须标明来源。）
2. 评分永远 `score + scale_max` 成对；跨源只用 `score_norm`。
3. 评价 append-only：改口用 `supersedes_id` 串版本链（`store.amend_review`），不 UPDATE 历史；「生效评价」= 不被任何 `supersedes_id` 引用的链尾。
4. 删评价（2.0 新增 `store.delete_review`）不破坏版本链：删链尾 → 前驱自动生效；删中段 → 直接把后继的 `supersedes_id` 改接到前驱（重新缝合）；删唯一一条 → 专辑保留、回到未评。删前写 `data/deleted/review-<id>-<stamp>.json`，并同步清理 `review_fts` 与 `review_insight`。
5. 推荐次数不写进 `album` 表；只写 `rec_event`，`album_stats` 物化。
6. 国家优先艺人所属国（`country_source` 标明来源是 artist 还是 edition）；语言拿不到就是 `unknown`。
7. 查不到留空（null），不拿其他信号硬凑。

### 4.3 迁移

- `KnowledgeBase.__init__` → `connection.init_db()`：执行 `schema.sql`（全 `IF NOT EXISTS`）后 `_migrate()`。
- 旧库缺列由 `albumdb/store.py::_ensure_columns` 补齐（含 `album.origin`）；`rec_event` 缺 `mb_rg_id/album_id` 时整表重建（日志性质，可接受）。
- 文档漂移：`schema.sql` 中 `review.rating` 注释仍写「0.5 步长」，与代码 0.1 步长不一致，评审改造时应同步。

---

## 5. 一次请求的完整生命周期

### 5.1 HTTP 接口（`src/server.py`）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 返回 `web/index.html` |
| GET | `/api/health` | 服务/LLM/外部源状态 + 计数（`albums / reviews / active_reviews / albums_with_review`）+ 工具目录 |
| POST | `/api/chat` | 入参 `{message, session_id}`；SSE 流式返回 |
| GET | `/api/albums?limit=` | 专辑卡片列表（按星级排序，含生效评分） |
| GET | `/api/albums/{id}` | 专辑档案：基础事实 + 评价版本链（每条带 `is_effective/recorded_at`）+ 维度 + 国家或地区 |
| POST | `/api/albums/{id}/delete` | 需 `{confirm:true}`，否则 409 返回标题与评价数；删前 JSON 备份 |
| POST | `/api/reviews/{id}/delete` | 删单条评价版本；需 `confirm:true`，否则 409；返回 `backup / album_id / new_effective_id` |
| GET | `/api/reviews?limit=` | 评价管理列表：全部版本，带专辑信息、`is_effective`、`supersedes_id` |
| POST | `/api/feedback` | 推荐反馈回写 `rec_event.user_action` + `album_stats` |
| GET | `/api/export.xlsx` | 导出三表 Excel |

### 5.2 `/api/chat` 的 SSE 事件序列

```
intent   {intent, confidence, source}          # 外层先 route 一次
plan     {type:"plan", goal, steps:[...]}      # 来自 reply.trace
tool     {type:"tool", tool, digest, ok, ms}   # 来自 reply.trace
message  {text, data, intent, mode}
done     {at}
error    {message}                             # LLMError 或未捕获异常（回传真实异常，不吞）
```

**已知问题**：`chat()` 为了先发 `intent` 事件调用 `route(body.message, llm)`，随后 `dispatch()` 内部再调一次 `route()`；同一句话路由两次，多一次 LLM 调用，且两次结果可能不一致（用户看到的意图标签与真正执行的分支可能不同）。

### 5.3 会话状态（`SESSIONS[session_id]`，进程内存）

| 键 | 写入时机 | 用途 |
| --- | --- | --- |
| `pending` | `reply.data["pending"]` | 待确认：`album_pick`（候选专辑选择，`reason=correct` 区分录入/更正）、`need_title`、`confirm_delete` |
| `confirm_delete` | `pending.kind == "confirm_delete"` | CorrectAgent 确认删除时定位 |
| `last_album_id` | 任何 `data.album_id` 出现时 | 更正/删除的指代兜底、Ingest 指代兜底 |
| `last_album` | `album_chat` 的 `data.facts`；`ingest/correct` 的 `data.album` | 上下文种子 `{title, artist, year, album_id, in_library, scene}`；2.0 起 `identity.resolve` 结果还带 `status / resolution / sources` |
| `history` | 每轮追加 `{at, user, intent}`，保留 20 条 | 仅审计/展示，**不进入 prompt**；`conversation_turn` 表未接 |

**边界**：`pending` 在 `data.pending` 存在时覆盖，在 ingest/correct 成功（有 `album_id` 或 `deleted_album`）时清空；同一会话并发请求无锁；重启丢上下文（`conversation_turn` 表虽已建但未读写）。

### 5.4 `dispatch()` 分发

```python
sess = SESSIONS.setdefault(session_id, {"pending": None, "history": []})
routed = route(message, llm)
if pending.kind == "album_pick" and parse_selection(message):
    routed["intent"] = "correct" if pending.reason == "correct" else "ingest"
if pending.kind == "confirm_delete":
    routed["intent"] = "correct"; routed["action"] = "delete_album"
    sess["last_album_id"] = pending["album_id"]

ingest        -> IngestAgent(kb, llm).run(message, routed, pending, sess)
correct       -> CorrectAgent(kb, llm).run(message, routed, sess)
recommend     -> RecommendAgent(kb, llm).run(message, routed, sess)
library_query -> ChatAgent(kb, llm).library_query(message)
artist_chat   -> ChatAgent(kb, llm).artist_chat(message, routed)
album_chat    -> ChatAgent(kb, llm).album_chat(message, routed, sess)
else          -> ChatAgent(kb, llm).smalltalk()
# 回写：pending / confirm_delete / last_album_id / last_album / history
```

---

## 6. 意图路由（`src/agent/router.py`）

两段式：`rule_intent(text)` 给基线，`route(text, llm)` 在 LLM 可用时调用 `INTENT_SYSTEM` 纠偏。

### 6.1 规则基线优先级（先命中先返回）

1. `SELF_KW`（你是谁/你能干什么…）→ `smalltalk`，`self_ref=True`（LLM 不可覆盖）。
2. `CORRECT_KW`（更正/改成/删掉/删除…）→ `correct`；有删除词时 `action=delete_album`。
3. `LIB_KW` 且无推荐词 → `library_query`。
4. 问句特征 + 有星级 + 无录入/推荐词 → `library_query`（问「4 星以上有哪些」不是打分）。
5. 有星级（`parse_stars` 非空）且无推荐词 → `ingest`。
6. 推荐词（推荐/类似/想听…）→ `recommend`，尝试抽 `artist_hint`。
7. 录入词（听了/打分/记录…）→ `ingest`。
8. 聊天词 + 艺人词（乐队/主唱/成员…）→ `artist_chat`。
9. `_CHAT_THIS`（「聊聊这张专辑」）→ `album_chat`。
10. `_REFINE`（「是 X 的 EP」）+ 拉丁名或年份 → `album_chat`，`refine=True`（LLM 不可覆盖）。
11. `_POINTER`（这张/那张/它）+ 无推荐/更正词 → `album_chat`。
12. 聊天词 → `album_chat`。
13. `_chat_about`（「聊聊 Rosalía 的 LUX」）或 `_OPINION` + 拉丁名/书名号 → `album_chat`。
14. 有问句 → `library_query`。
15. 否则 `smalltalk`。

### 6.2 LLM 纠偏的锁定条件

- 意图白名单：`ingest / album_chat / artist_chat / library_query / recommend / correct / smalltalk`。
- `self_ref`、`refine` 直接返回规则结果；文本含 `CORRECT_KW` 直接采用规则结果。
- 规则为 `album_chat`（confidence ≥ 0.85）不得被降为 `smalltalk`；规则为 `artist_chat` 不得被拉回 `album_chat / smalltalk`。
- 文本可解析出星级而 LLM 判成 `smalltalk/album_chat` → 强制 `ingest`。

**评价**：规则骨架保证离线可用与关键路径（删除、自我询问）不被模型改坏；代价是关键词表与正则耦合在模块顶部，新增说法要同时改规则与提示词，边界句（「这张改成 4 分」是 ingest 还是 correct）依赖规则顺序。

---

## 7. 身份识别层：Music Resolver（2.0 核心）

### 7.1 解析：`resolver.parse_query(text) -> Query`

只做**文本切分，不猜知识**：剥离「聊一聊/聊聊/介绍一下/关于」等前缀与「这张专辑/吧/呢」等后缀；抽 `year_hint`（`YYYY年`）与 `type_hint`（EP / Single / Live）；有书名号时书名号内为标题、书名号外找「X 的」或前置艺人名；无书名号时按「X 的 Y」切艺人/标题（排除「这张的」「他的」等指代）。输出 `Query{title, artist?, year_hint?, type_hint?, raw}`；解析不出返回 `None`。

### 7.2 解析实体：`MusicResolver.resolve(q)`

```
1. 本地库精确命中优先：kb.music.find_in_library(title, artist)
   → 命中即 status=matched, chosen=库内候选（sources 含 library + 已知外部 ID）   # 省网络，且这是用户自己的档案
2. 外部并发检索：providers 中 available() 的源，ThreadPoolExecutor(max_workers≤4)
   单源超时总预算 12s；单源异常只记 providers_failed，不影响其他源
   → 先按 (title, artist) 搜；带艺人但无有效候选时，再按 title 搜一次并合并
3. 合并实体簇 _merge()：按 (norm_title(title), fold(artist)) 聚合；汇总 titles/artists/years/
   type(Album 优先)/genres/label/track_count 与各源 (source, external_id, url)
4. 证据打分 _score_cluster(cluster, q)：
   title_sim = 标题相似度（相等 1.0；包含 0.88–0.97；否则 SequenceMatcher）
   artist_match = exact 1.0 / contains 0.95 / acronym 0.90 / token 0.75(封顶 0.70) / mismatch 0
   得分 = (0.40·title + 0.35·artist + 类型 0.02–0.10 + 多源一致 ≤0.20
          + 年份线索 ≤0.10 + raw_best≥95 加 0.03) / 本次可得满分（上限 1.0）
   否决：title_sim < 0.72 直接丢；给了艺人而艺人 mismatch/missing 直接否决；
        没给艺人且 title_sim < 0.90 封顶 0.70
5. 状态判定（config.RESOLVER：match_threshold=0.68, partial_threshold=0.50,
   margin=0.10, max_candidates=5）：
   top ≥ 0.68 且 strong_identity（title_sim≥0.90 且艺人 exact/contains/acronym）且领先第二名 ≥0.10：
       missing 为空 → matched；missing 非空（缺艺人/年份）→ partial_match
   top ≥ 0.50：与前二差距 < margin → multiple_matches；否则 partial_match（chosen=top）
   其他有 ≥2 个有效候选 → multiple_matches；否则 not_found
6. 返回 {status, query, chosen, candidates(≤5), rejected(≤3), sources_queried,
        providers_failed, elapsed_ms}
```

**设计取舍**：不让 LLM 参与实体识别，好处是「凭什么认成这张」可解释、可测试、可换源；代价是对生僻/拼写错误/中文译名的召回完全依赖外部目录与相似度阈值，且阈值尚无基准集调参依据。

### 7.3 Provider 能力矩阵（`src/music/providers.py`）

| Provider | 启用条件 | `search(title, artist)` | `album(external_id)`（详情+曲目） | 备注 |
| --- | --- | --- | --- | --- |
| MusicBrainz | 始终（注入 `kb.music.mb`） | 是（relevance 排序，`raw_score` 取 `match_score`） | 详情由 `albumdb/mb.py` 走录入链路；Provider 仅提供 search | 1 req/s 限流 |
| iTunes | 始终（免密钥） | 是（entity=album，limit≤20） | 是（lookup entity=song，取曲目表） | 第二来源 + 曲目源；`warmup` 不适用 |
| Discogs | `DISCOGS_TOKEN` 非空 | 是（type=release，title/artist） | 是（releases/{id}） | 需 token |
| Spotify | `SPOTIFY_CLIENT_ID + SECRET` 非空 | 是（client_credentials token） | 是（tracks，含时长） | 需密钥 |

统一 `Candidate`：`source / external_id / title / artist / date / year / type / secondary_types / track_count / genres / label / url / disambiguation / raw_score`。`classify_type` 把各家类型归一到 `Album / EP / Single / Live / Compilation`。所有 provider 超时 8s；`http_get_json / http_post_form` 为测试替换点。

### 7.4 身份适配器：`identity.resolve(kb, llm, text, slots, sess) -> seed`

2.0 起 `identity.py` 是**纯适配器**：不调用 LLM，只把 Resolver 结果转成旧链路沿用的 seed 契约。

- **候选已被用户选中**（`slots["resolver_choice"]`，由上层/前端传入——当前 **尚未接入**，见 §13）：直接 `candidate_to_seed`，挂库。
- **指代/追问沿用上一张**：`sess["last_album"]` 存在，且「没有新名字」且（含指代词 或 含追问词 或 句子 ≤12 字 或 含「类似/同一路」）→ 返回上一张（`source="session"`）。
- **有标题线索**：`parse_query(slots.album_hint or text)` → `MusicResolver.resolve(q)`；`matched / partial_match` 且 `chosen` → `candidate_to_seed` 并 `_attach_library`（命中库内则挂 `album_id`、把候选 `sources` 里的外部 ID 写进 `album_external_id` 与 `mb_rg_id`，`status` 升级为 `matched`）；否则返回**非空占位 seed**（`title=q.title, artist=q.artist or "", album_id=None, in_library=False, status=not_found|multiple_matches, resolution=...`）。
- **解析不出且无上一张**：返回 `status="not_found"` 的空占位 seed。

**seed 契约**：`{title, artist, year, album_id, in_library, scene, source, confidence, status, resolution?, sources?, type?, date?, track_count?, missing?}`。

**已知缺陷（有实测证据）**：`_has_new_name` 把「这张的**制作**有什么讲究？」「这张的**编曲**怎么样」判成「新名字」（`X 的 Y` 正则匹配到「这张的…」，且 `_FOLLOWUP` 用 `match` 只从句首匹配），导致本应沿用 `last_album` 的指代追问被送去 Resolver；对应测试 `tests/test_album_match.py::test_identity_pointer_uses_session` 失败。修复方向：`_has_new_name` 先排除以指代词开头的「X 的 Y」，或 `_FOLLOWUP` 改 `search` 并先判指代。

### 7.5 Music Research 资料层（`src/music/research.py`，已实现未接入）

`collect(kb, target, focus="overview", ...) -> dict`：为一张专辑收齐带来源的资料卡。

- **缓存**：`entity_key = fold(artist)|norm_title(title)`；`store.load_research(conn, key, max_age_days=14)` 命中 `marker` 行即直接 `_assemble(cached=True)`，不重复抓取。
- **并行三步**（ThreadPoolExecutor，max_workers=3，总超时 12s）：
  - `fetch_tracks`：优先库内已有曲目；否则按 `discogs → spotify → itunes` 顺序、用 `target.sources` 里已有的外部 ID 调 `provider.album(id)` 取曲目表与详情；取到则 `store.save_tracks`。
  - `fetch_reviews`：`agent.external.editorial(title, artist)`（Pitchfork → RYM）。
  - `fetch_background`：仅 `focus ∈ {background, production}` 且配了 `TAVILY_API_KEY` 时调用 Tavily。
- **落盘**：每条资料写一行 `album_research`：`kind / content / source / source_url / retrieved_at / confidence / payload`；末尾写 `kind=marker` 行（耗时、查询过的源、是否命中乐评）。
- **组装输出**：`{key, identity, tracks, tracklist, reviews, backgrounds, items, sources, missing, cached, review_hit}`；`missing` 列出缺 year / artist / tracklist / reviews。
- **状态**：`chat_agent.py` 当前仍调用旧 `external.editorial()`，没有调用 `collect()`；`prompts.ALBUM_CHAT_SYSTEM` 已按「资料卡」措辞，payload 却尚未提供资料卡（只提供旧「编辑评价」块）。

### 7.6 本地实体与外部 ID 映射（`albumdb/store.py`，部分接入）

- `link_external_id / find_by_external_id / external_ids`：维护 `album_external_id`；`identity._attach_library` 已在命中库内条目时回写。
- `upsert_local_album(conn, payload)`：从 Resolver 候选**不依赖 MusicBrainz** 建/补本地专辑（按外部 ID → `mb_rg_id` → 同艺人同标题 判重；只补缺失字段、不动评价；写 `origin='resolver'`、艺人、流派、外部 ID、曲目）；**当前无调用点**，因此「目录收录但 MB 未收录，或用户想直接记库外专辑」的链路尚未打通。

---

## 8. 各 Agent 详述

### 8.1 录入 `ingest_agent.py`

入口 `run(text, slots, pending=None, session=None)`。

**定位 `resolve(text, slots, pending, session)` 的优先级**（仍为旧 MB 链路，未接 Resolver）：

1. `pending.kind=="album_pick"` 且用户回序号 → 取候选的 `mb_rg_id` 或标题。
2. 指代词（这张/那张/它/刚才那张…）且有 `session["last_album"]`：先 `find_in_library(last.title, last.artist)`；再试 `last.album_id`；否则返回 `("session", None, [], last.title)`，由 `run()` 用 title + `last.artist` 去 MusicBrainz 搜，再 `_pick_candidate`（唯一 `match_score≥95` 且同标题强候选唯一才自动选，否则交候选确认）。
3. 本地库：对 `album_hint` 与 `guess_title_hints(text)` 逐个 `find_in_library`。
4. MusicBrainz：对前 3 个 hint 调 `tool_mb_search`，逐轮 `_pick_candidate`；否则 0.1s 后下一轮。

**主流程**：

```
rgid,row,cands,hint = resolve(...)
rgid == "session" → MB 搜索并 pick_candidate
无 rgid/row 且有候选 → reply.data.pending = {kind: album_pick, candidates, reason: ingest}
无 rgid/row 且无候选 → data.pending = {kind: need_title}，回「没找到…」
有 rgid → tool_album_ingest(kb, rgid)（MB 抓全量 → AlbumDraft → upsert_album）
有 row  → album_id = row.id，从 kb.music.get 组装 meta
ReviewExtractor(llm).extract(text) → 星级 / 维度 / 情绪 / 场景 / 情绪原话
已有生效评价且本次有星级 → supersede=True（amend_review 串新版本）
返回 AgentReply(data={album_id, review_id, created, stars, dims, extracted_by,
                      album:{title,artist,year,rgid,type,genres}, followups, pending?})
```

回执 `_receipt` 展示标题/艺人、年份/流派/国家或地区/语言、类型、MB 评分（票数≥10 才展示）、本次星级/维度/嫌弃点；改口时说明「串在旧评价后面」；`followups` 按本轮信号给两个后续话题按钮。

### 8.2 更正 / 删除 `correct_agent.py`

**定位 `_locate` 优先级**：`slots.album_hint` → 书名号 → 整句包含匹配库内最长标题（≥3 字）→ `confirm_delete` + 确认词 → 指代词 + `session["last_album_id"]` → 兜底 `last_album_id`。

**改分 `_amend`**：解析「改成/改到/改为 X」或 `parse_stars`；撤销（`_REVOKE`）置 `rating=None`；否定嫌弃点（`_NEGATION`）翻转对应维度；`_ACTUAL` 提取替代正向维度。无改动或同值不写新版本；有改动 → `store.amend_review`（保留原 `body`，新版本 `supersedes_id` 指向旧链尾）。

**删除 `_delete`**：会话未带 `confirm_delete == album_id` → 返回 `pending.kind="confirm_delete"`；否则 `store.delete_album` 先写 `data/deleted/album-*.json` 再删，返回备份路径。

**缺口**：只认 `session["last_album_id"]`，不认 `session["last_album"]`；而 `album_chat` 只写 `last_album`，「刚聊完库内专辑 → 这张改成 4.2 分」若此前没有 ingest 设置过 `last_album_id` 会定位失败。与 Ingest 的指代能力不对称。

### 8.3 聊专辑 `chat_agent.py::album_chat`（旧编排 + 新提示词，不一致点）

实际链路：

```
seed = identity.resolve(kb, llm, text, slots, sess)
  └ 恒为非空（Resolver 非唯一状态也返回占位 seed）；旧的 `if not seed` 转 artist_chat 分支已成死代码
plan = 固定八步 [confirm, genre, year, artist, background, influences, impact, ask]
common = _library_common(seed)   # 同艺人 / 同场景(流派) / 同年代(±4 年)
my = 库内专辑的生效评价 {stars, body[:200]}
ed = 仅当 not in_library：external.editorial(title, artist)（Pitchfork → RYM）
     ed.year 可补 seed.year；trace 记录命中/未命中
answer = _compose_llm(...) 或 _compose_rule(...)
LLM 可用时：_ensure_length(_scrub(answer)) → _self_check(answer)     # 扩写 + 模型逐句自查
再经：_fact_guard → _anchor → _ensure_editorial → _ensure_question
plan[1:].status 全部置 "ok"（计划回显，不是真实逐步状态机）
```

**四层事实与表达防线（当前代码仍在用）**：

1. 提示词约束（`ALBUM_CHAT_SYSTEM`）：只按话题回答；具体事实只能用资料卡里有的；缺失项不提不解释；不写套话、不汇报后台检索。
2. 规则清洗 `_scrub`：按句删元话语与自述；`_anchor` 消悬空「他」；英文术语替换中文；段落上限 5 段。
3. 规则事实闸门 `_fact_guard`：按句删六类——编造专名来历 / 封面画面 / 来源对不上的分数 / 评分人数 / 无出处口碑 / 近五年新专辑的模糊后继影响；分数白名单 = 本轮 editorial 摘要中的数字 + 用户自己的评分。
4. 模型自查 `_self_check`：成稿按句编号交 `FACT_CHECK_SYSTEM` 返回 `{"drop":[...]}`；首末句永不删；删除量封顶 `max(1, n//3)`；段级保护（≥2 句的段被标光则留一句规则未命中的）；≥ 全篇 2/3 视为没看懂放弃删除；额外一次 LLM 调用。

**补位函数**：`_ensure_length`（汉字 <560 且 ≥240，或某段 <80 字时扩写一次；<240 放弃，避免替模型编造）；`_ensure_editorial`（库外命中 Pitchfork/RYM 有分数而正文未提，在第 1 段末补一句带来源的分数）；`_ensure_question`（无问号时按 `_plan_hint` 方向补一句问题）。

**与 2.0 的不一致（评审必须知道）**：

| 项 | `ALBUM_CHAT_SYSTEM`（2.0 写法） | `chat_agent.py` 实际（旧编排） |
| --- | --- | --- |
| 回答形状 | 跟着问题走，2–4 句 80–220 字；展开才 300–600 字；不按模板 | 仍要求生成八步 `plan`；`_compose_llm` 注入「【八步怎么落段】第 1 段认片+流派+年代…第 5 段收束+问听感」 |
| 输入材料 | 引用【资料卡】【最近对话】 | payload 仍是【这张】【编辑评价】【库内共通点】【他自己对这张写过】+【本轮重点】；无资料卡、无最近对话 |
| 写后检查 | 不再提自查 | `_self_check` 仍执行；`_ensure_length` 的 560 字下限与「2–4 句」冲突（80–220 字不触发扩写，但 240–559 字会被扩到 560） |
| 结尾 | 「不一定抛问题」 | `_ensure_question` 仍强制全文必须有问号 |

**离线路径 `_compose_rule`**：用 seed/common/ed/my 模板拼 5 段，保证有内容与问句。

### 8.4 聊艺人 / 查库 / 闲聊

- `artist_chat(text, slots)`：提取艺人名（`_artist_name / _clean_artist`）；LLM 可用时结合 MusicBrainz 艺人档案片段 + 库内该艺人评价交集，按 `ARTIST_CHAT_SYSTEM` 生成；无 LLM 走模板。
- `library_query(text)`：清点类（`_LISTING`：我的库有哪些/全部/几张…）直接全量列出（含流派/年代/星级）；否则处理时间窗（去年/前年/今年）、星级阈值（`X 分以上`）、维度/极性词、关键词清洗，调 `tool_review_search` / `tool_dw_query`；有 LLM 时可总结（带 `cited_reviews`）。
- `smalltalk()`：固定自述（能力边界与「用你的原话当证据」），不调用 LLM。

### 8.5 推荐 `recommend_agent.py`

**输入**：`seed = identity.resolve(...)`；`not seed` 时回退库内最高分（`_top_rated_seed`，`source="library-top"`）；再无则请用户先给参照。**注意**：因 identity 现在恒返回非空 seed，`not seed` 回退实际不会触发；Resolver `not_found/multiple_matches` 的占位 seed 会被当作锚点直接进入推荐（见 §13 P0-1）。

**固定八步 `_plan`（mode=`same_coordinate`）**：`read_preferences`（画像只用于排序）→ `anchor`（种子专辑）→ `fingerprint`（拆声音坐标）→ `propose`（同坐标找真实唱片）→ `filter` → `score` → `explain` → `log`。

执行要点：

- `fingerprint + propose` 合并为一次 `_propose_raw()`：一个 `REC_CANDIDATE_SYSTEM` 调用同时返回 `axes`（2–6 条声音坐标）与 8–10 张候选（title/artist/year/scene/shared/why/confidence）；`_as_items()` 摊平模型可能套的壳。
- `filter`（`_filter`）：去重、剔除库内已有、垃圾标题（精选/现场/翻唱/合辑/EP 等正则）、同种子、`confidence < 0.55`；要求 `shared` 命中 `axes` ≥2 条（`MIN_AXIS_HITS=2`）；严格过滤为空时才放宽到 ≥1 条。
- `score`（`_rank`）：`0.55*seed_fit + 0.20*taste + 0.15*novelty + 0.10*confidence`；同一艺人最多 1 张。`scoring.py::score_candidate`（带重推/忽略/同艺人惩罚）**未被调用**，`/api/feedback` 写入的 `album_stats` 也不参与排序。
- `explain`：一次 `REC_REASON_SYSTEM` 为前 3 张补 `intro`（60–110 字）与 `reason`（25–45 字）及 `lead`；失败退回 `_rule_intro/_rule_reason/_evidence`。
- `log`：前 5 名 `log_recommendation` 写 `rec_event` 与 `album_stats`。
- 离线降级：无 LLM 时 `_offline_candidates` 从库内高分挑 5 张并**明确标注「不算推荐」**。

**已知风险**：候选由 LLM 凭常识提出，未做 MusicBrainz / 外部目录存在性校验；`shared` 与 `axes` 均为模型自写、用字符串包含判定命中，属于自我一致性检查而非外部验证。`rec_key`（`llm:艺人|标题`）用于库外候选稳定标识。

### 8.6 评价抽取 `review_extractor.py` / `signals.py`

- `signals.py` 全为确定性纯函数：`parse_stars`（5 星制、0.1 步长；支持 10 分制换算、中文星、X/5、分；round-half-up；夹到 [0,5]）、`extract_dims`（子句极性词典 −2..2）、`extract_relisten`、`clause_polarity`。
- `ReviewExtractor`：规则优先抽星/维度/情绪/亮点/嫌弃原话/重听；LLM 可用时只补规则抽不出的字段（不覆盖规则结果），模型异常退回规则；`guess_title_hints` 从书名号/引号/数字标题/英文串猜标题（排除分数与年份）。

---

## 9. 外部系统边界与降级

| 边界 | 文件 | 使用场景 | 行为 / 降级 |
| --- | --- | --- | --- |
| MusicBrainz | `albumdb/mb.py`；`providers.MusicBrainzProvider` | 录入链路（含指代接续）；Resolver 来源之一 | 1 req/s 限流、`mb_cache`、退避；失败候选为空 → 回「没找到」或候选确认 |
| iTunes | `providers.ITunesProvider` | Resolver 来源之一；`research.collect` 曲目源 | 免密钥；8s 超时；失败只记 `providers_failed` |
| Discogs / Spotify | `providers.DiscogsProvider / SpotifyProvider` | 配密钥后自动加入 Resolver；`research.collect` 曲目源 | 无密钥即 `available=False` 不启用 |
| Pitchfork | `agent/external.py::_pitchfork` | 聊库外专辑；`research.collect` | 按 `/{artist-slug}-{title-slug}/` 直连抓 HTML，正则抠 `reviewBody / musicRating.score / isBestNewMusic / datePublished`；校验 `<title>` 同时含标题与艺人；失败返回 None |
| RateYourMusic | `agent/external.py::_rym` | 仅 Pitchfork 未命中时 | RYM 直连 403，经 Tavily domain 限定搜索定位 `/release/album/`；`_url_ok()` 校验 URL 与页面内容相关；命中率约一半 |
| Tavily | `agent/external.py::_tavily` | RYM 定位；`research.collect` 背景资料 | 需 `TAVILY_API_KEY`；超时/失败返回 None |
| LLM | `agent/llm.py` | 路由纠偏、聊专辑组稿/扩写/自查、推荐候选/理由、聊艺人 | 未配 key 或认证失败熔断 → `available=False`，各 Agent 走规则降级 |

**Pitchfork/RYM 无持久化缓存**：每次聊库外专辑都重新抓取（`album_research` 缓存已建但 `research.collect` 未接入）。`WIKI_ENABLED` 仍在 config，主链路未使用维基。

---

## 10. LLM 适配层（`src/agent/llm.py`）

- `LLM` 单例由 `get_llm()` 懒加载；`available` = provider 非 offline 且未 `auth_failed`；启动时 `llm.probe()` 探活失败则整体走离线规则模式。
- 请求体：`model / messages / temperature / max_tokens / reasoning:{enabled}`；`json_mode` 带 `response_format={"type":"json_object"}`。
- **推理开关**：默认 `LLM_THINK=0` 关 reasoning；端点返回 400 且错误提到 reasoning 时自动去掉该字段重发。
- **空 content 处理**：先关 reasoning 重试；仍空则放大 `max_tokens`（上限 6000）再试；仍空抛 `LLMError` 并在 `last_error` 记 reasoning_tokens。
- **认证熔断**：401/403 → `auth_failed=True`；若 key 前缀（`sk-or-` / `sk-proj-` / `sk-`）与端点明显不配套，自动切到匹配端点重试一次并写 `endpoint_note`（`/api/health` 的 `llm.note` 可见）。
- **JSON 容错**：`_extract_json` 容忍代码块包裹与前后废话；`_unwrap_json` 仅在对象键全部是壳名时剥壳；`_is_substantive` 过滤空壳。
- `chat()` / `json()` 为同步 httpx 调用，超时 `LLM_TIMEOUT`（默认 60s）。

---

## 11. HTTP / SSE 与前端（`web/index.html`）

- 单文件无构建；`fetch('/api/chat', {method:'POST', body:{message, session_id}})` 后用 `ReadableStream` 逐行解析 SSE。
- 按事件渲染：`intent` 意图标签；`plan` 计划栏（`ACTION_CN` 映射八步动作）；`tool` 执行轨迹（digest / ms / ok）；`message` 正文 + data（facts / editorial / candidates / followups 等）；`done` / `error`。
- 布局：左侧钴蓝固定侧栏（品牌、库统计「专辑/评价/版本」、两个入口按钮、示例 chip、导出 Excel、服务与模型状态），长对话时统计不滚走；移动端顶栏 `sticky` 两行。右侧对话流 + 底部输入框（自动增高、字数计数、发送按钮）。
- 抽屉两页签：**专辑库**（`GET /api/albums`，搜索/排序 星级·标题·最近，点击进详情：`/api/albums/{id}` 展示事实、评价版本链、维度 chips、删除专辑）+ **评价管理**（`GET /api/reviews`，搜索/排序，每条标「生效/历史」，可单独删除 `POST /api/reviews/{id}/delete`，二次确认后删，提示新生效版本）。
- 推荐候选卡片：intro / reason / 反馈按钮（`POST /api/feedback`，accepted / rejected / ignored）。
- 自定义 modal（`askConfirm`）与 toast；删除类操作一律二次确认；`session_id` 前端生成并 `localStorage` 持久化。

---

## 12. 测试地图与当前状态

运行（`--basetemp` 指到 `/tmp` 是必要的，项目目录内建临时库会触发 WAL `disk I/O error`）：

```bash
cd /Users/xiyancui/WorkBuddy/agent
./.venv/bin/python -m pytest tests -q --basetemp=/tmp/albumpt
# 当前：225 passed, 0 failed
./.venv/bin/python -m src.music.benchmark            # 离线基准集 11/11
./.venv/bin/python -m src.music.benchmark --live     # 走真实 MusicBrainz / iTunes（需外网）
```

| 文件 | 覆盖 |
| --- | --- |
| `test_review.py` | 星级解析（10 分制、0.1 步长）、维度极性、重听、标题线索 |
| `test_database.py` | 建表、去重幂等、改口链、删除备份/恢复、评分区间 |
| `test_retrieval.py` | BM25 中文召回、过滤、偏好统计 |
| `test_correct.py` | 更正定位优先级、改分保原话、否定嫌弃点翻维度、删除二次确认+备份 |
| `test_router_chat.py` | 自我询问路由、艺人路由、全库清点、结构条件不被吞 |
| `test_album_match.py` | 同名不同艺人、聊天不查 MB、外部材料注入、库内跳过 editorial、推荐过滤与排序 |
| `test_t3_fixes.py` | 第三轮回归（结构化信号/路由等） |
| `test_t4_direct_llm.py` | LLM JSON 关推理、空 content 重试、端点/解析、Pitchfork 命中跳过 RYM、同名不同艺人 |
| `test_t5_chat_shape.py` | 2.1 话题式聊专辑：不注水、`_scrub` 不自述、资料卡/最近对话/话题注入、无 plan、不强制提问 |
| `test_t6_no_invented_clues.py` | 事实闸门：专名来历/封面/评分人数/来源分数/五年内影响按句删除 |
| `test_t7_fullness.py` | 篇幅跟问题走；`_fact_guard` 有来源分数保留、无来源删除 |
| `test_t8_identity_fill.py` | 重写为 Resolver 测试（11 条）：parse_query、matched、同名不同艺人、not_found、ambiguous、partial、指代、无上下文指代、保留原文、别名、resolver_choice |
| `test_t9_pointer_ingest.py` | 聊完接「这张打分」：库内不碰 MB、库外带艺人精确抓、显式标题压过指代 |
| `test_t10_review_delete.py` | 删评价：链尾回退、中段缝合、唯一评价回未评、备份落盘、`/api/reviews` 接口 |
| `test_t11_resolver_pipeline.py` | 基准集离线、verify 三态、ingest 多候选→回序号、本地建档挂外部 ID、partial 不写库、手动建档、not_found 提议建档、Orchestrator 只路由一次、resolver_pick 回填 |
| `test_t12_album_chat_conversation.py` | multiple/partial/not_found/无上下文指代、SQLite 历史回灌、内存 recent 优先、research 缓存与来源时间 |
| `test_t13_recommend_trust.py` | `_verify` 保留/剔除/降权、`_filter` 剔除伪候选与已拒绝、负向偏好、跨流派探索、端到端 plan 含 verify |
| `test_t14_preference_memory.py` | 单评价不成偏好、两评价生成 inferred、负面/流派偏好、explicit、证据不足抛错、update/dismiss/delete、证据删除自动 dismissed、偏好 API roundtrip |
| `test_t15_compare_and_apis.py` | 两张解析、对比事实并排、候选确认后续比、查无此片不编造、手动建档/别名/曲目评价/音乐关系 API |
| `test_t16_context_and_profile.py` | 2.2：类似请求沿用会话上一张、无上下文不拿最高分顶替、解析请求框架词、追问路由、session_state 重启接续、录入 receipt 数据、用户画像规则/模型/API |

公用夹具：`tests/conftest.py`（`FakeProvider`、`cand`、`fake_catalog`、`no_catalog`），测试不依赖外网。

---

## 13. 2.0 评审时的问题清单（2.1 已处理，见 §15）

### P0 / 架构与正确性

1. **身份层换代、上层状态机未接（当前最严重）**。`identity.resolve` 在 `not_found / multiple_matches / partial_match` 时返回非空占位 seed；`album_chat` 的 `if not seed` 分支已死，`recommend_agent` 的 `_top_rated_seed` 回退也失效。后果：没认出或将 Query 当标题直接组稿 / 当推荐锚点；多个候选不会向用户展示选择（`slots["resolver_choice"]` 无写入方，前端无候选选择 UI）。修复：`album_chat` / `recommend` 入口按 `seed["status"]` 分支——`matched` 直聊；`partial_match` 先向用户确认缺项；`multiple_matches` 返回候选列表并写 `pending`；`not_found` 请用户换写法；`resolver_choice` 由 `dispatch` 从 `pending` 注入 `slots`。
2. **聊专辑提示词与编排层不一致**。`ALBUM_CHAT_SYSTEM` 已是对话式，但 `album_chat` 仍产八步 plan、`_compose_llm` 仍注入八步/五段指令、仍执行 `_self_check` 与 `_ensure_length(560)`、`_ensure_question` 强制问号。结果：提示词要求的「2–4 句、按话题、可不提问」被编排层覆盖；上述 2 条 t5 失败即此不一致的映射。修复：按 2.0 重写 `album_chat`（去掉固定 plan、去 `_self_check`、接 `research.collect` 资料卡、会话历史注入 prompt、返回 `status/sources`）。
3. **指代识别缺陷**：`_has_new_name` 对「这张的 X」误判为新名字（有单测失败为证）。修复：先判 `_POINTER` 开头再判新名。
4. **请求内双次路由**：`/api/chat` 先 `route()` 发 `intent`，`dispatch()` 再 `route()` 一次；同一句话可能被 LLM 判成两个意图，且多一次调用。修复：`dispatch` 接受已算好的 `routed`，或把 `intent` 回调到外层。
5. **会话仅存内存且无并发保护**：重启丢 `last_album/pending`；同一 session 连发两条会竞态；`SESSIONS` 无 TTL/上限；`conversation_turn` 表与 `store.add_turn/recent_turns` 已建但未接。修复：`dispatch` 读写 `conversation_turn`，`last_album` 从最近轮次恢复，或会话落 SQLite + 会话级锁。
6. **同步阻塞 I/O**：FastAPI 同步生成器在线程池里跑；外部 HTTP（Pitchfork 8s、Tavily、LLM 60s）均同步 `httpx`；长请求占线程，无请求级总超时/取消传递。

### P1 / 能力与可靠性

1. **Research 资料层未接入**：`research.collect` 无调用点；聊库外专辑仍每次直抓 Pitchfork/RYM 且不缓存；`ALBUM_CHAT_SYSTEM` 要求的【资料卡】实际未提供。
2. **`upsert_local_album` 未接入**：Resolver 认出的库外专辑无法直接落本地实体；`album_external_id` 仅在命中库内条目时由 `_attach_library` 回写，库外识别结果的外部 ID 未沉淀。
3. **Ingest 未接 Resolver**：录入仍走 MusicBrainz 搜索 + `match_score` 阈值，与聊专辑的识别口径两套并存；「目录有、MB 无」的专辑无法录入。
4. **Correct 与 Ingest 的上下文能力不对称**（§8.2）：只认 `last_album_id`，不认 `last_album`。
5. **推荐候选未经外部存在性校验**，且反馈未闭环（`album_stats` 不入排序、`scoring.py` 未调用）。
6. **抓取脆弱**：Pitchfork 依赖页面内嵌 JSON 字段名与 URL slug；RYM 依赖 Tavily 且命中率约一半；无重试、无源页面留存；站点改版会静默返回 None。
7. **规则闸门是启发式**：`_fact_guard` / `_scrub` 正则可漏（同义改写）可误删（正常听感句命中关键词）；`_self_check` 以模型自查模型且有盲区；提示词与代码两处约束需同步维护。

### P2 / 工程细节

1. `config.RESOLVER` 阈值（0.68 / 0.50 / 0.10 / 0.72）无基准集验证；`album_benchmark.json` 未建。
2. 两套推荐打分公式并存：`scoring.py`（带惩罚项）与 `recommend_agent._rank`（当前主路径）；`config.REC_WEIGHTS/REC_PENALTY` 与实际公式不完全对应。
3. `schema.sql` 注释「5 星制，0.5 步长」与代码 0.1 步长不一致。
4. `tools.REGISTRY` 描述 9 个工具，但 Agent 多为直接函数调用；若未来要可审计工具调用，需要统一入口与权限。
5. 无结构化日志与聚合指标（仅 `ingest_log` 与 SSE trace 的 `ms`）；无并发/压力测试。
6. 离线降级覆盖不完整：推荐离线只是「库内高分（不算推荐）」，聊专辑离线只能模板拼接。

---

## 14. 2.0 评审时的建议改造顺序（2.1 已按此执行）

1. **先收口身份状态机**（P0-1、P0-3）：`album_chat / recommend` 按 `status` 四分支处理；`dispatch` 把 `pending` 里的候选注入 `slots["resolver_choice"]`；修 `_has_new_name` 对「这张的 X」的误判；补 Resolver 四状态单测与 `album_benchmark.json` 基准集。
2. **切换聊专辑编排到 2.0**（P0-2）：`album_chat` 改为「`identity` → `research.collect` 资料卡 → `conversation_turn` 最近轮次 → 对话式 prompt → 去掉八步/扩写/自查 / 保留 `_fact_guard` 等确定性闸门」，并同步更新 t5 断言。
3. **接通会话与资料持久化**（P0-5、P1-1）：`dispatch` 读写 `conversation_turn`；库外专辑先 `research.collect` 再决定是否 `upsert_local_album` 落本地；`album_external_id` 全量回写。
4. **统一录入与识别口径**（P1-3）：Ingest 的定位改为 Resolver + `upsert_local_album`，MB 仅作为 Provider 之一；保留候选确认流程。
5. **修请求层与推荐闭环**（P0-4、P0-6、P1-5）：复用单次路由结果；请求级超时；推荐统一到一套打分并把 `album_stats` 反馈接入排序；Top-N 做存在性校验。

---

## 附录 A：核心契约速查

| 契约 | 定义位置 | 字段 |
| --- | --- | --- |
| 身份 seed | `src/agent/identity.py::resolve` | `title, artist, year, album_id, in_library, scene, source, confidence, status, resolution?, sources?, type?, date?, track_count?, missing?` |
| Resolver 结果 | `src/music/resolver.py::MusicResolver.resolve` | `status, query, chosen, candidates, rejected, sources_queried, providers_failed, elapsed_ms` |
| 外部候选 | `src/music/providers.py::Candidate` | `source, external_id, title, artist, date, year, type, secondary_types, track_count, genres, label, url, disambiguation, raw_score` |
| 资料卡 | `src/music/research.py::collect` | `key, identity, tracks, tracklist, reviews, backgrounds, items, sources, missing, cached, review_hit` |
| Agent 回复 | `src/knowledge_base/models/preference.py::AgentReply` | `intent, text, data, trace` |
| SSE 事件 | `src/server.py::chat` | `intent / plan / tool / message / done / error` |

## 附录 B：复现与核对命令

```bash
cd /Users/xiyancui/WorkBuddy/agent
./run.sh 8765                                        # 启动，打开 http://127.0.0.1:8765
curl -s http://127.0.0.1:8765/api/health             # 服务/LLM/外部源/计数
./.venv/bin/python -m pytest tests -q --basetemp=/tmp/albumpt
./.venv/bin/python -c "from src.agent import identity; print(identity._has_new_name('这张的制作有什么讲究？', {}))"   # 复现 §7.4 缺陷：输出 True
```

---

## 15. 2.1 变更清单（对应 §13/§14 的关闭项）

**数据层（schema v5）**：新增 `album_alias`、`preference_memory`、`music_relationship`、`track_review` 四张表；`store.py` 新增对应的 CRUD，`add_preference_memory` 强制「inferred ≥2 条证据」。

**识别层**：
- `resolver.py`：`parse_query` 剥离「和/跟/像…的…类似的」；`_merge` 用 `_prefer_title` 避开 Deluxe/Remaster；新增 `verify_candidate`（本地库 → 多源搜索；目录不可达返回 `None` 而非 `False`）。
- `identity.py`：`resolve` 按 `resolver_choice / last_album / 无上下文指代 / Resolver 四状态` 分支；产出 `status`、`artist_input/title_input`、`resolution`；`attach_library` 回写 `album_external_id`；对外暴露 `status_of / is_actionable / rec_key`。
- `ingest_agent.py`：录入改走 `identity.resolve`，四状态分流；新增手动建档、候选回选、别名挂载、无 MB ID 的本地建档（`upsert_local_album` + 外部 ID 映射）。

**对话层**：
- `orchestrator.py`（新）：Interaction Layer 从 `server.py` 抽出；`dispatch` 单次路由、pending 状态机（`resolver_pick / album_pick / manual_album / confirm_delete`，含对比续问）、每轮写 `conversation_turn`、内存保留最近 12 轮。
- `chat_agent.py`：话题式 `album_chat`；接入 `research.collect`；库内专辑 `include_reviews=False`；`_recent_dialogue` 优先内存 recent、否则 SQLite；新增专辑对比链路；删除 `_self_check / _ensure_length / _ensure_question / _ensure_editorial` 与固定八步 plan。
- `prompts.py`：新增 `ALBUM_COMPARE_SYSTEM`；`REC_CANDIDATE_SYSTEM` 要求跨流派探索并避开负向偏好。

**推荐层**：
- `recommend_agent.py`：`run` 先过 Resolver 状态；三阶段 `_taste_model → _propose_raw → _verify → _filter → _rank → _explain`（plan 9 步，verify 在 filter 之前）；`config.REC_WEIGHTS` 7 项；`config.REC_VERIFY` 控制校验开关/降权/最低置信度；`_feedback_score` 接 `rec_event` 与 `album_stats`。
- `scoring.py`：保留旧 `DEFAULT_WEIGHTS`，与配置解耦。

**接口层（`server.py`）**：新增 `POST /api/albums`、`POST /api/albums/{id}/aliases`、`POST /api/albums/{id}/track-reviews`、`GET/POST/PATCH/DELETE /api/preferences`、`GET/POST /api/relationships`；`GET /api/albums/{id}` 增补 `aliases / tracks / track_reviews / external_ids`。

**基准与测试**：`album_benchmark.json` + `src/music/benchmark.py`；`tests/conftest.py`；t8 重写、t5/t6/t7/t4/t9/album_match 更新；新增 t11–t15；全量 **213 passed**（2.1）。

**仍未做（明确留给后续）**：Listening History / Album Journey / Artist Discography / Review Visualization / Preference Evolution / Music Timeline；Track-level Review 的对话入口；向量检索与图数据库（按原则不引入）。

---

## 16. 2.2 变更清单（上下文与画像）

**问题**：库内最高分《The Glow, Pt. 2》抢走了刚聊过的《Ceres & Calypso in the Deep Time》的种子位置；「找几张和《X》同路子的」按钮没有路由到推荐。

**根因与修复**：
- `src/agent/identity.py`：`_REC_ASK` 阻止「推荐类似的专辑」被 `_EXPLICIT_PAIR` 当成新名字（保留「和 Rosalía 的 LUX 类似的」这类真实新专辑）；`_FOLLOWUP_HEAD` 补「专辑/唱片/歌/音乐/作品」。
- `src/music/resolver.py`：`parse_query` 增加 `_ASK_PREFIX`、`_clean_artist` 与扩展 `_REL_TAIL`（同路/路子/路数…），修复「找几张和《X》同路子的」艺人被解析成「找几张和 同路子」、「推荐一个和 Rosalía 的 LUX 差不多的」艺人混入请求词。
- `src/agent/router.py`：`RECOMMEND_KW` 补「同路 / 找几张 / 来几张 / 挑几张 / 类似的 / 差不多」。
- `src/agent/recommend_agent.py`：引入 `_REFER_REQ`；指代上一张但上下文缺失时返回追问，不再用 `_top_rated_seed()` 顶替；沿用会话种子时写轨迹；`_propose_raw` 注入本轮原话作为硬约束。
- `albumdb/schema.sql` + `albumdb/store.py` + `src/orchestrator.py`：新增 `session_state`（v5）与 `set_session_state / get_session_state`；`Orchestrator` 新建 session 时接回 `last_album / pending`，每轮落盘。
- `src/agent/ingest_agent.py`：新增 `_receipt_data`，`data["receipt"]` 提供结构化录入回执（保留原文本回执）。
- `web/index.html`：`renderReceipt()` 渲染归档式回执卡；新增独立按钮「我的口味画像」与 `pf-panel` 面板（画像综述 / 4 项统计 / 流派与维度条形 / 分布 / 偏好记忆 / 夸奖抱怨 / 未涉猎与漂移，支持重新生成），全部沿用既有编辑海报风、`prefers-reduced-motion` 生效。
- `src/knowledge_base/analysis/profile_view.py`（新）+ `prompts.PROFILE_SUMMARY_SYSTEM` + `GET /api/profile`、`POST /api/profile/generate`。

**测试**：新增 `tests/test_t16_context_and_profile.py` 12 条；全量 **225 passed**。
