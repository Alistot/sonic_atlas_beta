# AGENT_DESIGN — Agent 与编排层设计

> 依据：Sonic Atlas 3.0 重构后源码（`src/core/schemas.py`、`src/agent/*`、`src/orchestrator.py`）。
> 所有类名、函数名、字段名均以当前代码为准。

## 1. 意图路由（src/agent/router.py）

### 1.1 rule_intent 的 15 级优先级

`rule_intent(text)` 是纯规则路由：关键词/正则按优先级从上到下命中即返回。顺序刻意设计，多数来自实测事故：

| 序 | 判定 | 输出意图 | 置信度 |
|---|---|---|---|
| 1 | 命中 `SELF_KW`（你是谁/你能干什么——带"谁""介绍"，必须先于艺人/专辑分支截住） | smalltalk（`self_ref: True`） | 0.95 |
| 2 | `_COMPARE`（对比/比较/PK）且出现两个书名号或连接词 | album_chat（`compare: True`） | 0.88 |
| 3 | 命中 `CORRECT_KW`（更正/删除——这类话常带"评价/打分"，不先截住会被当成新录入） | correct（`action`: delete_album / amend） | 0.90 |
| 4 | `LIB_KW` 且无推荐词（问句里的"4 星以上"不是一次新的打分） | library_query | 0.85 |
| 5 | 问句 + 显式星级 + 非录入/推荐语境 | library_query | 0.75 |
| 6 | 显式星级（`parse_stars`）且无推荐词 | ingest | 0.90 |
| 7 | 命中 `RECOMMEND_KW`（含 2.2 追加的"同路/找几张/来几张"等追着上一张要同类的说法） | recommend（`_ARTIST_PAT` 提取 artist_hint，`_artist_or_empty` 削掉"那样的/的专辑推荐"这类伪艺人） | 0.85（带聊天词 0.7） |
| 8 | 命中 `INGEST_KW` | ingest | 0.75 |
| 9 | 聊天词 + 艺人词（乐队/主唱/歌手/艺人…） | artist_chat（`LATIN_NAME` 提取名字） | 0.80 |
| 10 | `_CHAT_THIS`（"聊聊这张专辑"——没有"介绍/讲讲"也不能落 smalltalk） | album_chat | 0.85 |
| 11 | `_REFINE`（"是 2025 年 X 的 EP"改口重定位） | album_chat（`refine: True`） | 0.80 |
| 12 | `_POINTER`（这张/那张/它——指代上一张，必须靠会话接）且非推荐/更正 | album_chat | 0.80 |
| 13 | 命中 `CHAT_KW`（介绍/讲讲……先按专辑走，定位失败再退到艺人） | album_chat | 0.75 |
| 14 | `_chat_about`（"聊聊 Rosalía 的 LUX"）或 `_OPINION`（"你觉得《LUX》怎么样"） | album_chat | 0.80 |
| 15 | 疑问词兜底 → library_query；否则 → smalltalk | library_query / smalltalk | 0.55 / 0.40 |

### 1.2 LLM 纠偏与锁定条件（route()）

`route(text, llm)` 先跑规则，LLM 可用时再调 `llm.json(prompts.INTENT_SYSTEM, ...)` 纠偏。规则结果在以下情况**锁定不被覆盖**：

1. **白名单**：LLM 返回的 intent 不在 7 意图白名单（ingest/album_chat/artist_chat/library_query/recommend/correct/smalltalk）内 → 直接用规则结果。
2. **self_ref**：规则认出的"问 agent 自己"，LLM 一律不准改（"你是谁"常被 LLM 当成问艺人）。
3. **refine / compare**：改口重定位与对比依赖会话里的上一张，LLM 看不到上下文，以规则为准。
4. **降级保护**：规则以 ≥0.85 置信度认出 album_chat 时，不许被 LLM 降成 smalltalk；规则抓到明确星级时，若 LLM 给了 smalltalk/album_chat 一律改回 ingest；规则认出 artist_chat 时，LLM 给 album_chat/smalltalk 也保持 artist_chat。
5. **correct 保持**：文本命中 `CORRECT_KW` 时返回规则 intent，只采纳 LLM 的 confidence（下限 0.9）。

**G11 修复（提示词对齐）**：`prompts.INTENT_SYSTEM` 现已列出全部 **7 个意图**，明确 correct 与 artist_chat 的语义边界（correct 甚至说明"哪怕没有出现更正/修改这类字眼，只要是改口、调分、纠错、撤回的意思都算"）。重构前提示词只列 5 意图，LLM 永远路由不到 correct/artist_chat；对应的回归测试是 `tests/test_g11_intent_prompt_alignment.py`。

