# Sonic Atlas · 个人专辑库 Agent

一个对话式音乐笔记库：你随口说听后感，Agent 抓 MusicBrainz 元数据、把你的评价结构化成可检索、
可打分的资产；你也可以问库里的事，或让它按你的口味推荐，已评价的专辑一键导 Excel。

## 快速开始

```bash
cd /Users/xiyancui/WorkBuddy/agent
./run.sh                      # 自动挑一个装了依赖的解释器，没有就建 .venv 装上
./run.sh 9000                 # 换端口
```

`run.sh` 会依次检查 `.venv` → 当前激活的 conda/venv → 常见 conda 环境 → `python3`，
找到第一个 `fastapi/uvicorn/pydantic/openpyxl` 齐全的解释器再启动，所以**不会**出现
`ModuleNotFoundError: No module named 'fastapi'`。想手动控制就按老办法：

```bash
python3 -m pip install -r requirements.txt
python3 -m src.server 8765    # 打开 http://127.0.0.1:8765
```

## 目录结构

```
albumdb/                     数据底座（与 agent 层解耦，CLI 也能单独用）
  schema.sql                 schema v5：事实 / 判断 / 行为 + 别名 / 偏好记忆 / 音乐关系 / 曲目评价 / 会话状态
  util.py                    星级、日期精度、语言映射、流派同义归一
  mb.py                      MusicBrainz 工具（1 req/s 限流、缓存、退避）
  store.py                   写入、去重、多维检索、统计、别名/偏好/关系/曲目评价/对话轮次/会话状态
  cli.py                     命令行入口（8 个命令，全部支持 --json）

src/
  config.py                  路径、模型端点、RESOLVER 阈值、REC_WEIGHTS / REC_VERIFY
  music/
    providers.py             外部目录统一接口：Candidate、MB/iTunes/Discogs/Spotify、classify_type
    resolver.py              MusicResolver：parse_query → 库内/多源并发 → 簇合并 → 证据打分 → 四状态 + verify_candidate
    research.py              research.collect：资料卡（identity/tracklist/review/background）+ 缓存
    benchmark.py             基准集运行器（离线桩 / --live）
  knowledge_base/
    models/                  music / review / preference 三类领域模型
    database/                建表 + 就地迁移
    repositories/            music / review / preference 仓储（music 含别名查询）
    extraction/              signals、review_extractor、prompts
    retrieval/               review_search（BM25）、preference_search、rag
    analysis/                preference_analyzer（口味画像）、preference_memory（长期偏好）、profile_view（用户画像视图）
    knowledge_base.py        门面：一个连接、一套仓储、一个检索器
  agent/
    llm.py                   OpenAI 兼容适配器；无 key 自动降级
    router.py                意图路由（规则优先，LLM 纠偏；含专辑对比）
    identity.py              Resolver 适配器：统一 seed + 四状态 + 指代/候选选择
    tools.py                 能力函数 + 静态能力清单 + trace（无 LLM 工具执行器）
    ingest_agent.py          录入：Resolver 四状态分支、候选确认、手动建档、评分落库
    chat_agent.py            话题式聊专辑（资料卡 + 最近对话）、专辑对比、聊艺人、查库
    recommend_agent.py       推荐三阶段：Taste Modeling → 候选 → 目录核实 → 个性化排序
    chat_gates.py            聊专辑输出闸门（去自述废话 / 锚定艺人 / 无来源断言过滤）
    chat_compose.py          聊专辑离线组稿与资料卡文本拼装
    external.py              editorial()：Pitchfork 直连 → RYM（Tavily）
  orchestrator.py            Interaction Layer：单次路由、pending 状态机、会话记忆落盘
  export/excel_export.py     三表 Excel
  server.py                  FastAPI + SSE + REST 接口（含 /api/profile）

web/index.html               对话式前端（单文件，无构建）
tests/                       单测 20 个文件（225 条）
album_benchmark.json         专辑识别基准集（11 条用例）
data/albums.db               演示库
```

