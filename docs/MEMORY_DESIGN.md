# MEMORY_DESIGN — 记忆系统设计

> 门面：`src/knowledge_base/analysis/memory_manager.py::MemoryManager`（Phase 5）。
> 上层（agent / API）只依赖 MemoryManager，不各自摸仓储。全部实现委托既有模块，不重复业务逻辑。

## 1. 六层记忆架构

| 层 | MemoryManager 方法 | 底层存储 | 内容 |
|---|---|---|---|
| working | `working(task_id, **vars)` | 进程内 dict（`_working`） | 当前任务的临时变量，任务结束即弃 |
| session | `session(session_id)` | conversation_turn + session_state（SQLite） | 会话上下文 + 最近对话轮 |
| episodic | `episodic(session_id=None, limit=50)` | conversation_turn + rec_event + preference_memory 三表按时间合并（只读 SELECT，不写库） | 历史事件流：对话/推荐/偏好变更 |
| semantic | `semantic(entity=None)` | music_relationship 表（`db.get_relationships`） | 实体关系知识（同艺人/同流派强评分/推荐共现） |
| preferences | `preferences()` | preference_memory 表（经 `preference_memory.active`） | 长期偏好，保证带 evidence_review_ids |
| snapshot | `snapshot(save=True, note=None)` | profile_snapshot 表（`save_profile_snapshot`） | 口味画像版本化；payload 由 `profile_view.collect` 生成 |

与重构前（审计 G19 "只有 3.5 层"）的差异：semantic 层有了规则化维护入口（relationship_builder），snapshot 层有了版本化历史与 diff。

## 2. 偏好记忆生命周期（src/knowledge_base/analysis/preference_memory.py）

### 2.1 抽取（derive，幂等）

`derive(conn)` 按当前评价全量重算推断型偏好，两类来源：

1. **维度偏好**：对 `db.effective_insight_rows`（未被改口串链覆盖的 review_insight）按维度聚合——同向信号 ≥2 条且均值过阈值（正向 avg≥0.6 / 负向 avg≤-0.6）才成立，语句模板如"在「制作」上，做得好的专辑更容易拿到高分"。
2. **流派偏好**：对 `db.effective_genre_rows` 按流派聚合——≥2 条评价且均分明显偏高（≥4.1 → taste）或偏低（≤3.0 → aversion），confidence = min(0.9, 0.5 + 0.1×评价数)。

### 2.2 证据门禁（≥2）

inferred 偏好必须携带 ≥2 条评价证据（evidence_review_ids），**存储层直接强制**：`db.add_preference_memory` 对 evidence 不足的 inferred 记录 raise（test_t14 / test_g20 钉住）。API 层 `POST /api/preferences` 捕获 ValueError 转 400。

### 2.3 幂等键 origin_key（G20 边界）

- 每条模板偏好有稳定 origin_key（`dim:{dim}:pos|neg`、`genre:{genre}:pos|neg`）。derive 用 **origin_key 做 upsert 键**，不是 statement——用户手动改过措辞的偏好不会再生成模板副本冲突，证据更新落到原记录上。
- 无 origin_key 的旧记录兜底键为 `stmt:{statement}`。

### 2.4 降级与清理

- **证据失效自动 dismissed**：derive 末段扫描全部 active 的 inferred 记录，origin_key 不在本次 supported 集合里 → `update_preference_memory(status="dismissed", dismissed_by="system")`。
- **极性翻转降级**：旧方向不再被当前数据支持（其 origin_key 不在 supported 中）→ 立即 system dismissed，不再等"证据 <2 条"；同维度的新方向（另一个 origin_key）照常生成。
- **用户 dismissed 不复活**：`dismissed_by='user'` 的记录 derive 不触碰、不重置为 active。

### 2.5 写入方与读取方

- 写入触发点：IngestAgent 评价落库后轻量重算、profile_view.collect（refresh=True）、`GET /api/preferences?refresh=true`、RecommendAgent._taste_model。
- 读取方：`active()` / `positive_terms()` / `negative_terms()`；推荐排序的正负偏好特征（pos_terms/neg_terms）来自这里。

## 3. profile_snapshot 版本化与 diff

