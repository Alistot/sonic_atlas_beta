# MIGRATION_REPORT — 迁移报告（增量更新）

## 已执行的迁移

| 时间 | 迁移 | 目标库 | 结果 |
|---|---|---|---|
| 2026-12-22 10:41 | V001 constrain_review_semantics | data/albums.db | ⚠️ 已应用，期间发生级联丢数据事故，已完整恢复（见下） |
| 2026-12-22 10:41 | V002 add_memory_tables | data/albums.db | ✅ profile_snapshot + identity_resolution 创建 |
| 2026-12-22 | 副本演练 | tmp 副本 | 首轮演练有假阴性（裸连接 FK OFF），测试加固后重验通过 |

## 事故记录：V001 级联丢失 review_insight（2026-12-22）

**现象**：主库应用 V001 后 review_insight 从 26 行变 0 行。

**根因链**（三层叠加）：
1. V001 需 DROP TABLE review（重建法），SQLite 在 FK ON 时对 DROP TABLE 执行隐式 `DELETE FROM`，触发 `review_insight.review_id REFERENCES review(id) ON DELETE CASCADE`，子表数据被级联清空。
2. 迁移器使用 `executescript()`——它先隐式 COMMIT 掉显式事务，后续语句跑在自动提交模式，`PRAGMA defer_foreign_keys` 随事务结束失效，防不住级联。
3. 演练测试用裸 sqlite3 连接（FK 默认 OFF），级联未触发 → 副本演练假阴性；首轮回归测试又误用 store.connect 构造"旧库"（connect 已自动应用迁移 → apply_pending 空转），测试假阴性两次。

**恢复**：从迁移前 3 分钟的备份 `db-backup-20261222-104048.db` 回填 26 行 review_insight，逐行比对完全一致，PRAGMA foreign_key_check / integrity_check 均 ok。**用户数据零净损失。**

**修复**（全部有回归测试钉住，tests/test_migrations.py）：
1. 迁移器改为语句级拆分执行（弃用 executescript），真原子事务，失败可整体回滚。
2. 迁移期间 `PRAGMA foreign_keys=OFF`（在事务外设置才生效），完成后 `foreign_key_check` 强制校验引用完整性。
3. pre/post 校验新增行数快照对比 + 视图 v_review 复原校验。
4. 演练与回归测试一律用"裸连接 + FK ON + 旧 schema"精确复现主库路径。

**教训**：
- 任何"重建表"迁移必须显式管理外键动作；defer 不等于禁用。
- 演练环境必须与生产环境的连接配置逐项一致（FK、WAL、isolation），否则演练无效。
- 测试不得通过会被测系统自身初始化的路径构造前置状态。

## 回滚方案（当前迁移状态）

- 迁移前备份：`data/backups/db-backup-20261222-104048.db`、`phase0-audit-*.db`、`pre-3.0-20261222.db`
- 回滚步骤：关闭应用 → `cp db-backup-20261222-104048.db data/albums.db` → 删除 `schema_meta` 中 key=`applied_migrations` 行 → 重启（connect 会重新按旧 schema 建表并再次应用迁移，如需彻底回到旧 schema 请勿删除该行而是直接使用备份文件）
- 数据资产核对表：见 DATA_MIGRATION_PLAN §4，迁移后逐表核对通过（review_insight 以恢复后为准 26 行）