路由**每请求只跑一次**：server → orchestrator.stream_dispatch 跑一次 route，routed dict 随 dispatch 传递复用（test_t11 routes_once 钉住）。

## 2. 统一任务流（src/core/schemas.py）

Pydantic schema 收编了旧的三套隐式 dict 协议（审计 G8）。策略：`extra="allow"`（宽容额外字段，渐进迁移不炸存量）+ `Literal`（严卡枚举值，拼错立刻暴露）。边界处用 `validate_logged()` 校验，失败记 ERROR 日志返回 None，不阻断请求——它是 **bug 探测器而非运行时门禁**。

### 2.1 RoutedIntent — 路由结果协议

| 字段 | 类型 | 说明 |
|---|---|---|
| intent | Literal[7 意图] | 白名单枚举 |
| confidence | float 0..1 | 路由置信度 |
| album_hint / artist_hint / query | str | 槽位与改写后的检索意图 |
| self_ref / compare / refine / action / resolver_choice / compare_other / source | 额外字段 | extra="allow" 允许渐进收编 |

### 2.2 PendingState — 待确认状态协议

`pending.kind` 共 **5 种取值**（Literal `PENDING_KINDS`），此前散落 5 个文件，现在集中定义：

| kind | 场景 | 关键字段 |
|---|---|---|
| resolver_pick | 识别出多候选，等用户回序号 | candidates、intent、source_text、compare、compare_other、reason |
| album_pick | 更正定位到多张库内专辑，等用户挑 | candidates、reason="correct" |
| manual_album | 提议手动建档，等确认 | title、artist、source_text |
| confirm_delete | 删除专辑二次确认 | album_id、title |
| need_title | 识别失败，请用户补专辑名 | intent、source_text |

其余字段：candidates（list[dict]）、reason、intent、title、artist、source_text、compare、compare_other、album_id。

### 2.3 IdentitySeed — 识别 seed 协议

identity 层产出。`status` 是 Literal `RESOLVE_STATUSES`：matched / partial_match / multiple_matches / not_found。字段：entity_type、title、artist、year、status、confidence(0..1)、evidence、sources、requires_confirmation、artist_input、title_input（保留用户输入原文用于审计）。

### 2.4 AgentTask — 编排层统一任务单元

一次 dispatch = 一个 AgentTask。字段表：

| 字段 | 类型 | 说明 |
|---|---|---|
| task_id | str | uuid4().hex[:16]，贯穿日志/trace/SSE |
| session_id | str | 会话标识 |
| user_input | str | 用户原话 |
| intent | str | 默认 "smalltalk" |
| status | Literal[created, running, done, failed] | 随执行推进 |
| context / entities / constraints | dict/list | 任务上下文（渐进使用） |
| execution_plan | list | 执行计划 |
| trace | list[dict] | **共享列表**：agent 执行中追加，stream_dispatch 轮询它实现边执行边推 |
| llm_calls / provider_calls | int | 调用计数 |
| started_at / finished_at / total_duration_ms | 时间与耗时 |

trace 只记录动作与耗时，**不存模型私有推理**（spec §14；AgentResponse.validate 钉住）。

## 3. 编排层（src/orchestrator.py）

### 3.1 会话锁

每个 session_id 一把 `threading.RLock`（`_session_lock()`，按需创建、`_locks_guard` 保护注册表）。`dispatch()` 进门先拿锁——pending 状态机与会话字典不是并发安全的，同一会话的请求必须串行。

### 3.2 会话恢复

`_get_session()` 首次见到 session_id 时从 SQLite 接回（`db.get_session_state` / `db.recent_turns`，仓储在 `albumdb/repositories/conversations.py`）：last_album、pending、confirm_delete、最近对话轮（limit=24）。进程重启后指代（"这张"）与待确认候选仍成立。

### 3.3 pending 状态机（dispatch 内）

dispatch 前段按 pending.kind 接续：

- **resolver_pick / album_pick**：`parse_selection()` 解析序号，或按标题精确匹配候选。选中后 routed 被改写：`intent` 回到 pending 里记的原 intent（ingest/recommend/album_chat…）+ `resolver_choice`；reason=="correct" 时强制 intent=correct；compare/compare_other 随行。
- **manual_album**：强制 intent=ingest，由 IngestAgent 走手动建档。
- **confirm_delete**：强制 intent=correct + action=delete_album，并把 pending.album_id 写入 sess["last_album_id"]（"确认删除"四个字必须靠这里接住）。