## 三类意图怎么走

| 你说 | 路由 | 干了什么 |
|---|---|---|
| 「听了《In Rainbows》，4.5 星，鼓和贝斯很舒服，但后半张有点发散」 | ingest | 检索消歧 → 抓元数据 → 抽 4.5 星 + production(+1)/coherence(-1) → 写库 → 回执（回执带年份/流派/国家，方便你 3 秒发现抓错专辑） |
| 「讲讲《Kid A》」/「我去年给过 4 星以上的」 | album_chat / library_query | 先过 Resolver 四状态；matched 才组稿：资料卡（曲目/乐评/背景，带来源与抓取时间）+ 最近对话 + 这轮话题；查库走 BM25 + 维度过滤 |
| 「推荐点类似 Bob Dylan 的」/「推荐一个和 Rosalía 的 LUX 差不多的」 | recommend | 认种子（四状态）→ 口味建模（画像 + 偏好记忆）→ 模型提名 → **逐张目录核实**（查无此片剔除，目录不可达降权）→ 7 项打分（含负向偏好/反馈/跨流派探索）→ 写理由 → 记 rec_event |

推荐是 plan & solve：规划 → 逐步执行 → 每步状态回传前端，所以界面上能看到"它到底查了什么"。

## 几条不能被破坏的建模纪律

1. **专辑 = MusicBrainz release-group，版本 = release**。Nevermind 有 20 多个版本，按 release 建表会把一张专辑记成 20 条。
2. **评分永远 `score + scale_max` 成对存**。MB 是 0–5，用户在 5 星制，`score_norm` 才是跨源聚合的唯一依据。
3. **评价 append-only**。改口用 `supersedes_id` 串链，不 UPDATE；查询取"链尾"那条作为生效判断。
4. **推荐次数不进专辑表**，存 `rec_event` 明细，`album_stats` 只是可重建的物化视图。
5. **国家以艺人所属国为准**。用版本抽样推断会把 Nevermind 判成澳洲（最早那版是 AU 发行）。
6. **查不到就留空**。MB 没有评分就是 null，语言取不到就是 `unknown`，不拿别的信号硬凑。

## 启动排错

| 现象 | 原因 | 处理 |
|---|---|---|
| `ModuleNotFoundError: No module named 'fastapi'` | 当前 shell 里的 `python3` 和装了依赖的解释器不是同一个 | `./run.sh`，它会自己挑对解释器 |
| `[Errno 48] address already in use` | 上一次启动的服务还占着端口 | `pkill -f "src[.]server"`，或 `./run.sh 8766`。`run.sh` 会先报出占用端口的 PID |
| 启动日志「认证失败（HTTP 401）」 | **key 与端点不配套**，不是 key 过期 | 见下节 |

### key 与端点必须配套

401 最容易被误读成「key 过期」，实际最常见的是把 A 家的 key 发到了 B 家的地址：

| key 前缀 | 对应端点 |
|---|---|
| `sk-or-...` | `https://openrouter.ai/api/v1` |
| `sk-proj-...` | `https://api.openai.com/v1` |
| `sk-...`（DeepSeek 官方） | `https://api.deepseek.com/v1` |

程序已内置自愈：401 时若检测到 key 前缀指向另一家，会换到正确端点重试一次，成功后
`/api/health` 的 `llm.note` 会写明"已自动改用 XXX，建议把 LLM_BASE_URL 改成该地址"，
状态栏显示「在线（端点已纠正）」。这只保证当下能用，`.env` 里的 `LLM_BASE_URL` 仍建议改对，
否则下次换 key 又会撞一次。

健康接口 `/api/health` 的 `llm` 字段是可信的：`configured=false` 是"压根没配"，
`provider=offline + reason=...` 是"配了但用不了"，`note` 非空则是"能用但端点被自动纠正过"。

## 测试

