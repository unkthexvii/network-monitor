from __future__ import annotations
"""
In-memory cache for the device list and their current status.

Eliminates the need to query the database every 1-second ping cycle.
The cache is refreshed:
  - On startup (full load from DB)
  - Every 30 seconds (light refresh to pick up device adds/removes/edits)
  - Immediately when a device is added, updated, or deleted via the API
"""
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from datetime import datetime
import time

logger = logging.getLogger(__name__)


@dataclass
class CachedDevice:
    """Lightweight in-memory representation of a Device + its live status."""
    id: int
    name: str
    ip_address: str
    check_interval: int
    enabled: int
    alerts_muted: bool = False
    muted_until: Optional[datetime] = None
    latency_threshold_ms: float = 200.0
    packet_loss_threshold: float = 0.20
    # Live status fields (mirrors DeviceStatus table)
    status: str = "UNKNOWN"
    latency_ms: float = 0.0
    packet_loss: float = 0.0
    last_seen: Optional[datetime] = None
    offline_since: Optional[datetime] = None
    fail_count: int = 0
    recovery_count: int = 0
    # Flag to track if status needs to be flushed to DB
    dirty: bool = False
    # Concurrency lock to prevent overlapping ping executions for this specific device
    last_ping_start: float = 0.0  # time.monotonic() timestamp; 0 = not currently pinging
    # Track when the current failure streak started (for accurate offline_since calculation)
    first_fail_time: Optional[datetime] = None  # UTC datetime of first failure in current streak


