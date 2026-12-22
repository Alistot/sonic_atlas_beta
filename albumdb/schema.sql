-- AlbumDB schema v1
-- 设计纪律：
--   1) 事实层 / 判断层 / 行为层 三层分表，互不覆盖
--   2) 评分一律 score + scale_max 成对存
--   3) 评价 append-only，改口用 supersedes_id 串链
--   4) 推荐次数不落 album 表，存 rec_event 明细
--   5) 收 EP / Live / Compilation / Soundtrack：不设类型白名单，只记录类型

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- ============ 事实层 ============

CREATE TABLE IF NOT EXISTS album (
  id                    INTEGER PRIMARY KEY,
  user_id               TEXT NOT NULL DEFAULT 'local',
  mb_rg_id              TEXT,                       -- MusicBrainz release-group（可空，允许先记后补）
  title                 TEXT NOT NULL,
  title_norm            TEXT NOT NULL,
  primary_type          TEXT,                       -- Album / EP / Single / Broadcast ...
  secondary_types       TEXT,                       -- JSON 数组：Live / Compilation / Soundtrack / Remix ...
  first_release_date    TEXT,                       -- 保留原始精度 1991-09-24 / 1991-09 / 1991
  date_precision        INTEGER,                    -- 0=日 1=月 2=年 3=未知
  release_year          INTEGER,
  primary_country       TEXT,                       -- ISO-3166-1 alpha2，见 country_source
  country_source        TEXT,                       -- artist / edition / unknown（抽样会偏，必须记来源）
  artist_country        TEXT,                       -- 艺人所属国，用于交叉校验
  countries             TEXT,                       -- JSON 数组，抽样到的版本国家集合
  primary_language      TEXT,                       -- ISO-639-3，取不到就是 'unknown'
  language_confidence   TEXT,                       -- high / medium / unknown
  disambiguation        TEXT,                       -- MB 消歧注释
  artist_display        TEXT,
  status                TEXT NOT NULL DEFAULT 'confirmed',  -- confirmed / draft（MB 抓取失败先落 draft）
  origin                TEXT NOT NULL DEFAULT 'musicbrainz', -- musicbrainz / resolver / manual（从哪条路进来的）
  metadata_completeness INTEGER NOT NULL DEFAULT 0, -- 0-100，缺字段时降权用
  mb_fetched_at         TEXT,
  mb_payload_hash       TEXT,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_album_mb   ON album(mb_rg_id) WHERE mb_rg_id IS NOT NULL;
CREATE INDEX        IF NOT EXISTS ix_album_tn   ON album(title_norm);
CREATE INDEX        IF NOT EXISTS ix_album_year ON album(release_year);
CREATE INDEX        IF NOT EXISTS ix_album_genre_year ON album(primary_type, release_year);

CREATE TABLE IF NOT EXISTS artist (
  id            INTEGER PRIMARY KEY,
  mb_artist_id  TEXT UNIQUE,
  name          TEXT NOT NULL,
  name_norm     TEXT NOT NULL,
  sort_name     TEXT,
  country       TEXT,
  disambiguation TEXT
);
CREATE INDEX IF NOT EXISTS ix_artist_norm ON artist(name_norm);

CREATE TABLE IF NOT EXISTS album_artist (
  album_id  INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  artist_id INTEGER NOT NULL REFERENCES artist(id) ON DELETE CASCADE,
  role      TEXT NOT NULL DEFAULT 'main',   -- main / featured / composer
  position  INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (album_id, artist_id, role)
);
CREATE INDEX IF NOT EXISTS ix_aa_artist ON album_artist(artist_id);

CREATE TABLE IF NOT EXISTS genre (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,   -- 归一后的规范名
  parent      TEXT,
  display_zh  TEXT
);

CREATE TABLE IF NOT EXISTS genre_alias (
  alias      TEXT PRIMARY KEY,        -- 归一 key
  canonical  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS album_genre (
  album_id   INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  genre_id   INTEGER NOT NULL REFERENCES genre(id) ON DELETE CASCADE,
  source     TEXT NOT NULL DEFAULT 'mb',  -- mb / user / agent
  vote_count INTEGER NOT NULL DEFAULT 0,  -- MB 社区票数，当权重用
  is_primary INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (album_id, genre_id, source)
);
CREATE INDEX IF NOT EXISTS ix_ag_genre ON album_genre(genre_id);

CREATE TABLE IF NOT EXISTS edition (
  id              INTEGER PRIMARY KEY,
  album_id        INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  mb_release_id   TEXT UNIQUE,
  title           TEXT,
  country_codes   TEXT,        -- JSON 数组
  release_date    TEXT,
  date_precision  INTEGER,
  status          TEXT,        -- Official / Bootleg / Promotion ...
  label           TEXT,
  catalog_number  TEXT,
  format          TEXT,        -- CD / Vinyl / Digital Media
  barcode         TEXT,
  track_count     INTEGER,
  language        TEXT,        -- release.text-representation.language，常为 NULL
  script          TEXT,
  is_primary      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_edition_album ON edition(album_id);

-- 多源评分：MB 单一源也要带 scale_max，永不裸存分数
CREATE TABLE IF NOT EXISTS rating (
  id          INTEGER PRIMARY KEY,
  album_id    INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  source      TEXT NOT NULL,          -- mb / user
  score       REAL NOT NULL,
  scale_max   REAL NOT NULL,
  score_norm  REAL NOT NULL,          -- 0..1，跨源聚合只用它
  votes_count INTEGER NOT NULL DEFAULT 0,
  confidence  TEXT,                   -- high / low（votes < 20 记 low）
  url         TEXT,
  fetched_at  TEXT NOT NULL,
  UNIQUE (album_id, source)
);

-- ============ 判断层 ============

CREATE TABLE IF NOT EXISTS review (
  id               INTEGER PRIMARY KEY,
  album_id         INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  rating           REAL,                       -- 5 星制，0.5 步长
  rating_scale     REAL NOT NULL DEFAULT 5,
  body             TEXT NOT NULL,
  created_at       TEXT NOT NULL,              -- 评价时间（用户说的那个时间，不一定是入库时间）
  recorded_at      TEXT NOT NULL,              -- 实际入库时间
  supersedes_id    INTEGER REFERENCES review(id),  -- 改口串链，绝不 UPDATE
  mood_tags        TEXT,                       -- JSON 数组
  scene_tags       TEXT,                       -- JSON 数组
  would_relisten   INTEGER,                    -- 0/1/NULL 未知
  sentiment        REAL,                       -- -1..1
  highlight_quote  TEXT,                       -- 最正面的原话
  complaint_quote  TEXT,                       -- 最负面的原话
  parse_confidence REAL,                       -- agent 抽取置信度
  extracted_by     TEXT,                       -- agent 标识 / 版本
  UNIQUE (album_id, body, created_at)          -- 同一句话同一天不重复入库
);
CREATE INDEX IF NOT EXISTS ix_review_album ON review(album_id);
CREATE INDEX IF NOT EXISTS ix_review_time  ON review(created_at);
CREATE INDEX IF NOT EXISTS ix_review_rating ON review(rating);

-- 维度级信号：说"好在哪、差在哪"的部分，推荐理由要引用它
CREATE TABLE IF NOT EXISTS review_insight (
  id        INTEGER PRIMARY KEY,
  review_id INTEGER NOT NULL REFERENCES review(id) ON DELETE CASCADE,
  dim       TEXT NOT NULL,        -- production / lyrics / vocals / energy / coherence / originality / songwriting
  polarity  INTEGER NOT NULL,     -- -2..2
  quote     TEXT,
  UNIQUE (review_id, dim)
);
CREATE INDEX IF NOT EXISTS ix_insight_dim ON review_insight(dim, polarity);

-- 中文可检索：trigram 分词，LIKE '%词%' 也能走索引
CREATE VIRTUAL TABLE IF NOT EXISTS review_fts USING fts5(
  body, album_title, artist_name,
  tokenize='trigram'
);

CREATE TABLE IF NOT EXISTS tag (
  id     INTEGER PRIMARY KEY,
  name   TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL DEFAULT 'user'
);
CREATE TABLE IF NOT EXISTS album_tag (
  album_id INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  tag_id   INTEGER NOT NULL REFERENCES tag(id) ON DELETE CASCADE,
  PRIMARY KEY (album_id, tag_id)
);

-- ============ 行为层 ============

CREATE TABLE IF NOT EXISTS rec_event (
  id              INTEGER PRIMARY KEY,
  album_id        INTEGER REFERENCES album(id) ON DELETE CASCADE,  -- 库外推荐可为空
  mb_rg_id        TEXT,             -- 库外候选靠它标识，避免为了记一笔就入库
  recommended_at  TEXT NOT NULL,
  session_id      TEXT,
  trigger         TEXT,             -- review / query / serendipity / cold_start
  rank            INTEGER,
  score           REAL,
  score_breakdown TEXT,             -- JSON，解释"为什么推它"
  reason_text     TEXT,
  user_action     TEXT,             -- shown / accepted / rejected / ignored
  action_at       TEXT,
  feedback_note   TEXT
);
CREATE INDEX IF NOT EXISTS ix_rec_album ON rec_event(album_id, recommended_at);
CREATE INDEX IF NOT EXISTS ix_rec_time  ON rec_event(recommended_at);

-- 物化统计：随时可由 rec_event 重建，不是唯一真相
CREATE TABLE IF NOT EXISTS album_stats (
  album_id           INTEGER PRIMARY KEY REFERENCES album(id) ON DELETE CASCADE,
  recommend_count    INTEGER NOT NULL DEFAULT 0,
  last_recommended_at TEXT,
  shown_count        INTEGER NOT NULL DEFAULT 0,
  accept_count       INTEGER NOT NULL DEFAULT 0,
  reject_count       INTEGER NOT NULL DEFAULT 0,
  ignore_count       INTEGER NOT NULL DEFAULT 0,
  ignore_streak      INTEGER NOT NULL DEFAULT 0,
  updated_at         TEXT
);

-- ============ 审计 / 缓存 ============

CREATE TABLE IF NOT EXISTS mb_cache (
  url        TEXT PRIMARY KEY,
  endpoint   TEXT,
  body       TEXT NOT NULL,
  fetched_at TEXT NOT NULL,
  ttl_seconds INTEGER NOT NULL DEFAULT 604800
);

CREATE TABLE IF NOT EXISTS ingest_log (
  id         INTEGER PRIMARY KEY,
  kind       TEXT NOT NULL,     -- mb_search / mb_fetch / review_parse / manual
  ref        TEXT,
  status     TEXT NOT NULL,     -- ok / error / retry
  detail     TEXT,
  latency_ms INTEGER,
  created_at TEXT NOT NULL
);

-- ============ 便捷视图 ============

CREATE VIEW IF NOT EXISTS v_review AS
SELECT r.id            AS review_id,
       r.album_id,
       a.title,
       a.release_year,
       a.primary_type,
       a.primary_country,
       a.primary_language,
       a.artist_display,
       r.rating,
       r.body,
       r.created_at,
       r.sentiment,
       r.would_relisten,
       r.mood_tags,
       (SELECT group_concat(g.name, ', ')
          FROM album_genre ag JOIN genre g ON g.id = ag.genre_id
         WHERE ag.album_id = a.id) AS genres,
       (SELECT MAX(rating.score / rating.scale_max)
          FROM rating WHERE rating.album_id = a.id AND rating.source = 'mb') AS mb_rating_norm,
       (SELECT group_concat(i.dim || ':' || i.polarity, ' ')
          FROM review_insight i WHERE i.review_id = r.id) AS dims
  FROM review r JOIN album a ON a.id = r.album_id;

-- 偏好快照：由 analysis/preference_analyzer 定期重算，供推荐 plan 直接读
CREATE TABLE IF NOT EXISTS preference_profile (
  id         INTEGER PRIMARY KEY,
  user_id    TEXT NOT NULL DEFAULT 'local',
  payload    TEXT NOT NULL,          -- JSON：主力流派、厌恶面、维度偏好、口味漂移
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_pref_time ON preference_profile(created_at);

-- 向量索引预留：配置了 embedding 端点才写入，默认走 FTS5 BM25
CREATE TABLE IF NOT EXISTS review_vec (
  review_id  INTEGER PRIMARY KEY REFERENCES review(id) ON DELETE CASCADE,
  model      TEXT NOT NULL,
  dim        INTEGER NOT NULL,
  vec        BLOB NOT NULL,
  created_at TEXT NOT NULL
);


-- ============ Sonic Atlas 2.0：内部身份 / 曲目 / 资料 / 对话 ============

-- 外部标识映射：内部 album.id 才是唯一身份，mb_rg_id 只是其中一条外部 ID。
-- MusicBrainz 没收的专辑也能先建本地实体，之后补上 MB ID。
CREATE TABLE IF NOT EXISTS album_external_id (
  album_id    INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  source      TEXT NOT NULL,            -- musicbrainz / itunes / discogs / spotify
  external_id TEXT NOT NULL,
  url         TEXT,
  title       TEXT,
  artist      TEXT,
  fetched_at  TEXT NOT NULL,
  PRIMARY KEY (album_id, source, external_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_album_ext ON album_external_id(source, external_id);

-- 曲目表：资料层事实，来自外部目录（iTunes / Discogs / Spotify / MB）
CREATE TABLE IF NOT EXISTS track (
  id          INTEGER PRIMARY KEY,
  album_id    INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  disc        INTEGER NOT NULL DEFAULT 1,
  position    INTEGER NOT NULL,
  title       TEXT NOT NULL,
  duration_ms INTEGER,
  source      TEXT,
  external_id TEXT,
  UNIQUE (album_id, disc, position, title)
);
CREATE INDEX IF NOT EXISTS ix_track_album ON track(album_id, disc, position);

-- 资料缓存：每条资料都带来源、URL、抓取时间与置信度，可追溯、可复用
CREATE TABLE IF NOT EXISTS album_research (
  id           INTEGER PRIMARY KEY,
  entity_key   TEXT NOT NULL,            -- fold(artist)|norm_title(title)
  album_id     INTEGER REFERENCES album(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL,            -- identity / tracklist / review / background
  content      TEXT,
  source       TEXT,                     -- musicbrainz / itunes / pitchfork / rateyourmusic / tavily
  source_url   TEXT,
  retrieved_at TEXT NOT NULL,
  confidence   REAL,
  payload      TEXT                      -- JSON：分数、BNM、曲目数组等结构化字段
);
CREATE INDEX IF NOT EXISTS ix_research_key ON album_research(entity_key, kind);

-- 对话轮次：落盘保存，SESSIONS 内存清空后还能续上上下文
CREATE TABLE IF NOT EXISTS conversation_turn (
  id         INTEGER PRIMARY KEY,
  session_id TEXT NOT NULL,
  role       TEXT NOT NULL,              -- user / assistant
  content    TEXT NOT NULL,
  intent     TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_turn_session ON conversation_turn(session_id, id);

-- ============ Sonic Atlas 2.1：别名 / 偏好记忆 / 音乐关系 / 曲目评价 ============

-- 标题别名：原文标题、译名、缩写、不同语言标题都指同一张（Resolve 先查它）
CREATE TABLE IF NOT EXISTS album_alias (
  id         INTEGER PRIMARY KEY,
  album_id   INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  alias      TEXT NOT NULL,
  alias_norm TEXT NOT NULL,
  source     TEXT NOT NULL DEFAULT 'user',   -- user / mb / resolver
  created_at TEXT NOT NULL,
  UNIQUE (album_id, alias_norm)
);
CREATE INDEX IF NOT EXISTS ix_alias_norm ON album_alias(alias_norm);

-- 偏好记忆：从多条评价归纳出的长期偏好，与一次性对话内容严格分开。
-- basis=inferred 必须带 >=2 条 evidence_review_ids；basis=explicit 才允许单条。
CREATE TABLE IF NOT EXISTS preference_memory (
  id                  INTEGER PRIMARY KEY,
  user_id             TEXT NOT NULL DEFAULT 'local',
  statement           TEXT NOT NULL,
  kind                TEXT NOT NULL DEFAULT 'taste',   -- taste / aversion / exploration
  polarity            INTEGER NOT NULL DEFAULT 1,      -- 1 正向 / -1 负向
  basis               TEXT NOT NULL DEFAULT 'inferred', -- explicit / inferred
  confidence          REAL NOT NULL DEFAULT 0.6,
  evidence_review_ids TEXT NOT NULL DEFAULT '[]',     -- JSON 数组
  status              TEXT NOT NULL DEFAULT 'active',  -- active / dismissed
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL,
  UNIQUE (user_id, kind, statement)
);

-- 音乐关系：艺人/专辑/场景之间的可追溯关系，初期用 SQLite，不引入图数据库
CREATE TABLE IF NOT EXISTS music_relationship (
  id                INTEGER PRIMARY KEY,
  source_entity     TEXT NOT NULL,
  target_entity     TEXT NOT NULL,
  relationship_type TEXT NOT NULL,   -- member_of / influenced_by / scene_peer / produced_by / ...
  source            TEXT,
  source_url        TEXT,
  confidence        REAL,
  created_at        TEXT NOT NULL,
  UNIQUE (source_entity, target_entity, relationship_type)
);
CREATE INDEX IF NOT EXISTS ix_rel_source ON music_relationship(source_entity);
CREATE INDEX IF NOT EXISTS ix_rel_target ON music_relationship(target_entity);

-- 曲目级评价：允许对单曲独立打分，挂在专辑之下
CREATE TABLE IF NOT EXISTS track_review (
  id          INTEGER PRIMARY KEY,
  album_id    INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  track_id    INTEGER REFERENCES track(id) ON DELETE SET NULL,
  track_title TEXT NOT NULL,
  rating      REAL,
  body        TEXT NOT NULL,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_track_review_album ON track_review(album_id);

-- 会话状态：把 last_album / pending 这类跨轮上下文落盘，进程重启后仍能接上
CREATE TABLE IF NOT EXISTS session_state (
  session_id TEXT NOT NULL,
  key        TEXT NOT NULL,
  value      TEXT NOT NULL,              -- JSON
  updated_at TEXT NOT NULL,
  PRIMARY KEY (session_id, key)
);

INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('version', '5');