```bash
./.venv/bin/python -m pytest tests -q --basetemp=/tmp/albumpt   # 225 passed
./.venv/bin/python -m src.music.benchmark                        # 离线基准集 11/11
```

覆盖：星级解析（含 10 分制换算与一位小数）、维度极性、标题线索、去重幂等、改口链、评分区间、
BM25 中文召回、打分单调性与惩罚项、库外推荐的 FK 空值、意图路由（自我询问 / 艺人提问）、
清点全库、同名专辑消歧、改口重定位、沿用上一张、库里无关联时不引用、MB 未收录时的网络兜底。

> `--basetemp` 指到 `/tmp` 是必要的：项目目录下建临时库，本机沙箱偶尔会把 WAL 写入判成
> `disk I/O error`，看起来像代码坏了，其实只是临时目录不可写。


## 这一轮按实测反馈改了什么

| 反馈 | 改动 | 证据 |
|---|---|---|
| 评分 3.8 被存成 4.0，改不回 | 星级对齐从 0.5 改到 **0.1** 步长；新增「更正」链路（改分/改信号/撤销），一律在旧评价上生成新版本 | `tests/test_review.py::test_stars_snap_to_tenth`、`tests/test_correct.py`；实测 `更正一下，The Queen Is Dead 我给 3.8 分` → 3.6 → 3.8，版本 `#14 → #15` |
| 说"更正评价"被当成新专辑去抓，失败 | 新增 `correct` 意图，优先级高于录入；按「显式专辑名 > 指代词 > 会话」定位 | 实测：`把 The Queen Is Dead 的评分改成 3.6` → 生效 3.6，原话保留 |
| 聊乐队/艺人失败 | 新增 `artist_chat`：MB 艺人档案（成员与角色）+ 库内该艺人交集 + 外部资料 | 实测：The Smiths → 主唱 Morrissey，并引用你 3.8 星那条 |
| 不能直接看已评价专辑 | 前端加「我的专辑库」抽屉：搜索/排序/详情/改口记录/删除 | `/api/albums`、`/api/albums/{id}`、`/api/albums/{id}/delete` |
| 长对话时左侧统计被滚走；想单独删评价 | 前端重做：钴蓝固定侧栏（头部统计永不滚走，移动端顶栏 sticky）；「我的专辑库」抽屉分「专辑库 / 评价管理」两页签，每条评价版本可单独删并二次确认；新增 `GET /api/reviews`、`POST /api/reviews/{id}/delete`，删前落 JSON 备份，删当前自动回退、删中段自动缝合改口链 | `tests/test_t10_review_delete.py`；Playwright 实测长对话滚动统计仍在视口内，删当前 4 版本→3 版本、删唯一评价专辑回到未评 |
| 自然语言改库（删专辑） | 支持"删掉《X》这张"，**二次确认**；删前自动 JSON 备份，可 `restore_album` 还原 | `tests/test_correct.py::test_delete_requires_confirmation_then_backs_up` |
| 表格里"国家"不严谨 | 统一改为「国家或地区」（导出表头 + 回执 + CLI） | `src/export/excel_export.py` |
| 推荐理由五条一模一样 | 原因不是提示词，是模型把数组包成**键名为序号的对象**（`{"1":{...},"2":{...}}`），`isinstance(list)` 失败后静默走兜底；新增 `_as_items()` 摊平各种壳，兜底理由也改成带年代/流派/你的均分 | 实测五张五个说法且 `llm_notes` 为空 |
| 推荐没有专辑介绍 | 前 3 张并发补外部资料，卡片分「介绍 / 为什么给你」两段 | 实测：五张分别是数学摇滚/后摇滚/日系数摇，介绍与理由各不重复 |
| 录入后不引导对话 | 回执末尾按这张的信号给出两个后续话题 | 实测：`要不要接着聊：讲讲《OK Computer》这张的来路；聊聊你打高/低分的制作这一面` |
| 自我介绍太平 | 改成有立场的自述，说明"用你的原话当证据" | `smalltalk()` |
| 问"你是谁"被当成问艺人 | 加 `SELF_KW` 前置拦截，且在 LLM 纠偏里锁死（`self_ref`） | `tests/test_router_chat.py::test_self_question_routes_to_smalltalk` |
| "我库里有哪些专辑"只答出 1 张 | 清点类问法不再走全文检索：直接 `db_query` 全量列出（含流派/年代/星级） | `tests/test_router_chat.py::test_list_library_shows_every_album` |
| 裸调 `store.connect()` 会连到另一个空库 | `DEFAULT_DB` 改为「环境变量 > 项目 config（会读 .env）> ~/.albumdb」，相对路径按项目根解析 | 跨目录实测：`DEFAULT_DB = <项目>/data/albums.db` |