class DeviceCache:
    """
    Thread-safe in-memory device cache.
    Replaces per-second DB queries with O(1) dictionary lookups.
    """

    def __init__(self):
        self._devices: Dict[int, CachedDevice] = {}
        self._lock = None
        self._loaded = False

    @property
    def lock(self):
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def load_from_db(self):
        """Full load from database. Called once on startup."""
        from database.session import async_session
        from database.models import Device, DeviceStatus
        from sqlalchemy import select

        async with self.lock:
            async with async_session() as session:
                # Select only the columns the cache needs. Loading full ORM
                # rows would pull large status text (sys_descr, snmp_custom_data,
                # ap_cdp_data, ...) that the cache never reads.
                stmt = (
                    select(
                        Device.id,
                        Device.name,
                        Device.ip_address,
                        Device.check_interval,
                        Device.enabled,
                        Device.alerts_muted,
                        Device.muted_until,
                        Device.latency_threshold_ms,
                        Device.packet_loss_threshold,
                        DeviceStatus.status,
                        DeviceStatus.latency_ms,
                        DeviceStatus.packet_loss,
                        DeviceStatus.last_seen,
                        DeviceStatus.offline_since,
                        DeviceStatus.fail_count,
                        DeviceStatus.recovery_count,
                    )
                    .select_from(Device)
                    .outerjoin(DeviceStatus, Device.id == DeviceStatus.device_id)
                )
                result = await session.execute(stmt)

                self._devices.clear()
                for row in result.mappings():
                    interval = row["check_interval"]
                    cached = CachedDevice(
                        id=row["id"],
                        name=row["name"],
                        ip_address=row["ip_address"],
                        check_interval=interval if interval and interval > 0 else 60,
                        enabled=row["enabled"],
                        alerts_muted=bool(row["alerts_muted"]),
                        muted_until=row["muted_until"],
                        latency_threshold_ms=row["latency_threshold_ms"] or 200.0,
                        packet_loss_threshold=row["packet_loss_threshold"] or 0.20,
                    )
                    # Defaults match the fallbacks below, so this is equivalent
                    # whether or not a DeviceStatus row exists.
                    cached.status = row["status"] or "UNKNOWN"
                    cached.latency_ms = row["latency_ms"] or 0.0
                    cached.packet_loss = row["packet_loss"] or 0.0
                    cached.last_seen = row["last_seen"]
                    cached.offline_since = row["offline_since"]
                    cached.fail_count = row["fail_count"] or 0
                    cached.recovery_count = row["recovery_count"] or 0
                    self._devices[row["id"]] = cached

                self._loaded = True
                logger.info(f"Device cache loaded: {len(self._devices)} devices")

    async def refresh_from_db(self):
        """
        Light refresh — re-sync device list from DB to pick up
        adds/removes/edits. Called every 30 seconds.
        Preserves live status from memory (not overwritten by DB).
        """
        from database.session import async_session
        from database.models import Device, DeviceStatus
        from sqlalchemy import select

        async with self.lock:
            async with async_session() as session:
                # Metadata columns only: existing devices keep their in-memory
                # live status, and DeviceStatus rows are fetched just for
                # devices first seen during this refresh.
                stmt = select(
                    Device.id,
                    Device.name,
                    Device.ip_address,
                    Device.check_interval,
                    Device.enabled,
                    Device.alerts_muted,
                    Device.muted_until,
                    Device.latency_threshold_ms,
                    Device.packet_loss_threshold,
                )
                result = await session.execute(stmt)

                db_ids = set()
                new_rows = []
                for row in result.mappings():
                    device_id = row["id"]
                    db_ids.add(device_id)
                    cached = self._devices.get(device_id)
                    if cached is not None:
                        # Update metadata only, keep live status
                        interval = row["check_interval"]
                        cached.name = row["name"]
                        cached.ip_address = row["ip_address"]
                        cached.check_interval = interval if interval and interval > 0 else 60
                        cached.enabled = row["enabled"]
                        cached.alerts_muted = bool(row["alerts_muted"])
                        cached.muted_until = row["muted_until"]
                        cached.latency_threshold_ms = row["latency_threshold_ms"] or 200.0
                        cached.packet_loss_threshold = row["packet_loss_threshold"] or 0.20
                    else:
                        new_rows.append(row)

                if new_rows:
                    new_ids = [row["id"] for row in new_rows]
                    status_result = await session.execute(
                        select(
                            DeviceStatus.device_id,
                            DeviceStatus.status,
                            DeviceStatus.fail_count,
                            DeviceStatus.recovery_count,
                        ).where(DeviceStatus.device_id.in_(new_ids))
                    )
                    status_by_id = {
                        row["device_id"]: row for row in status_result.mappings()
                    }
                    for row in new_rows:
                        interval = row["check_interval"]
                        cached = CachedDevice(
                            id=row["id"],
                            name=row["name"],
                            ip_address=row["ip_address"],
                            check_interval=interval if interval and interval > 0 else 60,
                            enabled=row["enabled"],
                            alerts_muted=bool(row["alerts_muted"]),
                            muted_until=row["muted_until"],
                            latency_threshold_ms=row["latency_threshold_ms"] or 200.0,
                            packet_loss_threshold=row["packet_loss_threshold"] or 0.20,
                        )
                        status = status_by_id.get(row["id"])
                        if status is not None:
                            cached.status = status["status"] or "UNKNOWN"
                            cached.fail_count = status["fail_count"] or 0
                            cached.recovery_count = status["recovery_count"] or 0
                        self._devices[row["id"]] = cached

                # Remove devices that no longer exist in DB
                stale_ids = set(self._devices.keys()) - db_ids
                for sid in stale_ids:
                    del self._devices[sid]

    async def get_enabled_devices(self) -> List[CachedDevice]:
        """Return all enabled devices (no DB query, pure memory)."""
        async with self.lock:
            return [d for d in self._devices.values() if d.enabled]

    async def get_device(self, device_id: int) -> Optional[CachedDevice]:
        async with self.lock:
            return self._devices.get(device_id)

    async def get_all(self) -> List[CachedDevice]:
        async with self.lock:
            return list(self._devices.values())

    @property
    def loaded(self) -> bool:
        return self._loaded


# Global singleton
device_cache = DeviceCache()
