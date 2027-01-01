"""On-demand SNMP + LLDP snapshot helpers and single-flight bulk refresh.

The bulk refresh fetches SNMP and LLDP-MIB data for every SNMP-enabled device
from a background task so the HTTP request returns immediately (no long-held
connection competing with the SSE stream). Progress is published over SSE at
most once per PROGRESS_INTERVAL_SECONDS plus a single completion event, so a
large device set never floods client queues. Each device is committed
independently: failures keep the previous snapshot and never abort the job.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import select

from database.models import Device, DeviceStatus

logger = logging.getLogger(__name__)

# Minimum seconds between progress SSE events during a bulk refresh.
# Short jobs emit only the completion event.
PROGRESS_INTERVAL_SECONDS = 1.0

# Distinguishes this server process so clients can reset job-id ordering after
# a restart (job ids restart from 1 in each process).
INSTANCE_ID = uuid.uuid4().hex[:12]

ProgressPublisher = Callable[[str, Dict[str, Any]], Any]


@dataclass
class BulkRefreshState:
    """Mutable state for the single bulk refresh job (serialized via to_dict)."""

    instance_id: str = INSTANCE_ID
    job_id: int = 0
    running: bool = False
    total: int = 0
    completed: int = 0
    snmp_updated: int = 0
    snmp_failed: int = 0
    lldp_updated: int = 0
    lldp_failed: int = 0
    lldp_skipped: int = 0
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    duration_s: Optional[float] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "job_id": self.job_id,
            "running": self.running,
            "total": self.total,
            "completed": self.completed,
            "snmp_updated": self.snmp_updated,
            "snmp_failed": self.snmp_failed,
            "lldp_updated": self.lldp_updated,
            "lldp_failed": self.lldp_failed,
            "lldp_skipped": self.lldp_skipped,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_s": self.duration_s,
            "error": self.error,
        }


_state = BulkRefreshState()
_job_counter = 0
_task: Optional[asyncio.Task] = None


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_bulk_refresh_state() -> Dict[str, Any]:
    """Return a JSON-safe snapshot of the current/last bulk refresh job."""
    return _state.to_dict()


def reset_bulk_refresh_state() -> None:
    """Reset module state (tests only; cancel any running job first)."""
    global _state, _job_counter, _task
    _state = BulkRefreshState()
    _job_counter = 0
    _task = None


def apply_snmp_snapshot(
    status: DeviceStatus,
    data: Dict[str, Any],
    now: Optional[datetime] = None,
) -> DeviceStatus:
    """Replace all SNMP snapshot fields on a DeviceStatus row."""
    if now is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
    status.sys_name = data.get("sys_name")
    status.sys_contact = data.get("sys_contact")
    status.sys_location = data.get("sys_location")
    status.sys_descr = data.get("sys_descr")
    status.sys_uptime = data.get("sys_uptime")
    status.client_count = data.get("client_count")
    status.ap_count = data.get("ap_count")
    status.serial_number = data.get("serial_number")
    status.snmp_custom_data = data.get("custom_data")
    status.snmp_updated_at = now
    return status


def apply_lldp_snapshot(
    status: DeviceStatus,
    supported: bool,
    neighbors: Any,
    now: Optional[datetime] = None,
) -> DeviceStatus:
    """Store an LLDP-MIB snapshot on a DeviceStatus row."""
    if now is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
    supported = bool(supported)
    if not supported or not isinstance(neighbors, list):
        neighbors = []
    status.lldp_data = json.dumps({"supported": supported, "neighbors": neighbors})
    status.lldp_updated_at = now
    return status


async def get_or_create_status(session, device_id: int) -> DeviceStatus:
    """Return the DeviceStatus row for a device, creating it if missing."""
    status = await session.get(DeviceStatus, device_id)
    if status is None:
        status = DeviceStatus(device_id=device_id, status="UNKNOWN", fail_count=0)
        session.add(status)
    return status


async def load_snmp_devices(session) -> List[Dict[str, Any]]:
    """Load SNMP-enabled device settings as plain dicts for a bulk refresh.

    Credentials are kept only in memory for the fetch; they are never logged
    or included in state/SSE payloads.
    """
    result = await session.execute(
        select(
            Device.id,
            Device.name,
            Device.ip_address,
            Device.device_type,
            Device.snmp_version,
            Device.snmp_community,
            Device.snmp_v3_user,
            Device.snmp_v3_auth,
            Device.snmp_v3_priv,
        )
        .where(Device.snmp_version.in_(("v2c", "v3")))
        .order_by(Device.id)
    )
    devices: List[Dict[str, Any]] = []
    for row in result:
        devices.append({
            "id": row.id,
            "name": row.name,
            "ip_address": row.ip_address,
            "device_type": row.device_type,
            "snmp_version": row.snmp_version,
            "community": row.snmp_community,
            "v3_user": row.snmp_v3_user,
            "v3_auth": row.snmp_v3_auth,
            "v3_priv": row.snmp_v3_priv,
        })
    return devices


async def _fetch_device(device: Dict[str, Any]) -> Dict[str, Any]:
    """Fetch SNMP then LLDP for one device; never raises.

    LLDP is skipped when the SNMP query fails (no response): querying LLDP on
    an unreachable/wrong-credential device would only add timeouts.
    """
    from core import snmp_engine

    device_id = device["id"]
    device_ip = device["ip_address"]
    result: Dict[str, Any] = {
        "device_id": device_id,
        "snmp_ok": False,
        "snmp_data": None,
        "lldp_ok": False,
        "lldp_data": None,
        "lldp_skipped": False,
    }

    snmp_data = None
    try:
        snmp_data = await snmp_engine.fetch_snmp_data(
            device_ip=device_ip,
            snmp_version=device["snmp_version"],
            community=device["community"],
            v3_user=device["v3_user"],
            v3_auth=device["v3_auth"],
            v3_priv=device["v3_priv"],
            device_type=device["device_type"],
            device_name=device["name"],
        )
    except Exception as exc:
        logger.warning(
            "Bulk SNMP refresh error for device %s (%s): %s",
            device_id, device_ip, exc,
        )

    if not isinstance(snmp_data, dict):
        result["lldp_skipped"] = True
        return result
    result["snmp_ok"] = True
    result["snmp_data"] = snmp_data

    try:
        raw_lldp = await snmp_engine.fetch_lldp_neighbors(
            device_ip=device_ip,
            snmp_version=device["snmp_version"],
            community=device["community"],
            v3_user=device["v3_user"],
            v3_auth=device["v3_auth"],
            v3_priv=device["v3_priv"],
        )
        if isinstance(raw_lldp, dict):
            supported = bool(raw_lldp.get("supported"))
            neighbors = raw_lldp.get("neighbors")
            if not supported or not isinstance(neighbors, list):
                neighbors = []
            result["lldp_ok"] = True
            result["lldp_data"] = {"supported": supported, "neighbors": neighbors}
        else:
            logger.warning(
                "Bulk LLDP refresh invalid result for device %s (%s)",
                device_id, device_ip,
            )
    except Exception as exc:
        logger.warning(
            "Bulk LLDP refresh failed for device %s (%s): %s",
            device_id, device_ip, exc,
        )

    return result


async def _apply_result(session, result: Dict[str, Any]) -> bool:
    """Persist one device's fetched snapshot; returns False on DB error.

    Nothing is written (and no status row is created) when both fetches failed,
    so a failed refresh always leaves the previous snapshot untouched.
    """
    if not (result["snmp_ok"] or result["lldp_ok"]):
        return True
    try:
        status = await get_or_create_status(session, result["device_id"])
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if result["snmp_ok"] and isinstance(result["snmp_data"], dict):
            apply_snmp_snapshot(status, result["snmp_data"], now=now)
        if result["lldp_ok"] and isinstance(result["lldp_data"], dict):
            payload = result["lldp_data"]
            apply_lldp_snapshot(
                status,
                bool(payload.get("supported")),
                payload.get("neighbors"),
                now=now,
            )
        await session.commit()
        return True
    except Exception as exc:
        try:
            await session.rollback()
        except Exception:
            pass
        logger.warning(
            "Bulk refresh DB update failed for device %s: %s",
            result["device_id"], exc,
        )
        return False


def _count_result(state: BulkRefreshState, result: Dict[str, Any], applied: bool) -> None:
    if result["snmp_ok"] and applied:
        state.snmp_updated += 1
    else:
        state.snmp_failed += 1
    if result["lldp_skipped"]:
        state.lldp_skipped += 1
    elif result["lldp_ok"] and applied:
        state.lldp_updated += 1
    else:
        state.lldp_failed += 1
    state.completed += 1


async def _publish(
    publisher: Optional[ProgressPublisher],
    event: str,
    state: BulkRefreshState,
) -> None:
    if publisher is None:
        return
    try:
        await publisher(event, state.to_dict())
    except Exception as exc:
        # SSE delivery must never fail or delay the refresh itself.
        logger.warning("Bulk refresh SSE publish failed (non-fatal): %s", exc)


async def _run_bulk_job(
    state: BulkRefreshState,
    snapshots: List[Dict[str, Any]],
    session_factory,
    publisher: Optional[ProgressPublisher],
    concurrency: int,
) -> None:
    global _task
    started_mono = time.monotonic()
    last_progress_at = started_mono
    cancelled = False
    pending = deque(snapshots)
    results: asyncio.Queue = asyncio.Queue(maxsize=max(1, concurrency * 2))

    async def worker() -> None:
        # A small fixed worker pool: fetching stays bounded by concurrency
        # without creating one task per device for large device sets.
        while pending:
            device = pending.popleft()
            try:
                result = await _fetch_device(device)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Bulk refresh worker error for device %s: %s",
                    device["id"], exc,
                )
                result = {
                    "device_id": device["id"],
                    "snmp_ok": False,
                    "snmp_data": None,
                    "lldp_ok": False,
                    "lldp_data": None,
                    "lldp_skipped": True,
                }
            await results.put(result)

    workers = [
        asyncio.create_task(worker())
        for _ in range(min(concurrency, len(snapshots)))
    ]
    try:
        if session_factory is None:
            from database.session import async_session as session_factory
        async with session_factory() as session:
            for _ in range(state.total):
                result = await results.get()
                applied = await _apply_result(session, result)
                _count_result(state, result, applied)
                now_mono = time.monotonic()
                if (
                    PROGRESS_INTERVAL_SECONDS <= 0
                    or now_mono - last_progress_at >= PROGRESS_INTERVAL_SECONDS
                ) and state.completed < state.total:
                    last_progress_at = now_mono
                    await _publish(publisher, "snmp_refresh_progress", state)
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception as exc:
        logger.error("Bulk SNMP + LLDP refresh job failed: %s", exc, exc_info=True)
        state.error = "Bulk refresh failed unexpectedly"
    finally:
        for task in workers:
            if not task.done():
                task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        state.running = False
        state.finished_at = _iso_now()
        state.duration_s = round(time.monotonic() - started_mono, 2)
        try:
            if not cancelled:
                await _publish(publisher, "snmp_refresh_complete", state)
        finally:
            if _task is asyncio.current_task():
                _task = None


def _on_bulk_job_done(task: asyncio.Task) -> None:
    global _task
    if _task is task:
        _task = None
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.error("Bulk refresh task crashed: %s", exc, exc_info=exc)


def start_bulk_refresh(
    snapshots: List[Dict[str, Any]],
    *,
    session_factory=None,
    publisher: Optional[ProgressPublisher] = None,
    concurrency: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Start the single-flight bulk refresh; returns initial state or None.

    Returns None when another bulk refresh is already running or there are no
    snapshots to process.
    """
    global _state, _job_counter, _task
    if _state.running or not snapshots:
        return None
    if concurrency is None:
        from core.config import BULK_REFRESH_CONCURRENCY
        concurrency = BULK_REFRESH_CONCURRENCY
    concurrency = max(1, int(concurrency))
    _job_counter += 1
    state = BulkRefreshState(
        job_id=_job_counter,
        running=True,
        total=len(snapshots),
        started_at=_iso_now(),
    )
    _state = state
    task = asyncio.create_task(
        _run_bulk_job(state, snapshots, session_factory, publisher, concurrency)
    )
    _task = task
    task.add_done_callback(_on_bulk_job_done)
    return state.to_dict()


async def wait_for_bulk_refresh(timeout: Optional[float] = None) -> Dict[str, Any]:
    """Await the current bulk refresh task (if any) and return the state."""
    task = _task
    if task is not None and not task.done():
        if timeout is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        else:
            await asyncio.shield(task)
    return get_bulk_refresh_state()


async def shutdown_bulk_refresh() -> None:
    """Cancel the running bulk refresh job (application shutdown)."""
    task = _task
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning("Bulk refresh shutdown error (non-fatal): %s", exc)
