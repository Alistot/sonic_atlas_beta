# 个人专辑库（AlbumDB）产品方案 v0.2

> 一句话定位：**一个只有 Agent 会写、也只有 Agent 会查的「专辑级」个人音乐记忆库**。
> 用户只负责随口说感受，Agent 负责把它变成可查询、可计算、能被推荐引擎吃掉的资产。

---

## 1. 我先说清楚我在解决什么问题

普通"听歌记录 App"记的是**行为**（听了什么、听了几次）。
你要的这个库记的是**判断**——「这张好在哪、差在哪、我当时怎么想的、值几分」，并且这些判断要能被 Agent 在推荐时**当成证据引用**。

所以这不是一个 CRUD 表格，而是三层东西叠在一起：

| 层 | 内容 | 谁产生 |
|---|---|---|
| **事实层** | 专辑名、发行时间、国家、语言、artist、流派、网站评分 | MusicBrainz → 查询工具 |
| **判断层** | 用户评分、评价原文、评价时间、维度评价、情绪/场景标签 | 用户口述 → Agent 结构化 |
| **行为层** | 推荐次数、曝光/采纳/忽略、冷却期、口味漂移 | 推荐引擎自动写入 |

**关键设计原则：三层永不互相覆盖。** 网站评分是 4.45，用户给 9 分，Agent 算出的 affinity 是 0.83——三个数各自独立存、各自带来源和时间戳。混成一个"综合分"是这个项目最容易踩的坑，一旦混了，之后想解释"你为什么推荐这张"就永远说不清了。

**非目标**（先划出去，避免范围膨胀）：不做曲目级（track）评分、不做社交/UGC 公开、不做播放器、不做榜单聚合站。

---

## 2. 三条主流程

### 2.1 录入（唯一的高频入口）

> 用户：「听了 Nevermind，9 分吧。鼓太顶了，但后半张有点重复。」

Agent 的动作链：

1. **检索**：`mb_search("Nevermind", artist="Nirvana")` → 拿候选
2. **消歧**：命中多条（同名专辑/不同版本/致敬专辑）时，**给 2–3 个候选让用户点头，绝不自己猜**。同名不同专辑这件事在音乐里是常态（Weezer 有 Blue/Green/Red 三张都叫 "Weezer"）。
3. **落库**：写 `album` + `artist` + `genre` + `rating(mb)` + `edition`
4. **结构化**：把一句话拆成
   - `rating = 9.0 / 10`
   - `review_insight`: `{drums: +2, production: +1, coherence: -1, complaint: "后半张重复", would_relisten: true, sentiment: +0.7}`
   - `mood_tags`: `["raw", "angry"]`，`scene_tags`: `["通勤"]`
5. **回执**：一句话确认，不啰嗦——
   > 「记下了：Nevermind / Nirvana / 1991 / grunge / 你给 9.0，嫌弃点是后半张重复。」

**硬性要求：回执里必须出现 Agent 拉回来的元数据（年份、流派、国家）**，让用户在 3 秒内发现"抓错专辑了"。这是人工校验成本最低的位置。

### 2.2 查询（Agent 可查的核心价值）

用户不需要懂 SQL，说人话就行：

| 用户说 | Agent 调用 |
|---|---|
| 「我去年给过 8 分以上的 grunge 有哪些」 | `review_search(genres=["grunge"], rating_min=8, date_range=...)` |
| 「我说过哪几张'后半张不行'」 | `review_search(dim="coherence", polarity="negative")` |
| 「我评分最高的十张」 | `stats(kind="top_rated", limit=10)` |
| 「我对 90 年代英国专辑的整体态度」 | 聚合 + 语义检索，返回分布而非清单 |

三种检索模式并存，按问题选最便宜的那个：**结构化过滤（SQL）→ 全文（FTS5）→ 语义（向量）**。

### 2.3 推荐（记录 + 反哺）