### 一个必须记住的教训

「删掉范特西这张专辑」这句话里带"这张"。第一版定位是先看指代词，结果删掉了上一句提到的
The Queen Is Dead。已改为**显式专辑名优先**，并补了 `test_explicit_name_beats_context_pointer`
钉住这个顺序。删除类操作的正确性不能靠"用户不会这么说"。


## 测试 2.0 反馈改了什么（同名专辑 / 改口 / 硬擦边）

起因：`我们来聊聊 Magic, Alive! 这张专辑` → MB 里 `Magic Alive` 有两张（Mumboi 的 EP、
McKinley Dixon 的专辑），取了第一条；用户接着纠正"是 2025 年 McKinley Dixon 的 EP"，
系统只回"档案里那条 EP 是蒙特利尔的乐队，跟说唱歌手不是一回事"，然后放弃。

| 反馈 | 改动 | 证据 |
|---|---|---|
| 同名条目选错，且取了第一条就算 | 定位改为**多候选 + 类型/艺人校验**：用户说"专辑"就优先 album、说"EP"就优先 ep；同分不同艺人时把另一张摊出来让用户纠正 | `tests/test_album_match.py::test_same_title_picks_the_album_when_user_says_album` |
| 用户改口后不重新定位 | 会话记住上一张（`sess["last_album"]`）；出现"是 X 的 EP / 其实是……"且给出艺人或年份时，用**原标题 + 新艺人**重搜，命中就切换并在回答里一句话交代 | 实测：`是2025年McKinley Dixon的EP` → trace `按艺人重新定位：《Magic Alive》Mumboi → 《Magic, Alive!》McKinley Dixon` |
| 顺着上一张追问会被当成新标题 | 句子里没有真标题（MB 候选里主词对不上）时，**沿用上一张**继续聊 | 实测：trace `定位「Magic, Alive!」→ 沿用上一张` |
| MB 查不到就放弃 | 新增 `_web_only_chat`：MB 未收录时走搜索，且**只有结果里真出现该标题才采用**，回答明确标"不是 MB 事实" | `test_web_only_answer_when_mb_lacks_album`、`test_web_only_rejects_unrelated_hits` |
| 外部资料抓不到有用的 | `research()` 先打乐评站白名单（Pitchfork / RYM / AllMusic / DIY / Stereogum），结果太薄再泛搜；问叙事/制作时追加定向检索并带原文片段 | 实测 2.0s 拿回 Stereogum 访谈 + Rolling Stone + DIY 四星 |
| 硬从库里擦边 | `_library_relevant()`：召回的评价必须同艺人或同流派才算相关，否则整批不引用，并在轨迹里写明 | 实测：trace `4 条召回与这张没有实质关联，已不引用` |
| 聊专辑像百科，不引导对话 | 提示词改为「概念/叙事 → 音乐怎么做 → 来源标注 → 一个具体二选一提问」；问逐曲时从 MB 取真实曲目表，但**禁止把资料没写明的情节安到某首歌上** | 实测：11 首曲名照出，同时明说"哪首对应哪段情节，资料没写明" |
| `run.sh` 误判端口被占 | `lsof -ti tcp:PORT` 会把 WorkBuddy 自己的客户端连接也算成占用 → 改为只认 `-sTCP:LISTEN` | 实测：日志曾出现"端口 8765 已被进程 11878 占用"，该 PID 其实是客户端 socket |


