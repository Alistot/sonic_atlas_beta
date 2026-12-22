# API — HTTP 接口参考

> 以 `src/server.py` 当前代码为准（26 个路由，含静态首页）。服务绑定 127.0.0.1，端口默认 8765（`./run.sh`），无鉴权（本地信任边界设计）。
> 通用约定：成功响应含 `"ok": true`；校验/不存在类错误为 `{"ok": false, "error": "..."}` + 400/404；需要二次确认的删除类操作返回 409 + `need_confirm`。

## 1. 端点总表

| # | 方法 | 路径 | 说明 | 成功响应要点 | 错误码 |
|---|---|---|---|---|---|
| 1 | GET | `/` | 前端首页（web/index.html） | FileResponse | 404（index.html 不存在） |
| 2 | GET | `/api/health` | 健康检查 | ok、llm.describe()、external（provider_status）、counts（各表行数）、fts 状态、log_file、tools 清单 | - |
| 3 | POST | `/api/chat` | 对话主入口，**SSE 流式** | text/event-stream，见 §2 | SSE error 事件 |
| 4 | GET | `/api/tasks/{task_id}/trace` | 单条任务执行轨迹 | `{ok, trace}` | 404 |
| 5 | GET | `/api/tasks` | 轨迹列表（query: session_id?, limit≤200，默认 50） | `{ok, traces}` | - |
| 6 | GET | `/api/export.xlsx` | 评价导出 Excel 下载 | FileResponse（xlsx） | 500 |
| 7 | GET | `/api/albums` | 曲库列表（query: limit，默认 50，按评分序） | `{ok, albums: [AlbumCard...]}` | - |
| 8 | GET | `/api/albums/{album_id}` | 专辑档案聚合：基础事实 + 别名 + 曲目 + 曲目评价 + 外部 ID | `{ok, album}` | 404 |
| 9 | POST | `/api/albums` | 手动创建本地专辑实体（body: title 必填，artist/year/genres/alias 可选） | `{ok, album_id, created, album}` | 400（title 空） |
| 10 | POST | `/api/albums/{album_id}/aliases` | 加别名（body: alias 必填，source 默认 "user"） | `{ok, aliases}` | 404 / 400（alias 空） |
| 11 | POST | `/api/albums/{album_id}/track-reviews` | 加曲目评价（body: track_title、body 必填；rating、track_id 可选） | `{ok, track_review_id, track_reviews}` | 404 / 400 |
| 12 | POST | `/api/albums/{album_id}/delete` | 删专辑（body: confirm）。confirm=false → 409 预检（title + reviews 条数）；true 执行，删前落 JSON 备份 | `{ok, backup}` | 404 / 409 |
| 13 | GET | `/api/preferences` | 长期偏好（query: include_dismissed=true、refresh=true——默认先幂等重算推断项） | `{ok, memories}` | - |
| 14 | POST | `/api/preferences` | 手工写入偏好（body: statement 必填；kind=taste、polarity=1、basis=explicit、confidence、evidence_review_ids） | `{ok, id, created}` | 400（inferred 证据 <2 由存储层 raise） |
| 15 | PATCH | `/api/preferences/{memory_id}` | 修改偏好（body: statement/kind/polarity/status/confidence 任意子集） | `{ok, memory}` | 400（status 只允许 active/dismissed）/ 404 |
| 16 | DELETE | `/api/preferences/{memory_id}` | 删除偏好 | `{ok, deleted}` | 404 |
| 17 | GET | `/api/profile` | 用户画像：结构化统计 + 规则综述（query: refresh=true，不调模型） | `{ok, stats, top_genres, ..., summary}` | 500 |
| 18 | POST | `/api/profile/generate` | 生成画像：有模型时 narrative 由 LLM 撰写（source="llm"），离线退规则综述（source="rule"，note 说明） | `{ok, ..., narrative, source, note}` | 500 |
| 19 | GET | `/api/relationships` | 音乐关系（query: entity?、relationship_type?） | `{ok, relationships}` | - |
| 20 | POST | `/api/relationships` | 添加关系（body: source_entity、target_entity、relationship_type 必填；source/source_url/confidence 可选） | `{ok, id}` | 400 |
| 21 | GET | `/api/reviews` | 评价管理列表：全部评价版本带专辑信息与是否当前生效（query: limit，默认 300） | `{ok, reviews}` | - |
| 22 | POST | `/api/reviews/{review_id}/delete` | 删单条评价（body: confirm）。false → 409 预检；true 执行（可只删一次改口），删前落 JSON 备份 | `{ok, ...}` | 404 / 409 |
| 23 | POST | `/api/feedback` | 推荐反馈回写（body: album_id 或 mb_rg_id 二选一必填；action ∈ accepted/rejected/ignored，默认 ignored；note 可选）。更新最近一次 rec_event 并同步 album_stats | `{ok, recorded, updated_event}` | 400 |
| 24 | GET | `/api/memory/snapshots` | 口味画像快照列表含完整 payload（query: limit≤500，默认 100），时间倒序 | `{ok, snapshots}` | - |
| 25 | POST | `/api/memory/snapshot` | 手动生成一份画像快照（query: note?） | `{ok, snapshot_id, stats}` | - |
| 26 | GET | `/api/memory/snapshots/{snapshot_id}/diff` | 两份快照对比（query: against? 缺省取相邻旧快照） | `{ok, diff}` | 404（快照不存在）；最早快照无可比对象时 200 + `{ok:false, reason}` |