候选池两条来源：**库内重排**（高分但很久没提）+ **库外发现**（按用户高分专辑的 genre/artist 邻域去 MB 抓）。
排序后用 `rec_event` 记录，并把用户的反应（采纳/忽略/拉黑）回写。推荐理由**优先引用用户自己的原话**——「你上次说喜欢"鼓很顶"的东西，这张的鼓组是同一位制作人」。

---

## 3. 数据模型

### 3.1 最关键的一个决定：专辑用 release-group，不用 release

MusicBrainz 里 `release-group` 是"作品概念"，`release` 是"具体某个版本"。Nevermind 的 release-group 下挂着 **20 多个 release**（AU 版、EU 版、日本版、Deluxe、Super Deluxe…）。

用户说"这张专辑"时，**指的永远是 release-group**。如果直接拿 release 建表，一张专辑会被录成 20 条，推荐时会重复推同一张，评分也分散在 20 个 ID 上——这是数据模型层面的致命伤。

所以：`album` ↔ release-group（一对一），`edition` ↔ release（一对多）。**"国家/发行时间/语言"这三个字段本质上是版本属性**，在 album 层只存派生值（最早发行日、主要国家集合、主要语言 + 覆盖率标记）。

实测证据（`release-group/1b022e01`）：

```
primary-type:          "Album"
first-release-date:    "1991-09-24"
genres:                [{name:"grunge", count:52}, {name:"alternative rock", count:24}, ...]
rating:                {value: 4.45, votes-count: 75}      ← 注意：0–5 制，不是百分制
```

对应的 release（`1a86752d`）：

```
country:            "AU"
date:               "1991-09"
release-events:     [{area:{name:"Australia", iso-3166-1-codes:["AU"]}, date:"1991-09"}]
text-representation: {language: "eng", script: "Latn"}   ← 语言在这里，而且经常是 null
```

### 3.2 表清单

| 表 | 作用 | 关键字段 |
|---|---|---|
| `album` | 专辑主体 | `id`, `mb_rg_id`(uq, 可空), `title`, `title_norm`, `primary_type`, `secondary_types`(json), `first_release_date`, `date_precision`, `year`, `disambiguation`, `artist_display`, `primary_country`, `primary_language`, `metadata_completeness`, `mb_fetched_at`, `mb_payload_hash` |
| `artist` / `album_artist` | 艺人 + 多对多（含 role、顺序） | `mb_artist_id`, `name`, `role`(main/featured) |
| `genre` / `album_genre` | 流派，带来源与权重 | `name`, `name_norm`, `source`(mb/user/agent), `vote_count`, `is_primary` |
| `edition` | 版本/发行 | `mb_release_id`, `album_id`, `country_codes`(json), `release_date`, `label`, `format`, `barcode`, `track_count`, `language`, `is_primary` |
| `rating` | **多源**评分 | `album_id`, `source`(mb/discogs/rym/metacritic/douban/user), `score`, `scale_max`, `score_norm`, `votes_count`, `url`, `fetched_at` |
| `review` | 用户评价，**append-only + 版本链** | `album_id`, `rating`, `rating_scale`, `body`, `created_at`, `supersedes_id` |
| `review_insight` | 从评价里抽的结构化信号 | `review_id`, `dim`, `polarity`, `mood_tags`, `scene_tags`, `highlight_quote`, `complaint_quote`, `would_relisten`, `sentiment`, `model_version`, `confidence` |
| `review_embedding` | 语义检索向量 | `review_id`, `vec`, `dim`, `model` |
| `rec_event` | **推荐行为日志（只增不改）** | `album_id`, `recommended_at`, `session_id`, `trigger`, `rank`, `score_breakdown`(json), `reason_text`, `user_action`(shown/accepted/rejected/ignored), `action_at`, `feedback_note` |
| `album_stats` | 物化统计（可由 rec_event 重建） | `recommend_count`, `last_recommended_at`, `accept_count`, `reject_count`, `ignore_streak`, `play_count`, `last_played_at` |
| `tag` / `album_tag` | 用户自定义自由标签（"雨天""写代码"） | `name`, `source` |
| `ingest_log` | 抓取/解析审计 | `kind`, `ref`, `status`, `error`, `latency_ms` |