## 这一轮：聊天与推荐都不再"查库拼装"，改成直接生成

起因是最难听、但最准的一次反馈：聊 Rosalía 的《LUX》，系统认成了 Disappears 2013 年的
《Lux》，接着推荐了 Disappears / Yowie / CHON 一堆 post-rock、math rock，还硬说"和《LUX》
是同一条坐标"。根因不在推荐算法，在**事实来源**：旧链路把 MusicBrainz 的标签当真相，
标签一错，后面全错；而推荐又是"从库里的主力流派往外派"，越派越远。

| 改动 | 做法 | 证据 |
|---|---|---|
| 聊天不再查 MusicBrainz | 新增 `src/agent/identity.py`：只靠「用户这句话 + 库里已有条目 + 模型常识」锁定艺人+标题。**艺人对不上，就不认这个同名条目** | `tests/test_album_match.py`、`test_t4_direct_llm.py::test_same_title_other_artist_is_not_the_library_row` |
| 新专辑先端乐评 | `external.editorial()` 先直连抓 Pitchfork 乐评页（正文 `reviewBody`、分数 `musicRating`、发行年 `datePublished`），**没命中才去问 RYM**；取不到就明说没取到 | 实测《LUX》→ Pitchfork 8.6 + Best New Music，回答第一段就是它的转述；`test_pitchfork_hit_skips_rym` |
| 库只提供"共通点" | 同艺人 / 同场景 / 同年代三条对不上，就不许引用；库内专辑不再以"没取到乐评"开头 | `test_in_library_chat_does_not_open_with_missing_review` |
| 推荐不从库里翻 | 先拆种子的**声音坐标**（语言/流派/制作/人声/律动/年代），再让模型在同一坐标上给 8-10 张真实唱片，每张必须押中 ≥2 条坐标 | `test_single_axis_match_is_dropped`（The Midnight 那种只沾"电子制作"一条的被剔除） |
| 推理型模型太慢 | 结构化输出默认 `reasoning.enabled=false`；content 为空时**先关推理重来**，不再盲目放大预算 | `test_json_call_disables_reasoning`、`test_empty_content_retries_with_reasoning_off`；同一请求 34s → 3.3s |
| 端到端耗时 | 聊一张新专辑 5-7s，推荐五张 8-11s（此前 52s+） | 实测 `fingerprint 3.3s + explain 7.2s` |


## 2.1：核心体验打磨（Resolver 收口 / 对话连续性 / 推荐可信度）

底层能力（Resolver / Providers / 资料层 / 新表）2.0 已经建好，2.1 把它们真正接进主链路。

### 专辑识别只有一个入口

`identity.resolve()` → `resolve` 四状态：`matched`、`partial_match`、`multiple_matches`、`not_found`。
**三个入口（录入 / 聊专辑 / 推荐）都先看 `status`**：

| 状态 | 系统做什么 |
|---|---|
| `matched` | 直接用；库内命中挂 `album_id` 并回写 `album_external_id`，标题保留别名命中 |
| `partial_match` | 展示候选/缺项（如年份），写 `pending` 等用户回序号确认，**不自动写库** |
| `multiple_matches` | 列出候选（标题/艺人/年份），回 `1`/`2` 继续原流程 |
| `not_found` | 不把「搜不到」当「不存在」：请用户补充艺人，或带上分数提议**手动建档**（`POST /api/albums` 亦可） |

- 标题别名表 `album_alias`：译名/缩写/原文都能命中；`POST /api/albums/{id}/aliases` 追加。
- 艺人做规范化用于比对与展示，同时 seed 保留 `artist_input` / `title_input` 原文。
- `parse_query` 会剥掉「和/跟/像…的…类似的」这类连接词和场景词，不再把「和 类似」当艺人。
- 基准集 `album_benchmark.json`：Rosalía《LUX》、BC,NR《Forever Howlong》、《The Queen Is Dead》、
  多候选同名《Lux》、生僻独立音乐人新专辑等 11 条；`src/music/benchmark.py` 离线 `11/11`。

