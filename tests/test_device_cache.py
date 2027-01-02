"""Tests for core/device_cache.py — CachedDevice dataclass and DB sync."""
from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core.device_cache import CachedDevice, DeviceCache
from database.models import Base, Device, DeviceStatus


def test_cached_device_defaults():
    dev = CachedDevice(id=1, name="Test", ip_address="10.0.0.1", check_interval=60, enabled=True)
    assert dev.id == 1
    assert dev.name == "Test"
    assert dev.ip_address == "10.0.0.1"
    assert dev.status == "UNKNOWN"
    assert dev.latency_ms == 0.0
    assert dev.packet_loss == 0.0
    assert dev.fail_count == 0
    assert dev.recovery_count == 0
    assert dev.dirty is False
    assert dev.last_ping_start == 0.0
    assert dev.first_fail_time is None


def test_cached_device_custom_thresholds():
    dev = CachedDevice(
        id=2, name="Router", ip_address="10.0.0.2",
        check_interval=30, enabled=True,
        latency_threshold_ms=500.0, packet_loss_threshold=0.50
    )
    assert dev.latency_threshold_ms == 500.0
    assert dev.packet_loss_threshold == 0.50


def test_cached_device_status_fields():
    now = datetime(2026, 7, 21, 12, 0, 0)
    dev = CachedDevice(
        id=3, name="AP", ip_address="10.0.0.3",
        check_interval=120, enabled=False
    )
    dev.status = "ONLINE"
    dev.latency_ms = 15.5
    dev.packet_loss = 0.05
    dev.last_seen = now
    dev.offline_since = None
    dev.fail_count = 0
    dev.recovery_count = 1

    assert dev.status == "ONLINE"
    assert dev.latency_ms == 15.5
    assert dev.packet_loss == 0.05
    assert dev.last_seen == now
    assert dev.enabled is False


async def _make_cache_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "device_cache.db").as_posix()
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, session_factory


