"""Tests for maintenance features: retention, archive pruning/indexes, backups,
physical VACUUM, integrity checks, and single-file log rewriting."""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import core.config as config
from core.log_handlers import RewritingFileHandler
from core import scheduler as sched


def _db_url(path) -> str:
    return "sqlite+aiosqlite:///" + str(path).replace("\\", "/")


def _make_schema(con: sqlite3.Connection):
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS minute_stats (
            id INTEGER PRIMARY KEY,
            device_id INTEGER,
            minute DATETIME,
            avg_latency FLOAT,
            min_latency FLOAT,
            max_latency FLOAT,
            packet_loss FLOAT,
            uptime_percent FLOAT
        );
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY,
            device_id INTEGER,
            alert_type VARCHAR,
            message VARCHAR,
            created_at DATETIME
        );
        """
    )
    con.commit()


def _ms(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S")


# ── Cutoff + archive retention helpers ───────────────────────────────────────

def test_compute_retention_cutoffs_truncates_to_minute(monkeypatch):
    monkeypatch.setattr(config, "MINUTE_STAT_RETENTION_DAYS", 7)
    monkeypatch.setattr(config, "EVENT_HISTORY_RETENTION_DAYS", 90)
    now = datetime(2026, 12, 25, 13, 32, 37, 123456)
    cutoff_ms, cutoff_alerts = sched.compute_retention_cutoffs(now)
    assert cutoff_ms == datetime(2026, 12, 18, 13, 32, 0)
    assert cutoff_alerts == datetime(2026, 9, 26, 13, 32, 0)


def test_archive_retention_start_month_handles_year_boundary(monkeypatch):
    assert sched.archive_retention_start_month(datetime(2026, 12, 25), 3) == (2026, 10)
    assert sched.archive_retention_start_month(datetime(2026, 2, 1), 3) == (2025, 12)
    assert sched.archive_retention_start_month(datetime(2026, 1, 31), 3) == (2025, 11)
    assert sched.archive_retention_start_month(datetime(2026, 12, 25), 0) is None


def test_prune_old_archives_keeps_last_three_months(tmp_path):
    arch = tmp_path / "archives"
    arch.mkdir()
    names = [
        "archive_2026_06.db", "archive_2026_07.db", "archive_2026_08.db",
        "archive_2026_09.db", "archive_2026_10.db", "archive_2026_11.db",
        "archive_2026_12.db",
    ]
    for name in names:
        (arch / name).write_bytes(b"x")
    (arch / "archive_2026_09.db-wal").write_bytes(b"w")
    # Legacy malformed name (hyphen) must be left alone.
    (arch / "archive_2026-07.db").write_bytes(b"x")

    removed = sched.prune_old_archives(
        str(arch), now=datetime(2026, 12, 25), retention_months=3
    )
    assert removed == [
        "archive_2026_06.db", "archive_2026_07.db",
        "archive_2026_08.db", "archive_2026_09.db",
    ]
    remaining = sorted(p.name for p in arch.iterdir())
    assert "archive_2026_10.db" in remaining
    assert "archive_2026_11.db" in remaining
    assert "archive_2026_12.db" in remaining
    assert "archive_2026_09.db" not in remaining
    assert "archive_2026_09.db-wal" not in remaining
    assert "archive_2026-07.db" in remaining  # ignored legacy name


def test_prune_old_archives_disabled_when_zero(tmp_path):
    arch = tmp_path / "archives"
    arch.mkdir()
    (arch / "archive_2020_01.db").write_bytes(b"x")
    assert sched.prune_old_archives(str(arch), now=datetime(2026, 12, 25), retention_months=0) == []
    assert (arch / "archive_2020_01.db").exists()


# ── Backups ──────────────────────────────────────────────────────────────────

def test_backup_database_creates_verified_copy_and_prunes(tmp_path, monkeypatch):
    db = tmp_path / "monitor.db"
    con = sqlite3.connect(db)
    _make_schema(con)
    con.execute("INSERT INTO alerts (id, device_id, alert_type, message, created_at) VALUES (1, 1, 'OFFLINE', 'x', '2026-12-01 00:00:00')")
    con.commit()
    con.close()

    monkeypatch.setattr(config, "BACKUP_RETENTION_COUNT", 2)
    infos = [asyncio.run(sched.backup_database(str(db))) for _ in range(3)]
    backups = sorted((tmp_path / "backups").glob("monitor_*.db"))
    assert len(backups) == 2
    assert infos[-1]["kept"] == 2
    assert infos[-1]["pruned"]
    for b in backups:
        c = sqlite3.connect(b)
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 1
        c.close()


# ── Cleanup end-to-end ───────────────────────────────────────────────────────

def test_cleanup_backup_archive_indexes_and_retention(tmp_path, monkeypatch):
    db = tmp_path / "monitor.db"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    now = now.replace(microsecond=0)

    con = sqlite3.connect(db)
    _make_schema(con)
    # Minute rows: recent (<7d), 40d (within 3-month archive window), 130d (outside)
    recent_minute = now - timedelta(days=1)
    arch_minute = now - timedelta(days=40)
    old_minute = now - timedelta(days=130)
    con.executemany(
        "INSERT INTO minute_stats (id, device_id, minute, avg_latency, min_latency, max_latency, packet_loss, uptime_percent) VALUES (?,?,?,?,?,?,?,?)",
        [
            (1, 7, _ms(recent_minute), 1, 1, 1, 0, 100),
            (2, 7, _ms(arch_minute), 2, 2, 2, 0, 100),
            (3, 7, _ms(old_minute), 3, 3, 3, 0, 100),
            (4, 7, _ms(old_minute - timedelta(minutes=1)), 3, 3, 3, 0, 100),
        ],
    )
    # Alert rows: recent (<90d), old (>90d)
    recent_alert = now - timedelta(days=10)
    old_alert = now - timedelta(days=100)
    con.executemany(
        "INSERT INTO alerts (id, device_id, alert_type, message, created_at) VALUES (?,?,?,?,?)",
        [
            (1, 7, "OFFLINE", "recent", _ms(recent_alert)),
            (2, 7, "OFFLINE", "old", _ms(old_alert)),
        ],
    )
    con.commit()
    con.close()

    # Pre-existing archive for an older retained month without report indexes
    arch_dir = tmp_path / "archives"
    arch_dir.mkdir()
    # Pick a retained month (-1 or -2) distinct from the archive created for
    # arch_minute (40 days ago); on the 1st-3rd of a month both land in -2.
    arch_ym_tuple = (arch_minute.year, arch_minute.month)
    prev_ym = sched._shift_month(now.year, now.month, -2)
    if prev_ym == arch_ym_tuple:
        prev_ym = sched._shift_month(now.year, now.month, -1)
    old_archive_fn = f"archive_{prev_ym[0]}_{prev_ym[1]:02d}.db"
    ac = sqlite3.connect(arch_dir / old_archive_fn)
    _make_schema(ac)
    ac.execute("INSERT INTO minute_stats (id, device_id, minute, avg_latency, min_latency, max_latency, packet_loss, uptime_percent) VALUES (99, 7, ?, 1,1,1,0,100)", (_ms(arch_minute),))
    ac.commit()
    ac.close()

    monkeypatch.setattr(config, "DATABASE_URL", _db_url(db))
    monkeypatch.setattr(config, "MINUTE_STAT_RETENTION_DAYS", 7)
    monkeypatch.setattr(config, "EVENT_HISTORY_RETENTION_DAYS", 90)
    monkeypatch.setattr(config, "ARCHIVE_RETENTION_MONTHS", 3)
    monkeypatch.setattr(config, "BACKUP_RETENTION_COUNT", 2)

    res = asyncio.run(sched.cleanup_old_data())

    assert res["minute_stats"]["deleted"] == 3
    assert res["minute_stats"]["remaining"] == 1
    assert res["alerts"]["deleted"] == 1
    assert res["alerts"]["remaining"] == 1

    arch_ym = arch_minute.strftime("%Y-%m")
    assert res["minute_stats"]["archived_months"] == [arch_ym]
    assert res["minute_stats"]["discarded_months"] == [old_minute.strftime("%Y-%m")]
    assert res["alerts"]["archived_months"] == []  # 100d old is outside 3-month archive window
    assert res["alerts"]["discarded_months"] == [old_alert.strftime("%Y-%m")]

    # Backup was created and verified
    assert res["backup"]["file"].startswith("monitor_")
    assert (tmp_path / "backups" / res["backup"]["file"]).exists()

    # New archive exists with rows + unique id index + report index
    new_arch = arch_dir / f"archive_{arch_ym.replace('-', '_')}.db"
    assert new_arch.exists()
    c = sqlite3.connect(new_arch)
    assert c.execute("SELECT COUNT(*) FROM minute_stats").fetchone()[0] == 1
    idx = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "ux_minute_stats_id" in idx
    assert "ix_minute_stats_device_minute" in idx
    c.close()

    # Pre-existing archive got its missing report index backfilled
    c = sqlite3.connect(arch_dir / old_archive_fn)
    idx = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "ix_minute_stats_device_minute" in idx
    assert "ix_alerts_device_created" in idx
    c.close()

    # Outside-retention month must not have been archived
    old_arch = arch_dir / f"archive_{old_minute.strftime('%Y_%m')}.db"
    assert not old_arch.exists()

    # Backup retention: run twice more, only newest 2 remain
    asyncio.run(sched.cleanup_old_data())
    asyncio.run(sched.cleanup_old_data())
    backups = list((tmp_path / "backups").glob("monitor_*.db"))
    assert len(backups) == 2


# ── Vacuum physical shrink ───────────────────────────────────────────────────

def test_vacuum_db_physically_shrinks_wal_db(tmp_path, monkeypatch):
    db = tmp_path / "monitor.db"
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE payload (id INTEGER PRIMARY KEY, body TEXT)")
    body = "x" * 2000
    con.executemany("INSERT INTO payload (body) VALUES (?)", [(body,) for _ in range(2000)])
    con.commit()
    con.execute("DELETE FROM payload WHERE id % 10 != 0")
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    size_before = os.path.getsize(db)
    assert size_before > 1_000_000

    monkeypatch.setattr(config, "DATABASE_URL", _db_url(db))
    res = asyncio.run(sched.vacuum_db())
    size_after = os.path.getsize(db)
    assert size_after < size_before
    assert res["checkpoint"][0] == 0
    c = sqlite3.connect(db)
    assert c.execute("PRAGMA freelist_count").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM payload").fetchone()[0] == 200
    c.close()


# ── Integrity check ──────────────────────────────────────────────────────────

def test_integrity_check_ok_and_error(tmp_path, monkeypatch):
    db = tmp_path / "monitor.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    con.commit()
    con.close()
    monkeypatch.setattr(config, "DATABASE_URL", _db_url(db))
    res = asyncio.run(sched.integrity_check())
    assert res["status"] == "ok"
    assert sched.get_last_integrity_result()["status"] == "ok"

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a sqlite database" * 100)
    monkeypatch.setattr(config, "DATABASE_URL", _db_url(bad))
    res = asyncio.run(sched.integrity_check())
    assert res["status"] == "error"
    assert res["details"]


# ── Single-file log rewriting ────────────────────────────────────────────────

def test_rewriting_file_handler_truncates_in_place(tmp_path):
    log_path = tmp_path / "app.log"
    log_path.write_text("OLD CONTENT THAT MUST BE CLEARED\n" * 100, encoding="utf-8")

    fmt = logging.Formatter("%(message)s")
    handler = RewritingFileHandler(str(log_path), maxBytes=200, encoding="utf-8")
    handler.setFormatter(fmt)

    def emit(msg):
        rec = logging.LogRecord("test", logging.INFO, __file__, 1, msg, (), None)
        handler.emit(rec)

    emit("A" * 100)
    assert "A" * 100 in log_path.read_text(encoding="utf-8")
    assert "OLD CONTENT" not in log_path.read_text(encoding="utf-8")

    emit("B" * 100)  # would exceed 200 -> truncates same file and writes B only
    text = log_path.read_text(encoding="utf-8")
    assert "B" * 100 in text
    assert "A" * 100 not in text

    emit("C" * 100)
    text = log_path.read_text(encoding="utf-8")
    assert "C" * 100 in text
    assert "B" * 100 not in text
    assert os.path.getsize(log_path) <= 200
    # Never creates numbered rotation files
    assert sorted(p.name for p in tmp_path.iterdir()) == ["app.log"]
    handler.close()
