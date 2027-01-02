"""Tests for per-device alarm mute.

Muting suppresses only audible alarms (handled by the frontend from the SSE
`muted` flag). Monitoring, Alert history, status updates, dashboards and the
wall display must continue to work for muted devices.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.dashboard import get_recent_events
from api.devices import DeviceUpdate, _device_to_dict, edit_device
from core.alert_engine import (
    is_device_muted,
    is_mute_active,
    notify_state_change,
    register_notify_callback,
)
from core.device_cache import CachedDevice
from core.workers import _process_ping_chunk
from database.models import Alert, Base, Device, DeviceStatus


def _utcnow_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "mute.db").as_posix()
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, session_factory


# ── Mute clock logic ──────────────────────────────────────────────────────

def test_mute_logic_indefinite_timed_and_expired():
    now = datetime(2027, 1, 2, 12, 0, 0)
    future = now + timedelta(hours=1)
    past = now - timedelta(seconds=1)

    assert is_mute_active(False, None, now=now) is False
    assert is_mute_active(True, None, now=now) is True
    assert is_mute_active(True, future, now=now) is True
    assert is_mute_active(True, now, now=now) is False
    assert is_mute_active(True, past, now=now) is False


def test_is_device_muted_tolerates_missing_fields_and_aware_datetimes():
    class Minimal:
        pass

    assert is_device_muted(Minimal()) is False

    class AwareDevice:
        alerts_muted = True
        muted_until = datetime(2027, 1, 2, 13, 0, 0, tzinfo=timezone(timedelta(hours=2)))

    # 13:00+02:00 == 11:00 UTC, which is before 12:00 UTC.
    assert is_device_muted(AwareDevice(), now=datetime(2027, 1, 2, 12, 0, 0)) is False
    assert is_device_muted(AwareDevice(), now=datetime(2027, 1, 2, 10, 0, 0)) is True


# ── SSE payload ───────────────────────────────────────────────────────────

class _FakeDevice:
    id = 5
    name = "FlappyAP"
    ip_address = "10.0.0.5"
    device_type = "Access Point"
    remark = "Lobby"

    def __init__(self, alerts_muted=False, muted_until=None):
        self.alerts_muted = alerts_muted
        self.muted_until = muted_until


async def _capture_status_change(dev):
    received = []

    async def cb(event_type, data):
        received.append((event_type, data))

    register_notify_callback(cb)
    await notify_state_change("ONLINE", "OFFLINE", dev)
    return received


@pytest.mark.asyncio
async def test_status_change_payload_carries_mute_state():
    received = await _capture_status_change(_FakeDevice(alerts_muted=True))
    event_type, data = received[0]
    assert event_type == "status_change"
    assert data["status"] == "OFFLINE"
    assert data["muted"] is True

    received = await _capture_status_change(_FakeDevice(alerts_muted=True, muted_until=datetime(2020, 1, 1)))
    assert received[0][1]["muted"] is False

    received = await _capture_status_change(_FakeDevice(alerts_muted=False))
    assert received[0][1]["muted"] is False


# ── Device dict ───────────────────────────────────────────────────────────

def test_device_to_dict_exposes_effective_mute_state():
    future = _utcnow_naive() + timedelta(hours=1)
    dev = Device(name="Flap", ip_address="10.0.0.1", device_type="Access Point",
                 alerts_muted=True, muted_until=future)
    payload = _device_to_dict(dev, None)
    assert payload["muted"] is True
    assert payload["muted_until"] is not None
    assert payload["muted_until"].endswith("+00:00")

    dev_indefinite = Device(name="Flap2", ip_address="10.0.0.2", device_type="Access Point",
                            alerts_muted=True, muted_until=None)
    payload = _device_to_dict(dev_indefinite, None)
    assert payload["muted"] is True
    assert payload["muted_until"] is None

    dev_expired = Device(name="Flap3", ip_address="10.0.0.3", device_type="Access Point",
                         alerts_muted=True, muted_until=_utcnow_naive() - timedelta(hours=1))
    payload = _device_to_dict(dev_expired, None)
    assert payload["muted"] is False
    assert payload["muted_until"] is None

    dev_plain = Device(name="Plain", ip_address="10.0.0.4", device_type="Switch")
    payload = _device_to_dict(dev_plain, None)
    assert payload["muted"] is False
    assert payload["muted_until"] is None


# ── API update semantics ──────────────────────────────────────────────────

async def _add_device(session_factory, name="Flapper", ip="10.0.0.5"):
    async with session_factory() as session:
        dev = Device(name=name, ip_address=ip, device_type="Access Point", enabled=True)
        session.add(dev)
        await session.flush()
        session.add(DeviceStatus(device_id=dev.id, status="ONLINE", fail_count=0))
        await session.commit()
        return dev.id


@pytest.mark.asyncio
async def test_edit_device_mute_persists_indefinite_timed_expired_and_unmute(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        dev_id = await _add_device(session_factory)
        refresh_mock = AsyncMock()

        with patch("api.devices.device_cache.refresh_from_db", new=refresh_mock):
            # Indefinite mute.
            async with session_factory() as session:
                resp = await edit_device(dev_id, DeviceUpdate(muted=True), session=session)
            assert resp["muted"] is True
            assert resp["muted_until"] is None
            async with session_factory() as session:
                row = await session.get(Device, dev_id)
                assert bool(row.alerts_muted) is True
                assert row.muted_until is None

            # Timed mute: aware UTC input is stored as naive UTC and echoed as +00:00.
            until_aware = datetime.now(timezone.utc) + timedelta(hours=2)
            async with session_factory() as session:
                resp = await edit_device(
                    dev_id,
                    DeviceUpdate(muted=True, muted_until=until_aware),
                    session=session,
                )
            assert resp["muted"] is True
            assert resp["muted_until"] == until_aware.replace(tzinfo=None).replace(
                tzinfo=timezone.utc
            ).isoformat()
            async with session_factory() as session:
                row = await session.get(Device, dev_id)
                assert bool(row.alerts_muted) is True
                assert row.muted_until == until_aware.astimezone(timezone.utc).replace(tzinfo=None)

            # Updating unrelated configuration must not clear the mute.
            async with session_factory() as session:
                resp = await edit_device(dev_id, DeviceUpdate(name="Renamed"), session=session)
            assert resp["muted"] is True
            assert resp["muted_until"] is not None
            async with session_factory() as session:
                row = await session.get(Device, dev_id)
                assert row.name == "Renamed"
                assert bool(row.alerts_muted) is True
                assert row.muted_until is not None

            # Expiry in the past is treated as not muted and sanitized.
            async with session_factory() as session:
                resp = await edit_device(
                    dev_id,
                    DeviceUpdate(muted=True, muted_until=datetime.now(timezone.utc) - timedelta(minutes=1)),
                    session=session,
                )
            assert resp["muted"] is False
            assert resp["muted_until"] is None
            async with session_factory() as session:
                row = await session.get(Device, dev_id)
                assert bool(row.alerts_muted) is False
                assert row.muted_until is None

            # Re-mute, then unmute: clears both flags even if muted_until is supplied.
            async with session_factory() as session:
                await edit_device(dev_id, DeviceUpdate(muted=True), session=session)
            async with session_factory() as session:
                resp = await edit_device(
                    dev_id,
                    DeviceUpdate(muted=False, muted_until=datetime.now(timezone.utc) + timedelta(hours=1)),
                    session=session,
                )
            assert resp["muted"] is False
            assert resp["muted_until"] is None
            async with session_factory() as session:
                row = await session.get(Device, dev_id)
                assert bool(row.alerts_muted) is False
                assert row.muted_until is None

            assert refresh_mock.await_count == 6
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_null_muted_and_solo_muted_until_do_not_change_existing_mute(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        dev_id = await _add_device(session_factory, name="NullCheck", ip="10.0.0.6")
        with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
            async with session_factory() as session:
                await edit_device(dev_id, DeviceUpdate(muted=True), session=session)

            # muted=None with an expiry must be a no-op (existing mute kept).
            async with session_factory() as session:
                resp = await edit_device(
                    dev_id,
                    DeviceUpdate(muted=None, muted_until=datetime.now(timezone.utc) + timedelta(hours=1)),
                    session=session,
                )
            assert resp["muted"] is True
            assert resp["muted_until"] is None

            # muted_until without muted must be ignored.
            async with session_factory() as session:
                resp = await edit_device(
                    dev_id,
                    DeviceUpdate(muted_until=datetime.now(timezone.utc) + timedelta(hours=1)),
                    session=session,
                )
            assert resp["muted"] is True
            assert resp["muted_until"] is None
            async with session_factory() as session:
                row = await session.get(Device, dev_id)
                assert bool(row.alerts_muted) is True
                assert row.muted_until is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_pause_resume_notification_carries_mute_state(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        dev_id = await _add_device(session_factory)
        with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
            async with session_factory() as session:
                await edit_device(dev_id, DeviceUpdate(muted=True), session=session)

            notify_mock = AsyncMock()
            with patch("core.alert_engine.notify_state_change", new=notify_mock):
                async with session_factory() as session:
                    resp = await edit_device(dev_id, DeviceUpdate(enabled=False), session=session)
            assert resp["muted"] is True
            notify_mock.assert_awaited_once()
            old_status, new_status, updated_dev = notify_mock.await_args.args
            assert (old_status, new_status) == ("RESUMED", "PAUSED")
            assert is_device_muted(updated_dev) is True

        async with session_factory() as session:
            alerts = (await session.execute(
                select(Alert).where(Alert.device_id == dev_id)
            )).scalars().all()
        assert [a.alert_type for a in alerts] == ["PAUSED"]
    finally:
        await engine.dispose()


# ── Worker: alerts and SSE are still produced for muted devices ───────────

@pytest.mark.asyncio
async def test_ping_worker_records_alert_and_emits_muted_sse_for_muted_device(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        now = _utcnow_naive()
        until = now + timedelta(hours=1)
        async with session_factory() as session:
            dev = Device(
                name="FlappyAP", ip_address="10.9.9.9", device_type="Access Point",
                enabled=True, alerts_muted=True, muted_until=until,
            )
            session.add(dev)
            await session.flush()
            session.add(DeviceStatus(
                device_id=dev.id, status="ONLINE", fail_count=2, recovery_count=0, last_seen=now,
            ))
            await session.commit()
            dev_id = dev.id

        cached = CachedDevice(
            id=dev_id, name="FlappyAP", ip_address="10.9.9.9",
            check_interval=60, enabled=True,
            alerts_muted=True, muted_until=until,
        )
        cached.status = "ONLINE"
        cached.fail_count = 2

        ping_calls = []

        async def fake_ping(ips):
            ping_calls.append(list(ips))
            return [{
                "ip_address": "10.9.9.9",
                "status": "OFFLINE",
                "latency_ms": 0.0,
                "packet_loss": 1.0,
            }]

        sse_calls = []

        async def capture_notify(old_status, new_status, d):
            sse_calls.append((old_status, new_status, is_device_muted(d)))

        with patch("core.workers.ping_devices", new=fake_ping), \
                patch("core.workers.async_session", session_factory), \
                patch("core.workers.notify_state_change", new=capture_notify):
            await _process_ping_chunk([cached])

        assert ping_calls == [["10.9.9.9"]]
        async with session_factory() as session:
            alerts = (await session.execute(
                select(Alert).where(Alert.device_id == dev_id)
            )).scalars().all()
            status = await session.get(DeviceStatus, dev_id)
        assert [a.alert_type for a in alerts] == ["OFFLINE"]
        assert "went OFFLINE" in alerts[0].message
        assert status.status == "OFFLINE"
        assert status.fail_count == 3
        assert sse_calls == [("ONLINE", "OFFLINE", True)]
    finally:
        await engine.dispose()


# ── Dashboard events keep showing muted devices with a muted marker ───────

@pytest.mark.asyncio
async def test_recent_events_include_muted_devices_and_marker(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        now = _utcnow_naive()
        async with session_factory() as session:
            muted_dev = Device(name="Muted", ip_address="10.0.0.10", alerts_muted=True,
                               muted_until=now + timedelta(hours=1))
            plain_dev = Device(name="Loud", ip_address="10.0.0.11")
            session.add_all([muted_dev, plain_dev])
            await session.flush()
            session.add_all([
                Alert(device_id=muted_dev.id, alert_type="OFFLINE",
                      message="Muted went OFFLINE", created_at=now - timedelta(minutes=2)),
                Alert(device_id=plain_dev.id, alert_type="OFFLINE",
                      message="Loud went OFFLINE", created_at=now - timedelta(minutes=1)),
            ])
            await session.commit()
            muted_id, plain_id = muted_dev.id, plain_dev.id

        async with session_factory() as session:
            resp = await get_recent_events(page=1, limit=10, session=session)

        assert resp["total"] == 2
        by_id = {item["device_id"]: item for item in resp["items"]}
        assert by_id[muted_id]["muted"] is True
        assert by_id[plain_id]["muted"] is False
        assert {item["alert_type"] for item in resp["items"]} == {"OFFLINE"}
    finally:
        await engine.dispose()


# ── Auto-migration on existing databases ──────────────────────────────────

@pytest.mark.asyncio
async def test_init_db_migrates_mute_columns_on_existing_database(tmp_path):
    db_path = tmp_path / "legacy_mute.db"
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "CREATE TABLE devices (id INTEGER PRIMARY KEY, name VARCHAR, ip_address VARCHAR, "
            "device_type VARCHAR, check_interval INTEGER, enabled BOOLEAN, remark VARCHAR)"
        )
        con.execute(
            "CREATE TABLE device_status (id INTEGER PRIMARY KEY, device_id INTEGER, "
            "status VARCHAR, latency_ms FLOAT, packet_loss FLOAT, last_seen DATETIME, "
            "offline_since DATETIME, fail_count INTEGER)"
        )
        con.execute(
            "INSERT INTO devices (id, name, ip_address, device_type, check_interval, enabled, remark) "
            "VALUES (1, 'Legacy', '10.0.0.1', 'Switch', 60, 1, NULL)"
        )
        con.commit()
    finally:
        con.close()

    import database.session as db_session

    async_engine = create_async_engine("sqlite+aiosqlite:///" + db_path.as_posix())
    original_engine = db_session.engine
    db_session.engine = async_engine
    try:
        await db_session.init_db()
        async with async_engine.connect() as conn:
            device_cols = {
                row[1] for row in (await conn.execute(text("PRAGMA table_info(devices)"))).fetchall()
            }
            row = (await conn.execute(
                text("SELECT alerts_muted, muted_until FROM devices WHERE id = 1")
            )).fetchone()
        assert {"alerts_muted", "muted_until"} <= device_cols
        assert row == (0, None)
        # Idempotent: a second run adds nothing and does not raise.
        await db_session.init_db()
    finally:
        db_session.engine = original_engine
        await async_engine.dispose()
