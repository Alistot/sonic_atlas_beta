-- V004: 偏好记忆边界修复（Phase 5 / G20）——纯加列，不改数据。
-- origin_key：derive 的幂等键（模板来源），用户改 statement 不再产生副本
-- dismissed_by：区分用户手动 dismissed 与系统降级，用户的意志不被 derive 复活

ALTER TABLE preference_memory ADD COLUMN origin_key TEXT;
ALTER TABLE preference_memory ADD COLUMN dismissed_by TEXT;

-- 历史行回填：以 statement 本身作 origin_key（保持旧幂等语义）
UPDATE preference_memory SET origin_key = 'stmt:' || statement WHERE origin_key IS NULL;
