"""Phase 1: 备份脚本验收测试。

scripts/backup_db.py 必须完成：
1. WAL checkpoint(TRUNCATE)
2. 冷备到 data/backups/db-backup-{stamp}.db
3. 打开备份验证：integrity_check=ok + 行数核对表输出
4. 打印行数核对表（供 DATA_MIGRATION_PLAN 验收比对）
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# DATA_MIGRATION_PLAN §4 的行数核对表基线（迁移验收用）
BASELINE = {
    "album": 8,
    "review": 13,
    "review_insight": 26,
    "preference_memory": 6,
    "rec_event": 225,
    "ingest_log": 294,
    "conversation_turn": 10,
    "rating": 8,
    "edition": 23,
    "genre": 50,
    "album_genre": 30,
    "album_artist": 8,
}


def test_backup_script_creates_verified_backup():
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "backup_db.py")],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
    )
    assert out.returncode == 0, f"备份脚本失败: {out.stderr}"

    # 找到本轮生成的备份文件
    backups_dir = ROOT / "data" / "backups"
    new_files = sorted(
        backups_dir.glob("db-backup-*.db"), key=lambda p: p.stat().st_mtime
    )
    assert new_files, "未生成 db-backup-*.db 备份文件"
    latest = new_files[-1]

    # 备份必须可打开、完整性 ok、行数与核对表一致
    conn = sqlite3.connect(latest)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        for table, expected in BASELINE.items():
            actual = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert actual >= expected, (
                f"表 {table} 行数 {actual} 低于基线 {expected}，备份不完整"
            )
    finally:
        conn.close()

    # 脚本应输出行数核对表
    assert "album" in out.stdout and "review" in out.stdout