@pytest.mark.asyncio
async def test_load_from_db_maps_status_without_loading_large_text(tmp_path):
    engine, session_factory = await _make_cache_db(tmp_path)
    try:
        seen = datetime(2026, 7, 21, 12, 0, 0)
        async with session_factory() as session:
            with_status = Device(
                name="CoreSwitch", ip_address="10.0.0.1", device_type="Switch",
                check_interval=30, enabled=True,
                latency_threshold_ms=500.0, packet_loss_threshold=0.5,
            )
            no_status = Device(
                name="Lonely", ip_address="10.0.0.2", device_type="Switch",
                check_interval=0, enabled=False,
                latency_threshold_ms=None, packet_loss_threshold=None,
            )
            session.add_all([with_status, no_status])
            await session.flush()
            session.add(DeviceStatus(
                device_id=with_status.id, status="ONLINE", fail_count=2,
                recovery_count=3, latency_ms=12.5, packet_loss=0.25,
                last_seen=seen, offline_since=None,
                sys_descr="x" * 5000, snmp_custom_data='{"big": true}',
                ap_cdp_data='{"supported": true, "neighbors": []}',
            ))
            await session.commit()
            with_id, lonely_id = with_status.id, no_status.id

        statements = []

        def _capture(_conn, _cursor, statement, *_args):
            statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", _capture)
        cache = DeviceCache()
        with patch("database.session.async_session", session_factory):
            await cache.load_from_db()

        assert cache.loaded is True
        dev = await cache.get_device(with_id)
        assert dev.name == "CoreSwitch"
        assert dev.check_interval == 30
        assert dev.enabled is True
        assert dev.latency_threshold_ms == 500.0
        assert dev.packet_loss_threshold == 0.5
        assert dev.status == "ONLINE"
        assert dev.latency_ms == 12.5
        assert dev.packet_loss == 0.25
        assert dev.fail_count == 2
        assert dev.recovery_count == 3
        assert dev.last_seen == seen

        lonely = await cache.get_device(lonely_id)
        assert lonely.status == "UNKNOWN"
        assert lonely.check_interval == 60
        assert lonely.enabled is False
        assert lonely.latency_threshold_ms == 200.0
        assert lonely.packet_loss_threshold == 0.20
        assert lonely.fail_count == 0

        # Large text status columns are never fetched into the cache.
        load_sql = "\n".join(statements)
        assert "sys_descr" not in load_sql
        assert "snmp_custom_data" not in load_sql
        assert "ap_cdp_data" not in load_sql
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_load_and_refresh_sync_mute_fields(tmp_path):
    engine, session_factory = await _make_cache_db(tmp_path)
    try:
        until = datetime(2027, 1, 2, 12, 0, 0)
        async with session_factory() as session:
            muted = Device(
                name="Flap", ip_address="10.0.0.1", device_type="Access Point",
                check_interval=60, enabled=True, alerts_muted=True, muted_until=until,
            )
            plain = Device(
                name="Plain", ip_address="10.0.0.2", device_type="Switch",
                check_interval=60, enabled=True,
            )
            session.add_all([muted, plain])
            await session.commit()
            muted_id, plain_id = muted.id, plain.id

        cache = DeviceCache()
        with patch("database.session.async_session", session_factory):
            await cache.load_from_db()

        cached_muted = await cache.get_device(muted_id)
        assert cached_muted.alerts_muted is True
        assert cached_muted.muted_until == until
        cached_plain = await cache.get_device(plain_id)
        assert cached_plain.alerts_muted is False
        assert cached_plain.muted_until is None

        # Metadata refresh flips mute state on existing devices and picks it
        # up for newly added devices.
        async with session_factory() as session:
            db_muted = await session.get(Device, muted_id)
            db_muted.alerts_muted = False
            db_muted.muted_until = None
            db_plain = await session.get(Device, plain_id)
            db_plain.alerts_muted = True
            db_plain.muted_until = until
            added = Device(
                name="Added", ip_address="10.0.0.3", device_type="Access Point",
                check_interval=60, enabled=True, alerts_muted=True,
            )
            session.add(added)
            await session.commit()
            added_id = added.id

        with patch("database.session.async_session", session_factory):
            await cache.refresh_from_db()

        cached_muted = await cache.get_device(muted_id)
        assert cached_muted.alerts_muted is False
        assert cached_muted.muted_until is None
        cached_plain = await cache.get_device(plain_id)
        assert cached_plain.alerts_muted is True
        assert cached_plain.muted_until == until
        cached_added = await cache.get_device(added_id)
        assert cached_added.alerts_muted is True
        assert cached_added.muted_until is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_from_db_updates_metadata_keeps_live_status_and_adds_new(tmp_path):
    engine, session_factory = await _make_cache_db(tmp_path)
    try:
        async with session_factory() as session:
            existing = Device(
                name="OldName", ip_address="10.0.0.1", device_type="Switch",
                check_interval=60, enabled=True,
            )
            removed = Device(
                name="Gone", ip_address="10.0.0.9", device_type="Switch",
                check_interval=60, enabled=True,
            )
            session.add_all([existing, removed])
            await session.flush()
            session.add_all([
                DeviceStatus(
                    device_id=existing.id, status="ONLINE", fail_count=0,
                    latency_ms=5.0, recovery_count=0,
                    sys_descr="x" * 5000,
                ),
                DeviceStatus(device_id=removed.id, status="ONLINE", fail_count=0),
            ])
            await session.commit()
            existing_id, removed_id = existing.id, removed.id

        cache = DeviceCache()
        with patch("database.session.async_session", session_factory):
            await cache.load_from_db()

        # Simulate live ping state held only in memory.
        live = await cache.get_device(existing_id)
        live.status = "OFFLINE"
        live.latency_ms = 99.0
        live.fail_count = 4
        live.recovery_count = 1

        async with session_factory() as session:
            db_existing = await session.get(Device, existing_id)
            db_existing.name = "NewName"
            db_existing.ip_address = "10.0.0.11"
            db_existing.check_interval = 120
            db_existing.enabled = False
            db_removed = await session.get(Device, removed_id)
            await session.delete(db_removed)
            added = Device(
                name="Added", ip_address="10.0.0.3", device_type="Access Point",
                check_interval=120, enabled=True,
            )
            session.add(added)
            await session.flush()
            session.add(DeviceStatus(
                device_id=added.id, status="PAUSED", fail_count=1,
                recovery_count=2, sys_descr="x" * 5000,
            ))
            await session.commit()
            added_id = added.id

        statements = []

        def _capture(_conn, _cursor, statement, *_args):
            statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", _capture)
        with patch("database.session.async_session", session_factory):
            await cache.refresh_from_db()

        updated = await cache.get_device(existing_id)
        assert updated.name == "NewName"
        assert updated.ip_address == "10.0.0.11"
        assert updated.check_interval == 120
        assert updated.enabled is False
        # In-memory live status is preserved across the refresh.
        assert updated.status == "OFFLINE"
        assert updated.latency_ms == 99.0
        assert updated.fail_count == 4
        assert updated.recovery_count == 1

        assert await cache.get_device(removed_id) is None
        new_dev = await cache.get_device(added_id)
        assert new_dev.name == "Added"
        assert new_dev.status == "PAUSED"
        assert new_dev.fail_count == 1
        assert new_dev.recovery_count == 2

        # The 30-second refresh never fetches full status text, and only
        # queries DeviceStatus rows for devices newly discovered in this pass.
        refresh_sql = "\n".join(statements)
        assert "sys_descr" not in refresh_sql
        assert "snmp_custom_data" not in refresh_sql
        assert "ap_cdp_data" not in refresh_sql
        assert "device_status" in refresh_sql
    finally:
        await engine.dispose()
