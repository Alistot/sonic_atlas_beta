# Sonic Atlas

单机单用户的 AI 音乐档案 + 对话智能系统：你随口说听后感，它把你的评价结构化成可检索、可统计的资产；你可以聊专辑、聊艺人、查自己的库、要推荐、改口或删除。所有状态存在本机 SQLite（`data/albums.db`），LLM 不可用时全链路降级为离线规则，不崩、不编造。

> 架构与数据设计见 `ARCHITECTURE.md` / `DATABASE.md`（对应 3.0 重构，提交 4a3af33 后）；重构过程审计见 `docs/audit/`。

## 核心功能

| 功能 | 说明 |
|---|---|
| 对话 | 闲聊自述、聊专辑（话题式 + 资料卡）、专辑对比、聊艺人、查库（清点/条件/全文 BM25）；意图路由规则优先 + LLM 纠偏（7 意图），安全路径模型不可覆盖 |
| 录入 | 「听了《X》，4.5 星……」→ Resolver 四状态识别（matched/partial_match/multiple_matches/not_found），歧义必须确认，低置信度绝不自动写库；支持手动建档 |
| 更正与删除 | 改分/改信号/撤销走 append-only 版本链（`supersedes_id`），历史永不覆盖；删除需二次确认、先落 JSON 备份、可还原 |
| 推荐 | 三阶段（口味建模 → 模型提名 → 逐张目录核实三态校验）+ 7 项加权排序（纯函数 ranker）+ `rec_event` 反馈闭环；无上下文时停下来问种子，不拿最高分凑数 |
| 口味画像 | 「我的口味画像」面板：统计/流派/维度/年代/主题/漂移，模型基于同一份 JSON 写自然语言综述，离线退回规则综述 |
| 记忆 | 六层记忆门面（working/session/episodic/semantic/preferences/snapshot）；偏好记忆证据化（inferred 必须 ≥2 条评价证据），`profile_snapshot` 版本化可回看 |
| 研究 | 资料卡带来源/URL/抓取时间（Pitchfork 直连 → RYM 经 Tavily）；取不到就明说，不编分数不编引语 |
| 关系 | 实体关系（影响/成员/相似…）存 `music_relationship`，规则化生成 + `/api/relationships` 读写 |
| 其他 | 会话重启接续（session_state 落盘）、三表 Excel 导出、执行轨迹落库可查（task_trace） |

## 快速开始

```bash
cd /Users/xiyancui/WorkBuddy/agent
./run.sh                # 自动挑装了依赖的解释器；没有就建 .venv 装上；默认 8765 端口
./run.sh 9000           # 换端口
```

打开 http://127.0.0.1:8765 。手动方式：

```bash
python3 -m pip install -r requirements.txt
python3 -m src.server 8765
```

## 环境变量

全部可选，写在 `.env`（模板见 `.env.example`）；缺 key 不影响启动，自动降级离线规则。

| 变量 | 作用 | 不配的结果 |
|---|---|---|
| `LLM_API_KEY` | OpenAI 兼容端点密钥 | 离线规则模式（录入/查库/更正/删除/导出完整可用；聊专辑/推荐质量下降） |
| `LLM_BASE_URL` | 端点地址（默认 `https://api.deepseek.com/v1`） | 默认值 |
| `LLM_MODEL` | 模型名（默认 `deepseek-chat`） | 默认值 |
| `TAVILY_API_KEY` | RYM 定位与背景资料检索 | 聊库外专辑只取 Pitchfork；取不到就不提乐评 |
| `ALBUMDB_PATH` | 数据库文件路径 | 默认 `data/albums.db` |
| `MB_USER_AGENT` | MusicBrainz 请求标识（官方要求真实联系方式） | 默认占位值 |
| `LLM_THINK` | 推理链开关（默认关；推理型模型开推理会显著变慢且可能空返回） | 关 |
| `DISCOGS_TOKEN` / `SPOTIFY_CLIENT_ID` + `SPOTIFY_CLIENT_SECRET` | 追加识别来源 | 仅用 MusicBrainz + iTunes（免密钥即可工作） |

健康检查：`curl -s http://127.0.0.1:8765/api/health` 可看 LLM 状态、provider 状态与库计数。401 排错见下文「key 与端点必须配套」。

## 测试与基准

```bash
./.venv/bin/python -m pytest tests -q --basetemp=.pytest_tmp   # 340+ 条，CI 完全离线（FakeProvider/SpyLLM 替身）
./.venv/bin/python -m src.music.benchmark                      # 专辑识别基准集，离线 20/20（--live 走真实目录）
```

`--basetemp` 指向本地目录（项目已配 `.pytest_tmp`）：项目目录下建临时库时，沙箱偶尔会把 WAL 写入判成 `disk I/O error`，指定 basetemp 可避开。

## 常用命令

```bash
./.venv/bin/python scripts/backup_db.py       # 备份：WAL checkpoint → 冷备 → integrity 校验 → 行数核对表
./.venv/bin/python -m albumdb --help          # 数据库 CLI（8 个命令，支持 --json）
./.venv/bin/python -m src.music.benchmark     # 识别基准集
```

数据库 schema、版本链、迁移与备份细节见 `DATABASE.md`。

## 目录结构