### 对话记忆分三层

| 层 | 载体 | 作用 |
|---|---|---|
| Session Memory | 进程内存 `sess["recent"]`（最近 12 轮）+ `last_album` / `pending` | 指代、追问、候选回选 |
| Conversation Turn | SQLite `conversation_turn` | 重启后仍能回灌最近对话，不只靠内存 |
| User Music Memory | `preference_memory` | 长期偏好，带证据 `review_id` |

**偏好记忆的硬规则**：`basis=inferred` 至少要有 2 条评价证据，单次对话里的说法不会升级成长偏好
（`add_preference_memory` 直接抛 `ValueError`）；明确表达 `basis=explicit` 允许单条；
`derive()` 按当前有效评价幂等重算，证据失效就自动 `dismissed`；`/api/preferences` 可查看/修改/删除。

### 聊专辑改为话题式

取消固定八步、固定五段、`_ensure_length(560)`、`_ensure_question`、`_self_check`（方法已删除）。
`album_chat` 先判断这轮在聊什么（逐曲 / 叙事 / 制作 / 背景 / 概览 / 追问），把三样东西交给模型：

- **资料卡**：`research.collect()` 返回的曲目表、外部乐评、背景片段，带来源、URL、抓取时间；
  库内专辑跳过外部乐评（`include_reviews=False`），不拿别人的分数当自己的。
- **最近对话**：优先内存 recent，没有则读 SQLite 最近轮次；能接住「那它呢」这类追问。
- **这轮话题**：对应的小提示，而不是固定章节模板。

篇幅跟问题走；`_scrub` / `_fact_guard` / `_anchor` 确定性闸门保留：没有来源的分数、名单、
封面画面、榜单断言按句删掉，不编造。

### 专辑对比

「对比一下 Radiohead 的《Kid A》和《In Rainbows》」/「比较《A》和《B》」→ `album_chat(compare=True)`：
两边各自拿资料卡（曲目/乐评/你的评分），按同一组维度并排（制作/人声/节奏结构/氛围），
最后落到你的个人偏好。某一边有多个候选时先确认（`pending` 带 `compare` 标记），回序号继续对比；
查不到的一边直接说明，绝不编。新提示词 `ALBUM_COMPARE_SYSTEM`，离线有规则并排版。

### 推荐三阶段

1. **Taste Modeling**：口味画像 + 生效的偏好记忆（正向做探索线索，负向做避雷）。
2. **Candidate Retrieval**：模型在同一声音坐标上提名（含 1-2 张跨流派探索项）。
3. **实体验证 + 个性化排序**：每张候选调 `MusicResolver.verify_candidate()` 查目录——
   查无此片**剔除**；目录暂不可达标 `verified=None` 并降权；通过的回填目录年份/流派/艺人。
   `_rank` 用 7 项权重：声音相似、口味契合、新鲜度、负向偏好、跨流派探索、置信度、历史反馈；
   `_feedback_score` 接 `rec_event`（rejected 直接出局、ignored 降权）与 `album_stats`。

### 音乐知识库与接口

- `music_relationship`（source_entity / target_entity / relationship_type / source / confidence），
  SQLite 实现，不引入图数据库；`GET/POST /api/relationships`。
- `track_review` + `POST /api/albums/{id}/track-reviews`（曲线评价，对话入口后续再做）。
- `GET /api/albums/{id}` 增补 `aliases / tracks / track_reviews / external_ids`。
- `orchestrator.py` 抽出 Interaction Layer：`/api/chat` 只路由一次，`dispatch` 不再二次调用模型。

## 2.2：上下文接续、录入回执与用户画像

