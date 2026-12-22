# DATABASE — 数据库指南（albumdb）

> 对应 3.0 重构（提交 4a3af33 后）。schema 由 `albumdb/schema.sql` 唯一定义，版本化迁移在 `albumdb/migrations/`。当前 `applied_migrations = ["V001", "V002", "V003", "V004"]`。

## 1. 概览

单文件 SQLite 数据库 `data/albums.db`（WAL 模式），全部 SQL 收口在 `albumdb/repositories/`，对外经 `albumdb/store.py` 门面暴露函数（agent 不接触 SQL）。迁移由 `albumdb/migrations/runner.py` 管理，`connect()` 启动时自动应用未执行迁移。

## 2. Schema 域分组（30+ 张表）

按用途分组（与 schema.sql 的分区注释一致）：

### 2.1 音乐目录（事实层）

| 表 | 内容 |
|---|---|
| `album` | 专辑主实体。`mb_rg_id`（release-group，唯一索引）可空——允许先记后补；`title_norm`、`primary_type/secondary_types`、`first_release_date + date_precision`（保留原始精度 0=日/1=月/2=年/3=未知）、国家三字段（`primary_country + country_source + artist_country`，来源必记）、`primary_language`（取不到即 `unknown`）、`status`（confirmed/draft）、`origin`（musicbrainz/resolver/manual）、`metadata_completeness` 0-100 |
| `artist` | 艺人（`mb_artist_id` 唯一、`name_norm` 索引） |
| `album_artist` | 专辑-艺人多对多（`role`: main/featured/composer） |
| `genre` / `genre_alias` | 归一后的规范流派 + 别名映射（同义归一） |
| `album_genre` | 专辑-流派关联（`source`: mb/user/agent、`vote_count` 权重、`is_primary`） |
| `edition` | 版本（release）：厂牌、编号、载体、条码、国家集合 |
| `track` | 曲目（disc/position/title，`source + external_id` 可溯源） |
| `album_external_id` | 外部 ID 映射：内部 `album.id` 是唯一身份，MB/iTunes/Discogs/Spotify ID 都只是它的一条外部映射（`(source, external_id)` 唯一索引） |
| `album_alias` | 标题别名（译名/缩写/原文），`alias_norm` 索引，Resolver 先查它 |

### 2.2 评价（判断层）

| 表 | 内容 |
|---|---|
| `review` | 评价主表，append-only 版本链（见 §5）。`rating` 0-5 + `rating_scale` 成对；`sentiment` -1..1；`mood_tags/scene_tags` JSON；`would_relisten` 0/1/NULL；`highlight_quote/complaint_quote`；`parse_confidence + extracted_by`；`UNIQUE(album_id, body, created_at)` 防同句同日重复入库 |
| `review_insight` | 维度级信号：`dim`（production/lyrics/vocals/energy/coherence/originality/songwriting）+ `polarity` -2..2（CHECK 约束）+ 原话 `quote`，`UNIQUE(review_id, dim)` |
| `review_fts` | FTS5 trigram 全文索引（中文可检索，BM25） |
| `tag` / `album_tag` | 自由标签 |
| `track_review` | 曲目级评价（挂 `album_id`，`track_id` 可空，删曲目置 NULL 不删评价） |

### 2.3 评分（外部目录评分）

| 表 | 内容 |
|---|---|
| `rating` | 多源评分（`source`: mb/user）：`score + scale_max` 成对存，`score_norm` 0..1 是跨源聚合唯一依据；`votes_count < 20` 记 `confidence=low`；`UNIQUE(album_id, source)` |

### 2.4 偏好与画像

| 表 | 内容 |
|---|---|
| `preference_memory` | 长期偏好（详见 §6）：`kind` taste/aversion/exploration、`basis` explicit/inferred、`evidence_review_ids` JSON、`status` active/dismissed、`origin_key`/`dismissed_by`（V004） |
| `preference_profile` | 偏好快照（由 preference_analyzer 重算，供推荐 plan 读） |
| `profile_snapshot` | 画像版本化历史（V002 新增）：`payload` JSON + `note`，支持"口味怎么变了"回看与 diff |

### 2.5 关系与研究

| 表 | 内容 |
|---|---|
| `music_relationship` | 实体关系：`source_entity/target_entity/relationship_type`（member_of/influenced_by/scene_peer/produced_by…）+ `source/source_url/confidence`，`UNIQUE` 三元组 |
| `album_research` | 资料缓存：`entity_key`（fold(artist)|norm_title）、`kind` identity/tracklist/review/background、逐条 `source/source_url/retrieved_at/confidence`，可追溯 |
| `identity_resolution` | 识别留痕（V002 新增）：一次 resolve 的顶层结果（`status` 四状态、`confidence`、`canonical_entity/candidates/evidence/source_ids` JSON）落盘，事后可审计 |

### 2.6 推荐与行为（行为层）