## 2. SSE 事件类型（POST /api/chat）

请求体：`{"message": "...", "session_id": "default"}`。响应为 `text/event-stream`，每条事件 `data: {json}\n\n`（ensure_ascii=false；响应头带 Cache-Control: no-cache、X-Accel-Buffering: no）。

事件顺序固定：`intent → task → trace* → message → done`；异常时以 `error` 事件收尾。

| type | 载荷 | 说明 |
|---|---|---|
| intent | `{intent, confidence, source}` | 路由结果（source: "rule" / "llm"） |
| task | `{task_id, intent}` | AgentTask 创建（task_id 即 trace 查询键） |
| tool / plan | trace 事件原文 | **Phase 6 流式语义**：recommend 流程 trace 边执行边推（agent 写入 task.trace 共享列表，编排层每 0.15s 轮询增量推送）；chat/ingest/correct 的 trace 在完成后、message 之前一次性补发 |
| message | `{text, data, intent, mode}` | 最终回复正文与 data（mode = LLM provider 标识） |
| done | `{at}` | 本轮结束时间戳 |
| error | `{message}` | 模型调用失败（LLMError）或真实异常回传（`类型: 信息`），不吞 |

plan 事件形如 `{"type":"plan","goal":...,"mode":"same_coordinate","steps":[...],"source":"rule"}`；tool 事件形如 `{"type":"tool","tool":"verify","digest":"...","ok":true,"ms":123}`。

## 3. 请求示例（curl）

```bash
# 健康检查
curl -s http://127.0.0.1:8765/api/health | python3 -m json.tool

# 对话（SSE 流式）
curl -N -X POST http://127.0.0.1:8765/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"听了 Rosalía 的 LUX，我给 4.5 分","session_id":"default"}'

# 查任务轨迹（task_id 来自 SSE 的 task 事件）
curl -s http://127.0.0.1:8765/api/tasks/<task_id>/trace
curl -s 'http://127.0.0.1:8765/api/tasks?session_id=default&limit=10'

# 曲库
curl -s 'http://127.0.0.1:8765/api/albums?limit=20'
curl -s http://127.0.0.1:8765/api/albums/3

# 手动建专辑 + 别名 + 曲目评价
curl -X POST http://127.0.0.1:8765/api/albums \
  -H 'Content-Type: application/json' \
  -d '{"title":"LUX","artist":"Rosalía","year":2025,"genres":["art pop"],"alias":"露"}'
curl -X POST http://127.0.0.1:8765/api/albums/9/aliases \
  -H 'Content-Type: application/json' -d '{"alias":"Lux"}'
curl -X POST http://127.0.0.1:8765/api/albums/9/track-reviews \
  -H 'Content-Type: application/json' \
  -d '{"track_title":"Death Is Not the End","body":"结尾的神来之笔","rating":4.5}'

# 删除专辑（两步：预检 409 → confirm=true 执行）
curl -X POST http://127.0.0.1:8765/api/albums/9/delete \
  -H 'Content-Type: application/json' -d '{"confirm":false}'
curl -X POST http://127.0.0.1:8765/api/albums/9/delete \
  -H 'Content-Type: application/json' -d '{"confirm":true}'

# 偏好记忆
curl -s 'http://127.0.0.1:8765/api/preferences?refresh=true'
curl -X POST http://127.0.0.1:8765/api/preferences \
  -H 'Content-Type: application/json' \
  -d '{"statement":"偏爱制作细致的专辑","kind":"taste","polarity":1,"basis":"explicit"}'
curl -X PATCH http://127.0.0.1:8765/api/preferences/4 \
  -H 'Content-Type: application/json' -d '{"status":"dismissed"}'
curl -X DELETE http://127.0.0.1:8765/api/preferences/4

# 画像
curl -s http://127.0.0.1:8765/api/profile
curl -X POST http://127.0.0.1:8765/api/profile/generate

# 关系
curl -s 'http://127.0.0.1:8765/api/relationships?relationship_type=same_artist'
curl -X POST http://127.0.0.1:8765/api/relationships \
  -H 'Content-Type: application/json' \
  -d '{"source_entity":"album:1","target_entity":"album:2","relationship_type":"same_artist","source":"user"}'

# 推荐反馈
curl -X POST http://127.0.0.1:8765/api/feedback \
  -H 'Content-Type: application/json' \
  -d '{"album_id":5,"action":"accepted","note":"已加入歌单"}'

# 记忆快照
curl -s http://127.0.0.1:8765/api/memory/snapshots
curl -X POST 'http://127.0.0.1:8765/api/memory/snapshot?note=年末盘点'
curl -s 'http://127.0.0.1:8765/api/memory/snapshots/7/diff'

# 导出 Excel
curl -sOJ http://127.0.0.1:8765/api/export.xlsx
```

## 4. 与前端的关系

前端（web/）经统一 fetch 层（web/js/api.js）访问以上端点并解析 SSE；`GET /` 与 `/static/index.html` 均可取到首页，styles/js 子目录另挂静态层。前端未接线的端点（POST /api/albums、aliases、track-reviews、relationships）见审计 G37，属已知缺口。

## 5. 相关文档

- chat 流程内部机制：AGENT_DESIGN.md §3.4/§7
- 反馈语义：RECOMMENDATION_ENGINE.md §5
- 快照 diff 细节：MEMORY_DESIGN.md §3
