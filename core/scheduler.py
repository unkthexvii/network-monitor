from __future__ import annotations
import asyncio
import logging
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from database.session import async_session
from database.models import Device, MinuteStat
from core.workers import ping_worker
from core.config import OFFLINE_THRESHOLD, ONLINE_THRESHOLD
from core.ping_buffer import ping_buffer
from core.device_cache import device_cache
import time

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()

_ARCHIVE_RE = re.compile(r"^archive_(\d{4})_(\d{2})\.db$")
_ARCHIVE_INDEX_DEFS = {
    "minute_stats": ("ix_minute_stats_device_minute", "(device_id, minute)"),
    "alerts": ("ix_alerts_device_created", "(device_id, created_at)"),
}
_last_integrity_result = {"status": "not_run", "checked_at": None, "details": None}


def get_last_integrity_result() -> dict:
    """Return the result of the most recent scheduled/manual integrity check."""
    return dict(_last_integrity_result)


def resolve_db_path() -> str:
    """Resolve the SQLite database path (absolute), including frozen/exe fallbacks."""
    from core.config import DATABASE_URL

    db_path = DATABASE_URL.replace("sqlite+aiosqlite:///", "") or "monitor.db"
    if not os.path.exists(db_path):
        if getattr(sys, 'frozen', False):
            alt_path = os.path.join(os.path.dirname(sys.executable), db_path)
        else:
            alt_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", db_path)
        if os.path.exists(alt_path):
            db_path = alt_path
    return os.path.abspath(db_path)