### 3.3 三条建模纪律

1. **评分永远 `score + scale_max` 成对存**（+ 派生 `score_norm`）。MB 是 0–5，豆瓣是 0–10，Metacritic 是 0–100。少存一个 `scale_max`，半年后你的"平均分"就是错的。
2. **评价是版本链不是字段**。用户改口（"当时给 8 分，现在觉得 6 分"）时新增一条并 `supersedes` 旧条，**不 UPDATE**。这样"口味漂移"才可测，而"评价时间"才有意义——否则你永远只知道自己最后一次的想法。
3. **推荐次数不进 `album` 表**。存 `rec_event` 明细，`album_stats` 只是缓存视图。原因：计数器只能回答"推过几次"，答不了"推了 5 次他 4 次没理我"。

---

## 4. MusicBrainz 查询工具（你要的"查询工具"）

四个工具，职责切干净，都带缓存和审计：

| 工具 | 签名 | 用途 |
|---|---|---|
| `mb_search` | `(title, artist?, type?) → Candidate[]` | 录入消歧，返回精简字段 + score |
| `mb_fetch` | `(rg_id) → AlbumPayload` | 一次拉全：artists + genres + tags + ratings + releases |
| `mb_releases` | `(rg_id) → Edition[]` | 取国家/语言/发行日/厂牌/格式，选主版本 |
| `mb_browse` | `(artist_id \| genre, limit) → Candidate[]` | 推荐冷启动的邻域抓取 |

**工程约束（都是踩过坑才知道的）**：

- 限流 **1 req/s 硬闸** + 串行队列。超了会被封 IP 一整段时间，个人项目受不起。
- `User-Agent` **必须带联系方式**（`AlbumDB/0.1 ( mailto:you@example.com )`），裸 UA 会被拒。
- **429/503 指数退避**，失败不阻塞录入 → 落 `album.status = draft`，后台补齐。宁可先记下来，也不能让用户说完话却什么都没存。
- 缓存：`mb_fetch` TTL 7 天，`rating`/`genres` TTL 1 天（这两项是社区投票，会变）。
- 原始 JSON 归档（`mb_payload_hash` + 存档），便于回滚与离线重解析——MB 的 tag 体系会演进，别把解析逻辑焊死在数据上。

**三个必须处理的脏数据问题**：

1. **流派是同义标签大杂烩**。同一张专辑同时挂着 `grunge`、`alternative rock`、`seattle sound`、`punk/hardcore`。需要一个 genre 归一表（同义词 → 规范名 + 父级），并把 `vote_count` 保留为权重，否则"我的 grunge 偏好"算不准。
2. **MB 评分稀疏**。`votes-count` 常是个位数甚至 0，且是 0–5 制。`votes < 20` 时应标记低置信，不与高票专辑平等参与聚合。
3. **语言覆盖率低且常为 null**（Nevermind 这条就是 null）。只能标 `unknown`，**绝不用"美国乐队=英语"去猜**——Kraftwerk、Sigur Rós、Rammstein 都在等着打脸。

---

## 5. 推荐打分模型（v0 草案，先把可量化字段定下来）

```
affinity = 0.30·R_rating + 0.20·R_genre_fit + 0.15·R_artist_fit
         + 0.15·R_freshness + 0.10·R_engagement + 0.10·R_novelty
         − P_repeat − P_ignore − P_cooldown
```