dispatch 后段收尾：data 里有新 pending → 校验后写入 sess；ingest/correct 产生了 album_id 或 deleted_album → 清 pending；resolver_choice 消费掉且无 compare_missing → 清 pending。last_album / last_album_id / confirm_delete 同步更新，最后 `db.set_session_state` 把 last_album / pending / confirm_delete 三钥匙落盘。

### 3.4 stream_dispatch 流式机制（Phase 6）

```
stream_dispatch(message, session_id, routed=None, poll_interval=0.15)
  → generator，按序产出 SSE 事件 dict
```

1. 先本地跑一次 route，yield `{"type":"intent", ...}`。
2. 起一个 daemon **worker 线程**执行 `dispatch(..., task_out=holder)`：dispatch 在 agent 执行前把 AgentTask 放进 holder（task_out），worker 结束/异常后 set `threading.Event`。
3. 主 generator 每 0.15s 轮询：发现 task 后先 yield `{"type":"task", ...}`，然后把 `task.trace` 里未推送的条目（emitted 指针）逐条 yield——**RecommendAgent 的 9 步 plan 边执行边追加 trace，SSE 边执行边推**；chat/ingest/correct 不写共享 trace，完成后一次性补发（语义不丢）。
4. worker 结束后补发剩余 trace → `{"type":"message", text, data, intent, mode}` → `{"type":"done", at}`；worker 抛异常则产出 `{"type":"error", message}`（真实异常回传，不吞）。

会话锁仍在 dispatch 内生效，流式不会破坏同一会话串行化。

## 4. 统一 Agent 接口（src/agent/base.py）

### 4.1 AgentContext / AgentResponse / BaseAgent

- **AgentContext**（dataclass）：task(AgentTask)、message、routed、pending、sess、kb、llm——一次 agent 执行的全部输入。
- **AgentResponse**（dataclass）：标准化响应。`as_dict()` 输出固定 **9 键**：success / agent / intent / message / data / evidence / trace / errors / metadata，llm_calls 与 provider_calls 计数并入 metadata。`failure()` 类方法构造失败响应。
- **BaseAgent**（ABC）：模板 `run(ctx) = validate(execute(ctx)) → format_response`。`validate()` 检查 trace 步骤不含 `chain_of_thought / reasoning / cot` 私有推理键，且 success 时 message 非空——不合法则置 success=False 并记 errors。

### 4.2 适配器模式

既有 4 个 agent 未重写为继承 BaseAgent，而是各自提供 `run_task(ctx)` 适配器：内部调用旧的 `run(...)` 方法，把 AgentReply 转成 AgentResponse。编排层分派表只认 `run_task(ctx)`，替代了旧的 elif 与签名强耦合（G9）。

> 已知实现细节：IngestAgent/CorrectAgent/RecommendAgent 的 run_task 目前把 `agent='self.name'` 写成了字面量字符串（本意是取 agent.name="ingest"/"correct"/"recommend"）；ChatAgent 正确使用 `self.name`。查询 trace 时以 intent 字段为准更可靠。

## 5. 四个 Agent 的职责与关键行为

### 5.1 IngestAgent（src/agent/ingest_agent.py，name="ingest"）

口语 → 统一身份识别（identity.resolve）→ 入库 → 结构化评价 → 回执。

- **手动建档**：`_MANUAL` 正则或对 pending=manual_album 回"是/确认"触发。`_manual_create()` 至少要"标题 + 艺人"（解析 `手动建档《标题》- 艺人` 句式），成功走 `db.upsert_local_album(..., origin_note="manual")` 建本地实体后接评价保存；缺信息则回 pending=manual_album 再问一轮。
- **候选回选**：status 为 multiple_matches/partial_match 时 `_candidates_reply()` 展示去重后的 ≤5 个候选（chosen 排首位），回 pending=resolver_pick。库外 seed 只有 title/artist 时 `_hydrate()` 精确补一次目录实体（不猜）。
- **not_found 分支**：有明确名字 + 分数 → 提议手动建档（搜不到 ≠ 不存在）；无名字 → pending=need_title；缺上下文（指代但无上一张）→ 明说没接上。
- **评价落库**：`_ensure_album()` 库内直接用；库外有 MusicBrainz ID 走 `tools.tool_album_ingest`（MB 全量），失败或无 MB ID 走 `upsert_local_album` 并挂全部外部 ID（`db.link_external_id`）。`_save_review()` 经 ReviewExtractor 抽取，已存在生效评价且新评分非空时 `supersede=True` 串改口链（append-only），随后轻量重算偏好（`preference_memory.derive`，不阻塞录入）。回执含结构化 `_receipt_data`（前端渲染）与 3 条 followups。