| 表 | 内容 |
|---|---|
| `rec_event` | 推荐事件明细（推荐次数**不落 album 表**）：`album_id` 可空（库外候选靠 `mb_rg_id` 标识）、`trigger`、`rank/score/score_breakdown/reason_text`、`user_action` shown/accepted/rejected/ignored、`feedback_note` |
| `album_stats` | 物化统计：随时可由 rec_event 重建，**不是唯一真相**；含 `ignore_streak`（忽略≠厌恶） |

### 2.7 对话与系统

| 表 | 内容 |
|---|---|
| `conversation_turn` | 对话轮次落盘（session_id + role + intent），重启后回灌最近对话 |
| `session_state` | 会话状态（`last_album` / `pending` / `confirm_delete`），进程重启接续上下文 |
| `task_trace` | 任务执行轨迹（V003 新增，见 §4）：`task_id` 唯一、`agent/intent/status`、`steps/evidence` JSON、`llm_calls/provider_calls/total_duration_ms`、`error_summary` |
| `schema_meta` | 元数据：`version` + `applied_migrations`（JSON 数组，append-only，迁移器真读） |
| `mb_cache` | MusicBrainz 响应缓存（默认 TTL 7 天） |
| `ingest_log` | 摄入审计日志（kind/status/detail/latency_ms） |
| `review_vec` | 向量索引预留（配置了 embedding 端点才写入，默认走 FTS5 BM25） |

另有视图 `v_review`（评价 + 专辑事实 + 流派 + MB 分 + 维度的便捷联查）与 `review_fts_*` 影子表。

## 3. 三层设计

schema.sql 的核心纪律：**事实层 / 判断层 / 行为层三层分表，互不覆盖**。

1. **事实层**：专辑/艺人/版本/曲目/流派/外部 ID——客观目录事实，来自 provider 或用户手动建档，带来源与精度。
2. **判断层**：review/review_insight/rating——用户的评价与外部评分，只追加不覆盖。
3. **行为层**：rec_event/album_stats/conversation_turn/ingest_log——系统与用户的交互记录，明细可重建物化（album_stats）。

配套纪律：评分一律 `score + scale_max` 成对存（MB 单一源也不裸存分数）；推荐次数不进 album 表；EP/Live/Compilation 不设类型白名单只记录类型。

## 4. 评分语义

- **用户星级**：`review.rating` 5 星制、0.1 步长（round-half-up，有真实事故回归测试钉住）、夹在 0–5；10 分制 ÷2 后对齐。V001 起 `CHECK (rating IS NULL OR (rating >= 0 AND rating <= 5))`。
- **成对存储**：`rating` 表永远 `score + scale_max + score_norm` 三个一起写；`score_norm = score/scale_max` 是跨源聚合的唯一依据。
- **维度极性**：`review_insight.polarity` 取值 -2..2，V001 起 CHECK 约束；`review.sentiment` -1..1，同样 CHECK。
- 迁移前这些约束只靠约定（审计 G31），V001 以"重建表法"下放到数据库层强制。

## 5. 评价 append-only 版本链

- **改口**：`amend_review` 不 UPDATE 旧行，而是插入新行并令 `supersedes_id` 指向旧链尾；查询取"不被任何行引用的那条"（链尾）为生效评价（`_effective_review_sql` 公共片段统一该语义）。
- **删除**：删除前把该条评价及维度信号写 JSON 备份到 `data/deleted/review-<id>-<时间>.json`，然后：
  - 删链尾 → 上一条历史版本自动变回生效；
  - 删中段 → 直接后继缝合到它的前驱（后续版本不丢）；
  - 删唯一评价 → 专辑保留、回到"未评"。
- **删专辑**：先整包 JSON 备份（`data/deleted/album-<id>-<时间>.json`），`store.restore_album` 可还原；服务端要求显式 `confirm=true` 二次确认。
- 同一句原话同一天 `UNIQUE(album_id, body, created_at)` 幂等。

## 6. 偏好记忆 origin_key / dismissed_by（V004）

- `origin_key`：derive 的幂等键。V004 前用户修改 statement 后，下次 derive 按模板会**再生一条副本**（UNIQUE(user_id, kind, statement) 拦不住模板重算）；V004 把幂等键改为来源模板（历史行回填 `'stmt:' || statement`），改文案不再产生副本。
- `dismissed_by`：区分"用户手动 dismissed"与"系统因证据失效自动降级"。用户的 dismiss 意志在 derive 幂等重算时**不会被复活**；极性翻转（用户改口否定旧偏好）会降级旧偏好而不是留 active 陈旧证据。
- 证据门禁保留：`basis=inferred` 证据 `<2` 条在存储层（`add_preference_memory`）直接 raise。

## 7. 迁移体系

### 7.1 机制

- `schema_meta.applied_migrations`（JSON 数组，append-only）**真读**——每次 `connect(init=True)` 时 runner 按序执行未应用迁移，已应用跳过（幂等）。
- 每个迁移 = 一个带编号 SQL 文件 + runner 注册项（pre_check/post_check）。
- 执行细节（`_apply_one`）：
  - 语句级拆分执行（**弃用 executescript**——它会隐式 COMMIT 掉显式事务，是 V001 级联事故根因之一）；
  - 真原子事务（BEGIN IMMEDIATE / 失败整体回滚）；
  - 迁移期间 `PRAGMA foreign_keys=OFF`（事务外设置才生效），完成后 `foreign_key_check` 强制校验引用完整性；
  - pre_check 发现越界/脏数据即拒绝执行（不静默改数据）；post_check 校验行数快照、CHECK 约束存在、视图复原。