这一轮来自一次真实使用反馈：刚聊完《Ceres & Calypso in the Deep Time》再问「推荐类似的」，
结果却按库里最高分的《The Glow, Pt. 2》去推。根因不在模型，在上下文和路由：

- **「类似的」被当成新专辑标题**：`identity._has_new_name` 把「能给我推荐类似的专辑吗…」
  误判成「艺人 的 标题」的新名字，导致 Resolver 没走会话里的 `last_album`，
  推荐 Agent 只好回退到「库里最高分」。现在 `_REC_ASK` 把请求词/通用名词挡在新名字之外，
  「类似的/这张/那张」在无新名字时优先沿用上一张；没有上下文时**停下来问是哪一张**，
  绝不悄悄拿最高分顶替。
- **跟进按钮路由掉进 smalltalk**：「找几张和《X》同路子的」以前不在 `RECOMMEND_KW`，
  现在补上「同路 / 找几张 / 来几张 / 类似的 / 差不多」；`parse_query` 也会剥掉
  「找几张和…同路子的」「推荐一个和 X 的 Y 差不多的」里的请求/场景词，不再把
  「找几张和 同路子」当成艺人。
- **上下文落盘**：新增 `session_state`（schema v5），`Orchestrator` 把 `last_album` 与
  `pending` 写入 SQLite；进程重启或新开 Orchestrator 后自动接回，指代依然成立。
- **推荐把本轮补充要求交给模型**：`_propose_raw` 增加「用户本轮原话（硬约束）」，
  「童话风格的 shoegaze」这类补充要求不会再被种子专辑的流派惯性盖过。
- **录入回执 UI**：`ingest` 回复新增结构化 `data.receipt`，前端渲染成归档卡
  （标题/艺人/年份/流派、MY RATING 大分、维度 chips、你的原话、改口/重复说明），
  不再是带全角空格的纯文本；API 仍保留原文本回执。
- **我的口味画像**：左栏新增独立按钮「我的口味画像」，面板按 `GET /api/profile` 展示
  统计、偏爱/回避流派、最在意维度、年代/地区/语言、长期偏好记忆、夸奖/抱怨主题、
  未涉猎流派与年度漂移；随后 `POST /api/profile/generate` 用模型基于同一份 JSON 写
  自然语言画像（离线退回规则综述并注明来源），可点「重新生成」。

## 已知限制

- **没有 LLM key 时**：走确定性规则（关键词路由 + 正则/词典抽取 + 模板拼装）。功能完整、可验证，
  但读起来是"拼的"，不是"聊的"；推荐会退回"库里高分"并明确标注不算推荐。填 `LLM_API_KEY` 即切换。
- **推理型模型**：本机配的 `deepseek/deepseek-v4.1-flash-1017` 会把 `max_tokens` 全烧在
  `reasoning` 上，content 为空而 `finish_reason` 仍是 `stop`（看起来像成功）。现在结构化输出
  默认发 `reasoning.enabled=false`（同一请求 34s → 3.3s）；确实需要深想时置 `LLM_THINK=1`。
  内容仍为空时会先关推理重试，再放大预算，失败原因写进 `data.llm_notes` 与轨迹。
- **RYM 直连 403**：站点挡爬虫，只能经 Tavily 定位 `/release/album/` 页；因此只有当 Pitchfork
  没收录时才走这条路，命中率约一半。Pitchfork 是主路径（直连、稳、快）。
- **库外候选的年份/流派来自目录核实**：模型提名后经 `verify_candidate` 回填；排序是 7 项加权，不再只看坐标重合度。
- **MusicBrainz 是 Provider 之一**：录入、聊专辑识别、推荐核实都经 `MusicResolver` 统一访问（含 iTunes 等来源），不再各自直连。
- **推荐采纳反馈已闭环**：候选卡上的「想听这张 / 不感兴趣」会回写 `rec_event.user_action`
  与 `album_stats`（accept/reject/ignore + ignore_streak），下一轮打分直接用这两个信号。