### 5.2 CorrectAgent（src/agent/correct_agent.py，name="correct"）

改评分、改维度信号、撤销嫌弃点、撤销评价、删专辑。

- **定位优先级（_locate，顺序刻意）**：显式槽位/书名号 → 整句最长标题反查（`db.find_album_id_by_longest_title`）→ confirm_delete 会话键 + 确认词 → 指代词 + last_album_id → 兜底 last_album_id。**显式名字必须压过指代词**——"删掉范特西这张专辑"里带"这张"，若先看指代就会删错（不可逆事故，实测踩过）。定位到多张时回 pending=album_pick（reason="correct"），不替用户猜。
- **版本链（_amend）**：一律 `db.amend_review(...)` 在旧评价之上生成新版本，不 UPDATE 原地改；支持改评分（`_SET_STARS`，>5 按 10 分制折半，0.1 网格）、否定嫌弃点（维度翻正 + 清 complaint）、补正向维度。**同值不算更正**（noop 直接返回，防止空版本淹没历史）。
- **删除二次确认（_delete）**：session.confirm_delete != album_id 时回 pending=confirm_delete，明说会连带删多少条评价；确认后 `db.delete_album` 硬删，删前整张专辑存 JSON 备份到 data/deleted/。

### 5.3 RecommendAgent（src/agent/recommend_agent.py，name="recommend"）

种子唯一方向来源。种子未确认（指代"类似的"但会话里没有上一张）时**停下来问，绝不拿最高分顶替**；用户没点名时才允许 `_top_rated_seed()` 用 ≥4 星的最高分专辑当种子。详细计算链路见 RECOMMENDATION_ENGINE.md，此处只列 agent 侧行为：

- **9 步固定 plan**（`_plan()`，mode="same_coordinate"，source="rule"）：read_preferences → anchor → fingerprint → propose → verify → filter → score → explain → log。每步有 PlanStep（status/digest），trace 里以 `{"type":"plan"}` 事件开头，逐步追加 `{"type":"tool"}` 事件。
- **种子纪律**：方向只来自种子专辑本身（fingerprint 拆声音坐标），用户口味只进排序（`_taste_model`：pos/neg_dims + 偏好记忆 pos/neg_terms），不从库里"翻"。`_propose_raw()` 一次 LLM 调用同时拿坐标与候选（temperature=0.55，max_tokens=3200），`_as_items()` 摊平各种 JSON 壳。无模型时退回 `_offline_candidates()`（库内高分，明确标注"不算推荐"）。
- **verify/filter/rank 委托**：`verify_candidates`（三态校验）、`rank`（纯函数排序）已下沉 src/music/recommendation/，agent 负责把查库所得（反馈分、口味画像、库内艺人/流派词表）整理成纯输入。
- **过滤纪律（_filter）**：丢库内已有、junk release（精选/翻唱/拼盘/无日期）、种子自己、verified=False、置信度 < min_confidence(0.55)、反馈分 ≤0.1（被拒绝/反复忽略）；shared 坐标至少押中 `MIN_AXIS_HITS=2` 条——但 **local: 前缀候选豁免**（它们没有 LLM 的 shared 解释，不能误杀；轴契合交给 ranker 的 sonic 项）。严格过滤清零后放宽到命中 1 条。
- **explain/log**：LLM 写 reason/intro（失败退规则理由 `_rule_reason`/`_rule_intro`），top5 逐条 `kb.log_recommendation` 落 rec_event（反馈闭环入口）。

### 5.4 ChatAgent（src/agent/chat_agent.py，name="chat"）

run_task 按 intent 分派四个方法：album_chat / artist_chat / library_query / smalltalk。

- **两条硬规则**：聊天不查 MusicBrainz（同名撞车的教训）；外部乐评只取 Pitchfork / RYM，取不到明说，不编分数不编引语。
- **四道输出闸门**（组稿后依次过）：
  1. **提示词硬约束**（ALBUM_CHAT_SYSTEM / ALBUM_COMPARE_SYSTEM / ARTIST_CHAT_SYSTEM）：只答当前话题、资料卡没有的事实一字不编、缺失项不提不解释；
  2. **`gates.scrub`**：按句删元话语/自述式废话、英文术语替换中文、压空段；
  3. **`gates.anchor`**：消悬空"他"（`_ORPHAN` → 替换成真实艺人名）；
  4. **`gates.fact_guard`**：按句删无来源断言——专名来历/封面画面/评分人数/来源对不上的分数/近五年新专辑的模糊影响；分数白名单 = 本轮 editorial 摘要中的数字 + 用户自己的评分。