- 失败快速失败：迁移抛错 → `connect()` 抛 RuntimeError，应用不带着未迁移 schema 启动。核对场景用 `connect(init=False)` 跳过。

### 7.2 V001–V004 各做什么

| 版本 | 名称 | 内容 |
|---|---|---|
| V001 | constrain_review_semantics | 12 步重建表法给 `review.rating`（0-5）、`review.sentiment`（-1..1）、`review_insight.polarity`（-2..2）补 CHECK；行原样搬运，前后行数快照必须一致；期间先摘除再复原视图 v_review |
| V002 | add_memory_tables | 纯新增：`profile_snapshot`（画像版本化）+ `identity_resolution`（识别留痕） |
| V003 | add_task_trace | 纯新增：`task_trace`（任务执行轨迹落库） |
| V004 | preference_origin_key | 纯加列：`preference_memory.origin_key` / `dismissed_by`，历史行回填 `origin_key='stmt:'\|\|statement` |

### 7.3 如何新增 V005

1. **写 SQL**：新建 `albumdb/migrations/V005_<name>.sql`。纯新增表/加列优先；重建表必须参考 V001 的"摘视图 → 重建 → 搬行 → 复原视图"套路。
2. **runner 注册**：在 `albumdb/migrations/runner.py` 的 `MIGRATIONS` 列表追加 `{"version": "V005", "name": ..., "sql_file": ..., "pre_check": ..., "post_check": ...}`。有数据改写风险必须写 pre_check（发现脏数据拒绝执行）；post_check 至少校验结构生效。
3. **副本演练**：`cp data/albums.db /tmp/rehearsal.db`，用**裸连接 + FK ON**（与生产连接配置逐项一致）跑 `runner.apply_pending`，核对行数与 `foreign_key_check`。不得用 `store.connect()` 构造"旧库"——它会自动应用迁移导致演练空转（V001 事故的假阴性教训）。
4. **备份**：`python scripts/backup_db.py`（checkpoint → 冷备 → integrity 校验 → 行数核对表）。
5. **上线**：直接启动应用，`connect()` 自动应用；`tests/test_migrations.py` 模式补回归测试。

### 7.4 铁律

1. 永不删除原库；所有迁移先在副本演练。
2. 用户评价、版本链、偏好记忆、行为记录只读不改语义。
3. 失败即停：任何步骤抛错 → 整体回滚 → 保留现场报告。

## 8. 备份与恢复

### 8.1 备份（脚本）

```bash
./.venv/bin/python scripts/backup_db.py
# → checkpoint WAL(TRUNCATE) → 冷备到 data/backups/db-backup-<stamp>.db
# → integrity_check + 18 张基线表行数核对表；任何校验不过即非 0 退出
```

删除类操作的 JSON 备份在 `data/deleted/`（album/review 各自独立文件，可 `store.restore_album` 还原专辑）。

### 8.2 手动恢复

```bash
# 1. 关闭应用
pkill -f "src[.]server"
# 2. 覆盖主库（备份已含 checkpoint，无需处理 -wal）
cp data/backups/db-backup-<stamp>.db data/albums.db
# 3. 重启（connect 会读 applied_migrations，已应用的迁移不会重复执行）
./run.sh
```

若要**连迁移状态一起回滚**（回到某迁移应用之前）：用迁移前的备份文件覆盖后，删除 `schema_meta` 中 `key='applied_migrations'` 行（或从 JSON 数组中移除对应版本）再重启——但注意重启后 runner 会重新应用这些迁移；如需彻底回到旧 schema，直接使用备份文件且**不要**删除该行。

## 9. 连接管理

- **线程本地 + `check_same_thread=False`**：`repositories/connection.py::connect()` 每线程持有连接（有测试钉住该语义）。
- **PRAGMA**：`journal_mode=WAL`、`foreign_keys=ON`。迁移期间临时 OFF（事务外设置），完成即恢复并 `foreign_key_check`。
- **路径解析**：`ALBUMDB_PATH` 环境变量 > 项目 config（读 .env，相对路径按项目根解析）> `~/.albumdb/albums.db`——裸调 `store.connect()` 不会再静默连到另一个空库。
- **FTS 自愈**：`ensure_fts_index` 启动时检查 review_fts 与 review 的一致性（缺行/孤儿），不一致自动重建。
- **checkpoint 时机**：WAL 平时持续累积，`scripts/backup_db.py` 在备份前执行 `PRAGMA wal_checkpoint(TRUNCATE)` 保证复制的是完整一致状态；这是目前唯一的例行 checkpoint 点。
- **事务边界**：写入函数内部经 `_commit_if_standalone`——独立调用立即提交，处于 `unit_of_work(conn)` 内则延迟到最外层提交（嵌套用 SAVEPOINT）。