| 信号 | 来源字段 | 说明 |
|---|---|---|
| `R_rating` | `review.rating` | 无评分时回退同类均值，并降权 |
| `R_genre_fit` | `album_genre` + 高分专辑的流派分布 | 余弦相似 |
| `R_artist_fit` | `album_artist` | 同艺人已高分 → 加分；已拉黑 → 归零 |
| `R_freshness` | `rec_event` 计数 | `1/(1+n)`，推过越多越衰减 |
| `R_engagement` | `play_count`, `would_relisten`, 采纳率 | 冷启动期置 0，不硬编 |
| `R_novelty` | 艺人/年代/国家是否首次 | **显式参数**，防信息茧房，用户可调"探索度" |
| `P_repeat` | 同专辑 30 天内重推 | 硬惩罚 |
| `P_ignore` | `ignore_streak ≥ 3` | 递减权重，不是永久拉黑 |
| `P_cooldown` | 同艺人一轮最多 1 张 | 多样性约束 |

**权重全部放在配置表里**，不写进代码。前期必然要调，而且"为什么推这个"要能对着 `score_breakdown` 讲明白。

推荐效果的最小可测指标：**top-10 里 ≥6 条能引用用户自己的原话作理由**（这是"个性化"唯一诚实的检验方式）；采纳率、重复推荐率、genre 覆盖广度（HHI）作为长期观测。

---

## 6. 技术选型

**主选：SQLite 单文件**（`~/.workbuddy/albumdb/albums.db`，WAL 模式）

- 个人库 500–5000 张专辑，SQLite 毫无压力；向量总数 <1e4，暴力算余弦就够，**不需要向量数据库**。
- 自带 FTS5 全文索引，评价原文检索零成本。
- 单文件 = 备份/迁移/离线全在掌握里，这是个人数据该有的样子。
- 查询层：薄服务（Python/TS）+ **MCP server 暴露 7 个工具**，Agent 只调工具、**不直接跑 SQL**（防注入、防误删、防它自己发明字段）。

**迁移路径**：如果以后要多端同步或多用户 → Postgres/Supabase，**schema 不变，只换驱动**。所以现在就把 `user_id` 字段预留上（默认 `local`），不写死单用户。

**备选（如果你想要网页版）**：Supabase + 一个只读 API。但先做本地，本地跑通了再谈托管。

---

## 7. 里程碑

| 阶段 | 交付 | 验收 |
|---|---|---|
| **M0** 地基 | migrations + 4 个 MB 工具 + 3 张专辑联调 | 抓 10 张专辑，字段无 null 意外、无 429 |
| **M1** 录入闭环 | 自由文本 → 结构化 + 消歧确认 + 回执 | 20 句真实口语，结构化准确率 ≥90% |
| **M2** 可查 | 三种检索 + 统计 | 上面第 2.2 节的问句全部答得出 |
| **M3** 推荐 | 打分 + rec_event + 理由生成 + 冷启动 | top-10 出 10 条，理由可溯源 |
| **M4** 复盘 | 月度/年度报告、口味漂移、遗忘专辑重推 | 生成一份能看的年度总结 |

---

## 8. 已确认的决策（按你的回答定稿）

| # | 决策 | 对设计的影响 |
|---|---|---|
| 1 | **单人自用** | 单文件 SQLite，零运维；`user_id` 字段保留（默认 `local`），将来要多用户不必改表 |
| 2 | **5 星制（0.5 步长）** | `review.rating` 存 0–5，`rating_scale=5`。好处：与 MusicBrainz 的 0–5 天然同量纲，`score_norm` 统一算 |
| 3 | **全收** | 不设类型白名单，`primary_type` + `secondary_types` 全量记录。EP/现场/精选/原声带都能进，统计时按类型分组即可 |
| 4 | **评分源仅 MusicBrainz** | `rating` 表保留多源结构但只写 `mb`。**MB 没有评分就留空，不拿别的源硬凑** |
| 5 | **不接播放数据** | 无 `play_count`。engagement 只用两个弱信号：是否采纳推荐、是否标记"愿意再听"。**不假装有播放量** |
| 6 | **先能查** | M1 录入 + M2 查询先行，推荐（M3）后置 |

