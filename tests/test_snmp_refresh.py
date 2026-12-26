"""Tests for the on-demand SNMP refresh endpoint and snapshot persistence."""
from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.devices import refresh_device_snmp
from database.models import Base, Device, DeviceStatus


async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "snmp_refresh.db").as_posix()
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, session_factory


async def _add_device(session, **overrides):
    data = {
        "name": "CoreSwitch",
        "ip_address": "10.0.0.10",
        "device_type": "Switch",
        "snmp_version": "v2c",
        "snmp_community": "public",
    }
    data.update(overrides)
    device = Device(**data)
    session.add(device)
    await session.flush()
    status = DeviceStatus(device_id=device.id, status="ONLINE", fail_count=0)
    session.add(status)
    await session.commit()
    return device.id


@pytest.mark.asyncio
async def test_refresh_persists_full_snapshot_and_clears_stale_fields(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            device_id = await _add_device(session)
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == device_id)
            )).scalar_one()
            status.sys_name = "OLD-NAME"
            status.client_count = 99
            status.snmp_custom_data = json.dumps({"Old": "stale"})
            status.snmp_updated_at = datetime(2020, 1, 1)
            await session.commit()

            fetched = {
                "sys_name": "NEW-NAME",
                "sys_contact": "noc@example.com",
                "sys_location": "Rack 4",
                "sys_descr": "Cisco IOS Software",
                "sys_uptime": "2d 03:04:05",
                "serial_number": "SN12345",
                "custom_data": json.dumps({"CPU 5min %": "25", "Model Name": "WS-C3750"}),
            }
            mock_fetch = AsyncMock(return_value=fetched)
            with patch("core.snmp_engine.fetch_snmp_data", new=mock_fetch):
                response = await refresh_device_snmp(device_id, session=session)

            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.10",
                snmp_version="v2c",
                community="public",
                v3_user=None,
                v3_auth=None,
                v3_priv=None,
                device_type="Switch",
                device_name="CoreSwitch",
            )
            assert response["message"] == "SNMP snapshot updated"
            assert response["elapsed_s"] >= 0

            device_data = response["device"]
            assert device_data["sys_name"] == "NEW-NAME"
            assert device_data["sys_contact"] == "noc@example.com"
            assert device_data["sys_location"] == "Rack 4"
            assert device_data["sys_descr"] == "Cisco IOS Software"
            assert device_data["sys_uptime"] == "2d 03:04:05"
            assert device_data["serial_number"] == "SN12345"
            # Fields absent from the new snapshot must be cleared, not kept stale.
            assert device_data["client_count"] is None
            assert device_data["ap_count"] is None
            assert device_data["snmp_custom_data"] == {"CPU 5min %": "25", "Model Name": "WS-C3750"}
            assert device_data["snmp_updated_at"] is not None
            assert device_data["snmp_updated_at"].endswith("+00:00")
            expected_time = datetime.fromisoformat(device_data["snmp_updated_at"])
            assert expected_time.tzinfo is not None and expected_time.year >= 2025

        async with session_factory() as session:
            persisted = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == device_id)
            )).scalar_one()
            assert persisted.sys_name == "NEW-NAME"
            assert persisted.sys_descr == "Cisco IOS Software"
            assert persisted.client_count is None
            assert persisted.ap_count is None
            assert json.loads(persisted.snmp_custom_data)["CPU 5min %"] == "25"
            assert persisted.snmp_updated_at > datetime(2020, 1, 1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_failure_keeps_previous_snapshot(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        old_time = datetime(2025, 5, 1, 12, 0, 0)
        async with session_factory() as session:
            device_id = await _add_device(session)
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == device_id)
            )).scalar_one()
            status.sys_name = "KEEP-ME"
            status.sys_descr = "previous description"
            status.serial_number = "OLD-SN"
            status.snmp_custom_data = json.dumps({"Temperature": "40"})
            status.snmp_updated_at = old_time
            await session.commit()

            with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(return_value=None)):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_snmp(device_id, session=session)
            assert exc_info.value.status_code == 502
            assert "previous snapshot kept" in exc_info.value.detail

        async with session_factory() as session:
            persisted = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == device_id)
            )).scalar_one()
            assert persisted.sys_name == "KEEP-ME"
            assert persisted.sys_descr == "previous description"
            assert persisted.serial_number == "OLD-SN"
            assert json.loads(persisted.snmp_custom_data) == {"Temperature": "40"}
            assert persisted.snmp_updated_at == old_time
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_exception_keeps_previous_snapshot(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            device_id = await _add_device(session)
            with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(side_effect=RuntimeError("boom"))):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_snmp(device_id, session=session)
            assert exc_info.value.status_code == 502
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_rejects_device_without_snmp(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            device_id = await _add_device(session, snmp_version="None", ip_address="10.0.0.11")
            mock_fetch = AsyncMock()
            with patch("core.snmp_engine.fetch_snmp_data", new=mock_fetch):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_snmp(device_id, session=session)
            assert exc_info.value.status_code == 400
            mock_fetch.assert_not_awaited()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_missing_device_returns_404(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            with pytest.raises(HTTPException) as exc_info:
                await refresh_device_snmp(999999, session=session)
            assert exc_info.value.status_code == 404
    finally:
        await engine.dispose()