def compute_retention_cutoffs(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return (minute_stats cutoff, alerts cutoff), truncated to whole minutes.

    Minute rows are stamped at HH:MM:00. Truncating the cutoff avoids the
    boundary-minute trickle where rows at HH:MM:00 are considered older than a
    cutoff at HH:MM:37 right after cleanup.
    """
    from core.config import MINUTE_STAT_RETENTION_DAYS, EVENT_HISTORY_RETENTION_DAYS

    if now is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff_minute = (now - timedelta(days=MINUTE_STAT_RETENTION_DAYS)).replace(second=0, microsecond=0)
    cutoff_event = (now - timedelta(days=EVENT_HISTORY_RETENTION_DAYS)).replace(second=0, microsecond=0)
    return cutoff_minute, cutoff_event


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def archive_retention_start_month(now: datetime | None = None, retention_months: int | None = None):
    """Return (year, month) of the oldest archive to keep, or None if disabled.

    ``retention_months=3`` in December keeps Oct, Nov and Dec.
    """
    from core.config import ARCHIVE_RETENTION_MONTHS

    if retention_months is None:
        retention_months = ARCHIVE_RETENTION_MONTHS
    if not retention_months or retention_months <= 0:
        return None
    if now is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
    return _shift_month(now.year, now.month, -(retention_months - 1))


def prune_old_archives(archive_dir: str, now: datetime | None = None, retention_months: int | None = None) -> list:
    """Delete monthly archive files older than the retention window.

    Only files named ``archive_YYYY_MM.db`` are considered; malformed/legacy
    names are left untouched. Returns the list of removed archive filenames.
    """
    from core.config import ARCHIVE_RETENTION_MONTHS

    if retention_months is None:
        retention_months = ARCHIVE_RETENTION_MONTHS
    threshold = archive_retention_start_month(now, retention_months)
    removed = []
    if threshold is None or not os.path.isdir(archive_dir):
        return removed

    for fn in sorted(os.listdir(archive_dir)):
        m = _ARCHIVE_RE.match(fn)
        if not m:
            continue
        y, mo = int(m.group(1)), int(m.group(2))
        if not (1 <= mo <= 12):
            continue
        if (y, mo) < threshold:
            base = os.path.join(archive_dir, fn)
            for path in (base, base + "-wal", base + "-shm"):
                if os.path.isfile(path):
                    try:
                        os.remove(path)
                    except OSError as e:
                        logger.warning(f"Archive retention: failed to remove {path}: {e}")
            if not os.path.exists(base):
                removed.append(fn)

    if removed:
        logger.info(
            f"Archive retention: removed {len(removed)} old archive(s) "
            f"(keeping {retention_months} months): {removed}"
        )
    return removed


async def backup_database(db_path: str | None = None, backup_dir: str | None = None, keep: int | None = None) -> dict:
    """Create a consistent, verified copy of the main DB in ``backups/``.

    Uses ``VACUUM INTO`` so the copy is compact and transactionally consistent
    even while the app is running in WAL mode. Only the newest ``keep`` backups
    are retained (default 7).
    """
    import aiosqlite
    import shutil
    import sqlite3
    from core.config import BACKUP_RETENTION_COUNT

    if keep is None:
        keep = BACKUP_RETENTION_COUNT
    if not keep or keep < 1:
        keep = 1
    db_abs = os.path.abspath(db_path) if db_path else resolve_db_path()
    if not os.path.exists(db_abs):
        raise FileNotFoundError(f"Database not found: {db_abs}")
    if backup_dir is None:
        backup_dir = os.path.join(os.path.dirname(db_abs), "backups")
    os.makedirs(backup_dir, exist_ok=True)

    db_size = os.path.getsize(db_abs)
    free = shutil.disk_usage(backup_dir).free
    required = int(db_size * 1.1) + 16 * 1024 * 1024
    if free < required:
        raise RuntimeError(
            f"Not enough free disk space for backup: need ~{required / 1024 / 1024:.0f} MB, "
            f"only {free / 1024 / 1024:.0f} MB free"
        )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    target = os.path.join(backup_dir, f"monitor_{stamp}.db")
    suffix = 1
    while os.path.exists(target):
        target = os.path.join(backup_dir, f"monitor_{stamp}_{suffix}.db")
        suffix += 1
    target_sql = target.replace("'", "''")

    async with aiosqlite.connect(db_abs) as db:
        async with db.execute("PRAGMA busy_timeout=30000"):
            pass
        async with db.execute(f"VACUUM INTO '{target_sql}'"):
            pass

    # Verify the backup before trusting it.
    check_rows = None
    try:
        chk = sqlite3.connect("file:" + target.replace("\\", "/") + "?mode=ro", uri=True)
        try:
            check_rows = [r[0] for r in chk.execute("PRAGMA quick_check(1)").fetchall()]
        finally:
            chk.close()
    except Exception as e:
        check_rows = [f"error: {e}"]
    if check_rows != ["ok"]:
        try:
            os.remove(target)
        except OSError:
            pass
        raise RuntimeError(f"Backup verification failed: {check_rows}")

    # Retain only the newest N backups.
    pattern = re.compile(r"^monitor_\d{8}_\d{6}(?:_\d+)?\.db$")
    backups = [
        f for f in os.listdir(backup_dir)
        if pattern.match(f) and os.path.isfile(os.path.join(backup_dir, f))
    ]
    backups.sort(key=lambda f: (os.path.getmtime(os.path.join(backup_dir, f)), f))
    pruned = []
    while len(backups) > keep:
        old = backups.pop(0)
        try:
            os.remove(os.path.join(backup_dir, old))
            pruned.append(old)
        except OSError:
            pass

    size_mb = round(os.path.getsize(target) / 1024 / 1024, 1)
    logger.info(
        f"Database backup created: {os.path.basename(target)} ({size_mb} MB), "
        f"kept {len(backups)}, pruned {len(pruned)}"
    )
    return {
        "file": os.path.basename(target),
        "backup_dir": backup_dir,
        "size_mb": size_mb,
        "kept": len(backups),
        "pruned": pruned,
    }


async def _ensure_attached_archive_indexes(db, table: str):
    """Create report indexes on an attached archive database."""
    idx_name, cols = _ARCHIVE_INDEX_DEFS[table]
    await db.execute(f"CREATE INDEX IF NOT EXISTS archive.{idx_name} ON {table}{cols}")


async def _backfill_archive_indexes(archive_dir: str) -> list:
    """Ensure every retained archive DB has the report indexes."""
    import aiosqlite

    added = []
    if not os.path.isdir(archive_dir):
        return added
    for fn in sorted(os.listdir(archive_dir)):
        if not _ARCHIVE_RE.match(fn):
            continue
        path = os.path.join(archive_dir, fn)
        if not os.path.isfile(path):
            continue
        try:
            async with aiosqlite.connect(path) as adb:
                await adb.execute("PRAGMA busy_timeout=30000")
                async with adb.execute("SELECT name FROM sqlite_master WHERE type='table'") as c:
                    tables = {r[0] for r in await c.fetchall()}
                for table, (idx_name, cols) in _ARCHIVE_INDEX_DEFS.items():
                    if table not in tables:
                        continue
                    async with adb.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (idx_name,)
                    ) as c:
                        exists = await c.fetchone()
                    if not exists:
                        await adb.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table}{cols}")
                        await adb.commit()
                        added.append(f"{fn}:{idx_name}")
        except Exception as e:
            logger.warning(f"Archive index check failed for {fn}: {e}")
    if added:
        logger.info(f"Archive indexes created: {added}")
    return added

# A simple counter to manage check intervals.
# If tick % device.check_interval == 0, the device is due for a ping.
# Note: In asyncio's single-threaded event loop, this is safe due to the GIL.
# For multi-process/threading scenarios, this would need asyncio.Lock protection.
_tick = 0


def _get_tick() -> int:
    """Get current tick value (thread-safe in asyncio context)."""
    return _tick


def _increment_tick() -> int:
    """Increment tick and return new value (atomic in asyncio context)."""
    global _tick
    _tick += 1
    return _tick

def _handle_task_exception(task: asyncio.Task):
    """Callback attached to fire-and-forget tasks to log exceptions."""
    try:
        exc = task.exception()
        if exc:
            logger.error(f"Background task failed: {exc}", exc_info=exc)
    except asyncio.CancelledError:
        pass

async def schedule_pings():
    tick = _increment_tick()

    # Read device list from in-memory cache (ZERO database queries)
    enabled = await device_cache.get_enabled_devices()

    due_devices = []
    now = time.monotonic()
    for cached_dev in enabled:
        # Per-device backpressure: prevent overlapping ping cycles for the SAME device.
        # If last_ping_start > 0, a ping cycle is in progress or was orphaned.
        # Allow re-ping if elapsed > 60s (catches orphaned tasks without stalling permanently).
        elapsed = now - cached_dev.last_ping_start
        if cached_dev.last_ping_start > 0 and elapsed < 60.0:
            continue

        interval = cached_dev.check_interval

        # Fast Retry Mode (Smart Debounce)
        if (0 < cached_dev.fail_count < OFFLINE_THRESHOLD) or (0 < cached_dev.recovery_count < ONLINE_THRESHOLD):
            interval = 30

        # Spread out ping load across the interval to prevent "thundering herd" CPU spikes
        # when hundreds of devices share the exact same interval.
        offset = cached_dev.id % interval
        
        # For UNKNOWN devices (e.g. after mass import), use a minimum 10s interval
        # instead of pinging every 1-second tick, to prevent a ping storm.
        effective_interval = interval
        if cached_dev.status == "UNKNOWN":
            effective_interval = max(interval, 10)
        
        if (tick + offset) % effective_interval == 0:
            cached_dev.last_ping_start = time.monotonic()
            due_devices.append(cached_dev)

    if due_devices:
        # Fire and forget! The ping_worker will clear the is_pinging flag when done.
        # Store the task reference and attach an exception handler to prevent
        # "Task exception was never retrieved" errors.
        task = asyncio.create_task(ping_worker(due_devices))
        task.add_done_callback(_handle_task_exception)


async def aggregate_minute_stats():
    """
    Aggregate ping data from the in-memory PingBuffer into minute_stats.
    Runs every 60 seconds.

    This replaces the old RawPing-based SQL aggregation with a pure-RAM
    computation, reducing database load by ~98%.
    """
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        minute_start = now.replace(second=0, microsecond=0) - timedelta(minutes=1)

        # Atomically grab and clear the buffer
        snapshot = await ping_buffer.flush()

        if not snapshot:
            return

        async with async_session() as session:
            # Get check_interval from cache (no DB query needed)
            stats_to_add = []
            for device_id, samples in snapshot.items():
                if not samples:
                    continue

                total = len(samples)
                online = sum(1 for s in samples if s.status == "ONLINE")
                offline = total - online

                # Single-pass computation — avoids 2 intermediate lists and 4 traversals
                total_lat = 0.0
                count_lat = 0
                min_latency = float('inf')
                max_latency = 0.0
                total_loss = 0.0
                count_loss = 0
                for s in samples:
                    if s.latency_ms is not None and s.latency_ms > 0:
                        if count_lat == 0:
                            min_latency = s.latency_ms
                            max_latency = s.latency_ms
                        else:
                            if s.latency_ms < min_latency:
                                min_latency = s.latency_ms
                            if s.latency_ms > max_latency:
                                max_latency = s.latency_ms
                        total_lat += s.latency_ms
                        count_lat += 1
                    if s.packet_loss is not None:
                        total_loss += s.packet_loss
                        count_loss += 1

                avg_latency = total_lat / count_lat if count_lat else 0.0
                avg_loss = total_loss / count_loss if count_loss else 0.0
                if count_lat == 0:
                    min_latency = 0.0

                cached_dev = await device_cache.get_device(device_id)
                check_interval = cached_dev.check_interval if cached_dev else 60

                # Uptime calculation (debounce-aware)
                if total == 0:
                    uptime_pct = 0.0
                elif online == 0:
                    uptime_pct = 0.0
                elif offline == 0:
                    uptime_pct = 100.0
                else:
                    fast_retry_fails = min(offline, OFFLINE_THRESHOLD)
                    normal_fails = max(0, offline - OFFLINE_THRESHOLD)
                    # During debounce, fast retry interval is 30s. So each failure represents 30s of downtime.
                    downtime_seconds = (fast_retry_fails * 30) + (normal_fails * check_interval)
                    downtime_seconds = min(downtime_seconds, 60)
                    uptime_pct = max(0.0, (60 - downtime_seconds) / 60 * 100)

                stats_to_add.append(MinuteStat(
                    device_id=device_id,
                    minute=minute_start,
                    avg_latency=avg_latency,
                    min_latency=min_latency,
                    max_latency=max_latency,
                    packet_loss=avg_loss,
                    uptime_percent=uptime_pct,
                ))

            # Bulk insert all MinuteStat records in one commit
            if stats_to_add:
                session.add_all(stats_to_add)
                await session.commit()
                logger.info(f"Aggregated minute stats for {len(stats_to_add)} devices (from RAM)")

    except Exception as e:
        logger.error(f"aggregate_minute_stats failed: {e}", exc_info=True)


async def refresh_device_cache():
    """Periodically refresh device cache from DB to pick up adds/removes."""
    try:
        await device_cache.refresh_from_db()
    except Exception as e:
        logger.error(f"Device cache refresh failed: {e}", exc_info=True)


async def cleanup_sessions():
    """Remove expired sessions from the in-memory session store."""
    try:
        from core.auth import session_store
        removed = session_store.cleanup()
        if removed:
            logger.info(f"Session cleanup: removed {removed} expired session(s)")
    except Exception as e:
        logger.error(f"Session cleanup failed: {e}", exc_info=True)


async def cleanup_old_data():
    """Create a backup, archive old records into monthly DBs, then delete from
    main in batches. Also prunes archive files beyond the retention window and
    ensures archive report indexes exist.

    Returns a dict with per-table summary. Raises on failure so the scheduler
    and /api/diag/cleanup report the real error instead of silently leaving
    old rows behind.
    """
    import calendar
    import aiosqlite
    from core.config import ARCHIVE_RETENTION_MONTHS

    db_abs = resolve_db_path()
    archive_dir = os.path.join(os.path.dirname(db_abs), "archives")
    os.makedirs(archive_dir, exist_ok=True)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff_minute, cutoff_event = compute_retention_cutoffs(now)
    retention_threshold = archive_retention_start_month(now)

    # Snapshot the main DB before any destructive work. Failing to create a
    # verified backup aborts cleanup rather than deleting rows unprotected.
    backup_info = await backup_database(db_abs)

    # Remove archive files older than the retention window before doing work.
    pruned_archives = prune_old_archives(archive_dir, now=now)

    # Delete in bounded batches to keep WAL/transaction size manageable.
    DELETE_BATCH_SIZE = 100_000

    result = {
        "backup": backup_info,
        "archives": {
            "retention_months": ARCHIVE_RETENTION_MONTHS,
            "pruned": pruned_archives,
        },
    }
    async with aiosqlite.connect(db_abs) as db:
        await db.execute("PRAGMA busy_timeout=30000")
        await db.execute("PRAGMA journal_size_limit=67108864")
        for table, cutoff, col in [
            ("minute_stats", cutoff_minute, "minute"),
            ("alerts", cutoff_event, "created_at"),
        ]:
            cutoff_s = cutoff.strftime("%Y-%m-%d %H:%M:%S")
            async with db.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} < ?", (cutoff_s,)) as c:
                total_before = (await c.fetchone())[0]

            if not total_before:
                async with db.execute(f"SELECT COUNT(*) FROM {table}") as c:
                    after = (await c.fetchone())[0]
                result[table] = {"deleted": 0, "remaining": after, "archived_months": []}
                continue

            # Get distinct months that have old data
            async with db.execute(
                f"SELECT DISTINCT strftime('%Y-%m', {col}) FROM {table} WHERE {col} < ? ORDER BY 1", (cutoff_s,)
            ) as c:
                months = [row[0] for row in await c.fetchall()]

            archived_months = []
            discarded_months = []
            for ym in months:
                year, month = map(int, ym.split('-'))
                # Months outside the archive retention window are deleted
                # directly instead of being archived and immediately pruned.
                if retention_threshold is not None and (year, month) < retention_threshold:
                    discarded_months.append(ym)
                    continue

                _, last_day = calendar.monthrange(year, month)
                month_start = f"{year}-{month:02d}-01 00:00:00"
                month_end = f"{year}-{month:02d}-{last_day} 23:59:59"

                # Must match core/archive_query.py naming: archive_YYYY_MM.db
                archive_path = os.path.join(archive_dir, f"archive_{year}_{month:02d}.db")
                archive_path_sql = archive_path.replace("'", "''")

                # Copy only rows that are about to be deleted (< cutoff).
                # Older rows already archived on previous runs (and removed
                # from main) must be preserved, so never wipe the month.
                # The unique index + INSERT OR IGNORE makes a retry after a
                # crash between archive and delete idempotent.
                await db.execute(f"ATTACH DATABASE '{archive_path_sql}' AS archive")
                try:
                    await db.execute(
                        f"CREATE TABLE IF NOT EXISTS archive.{table} AS SELECT * FROM main.{table} WHERE 0"
                    )
                    await db.execute(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS archive.ux_{table}_id ON {table}(id)"
                    )
                    await _ensure_attached_archive_indexes(db, table)
                    await db.execute(
                        f"INSERT OR IGNORE INTO archive.{table} "
                        f"SELECT * FROM main.{table} "
                        f"WHERE {col} >= ? AND {col} <= ? AND {col} < ?",
                        (month_start, month_end, cutoff_s),
                    )
                    await db.commit()
                finally:
                    try:
                        await db.execute("DETACH DATABASE archive")
                    except Exception:
                        pass
                archived_months.append(ym)

            # Delete old rows from main in batches, checkpointing between
            # batches so the WAL does not grow to gigabytes.
            deleted = 0
            while True:
                cur = await db.execute(
                    f"DELETE FROM {table} WHERE rowid IN ("
                    f"SELECT rowid FROM {table} WHERE {col} < ? ORDER BY rowid LIMIT ?)",
                    (cutoff_s, DELETE_BATCH_SIZE),
                )
                await db.commit()
                n = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                await cur.close()
                if n == 0:
                    break
                deleted += n
                ck = await db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                await ck.close()

            async with db.execute(f"SELECT COUNT(*) FROM {table}") as c:
                after = (await c.fetchone())[0]
            table_result = {
                "deleted": deleted,
                "remaining": after,
                "archived_months": archived_months,
            }
            if discarded_months:
                table_result["discarded_months"] = discarded_months
            result[table] = table_result

    # Ensure all retained archives (including pre-existing ones) have the
    # report indexes needed for fast device/history queries.
    result["archives"]["indexes_added"] = await _backfill_archive_indexes(archive_dir)
    return result


async def run_wal_checkpoint():
    """Periodic WAL truncation to prevent unbounded growth."""
    from sqlalchemy import text
    try:
        async with async_session() as session:
            await session.execute(text("PRAGMA wal_checkpoint(PASSIVE)"))
            logger.debug("Executed SQLite WAL checkpoint (PASSIVE)")
    except Exception as e:
        logger.error(f"WAL checkpoint failed: {e}", exc_info=True)


async def vacuum_db():
    """
    Weekly VACUUM to physically reclaim disk space after cleanup deletes old rows.

    In WAL mode, VACUUM writes the rebuilt database into the WAL and the main
    file only shrinks after a TRUNCATE checkpoint when no other connections
    hold old snapshots. This function pauses the scheduler, disposes the
    SQLAlchemy connection pool, runs VACUUM + wal_checkpoint(TRUNCATE) on a
    dedicated connection, then resumes the scheduler.

    Raises on failure so callers (scheduler logs, /api/diag/vacuum) see the
    real error instead of a false "completed" status.
    """
    import shutil
    import tempfile
    import aiosqlite
    from apscheduler.schedulers.base import STATE_RUNNING
    from database.session import dispose_engine

    db_abs = resolve_db_path()
    if not os.path.exists(db_abs):
        raise FileNotFoundError(f"Database not found: {db_abs}")
    db_size = os.path.getsize(db_abs)
    # VACUUM builds a temporary copy roughly the size of the database.
    # Check both the DB volume and the temp volume before starting.
    free_db = shutil.disk_usage(os.path.dirname(db_abs)).free
    free_tmp = shutil.disk_usage(tempfile.gettempdir()).free
    free = min(free_db, free_tmp)
    required = int(db_size * 1.1) + 64 * 1024 * 1024
    if free < required:
        raise RuntimeError(
            f"Not enough free disk space for VACUUM: need ~{required / 1024 / 1024:.0f} MB, "
            f"only {free / 1024 / 1024:.0f} MB free"
        )

    paused = False
    ck = None
    try:
        try:
            should_pause = scheduler.state == STATE_RUNNING
        except Exception:
            should_pause = False
        if should_pause:
            scheduler.pause()
            paused = True
        # Close pooled connections so no reader/writer blocks the truncate
        # checkpoint. New sessions will reconnect once maintenance is done.
        await dispose_engine()
        await asyncio.sleep(0.3)
        async with aiosqlite.connect(db_abs) as db:
            async with db.execute("PRAGMA busy_timeout=30000"):
                pass
            async with db.execute("PRAGMA optimize"):
                pass
            async with db.execute("VACUUM"):
                pass
            await db.commit()
            # An in-flight ping_worker task (started before the scheduler was
            # paused) or a concurrent read can briefly hold a WAL snapshot, in
            # which case TRUNCATE returns busy immediately. Dispose the pool
            # again and retry until all snapshots are gone so the physical file
            # (not only the WAL) is actually shrunk.
            for attempt in range(10):
                await dispose_engine()
                async with db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as c:
                    ck = await c.fetchone()
                if ck and ck[0] == 0:
                    break
                await asyncio.sleep(0.3)
        logger.info(f"Database vacuum completed (checkpoint={ck})")
    except Exception as e:
        logger.error(f"Database vacuum failed: {e}", exc_info=True)
        raise
    finally:
        if paused:
            try:
                scheduler.resume()
            except Exception as e:
                logger.warning(f"Failed to resume scheduler after vacuum: {e}")

    size_after = os.path.getsize(db_abs)
    return {
        "db_size_mb": round(size_after / 1024 / 1024, 1),
        "checkpoint": list(ck) if ck is not None else None,
    }


async def integrity_check():
    """Run PRAGMA quick_check and log/store the result (scheduled weekly)."""
    import aiosqlite

    global _last_integrity_result
    db_abs = resolve_db_path()
    checked_at = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    try:
        async with aiosqlite.connect(db_abs) as db:
            await db.execute("PRAGMA busy_timeout=30000")
            async with db.execute("PRAGMA quick_check(20)") as c:
                rows = [r[0] for r in await c.fetchall()]
    except Exception as e:
        rows = [f"error: {e}"]
    ok = rows == ["ok"]
    _last_integrity_result = {
        "status": "ok" if ok else "error",
        "checked_at": checked_at,
        "details": None if ok else rows,
    }
    if ok:
        logger.info("Database integrity check: ok")
    else:
        logger.error(f"Database integrity check FAILED: {rows}")
    return dict(_last_integrity_result)


async def purge_logs():
    """Remove stale crash.log from working directory.

    app.log and snmp_failures.log are single files rewritten in place by
    RewritingFileHandler (no .1/.2 rotation backups), so there is nothing to
    purge for them. Only crash.log (one-shot dump) is cleaned here.
    """
    import time as time_module

    try:
        cutoff = time_module.time() - (72 * 3600)  # keep crash.log for 3 days
        crash_path = os.path.join(os.getcwd(), "crash.log")
        if os.path.isfile(crash_path):
            try:
                if os.stat(crash_path).st_mtime < cutoff:
                    os.remove(crash_path)
                    logger.info("Log purge: removed stale crash.log")
            except OSError:
                pass
    except Exception as e:
        logger.error(f"Log purge failed: {e}", exc_info=True)


async def memory_cleanup():
    """Periodic memory cleanup — force GC, clear stale SSE clients, and reset
    the SNMP engine if RSS exceeds a safety threshold.

    The singleton SnmpEngine with lookupMib=False prevents unbounded MIB cache
    growth, so this is purely a safety net for unexpected memory conditions."""
    import gc
    import api.stream as stream_module

    # Clear stale SSE clients
    await stream_module._cleanup_stale_clients()

    # Force garbage collection
    collected = gc.collect()
    logger.info(f"Memory cleanup: GC collected {collected} objects")

    # Safety net: if RSS still exceeds threshold after GC, reset the
    # SNMP engine to free any accumulated transport/MIB state.
    _RSS_THRESHOLD_MB = 300
    try:
        import psutil
        rss_mb = psutil.Process().memory_info().rss / (1024 * 1024)
        if rss_mb > _RSS_THRESHOLD_MB:
            logger.warning(
                f"RSS {rss_mb:.0f} MB exceeds threshold ({_RSS_THRESHOLD_MB} MB), "
                f"resetting SNMP engine"
            )
            from core.snmp_engine import reset_snmp_engine
            await reset_snmp_engine()
    except Exception as ex:
        logger.warning(f"Memory threshold check failed (non-fatal): {ex}")


def start_scheduler():
    from core.snmp_engine import poll_all_devices

    # Schedule the ping polling every 1 second
    scheduler.add_job(schedule_pings, 'interval', seconds=1, id='ping_poller')

    # Schedule aggregation every 1 minute
    scheduler.add_job(aggregate_minute_stats, 'interval', minutes=1, id='minute_aggregator')

    # Refresh device cache every 30 seconds
    scheduler.add_job(refresh_device_cache, 'interval', seconds=30, id='device_cache_refresh')

    # Truncate WAL every 5 minutes
    scheduler.add_job(run_wal_checkpoint, 'interval', minutes=5, id='wal_checkpoint')

    # SNMP Polling every 5 minutes
    scheduler.add_job(poll_all_devices, 'interval', minutes=5, id='snmp_poller')

    # Daily database cleanup at 2 AM (creates verified backup, archives, prunes old archives)
    scheduler.add_job(cleanup_old_data, 'cron', hour=2, minute=0, id='db_cleanup')

    # Weekly vacuum to physically reclaim disk space — Sunday 3 AM (low traffic)
    scheduler.add_job(vacuum_db, 'cron', day_of_week=6, hour=3, minute=0, id='db_vacuum')

    # Weekly integrity check — Sunday 4 AM
    scheduler.add_job(integrity_check, 'cron', day_of_week=6, hour=4, minute=0, id='db_integrity_check')

    # Hourly cleanup of stale crash.log
    scheduler.add_job(purge_logs, 'interval', hours=1, id='log_purge')

    # Session cleanup every 6 hours
    scheduler.add_job(cleanup_sessions, 'interval', hours=6, id='session_cleanup')

    # Memory cleanup every 5 minutes — force GC, clear stale SSE clients,
    # reset SNMP engine if RSS exceeds safety threshold
    scheduler.add_job(memory_cleanup, 'interval', minutes=5, id='memory_cleanup')

    scheduler.start()
    logger.info("Scheduler started: ping_poller (1s), minute_aggregator (1m), cache_refresh (30s), wal_checkpoint (5m), snmp_poller (5m), memory_cleanup (5m, includes SNMP engine reset on RSS > 300MB), db_cleanup (daily 2AM, backup + archive prune), db_vacuum (Sun 3AM), db_integrity_check (Sun 4AM), log_purge (1h)")

def shutdown_scheduler():
    """Gracefully shut down the scheduler and release all resources."""
    scheduler.shutdown(wait=False)

    # Flush any buffered ping data so it isn't lost on restart
    import asyncio as _asyncio
    try:
        loop = _asyncio.get_event_loop()
        if loop.is_running():
            _asyncio.ensure_future(ping_buffer.flush())
    except Exception:
        pass

    logger.info("Scheduler shut down")
