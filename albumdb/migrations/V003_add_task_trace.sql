-- V003: 任务执行轨迹落表（Phase 3 / G12）——纯新增，不改旧表。
-- trace 只记录动作、输入输出引用、耗时、错误计数，不存模型私有推理。

CREATE TABLE IF NOT EXISTS task_trace (
  id                INTEGER PRIMARY KEY,
  task_id           TEXT NOT NULL UNIQUE,       -- orchestrator 生成的任务标识
  session_id        TEXT,
  agent             TEXT,                        -- 执行的 agent 名
  intent            TEXT,
  status            TEXT NOT NULL DEFAULT 'done',  -- done / failed / partial
  steps             TEXT,                        -- JSON 数组：[{name,status,duration_ms,...}]
  evidence          TEXT,                        -- JSON 数组：证据引用
  llm_calls         INTEGER NOT NULL DEFAULT 0,
  provider_calls    INTEGER NOT NULL DEFAULT 0,
  total_duration_ms INTEGER NOT NULL DEFAULT 0,
  error_summary     TEXT,                        -- 失败时的简短摘要（不含堆栈细节）
  created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_task_trace_session ON task_trace(session_id, created_at);
