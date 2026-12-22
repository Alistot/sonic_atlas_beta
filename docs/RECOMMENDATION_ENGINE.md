# RECOMMENDATION_ENGINE — 推荐引擎设计

> 代码：`src/music/recommendation/{ranker,verifier,candidates}.py`（Phase 6 从 RecommendAgent 拆出）。
> 反馈闭环的数据面：rec_event / album_stats / feedback（albumdb）。

## 1. 引擎与 Agent 的边界

| | RecommendAgent（src/agent/recommend_agent.py） | 推荐引擎（src/music/recommendation/） |
|---|---|---|
| 职责 | 意图与对话：种子确认、plan 编排、LLM 提示词、候选解释、推荐事件落库、反馈读取 | 确定性计算：排序、存在性校验、本地候选收集 |
| 允许 IO | 查库、调 LLM、出网（经 resolver/providers） | ranker 零 IO；verifier 仅经 resolver 出网；candidates 仅读本地库 |
| 依赖方向 | agent → domain | **不 import src.agent**（test_phase6 源码扫描断言） |

铁律（ranker.py 模块头）：**纯函数——不查库、不调 LLM、不 import src.agent**。给定 candidates / weights / taste_profile / feedback / seed_album → 输出确定性排序。

## 2. ranker 纯函数

### 2.1 七项权重（config.REC_WEIGHTS，和恒为 1）

| 项 | 权重 | 取值语义 |
|---|---|---|
| sonic_similarity | 0.28 | shared 坐标与种子 axes 折叠互相包含的命中数 / axes 数；无 axes 取中性 0.5 |
| taste_compatibility | 0.18 | 主力流派命中 1.0 / 未命中 0.35；自己打过的分 max(stars/5)；偏好记忆「」关键词命中抬到 0.85 |
| novelty | 0.12 | 库内见过的艺人 ×0.5、纯库内流派 ×0.7 |
| negative_preference | 0.14 | 每命中一条负向（avoid_genres + 负向记忆「」特征）扣 0.5 |
| exploration | 0.10 | 既不在库内流派词表也不是主力偏好 → 1.0，否则 0.25 |
| confidence | 0.08 | breakdown.confidence；verified=None 时乘 REC_VERIFY.unverified_factor(0.55) |
| feedback | 0.10 | 调用方查库算好传入；键与 identity.rec_key 同形兜底（`llm:{fold artist}|{norm title}`） |

### 2.2 mode 三档（REC_MODE_MULTIPLIERS，乘倍率后再归一化，和恒为 1）

| mode | 倍率 | 效果 |
|---|---|---|
| balanced | `{}`（不乘） | 默认主线，与历史行为一致 |
| exploration | novelty ×2.5、exploration ×3.0、taste_compatibility ×0.5 | 多推没听过的路子 |
| production | taste_compatibility ×2.0、confidence ×1.3、novelty ×0.3、exploration ×0.3 | 求稳 |

当前 RecommendAgent._rank 固定传 mode="balanced"（mode 机制由 `mode_weights()` 提供并可独立测试）。

### 2.3 score_breakdown 可解释性

输出每条候选为输入 dict 的浅拷贝 + `score` + `score_breakdown`（JSON 可序列化）：每个评分项 `{value, weight, contribution}`，另带 `negative_hits`（命中数本身）。排序键 `(-score, title)`，与旧实现一致；**同一艺人最多保留 1 张**（种子艺人也适用）。RecommendAgent 把 breakdown 值回填进 Candidate.breakdown（新旧键名并存）供前端展示。

## 3. verifier 三态语义与并发化

`verify_candidates(kb, candidates, *, max_workers=4, per_timeout=12.0, resolver=None)`，单条校验委托 `MusicResolver.verify_candidate`（标题+艺人同时在真实目录对上才算 True；候选事实以目录回填，杜绝 LLM 编专辑）。

### 3.1 三态语义

| verified | 语义 | 处理 |
|---|---|---|
| True | 目录确认存在 | 保留；confidence 抬到 ≥0.75；目录事实回填 artist/year/genres/sources |
| None | 目录不可达（providers 全失败/超时/异常） | **保留但降权**：confidence × REC_VERIFY.unverified_factor = 0.55（"不知道有没有"不能冒充"存在"也不能当成"不存在"） |
| False | 查无此片 | **剔除**（不出现在返回列表里） |

特例：`source == "library"` 或 `local:*` 前缀的候选是本地确定性事实，**不出网校验**，直接 verified=True（reason="library"）。

### 3.2 并发化（解 G32）

- ThreadPoolExecutor，max_workers 上限 4；
- 相同 (fold title, fold artist, year) **去重只提交一次**，结果顺序与输入严格一致；
- 单条超过 per_timeout(12s) 按 None（目录不可达）处理，一个卡死的 provider 不拖垮整批；
- 单条异常同样按 None 处理。

