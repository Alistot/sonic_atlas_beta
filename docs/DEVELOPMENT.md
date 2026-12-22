# DEVELOPMENT — 开发指南

## 1. 环境搭建

### 1.1 启动：run.sh（自动挑选/创建解释器）

```bash
./run.sh          # 默认 8765 端口，绑定 127.0.0.1
./run.sh 9000     # 指定端口
```

run.sh 的解释器挑选逻辑（按序探测，`has_deps` 检查 fastapi/uvicorn/pydantic/openpyxl 四个关键包）：

1. 项目内 `.venv/bin/python`（最可复现）；
2. 当前激活的 VIRTUAL_ENV / CONDA_PREFIX；
3. 常见 conda 环境名（music_agent / sonic-atlas / agent）与其余 `~/opt/miniconda3/envs/*`、`/opt/anaconda3/envs/*`；
4. 系统 python3。

全部不可用时自动 `python3 -m venv .venv && pip install -r requirements.txt`。启动前用 `lsof -tiTCP:<port> -sTCP:LISTEN` 检查端口占用（只认 LISTEN，避免浏览器长连接被误判为占用），占用时直接给出 kill/换端口提示。

用错解释器（缺依赖）时 `src/server.py` 顶部会打印可直接执行的修复命令而非裸 traceback。

### 1.2 LLM 与外部服务（全部可选，缺了自动降级）

`.env`（src/config.py 极简解析，已存在的环境变量优先）：

| 变量 | 默认 | 说明 |
|---|---|---|
| LLM_API_KEY | 空 | 缺省 → 全链路离线规则模式 |
| LLM_BASE_URL | https://api.deepseek.com/v1 | OpenAI 兼容端点 |
| LLM_MODEL | deepseek-chat | |
| LLM_THINK | 0 | 推理型模型的 thinking 开关（默认关） |
| TAVILY_API_KEY / DISCOGS_TOKEN / SPOTIFY_CLIENT_ID+SECRET | 空 | 背景抓取 / 可选音乐目录 |
| ALBUMDB_PATH | data/albums.db | 相对路径按项目根解析 |
| LOG_LEVEL | INFO | |

启动时 LLM probe 失败会明确提示"已配置但不可用 → 离线规则模式"，本体不受影响。

## 2. 测试

```bash
./.venv/bin/python -m pytest tests -q --basetemp=.pytest_tmp -p no:cacheprovider
```

**为什么必须带 `--basetemp` 和 `-p no:cacheprovider`**（本项目历史踩坑口径）：

- `--basetemp`：pytest 默认在**项目目录**下建临时库跑测试，本机沙箱偶尔会把 SQLite WAL 写入判成 `disk I/O error`（FEATURES.md/ARCHITECTURE.md 记录的既有故障模式）；把 basetemp 指出项目目录规避。早期口径用 `--basetemp=/tmp/albumpt`，后来统一为项目内 `.pytest_tmp`（沙箱/系统临时目录权限受限的环境用 `/tmp` 更稳，二选一，关键是别落在默认位置）。
- `-p no:cacheprovider`：禁用 pytest 缓存目录（.pytest_cache）写入，避免同类沙箱写权限问题污染结果。

测试纪律：**全部离线确定性**——FakeProvider / SpyLLM 替身、零真实 API 依赖（tests/conftest.py 提供 fake_catalog fixture 与 isolated_deleted_dir，删除类备份落到各用例 tmp_path 不污染 data/deleted）。当前基线 333 条全绿（重构前 226 条语义全部保留，新增 107 条含回归钉子）。

## 3. 基准集运行（专辑识别）

```bash
./.venv/bin/python -m src.music.benchmark            # 离线：固定目录事实（_CatalogProvider），秒级
./.venv/bin/python -m src.music.benchmark --live     # 在线：真实 MusicBrainz/iTunes，慢
```

- 数据：项目根 `album_benchmark.json`（cases 数组；每条含 input/expect/catalog，`live: true` 的用例只在 --live 模式跑）。
- **离线 vs --live 的区别**：离线用例把 catalog 里的固定事实包装成假 Provider，验证 resolver 的解析/打分/状态判定逻辑，可进 CI；--live 用临时库（`tempfile.mkdtemp` 建 KnowledgeBase），避免基准跑分写进用户数据，并对外部目录限流做一次 1.3s 重试。
- 失败退出码非 0；`--json` 输出结构化结果，`--path` 指定其他基准文件。

## 4. 数据库操作

### 4.1 备份

```bash
./.venv/bin/python scripts/backup_db.py [--source data/albums.db]
```

流程：WAL checkpoint(TRUNCATE) → 冷备到 `data/backups/db-backup-{stamp}.db` → 打开备份跑 `PRAGMA integrity_check` → 输出 18 张用户资产表的行数核对表（album/review/review_insight/preference_memory/rec_event/…）。任何校验不过即失败退出，不静默。

