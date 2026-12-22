# DATA_MIGRATION_PLAN — 数据迁移计划（Phase 0）

## 1. 现状盘点（实测）

- 库文件：`data/albums.db`（2.4MB）+ `albums.db-wal`（4.1MB，**未 checkpoint**）+ `albums.db-shm`
- schema 版本：`schema_meta.version = 5`（**只写不读，无迁移机制**）
- 用户数据量：album 8 / review 13（含 supersedes 版本链）/ review_insight 26 / preference_memory 6 / conversation_turn 10 / rec_event 225 / ingest_log 294 / mb_cache 196 / album_research 3 / edition 23 / genre 50 / artist 14
- 已有备份：`data/backups/pre-3.0-20261222.db`、`data/backup-before-cleanup.db`、本轮新增 `data/backups/phase0-audit-*.db`（integrity_check=ok）
- 运行时数据目录：`data/deleted/`（96 个删除 JSON 备份，无 TTL）、`data/exports/`、`data/logs/`

## 2. 铁律（全程有效）

1. **永不删除原库**；所有迁移先在副本上演练。
2. 迁移前：checkpoint WAL → 冷备 → 验证（可打开 + 行数一致 + integrity_check）。
3. 用户评价（review/review_insight/review_fts）、版本链（supersedes_id）、偏好记忆（preference_memory 含证据）、行为记录（rec_event/ingest_log）**只读不改语义**。
4. 每次迁移 = 一个带编号的 SQL 文件 + Python 执行器 + 回滚说明；执行后行数核对表必须输出并比对。
5. 失败即停：迁移器任何步骤抛错 → 整体回滚事务 → 保留现场报告。

## 3. 迁移设计

### 3.1 迁移器（Phase 1 落地）

- 新增 `albumdb/migrations/`（或 infrastructure/database/migrations/）：`V001_xxx.sql ...` + `runner.py`。
- `schema_meta` 增加行 `applied_migrations`（JSON 数组，append-only）；版本号读取逻辑首次真正生效。
- `connect()` 启动时：读版本 → 按序执行未应用的迁移（单事务包裹每条）→ 记录。

### 3.2 V001：一致性约束（无数据改写）

- 为 `review.rating`（CHECK 0<=rating<=5）、`review_insight.polarity`（CHECK -2..2）、`review.sentiment`（CHECK -1..1）下放 CHECK。
- SQLite 改 CHECK 需 12 步重建表法（rename→create new with CHECK→copy→drop→rename）——**先在副本演练**。
- 迁移前先扫描违规行：预期为 0（当前极值 rating 3.0–4.5 / polarity 1..2），若非 0 先出报告再人工裁决。

### 3.3 V002：记忆/画像补表（新增不改旧）

- `profile_snapshot`（id, created_at, payload JSON）——画像快照历史版本化，解 G19。
- `identity_resolution`（task 引用、entity_type、status、confidence、evidence JSON、source_ids JSON、created_at）——解 G16 识别结果不落盘。
- `research` 表清理策略字段（不删旧数据，加 TTL 判断逻辑于读取侧）。

### 3.4 事务边界重构（伴随 Phase 2 代码拆分，无 schema 变更）

- Unit of Work：`upsert_local_album` 内 link_external_id/save_tracks 合并进单事务（解半成品风险）。
- 连接管理：显式连接工厂 + 每线程单连接维持（保留 test_t17 语义）。

## 4. 行数核对表（迁移验收基线）

| 表 | 迁移前基线（2026-12-22） | 允许变化 |
|---|---|---|
| album | 8 | 只增不减 |
| review | 13 | 只增不减（版本链行） |
| review_insight | 26 | 只增不减 |
| preference_memory | 6 | 只增不减（status 可变） |
| rec_event | 225 | 只增不减 |
| ingest_log | 294 | 只增不减 |
| conversation_turn | 10 | 只增不减 |
| rating / edition / genre / album_genre / album_artist | 8 / 23 / 50 / 30 / 8 | 不减 |
| mb_cache / album_research | 196 / 3 | 缓存类可过期但不手工清 |

## 5. 回滚方案

- 每次迁移前备份命名：`data/backups/pre-V{NNN}-{stamp}.db`。
- 回滚 = 关闭应用 → 恢复备份文件（cp 覆盖）→ 删除 schema_meta 中 applied_migrations 对应记录 → 重启。
- git 中不追踪 .db；备份留存磁盘（当前阶段手工管理，TTL 策略待 Phase 8 定）。