---

## 9. 已经跑起来了（v0.2 实现现状）

不是原型图，是能跑的东西。7 张真实专辑、8 条中文评价已在库里。

```
albumdb/
  schema.sql   # 事实/判断/行为三层，11 张主表 + 全文索引
  util.py      # 标题归一、日期精度、语言映射、流派同义归一（60+ 条种子）
  mb.py        # MusicBrainz 工具：search / fetch_release_group / fetch_release / fetch_artist
  store.py     # 写入、去重、多维检索、统计
  cli.py       # 8 个命令，全部支持 --json
data/albums.db # 演示库
```

| 命令 | 作用 |
|---|---|
| `albumdb mb-search "Nevermind" --artist Nirvana` | 只查不写，返回候选与匹配度 |
| `albumdb add "OK Computer" --artist Radiohead` | 抓取入库；有歧义就停下等人确认 |
| `albumdb review --album 7 --stars 4.5 --body "..." --dim production:2` | 写评价 + 维度信号 |
| `albumdb query --genre grunge --star-min 3.5 --order rating` | 组合条件查专辑 |
| `albumdb reviews --text "后半张"` | 中文全文检索评价原文 |
| `albumdb reviews --dim coherence --polarity -1` | 按"哪里不行"查 |
| `albumdb show 7` / `albumdb stats` / `albumdb export` | 档案 / 统计 / 导出 |

**实测中暴露并修掉的三个坑**（这三个如果没抓，数据会悄悄错）：

1. **专辑国家不能从版本抽样推断**。Nevermind 抓到的最早版本是 1991-09 澳洲版，第一版实现直接把国家写成了 `AU`。改成以**艺人所属国**为准（US），版本国家集合单独存 `countries`，并记 `country_source` 标明来源。
2. **MB 会 503**。中文专辑《范特西》第一次抓取就被服务器回绝。已内置指数退避 + 缓存，失败时落 `status=draft`，不阻塞录入。
3. **长尾 tag 会污染流派统计**。Loveless 挂着 `noise rock`、`space rock revival`、`post britpop` 等一堆 1 票标签。已加"票数 <2 的标签压掉，但小众专辑至少留 3 个"的规则，重跑后流派干净了。

**已验证的行为**：重复录入同一专辑只刷新元数据、不产生第二条、不动评价（7 张重抓后 8 条评价完好）；改口走 `supersede` 串链，`show` 显示生效评分 3.5，历史 4.5 仍在；`范特西` 与 `依然范特西` 触发消歧；中文 `后半张` 可全文检索；MB 无评分的《范特西》保持空值。

---

## 10. 下一步

- ~~**M3 推荐引擎**~~ → 已实现：`src/agent/recommend_agent.py`（plan & solve，6 步规划，逐帧回传状态），
  打分走 `src/agent/scoring.py` 纯函数，推荐日志落 `rec_event`。
- ~~**对话式录入与查库**~~ → 已实现：意图路由 3+1 类，录入带消歧确认，查库支持 BM25 + 维度过滤 + 时间窗。
- ~~**Excel 导出**~~ → 已实现：三张工作表（专辑总表 / 评价明细 / 统计）。
- ~~**推荐采纳反馈**~~ → 已实现：候选卡上「想听这张 / 不感兴趣」→ `POST /api/feedback` →
  回写 `rec_event.user_action` 与 `album_stats`，`ignore_streak` 直接进入下一轮打分惩罚。
- **待做：MCP server 封装**。把 9 个工具包成 MCP，任何 agent 可直接挂载，不用走 HTTP。
- ~~**库外候选评分**~~ → 试过并撤回：补抓 5 张实测 +20 秒，覆盖率仅 1/5，还出现"2 票的 5.0 分
  排第一"的失真。库外排序仍用流派邻近度（含父流派）+ 探索度，这是有测量依据的决定。