### 4.2 迁移机制（自动应用）

- 迁移器：`albumdb/migrations/runner.py`。版本记录在 schema_meta 表 key=`applied_migrations`（JSON 数组，append-only）——版本号从此**真实被读取**（修复旧 version=5 只写不读的 G28）。
- **自动应用**：连接建立时 `albumdb/repositories/connection.py` 调 `runner.apply_pending(conn)`，无需手工执行；幂等，已应用版本跳过。
- 单迁移 = 真原子事务（BEGIN IMMEDIATE + 逐语句执行，不用 executescript——它会隐式 COMMIT 破坏原子性）+ 前置校验（pre_check，如 V001 拒绝在越界脏数据上补 CHECK）+ 后置校验（post_check，行数不丢/约束生效/视图复原）+ 迁移期间 `PRAGMA foreign_keys=OFF`（防 DROP 重建触发 ON DELETE CASCADE 级联清空子表——2026-12-22 主库事故根因），完成后 `foreign_key_check` 复验。失败整体回滚抛 MigrationError。

### 4.3 新增迁移的步骤

1. 在 `albumdb/migrations/` 新建 `V00N_<name>.sql`（纯 SQL 语句序列）；
2. 在 `runner.py` 的 `MIGRATIONS` 列表追加条目：version / name / sql_file，并按需写 pre_check / post_check（后置校验必须能证明迁移生效且用户数据未丢）；
3. 重启服务或跑测试（连接建立时自动应用）；先备份（§4.1）再动真库；
4. 在 `tests/test_migrations.py` 补迁移测试（裸连接 + FK ON 验证，防 apply_pending 空转的假阴性）。

已有迁移：V001（review 语义 CHECK 约束）、V002（profile_snapshot/identity_resolution 记忆表）、V003（task_trace）、V004（preference_memory 的 origin_key/dismissed_by 列）。

## 5. 代码结构约定（分层规则）

```
web/            前端（原生 JS，无构建）
src/server.py   接入层（FastAPI）
src/orchestrator.py   编排层
src/agent/      agent 层
src/music/      领域层（resolver/providers/research/recommendation）
src/knowledge_base/  知识库（抽取/分析/检索/仓储门面）
albumdb/        数据层（store 收口全部 SQL；repositories/；migrations/；schema.sql 唯一建表来源）
src/infrastructure/  外部服务适配（providers/editorial 等）
```

硬规则（验收标准 #6/#7/#8 与 test_t17/test_phase6 断言）：

1. **agent 不写 SQL**：全部经 albumdb（store / repositories）收口。
2. **domain 不 import agent**：依赖方向只允许 domain ← agent。历史教训：music.research 曾反向 lazy import agent.external（G5 逻辑环），现已下沉 src/infrastructure/providers/editorial，research.py 经 editorial_fn 参数注入。
3. **ranker/verifier/candidates 是纯/半纯模块**：ranker 不查库不调 LLM 不 import agent；candidates 只读本地库；verifier 只经 resolver 出网。
4. **prompt 全部集中** `src/knowledge_base/extraction/prompts.py`（调参与审阅只看一处）。
5. **新端点走 services 化方向**：审计 G1 遗留约 10 个端点内嵌业务逻辑（albums/{id} 聚合、preferences 校验、profile/generate 降级等）；新增端点应把业务逻辑下沉 services 层，保持处理器薄，不要再往函数体里堆。
6. 迁移期间禁 executescript（见 §4.2）；schema 变更必须走迁移文件，不直接改 schema.sql 的既有表。

## 6. 调试

| 手段 | 位置/命令 |
|---|---|
| 日志 | `data/logs/sonic_atlas.log`（RotatingFileHandler 5MB×3，`albumdb/logging_setup.py`；幂等，写盘失败仅 stderr）。stderr 同步输出；LLM 连通性启动时打印 |
| 任务轨迹 | `GET /api/tasks?session_id=...` 与 `GET /api/tasks/{task_id}/trace`（trace 落库，重启可查） |
| 健康检查 | `GET /api/health`：LLM 描述、external provider 状态、各表行数（counts）、FTS 状态、日志文件路径、工具清单 |
| 会话状态 | `session_state` 表三钥匙（last_album/pending/confirm_delete）+ conversation_turn 最近轮 |
| 识别留痕 | identity_resolution 表（G16：候选/来源/置信度落盘，事后可审计） |

## 7. git 纪律

- **每 Phase 全绿提交**：一个重构 Phase 的完成标准是全量测试通过 + 基准集离线全过，然后才提交；不带绿提交半成品。
- 迁移与删除类改动前先备份（scripts/backup_db.py）；`data/deleted/` 的 JSON 备份是删除操作的还原依据。
- 不改写用户资产表的历史数据（append-only 纪律：评价走 supersedes 链，不 UPDATE 原地改）。