- **建表**：迁移 V002（profile_snapshot：id / created_at / payload JSON / note）。读写收口在 `albumdb/repositories/profile_snapshots.py`。
- **生成**：`MemoryManager.snapshot()` → `profile_view.collect(kb)`（refresh=True 先重算偏好）产出完整画像 JSON（stats/top_genres/avoid_genres/dimensions/decades/countries/languages/praise_themes/complaint_themes/taste_drift/unseen_genres/memories/summary）→ `save_profile_snapshot` 写表返回 snapshot_id。手动入口 `POST /api/memory/snapshot`。
- **diff**：`snapshot_diff(conn, old_id, new_id)` 只对比两边 payload **实际共有**的键，缺什么不报什么（禁止编造）：
  - top_genres / avoid_genres：genres_added / avoid_genres_added / *_removed；
  - memories：memory_added / memory_removed（按 statement 集合）；
  - stats：avg_stars 与 albums 的 old/new/delta（old 缺失不算）。
  - 缺省对比对象：`GET /api/memory/snapshots/{id}/diff` 不传 against 时取相邻旧快照；最早快照返回结构化 ok=False（HTTP 200），不是 500。

## 4. 语义关系生成器（src/knowledge_base/analysis/relationship_builder.py）

从库内确定性事实规则化生成 music_relationship（解 G19 "表存在但 0 行、无维护入口"）。

### 4.1 三条确定性规则

| 规则 | 来源查询 | relationship_type | confidence |
|---|---|---|---|
| 同艺人 | album_artist 自连接（同 artist_id 的专辑两两配对） | same_artist | 固定 0.9（SAME_ARTIST_CONFIDENCE） |
| 同流派强评分 | album_genre 聚簇 ∩ 强评分专辑（review.rating/rating_scale ≥0.8 或 rating.score_norm ≥0.8，且未被 supersedes 覆盖）两两配对 | same_genre_strong | 流派内强评分占比（证据比例，round 2 位） |
| 推荐共现 | rec_event 按 session_id 聚合，同 session 内被一起推荐的库内专辑对 | co_recommended | min(1.0, 0.2 × 共现 session 数) |

### 4.2 纪律

- **绝不由 LLM 编造**：关系只能来自上述确定性事实；confidence 是按证据数推导的确定性 0-1 值，不随机、不模型生成。
- **幂等**：依赖表上 UNIQUE(source_entity, target_entity, relationship_type) + 先查后插；重复调用 build_relationships 时 created/updated 归零、只 skipped。
- **实体命名**：专辑实体统一 `album:<album_id>`，与库内行一一对应、可追溯。
- 写入复用 `albumdb/repositories/relationships.add_relationship` 的 upsert；单条失败由调用方 try/except 兜底，不影响其他功能。返回 {created, updated, skipped}。

## 5. 会话持久化（conversation_turn + session_state 三钥匙）

仓储：`albumdb/repositories/conversations.py`。

- **conversation_turn**：每轮对话写两条（user + assistant，各带 intent），`add_turn`；恢复时 `recent_turns`（orchestrator 读 limit=24，MemoryManager 默认 12）。内存侧保留最近 12 轮（sess["recent"] 列表上限 24 条消息）。
- **session_state**：键值 JSON 存储。每次 dispatch 结束写三把钥匙（`set_session_state`）：
  1. `last_album` —— 上一张专辑 facts（title/artist/year/rgid/…），支撑指代（"这张打分""它呢"）；
  2. `pending` —— 待确认状态（PendingState 协议，见 AGENT_DESIGN §2.2），支撑候选回选与二次确认跨重启接续；
  3. `confirm_delete` —— 删除确认目标 album_id。
  首次遇到 session 时 `_get_session()` 读回（orchestrator.py:56-66）。回归证据：test_t16 + test_phase8_integration::test_session_state_survives_new_orchestrator。

## 6. 相关文档

- 编排层如何使用这些层：AGENT_DESIGN.md §3
- 偏好在推荐排序中的用法：RECOMMENDATION_ENGINE.md §2/§5
- 记忆相关 API：API.md（/api/preferences、/api/memory/*、/api/relationships）