```text
src/
  server.py              FastAPI 路由 + SSE
  orchestrator.py        编排层：AgentTask、分派、pending 状态机、trace 落盘
  core/schemas.py        Pydantic 任务 schema（routed/pending/seed）
  agent/                 base.py 统一接口 + router + 4 个业务 agent + gates/compose
  music/                 resolver 四状态识别、providers、research 资料卡、
                         recommendation/（candidates/verifier/ranker 推荐引擎）、benchmark
  knowledge_base/        抽取、偏好记忆、检索（BM25/RAG）、画像、六层记忆门面
  infrastructure/providers/editorial.py   Pitchfork/RYM 乐评抓取
  export/                Excel 导出
albumdb/                 数据底座：schema.sql、store 门面、repositories/、
                         migrations/（V001-V004）、uow.py、mb.py、cli.py
web/                     index.html + js/（api/main/chat/library/profile）+ styles/
tests/                   39 个测试模块（全部离线）
scripts/backup_db.py     备份脚本
album_benchmark.json     识别基准集 20 例
data/albums.db           数据库（backups/ 备份、deleted/ 删除备份、exports/ 导出）
```

分层与依赖规则见 `ARCHITECTURE.md`。

## 文档索引

| 文档 | 内容 |
|---|---|
| `ARCHITECTURE.md` | 3.0 架构总图、目录结构、职责矩阵、依赖规则、设计决策 |
| `DATABASE.md` | schema 域分组、评分语义、版本链、迁移体系、备份恢复、连接管理 |
| `FEATURES.md` | 功能说明书（触发方式/系统行为/边界；2.2 时点，功能语义仍准确） |
| `docs/audit/` | Phase 0 审计（CURRENT_ARCHITECTURE / GAP_ANALYSIS / MODULE_DEPENDENCY_MAP / DATA_MIGRATION_PLAN）、MIGRATION_REPORT、ACCEPTANCE_CHECKLIST、REFACTOR_ROADMAP |
| `docs/Sonic_Atlas_软件架构说明书_v1.md` | 2.x 时代旧版说明书（正文多处过时，以 audit 文档与本目录新文档为准） |

## 启动排错

| 现象 | 原因 | 处理 |
|---|---|---|
| `ModuleNotFoundError: No module named 'fastapi'` | 当前 shell 的 `python3` 不是装了依赖的解释器 | 用 `./run.sh`，它会自己挑对解释器 |
| `[Errno 48] address already in use` | 上次的服务占着端口 | `pkill -f "src[.]server"` 或 `./run.sh 8766` |
| 启动日志「认证失败（HTTP 401）」 | key 与端点不配套（最常见），不是 key 过期 | 见下节 |
| 测试报 `disk I/O error` | 临时目录 WAL 写入受限 | 测试已带 `--basetemp=.pytest_tmp` |

### key 与端点必须配套

| key 前缀 | 对应端点 |
|---|---|
| `sk-or-...` | `https://openrouter.ai/api/v1` |
| `sk-proj-...` | `https://api.openai.com/v1` |
| `sk-...`（DeepSeek 官方） | `https://api.deepseek.com/v1` |

程序内置自愈：401 时若检测到 key 前缀指向另一家，会换正确端点重试一次，`/api/health` 的 `llm.note` 会写明。`/api/health` 的 `llm` 字段是可信的：`configured=false` 是没配，`provider=offline + reason=...` 是配了但用不了，`note` 非空是端点被自动纠正过。

## 数据纪律（不能被破坏的几条）

1. **专辑 = MusicBrainz release-group，版本 = release**。按 release 建表会把一张专辑记成 20 条。
2. **评分永远 `score + scale_max` 成对存**，`score_norm` 是跨源聚合唯一依据。
3. **评价 append-only**：改口 `supersedes_id` 串链，不 UPDATE；查询取链尾为生效。
4. **推荐次数不进专辑表**，`rec_event` 是明细，`album_stats` 只是可重建的物化视图。
5. **国家以艺人所属国为准**（版本抽样会偏，如 Nevermind 最早版本是 AU 发行）。
6. **查不到就留空**：MB 没有评分就是 null，语言取不到就是 `unknown`，不硬凑。

## 已知限制

- **无 LLM key 时**：走确定性规则（关键词路由 + 正则/词典抽取 + 模板拼装），功能完整但生硬；推荐退回库内高分并明确标注不算推荐。
- **部分 API 端点仍内嵌业务逻辑**：chat/trace/tasks 已瘦身为编排委托，但 albums/{id} 聚合、preferences 校验、profile/generate 降级逻辑还在端点函数体内（验收清单 🟡 项，见 `docs/audit/ACCEPTANCE_CHECKLIST.md`）。
- **前端视图缺口**：推荐历史视图、关系浏览器未建；文本非逐字流式（message 事件一次性到达）。
- **RYM 直连 403**：站点挡爬虫，只能经 Tavily 定位；Pitchfork 是主路径。
- **推理型模型**：结构化输出默认发 `reasoning.enabled=false`（同一请求 34s → 3.3s）；需要深想时置 `LLM_THINK=1`。
- **非多用户**：无登录、无鉴权、无并发锁，仅本机单人使用。

其他遗留项与验收证据逐条见 `docs/audit/ACCEPTANCE_CHECKLIST.md`。