耗时对比（验收基线实测，5 候选 × 0.3s 模拟延迟）：串行 1.52s → 并发 0.61s（**2.5x**）。旧实现的 woraworst case（5 候选 × 12s 串行 ≈ 60s）被压到 ≤12s 量级。

## 4. candidates 多源（G22）

`collect_local_candidates(kb, seed, taste_profile, *, limit=12)`：只读用户自己的库，产出与 LLM 候选同形状的 dict（source="local:<来源>"）。四个确定性来源，按序收集、先到先得去重（键 (norm_title, fold artist)）：

| 序 | source | 逻辑 |
|---|---|---|
| 1 | local:same_artist | 种子艺人的其他专辑（按评分序，limit 6） |
| 2 | local:same_genre | 种子流派 + 口味主力流派（前 2 个）的高分专辑 |
| 3 | local:relationship | music_relationship 关系另一端的专辑（语义记忆层，实体 `album:<id>`） |
| 4 | local:same_era_genre | 同年代（种子年份所在十年）+ 同流派 |

职责边界：不做排序（ranker 的事）、不做存在性校验（verifier 的事）、不调 LLM、不出网；单一来源失败不拖垮其余来源。

### 4.1 与 LLM 候选的合并

RecommendAgent._merge_local_candidates：本地结果并入池尾，去重键 (norm_title, fold artist)，**同一张片 LLM 候选优先**（保留其 shared/why 解释），本地只补位。合并后统一走 verify/rank；「不从库里翻」的过滤纪律不变——本地候选同样要过 _filter 的库内检查（库内已有的仍被丢掉），它们主要在 LLM 池薄弱时补足信号、并让排序/反馈闭环看到完整候选面。

### 4.2 MIN_AXIS_HITS 对 local: 豁免的理由

`_filter` 要求 LLM 候选的 shared 坐标至少同时押中 `MIN_AXIS_HITS=2` 条（只押 1 条时什么都能挤进来——聊日系电子摇滚靠一句"电子化制作"就能混进合成器流行）。但 local: 候选**没有 LLM 写的 shared 坐标解释**（breakdown.shared 为空），拿这条规则去整体误杀等于把多源白收了；它们与种子的轴契合度由 ranker 的 sonic_similarity 项体现（无 shared 时取中性 0.5，有 genres 时不参与该项）。因此过滤条件显式排除 `c.source.startswith("local:")`。

## 5. 反馈闭环

```
RecommendAgent.log 步（top5 逐条 kb.log_recommendation）
        → rec_event（album_id / mb_rg_id / rank / score / breakdown / reason_text / user_action）
        → 用户反馈（POST /api/feedback：accepted / rejected / ignored）
        → db.record_feedback：更新最近一次 rec_event.user_action + 同步物化 album_stats
        （accept_count / reject_count / ignore_streak）
        → 下一轮 _feedback_score(c)：
            近 3 条反馈里有 rejected → 0.05（不可再推）
            每次 ignored 扣 0.12（上限 0.5）
            album_stats.reject_count≥1 且 accept_count==0 → 0.05
            ignore_streak 每条扣 0.12（上限 0.4）
        → 作为 ranker 的 feedback 项（权重 0.10）参与排序
```

**忽略 ≠ 厌恶**：ignored 只线性降权、可恢复，明确 rejected 才判 0.05 —— 历史反馈由 `db.feedback_actions(conn, key, album_id, 20)` 读出。库外候选的稳定 key 由 `identity.rec_key`（`llm:{fold artist}|{norm title}`）生成，反馈回写靠它找回 rec_event。

## 6. 已知边界

1. **LLM 单源出创意候选仍是主通道**：local: 四源只是确定性补充（同艺人/同流派/关系/同年代），"在同坐标上找没听过的唱片"这一创意能力仍依赖 LLM；LLM 不可用时只有库内高分降级模式（明确标注"不算推荐"）。
2. mode 机制已就位但主流程固定 balanced，exploration/production 尚未接入对话交互。
3. `_axis_hits` 用折叠互相包含判定，模型措辞差异过大时可能漏配（与旧实现一致，测试钉住）。
4. 反馈的 feedback_actions 只看最近 20 条，极重度使用下旧反馈淡出是设计取舍。

## 7. 相关文档

- 9 步 plan 与 agent 侧行为：AGENT_DESIGN.md §5.3
- 反馈 API：API.md（POST /api/feedback）
- 专项测试：tests/test_phase6_recommendation_engine.py（含"ranker/verifier/candidates 不 import agent"的源码扫描断言）
