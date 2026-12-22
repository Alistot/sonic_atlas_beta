-- V001: 语义约束下放数据库（G28/G31）
-- review.rating 0..5、review.sentiment -1..1、review_insight.polarity -2..2
-- 此前全靠约定，无 CHECK 约束；本迁移以"12 步重建表法"补上，不改任何数据。
-- 前置条件：runner 的 pre_check 已确认现库无违规行（迁移器发现违规即拒绝执行）。

-- 视图引用 review/review_insight，表重建期间必须先摘除再复原，
-- 否则 DROP TABLE 触发 schema 重解析时报 no such table
DROP VIEW IF EXISTS v_review;

-- ===== review 重建 =====
CREATE TABLE review_new (
  id               INTEGER PRIMARY KEY,
  album_id         INTEGER NOT NULL REFERENCES album(id) ON DELETE CASCADE,
  rating           REAL CHECK (rating IS NULL OR (rating >= 0 AND rating <= 5)),
  rating_scale     REAL NOT NULL DEFAULT 5,
  body             TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  recorded_at      TEXT NOT NULL,
  supersedes_id    INTEGER REFERENCES review_new(id),
  mood_tags        TEXT,
  scene_tags       TEXT,
  would_relisten   INTEGER,
  sentiment        REAL CHECK (sentiment IS NULL OR (sentiment >= -1 AND sentiment <= 1)),
  highlight_quote  TEXT,
  complaint_quote  TEXT,
  parse_confidence REAL,
  extracted_by     TEXT,
  UNIQUE (album_id, body, created_at)
);

INSERT INTO review_new SELECT * FROM review ORDER BY id;

DROP TABLE review;
ALTER TABLE review_new RENAME TO review;

CREATE INDEX IF NOT EXISTS ix_review_album ON review(album_id);
CREATE INDEX IF NOT EXISTS ix_review_time  ON review(created_at);
CREATE INDEX IF NOT EXISTS ix_review_rating ON review(rating);

-- ===== review_insight 重建 =====
CREATE TABLE review_insight_new (
  id        INTEGER PRIMARY KEY,
  review_id INTEGER NOT NULL REFERENCES review(id) ON DELETE CASCADE,
  dim       TEXT NOT NULL,
  polarity  INTEGER NOT NULL CHECK (polarity >= -2 AND polarity <= 2),
  quote     TEXT,
  UNIQUE (review_id, dim)
);

INSERT INTO review_insight_new SELECT * FROM review_insight ORDER BY id;

DROP TABLE review_insight;
ALTER TABLE review_insight_new RENAME TO review_insight;

CREATE INDEX IF NOT EXISTS ix_insight_dim ON review_insight(dim, polarity);

-- ===== 复原视图（定义与 schema.sql 保持一致） =====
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
