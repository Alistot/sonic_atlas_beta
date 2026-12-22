# KNOWN_LIMITATIONS — 已知限制与后续工作（Phase 8 收尾时点）

按 spec §21「不假装完成」纪律如实列出。每项注明现状与建议路径。

## 部分完成

1. **API 端点业务逻辑未全部下沉**（验收 #8 🟡）：
   `GET /api/albums/{id}` 的数据聚合、`POST /api/albums` 校验、`POST /api/profile/generate` 的 LLM 降级链仍在端点函数体内。chat/trace/tasks/memory 端点已薄。建议：Phase 2 路线图的 services 层拆分继续推进（profile_generate → services/profile.py）。

2. **SSE 流式覆盖范围**：recommend 流程 trace 逐事件实时推送；chat/ingest/correct 的 trace 仍为完成态一次性补发（它们的 trace 是方法内局部列表，未接 trace_sink）。接法与 RecommendAgent 相同（run() 加 trace_sink 参数）。

3. **推荐候选的创意源仍以 LLM 为主**：本地多源候选（同艺人/同流派/关系图/共现）已并入候选池，但"发现新东西"类候选仍依赖 LLM propose。外部目录（MB/iTunes）作为候选源尚未接入 collectors（verify 阶段已用）。

4. **多用户**：全库 user_id='local' 硬编码；单用户部署模型按 spec 保留。

## 已知技术债

5. **store.py 门面的 monkeypatch 垫片**：拆分后为兼容 `store.X = ...` 形式的测试补丁保留 `__setattr__` 同步机制；新增代码请直接 import repositories 子模块，勿依赖垫片。
6. **benchmark resolve 用例依赖网络不可达降级**：离线跑 ~12s（provider 尝试后失败→not_found）。可给 benchmark 加 provider 禁用开关提速。
7. **`connect()` 每次执行 schema.sql + 迁移检查**：启动开销可测（空库 <5ms），库增大后 ensure_fts_index 的 4 个 COUNT 是启动主要开销。
8. **前端 Google Fonts 外链**：离线静默退化（已有 font-display 行为），无本地兜底字体文件。
9. **`sess["history"]` 字段**：写而不读（既有遗留），保留以免破坏会话落盘结构，Phase 9 后可清理。
10. **provider_status 的 musicbrainz 口径**：默认 True + note 说明；真实可用性取决于 MBClient 运行时状态，未做动态探测。

## 明确不做（本轮范围决定）

- 鉴权/CORS/多实例部署（单机 127.0.0.1 信任边界，spec 保持单用户模型）
- 微服务化（spec 明确模块化单体）
- 向量检索（review_vec 表预留，无需求驱动不实现）
