-- V002: 记忆/画像补表（G16/G19）——纯新增，不改旧表不写旧数据。

-- 口味画像快照：版本化历史，支持"我的口味怎么变了"类回看
CREATE TABLE IF NOT EXISTS profile_snapshot (
  id         INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  payload    TEXT NOT NULL,          -- JSON：结构化画像（collect() 输出）
  note       TEXT                    -- 生成来源/触发方式说明
);
CREATE INDEX IF NOT EXISTS ix_profile_snapshot_time ON profile_snapshot(created_at);

-- 身份识别留痕：resolve 顶层结果（候选/证据/来源）落盘，事后可审计一次识别
CREATE TABLE IF NOT EXISTS identity_resolution (
  id               INTEGER PRIMARY KEY,
  created_at       TEXT NOT NULL,
  session_id       TEXT,
  user_input       TEXT,
  entity_type      TEXT,              -- album / artist / track / ep / single / compilation / live
  status           TEXT NOT NULL,     -- matched / partial_match / multiple_matches / not_found
  confidence       REAL,
  canonical_entity TEXT,              -- JSON
  candidates       TEXT,              -- JSON 数组
  evidence         TEXT,              -- JSON 数组
  source_ids       TEXT               -- JSON：参与检索的 provider 及状态
);
CREATE INDEX IF NOT EXISTS ix_identity_resolution_time ON identity_resolution(created_at);
