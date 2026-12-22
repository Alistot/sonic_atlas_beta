#!/usr/bin/env python3
"""数据库备份脚本（Phase 1 地基）。

流程：WAL checkpoint(TRUNCATE) → 冷备到 data/backups/db-backup-{stamp}.db
     → 打开备份验证 integrity_check → 输出行数核对表（DATA_MIGRATION_PLAN §4）。

用法：python scripts/backup_db.py [--source data/albums.db]
退出码：0 成功；非 0 失败（任何校验不过即失败，不静默）。
"""
from __future__ import annotations

import argparse
import datetime
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 行数核对表：键为表名；这些表是用户资产，迁移/备份后不得低于该基线
BASELINE_TABLES = [
    "album",
    "artist",
    "review",
    "review_insight",
    "preference_memory",
    "rec_event",
    "ingest_log",
    "conversation_turn",
    "rating",
    "edition",
    "genre",
    "album_genre",
    "album_artist",
    "track",
    "track_review",
    "music_relationship",
    "album_alias",
    "session_state",
]


def checkpoint_wal(db_path: Path) -> None:
    """对源库做 WAL checkpoint，保证随后的文件复制即完整一致状态。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def verify_backup(backup_path: Path) -> list[tuple[str, int]]:
    """验证备份：可打开、integrity ok、核对表行数。返回行数表。"""
    conn = sqlite3.connect(backup_path)
    rows: list[tuple[str, int]] = []
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise SystemExit(f"备份完整性校验失败: {result} ({backup_path})")
        for table in BASELINE_TABLES:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if exists else 0
            rows.append((table, count))
    finally:
        conn.close()
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="备份 albums.db 并验证")
    parser.add_argument(
        "--source",
        default=str(ROOT / "data" / "albums.db"),
        help="源数据库路径",
    )
    args = parser.parse_args()

    src = Path(args.source)
    if not src.exists():
        print(f"错误：源数据库不存在 {src}", file=sys.stderr)
        return 2

    backups_dir = ROOT / "data" / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)

    # 1. checkpoint
    checkpoint_wal(src)

    # 2. 冷备
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = backups_dir / f"db-backup-{stamp}.db"
    shutil.copy2(src, dst)

    # 3. 验证 + 行数核对表
    rows = verify_backup(dst)
    print(f"备份完成: {dst}")
    print("行数核对表:")
    for table, count in rows:
        print(f"  {table}: {count}")
    print("integrity_check: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