- **album_chat**：话题判断（_TOPIC_RULES：track/narrative/production/background/overview/followup）→ 库内共通点（same_artist/same_scene/same_era，各限 3/2/2）→ `research.collect` 资料卡（库内不强制外探乐评，editorial_fn 传 None 占位防依赖反转）→ LLM 组稿或规则组稿（compose.compose_rule）。四状态分支与 ingest 一致：多候选回 resolver_pick，not_found 带 need_title 或转 artist_chat。
- **专辑对比**：`_parse_two_albums`（两个书名号或连接词切分）→ 两边分别 resolve（未确认的一边回 resolver_pick 且 compare=True、compare_other 记下另一张）→ 并排资料卡组稿。
- **library_query**：清点式问法（_LISTING）直接列全库；否则维度负向 → 关键词 → 结构化条件三级检索（`tools.tool_review_search`），"最喜欢/最高"退高分榜（`pref.top_rated_albums`）；LLM 可用时基于检索原话总结（不许编造），失败退原文列表。

## 6. trace 落库与查询

- **表**：`task_trace`（迁移 V003，见 albumdb/migrations/V003_add_task_trace.sql）：task_id(UNIQUE)、session_id、agent、intent、status、steps(JSON)、evidence(JSON)、llm_calls、provider_calls、total_duration_ms、error_summary、created_at；索引 ix_task_trace_session(session_id, created_at)。写入走 `albumdb/repositories/task_trace.py::save_task_trace`。
- **落库时机**：每次 dispatch 结束（orchestrator._dispatch），失败只 warning 不阻断主链路；llm_calls 由 LLM 计数器差值算出。
- **查询**：
  - `GET /api/tasks/{task_id}/trace` → `db.get_task_trace`，无记录 404；
  - `GET /api/tasks?session_id=&limit=` → `db.recent_task_traces`（limit 上限 200）。
- trace 跨重启可查（test_phase3::test_trace_survives_reopen）；SSE 事件里的 trace 与落库内容一致（只含动作/耗时/计数，无模型私有推理）。

## 7. 执行时序（以 recommend 流式一轮为例）

```
 Client                server.py /chat(SSE)        Orchestrator                     RecommendAgent            DB/LLM/Providers
   |  POST /api/chat         |                          |                                 |                        |
   |------------------------>|  stream_dispatch()       |                                 |                        |
   |                         |--- route(text) --------->| (router: 规则+LLM 纠偏)         |                        |
   |<-- SSE intent ----------|  yield {type:intent}     |                                 |                        |
   |                         |  启动 worker 线程         |                                 |                        |
   |                         |   dispatch() 持会话锁 -->|  生成 AgentTask(task_id)        |                        |
   |                         |                          |  task_out -> holder             |                        |
   |<-- SSE task ------------|  轮询发现 task            |                                 |                        |
   |                         |                          |--- run_task(ctx) -------------> |                        |
   |                         |                          |    trace_sink = task.trace      |                        |
   |                         |                          |                                 |-- identity.resolve --->| 本地库+MB/iTunes...
   |                         |  轮询 task.trace          |                                 |<-- seed(matched) ------|
   |<-- SSE plan ------------|  yield {type:plan}        |                                 |                        |
   |                         |                          |                                 |-- LLM 出候选+坐标 ----->|
   |<-- SSE tool(propose) ---|  yield 逐事件             |                                 |-- collect_local ------| 本地四源
   |                         |                          |                                 |-- verify_candidates -->| 并发目录校验(≤4线程)
   |<-- SSE tool(verify) ----|                          |                                 |-- rank (纯函数)        |
   |<-- SSE tool(score) ----|                          |                                 |-- explain (LLM/规则)   |
   |                         |                          |                                 |-- log_recommendation ->| rec_event
   |                         |                          |<-- AgentResponse -------------- |                        |
   |                         |                          |  save_task_trace -------------->| task_trace 表           |
   |                         |                          |  session_state/conversation_turn 落盘                    |
   |<-- SSE message ---------|  补发剩余 trace 后 message |                                 |                        |
   |<-- SSE done ------------|  {type:done}             |                                 |                        |
```

chat/ingest/correct 的差异：它们不向 task.trace 写共享事件，SSE 上 trace 事件在 message 之前一次性补发；recommend 因 trace_sink 是唯一"边执行边推"的流程。

## 8. 相关文档

- 记忆系统：MEMORY_DESIGN.md
- 推荐引擎细节：RECOMMENDATION_ENGINE.md
- HTTP/SSE 接口：API.md
