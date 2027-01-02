"""Tests for the dashboard recent-events feed used by the wall rail."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.dashboard import get_recent_events
from database.models import Alert, Base, Device, DeviceStatus


async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "events.db").as_posix()
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, session_factory


@pytest.mark.asyncio
async def test_recent_events_include_device_id_and_skip_old_or_initialized(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            device = Device(
                name="CoreSwitch", ip_address="10.0.0.10",
                device_type="Switch", remark="Core rack",
            )
            session.add(device)
            await session.flush()
            session.add(DeviceStatus(device_id=device.id, status="OFFLINE", fail_count=1))
            now = datetime.utcnow()
            session.add_all([
                Alert(device_id=device.id, alert_type="OFFLINE",
                      message="CoreSwitch went OFFLINE", created_at=now - timedelta(minutes=5)),
                Alert(device_id=device.id, alert_type="ONLINE",
                      message="CoreSwitch went ONLINE", created_at=now - timedelta(minutes=1)),
                Alert(device_id=device.id, alert_type="INITIALIZED",
                      message="Device Initialized", created_at=now),
                Alert(device_id=device.id, alert_type="OFFLINE",
                      message="old event", created_at=now - timedelta(days=3)),
            ])
            await session.commit()

            resp = await get_recent_events(page=1, limit=10, session=session)

            assert resp["total"] == 2
            assert [e["alert_type"] for e in resp["items"]] == ["ONLINE", "OFFLINE"]
            first = resp["items"][0]
            assert first["device_id"] == device.id
            assert first["device_name"] == "CoreSwitch"
            assert first["ip_address"] == "10.0.0.10"
            assert first["remark"] == "Core rack"
            assert first["muted"] is False
            assert first["timestamp"].endswith("+00:00")
            assert resp["items"][1]["device_id"] == device.id
    finally:
        await engine.dispose()
