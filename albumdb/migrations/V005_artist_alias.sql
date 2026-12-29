-- V005: 艺人别名表 —— 中文译名/昵称/拼写变体 → 目录通用写法的学习闭环。
-- 来源 source: builtin(内置表) / llm(LLM 归一) / user_confirmed(用户确认候选后回写)。
-- 用户确认过的别名下次走确定性路径，不再依赖 LLM。
CREATE TABLE IF NOT EXISTS artist_alias (
  id          INTEGER PRIMARY KEY,
  alias_norm  TEXT NOT NULL UNIQUE,
  alias       TEXT NOT NULL,
  canonical   TEXT NOT NULL,
  source      TEXT NOT NULL DEFAULT 'llm',
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_artist_alias_norm ON artist_alias(alias_norm);
