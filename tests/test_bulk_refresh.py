"""Tests for the single-flight bulk SNMP + LLDP refresh."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.devices import read_refresh_all_status, refresh_all_devices
from core import snmp_refresh
from core.snmp_engine import LldpSnmpError
from database.models import Base, Device, DeviceStatus


@pytest_asyncio.fixture(autouse=True)
async def _clean_bulk_state():
    await snmp_refresh.shutdown_bulk_refresh()
    snmp_refresh.reset_bulk_refresh_state()
    yield
    await snmp_refresh.shutdown_bulk_refresh()
    snmp_refresh.reset_bulk_refresh_state()


async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "bulk_refresh.db").as_posix()
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, session_factory


async def _add_device(session, status=None, **overrides):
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
    if status is not None:
        session.add(DeviceStatus(device_id=device.id, **status))
    await session.commit()
    return device.id


def _snapshot(device_id, ip_address, **overrides):
    data = {
        "id": device_id,
        "name": f"SW{device_id}",
        "ip_address": ip_address,
        "device_type": "Switch",
        "snmp_version": "v2c",
        "community": "public",
        "v3_user": None,
        "v3_auth": None,
        "v3_priv": None,
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_load_snmp_devices_selects_all_snmp_versions(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            v2c_id = await _add_device(session, name="SW1", ip_address="10.0.0.1")
            v3_id = await _add_device(
                session,
                name="SW2",
                ip_address="10.0.0.2",
                snmp_version="v3",
                snmp_community=None,
                snmp_v3_user="user1",
                snmp_v3_auth="auth1",
                snmp_v3_priv="priv1",
                enabled=False,
            )
            await _add_device(
                session,
                name="Plain",
                ip_address="10.0.0.3",
                snmp_version="None",
                snmp_community=None,
            )

            rows = await snmp_refresh.load_snmp_devices(session)

        assert [row["id"] for row in rows] == [v2c_id, v3_id]
        assert rows[0]["community"] == "public"
        assert rows[1]["v3_user"] == "user1"
        assert rows[1]["v3_auth"] == "auth1"
        assert rows[1]["v3_priv"] == "priv1"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_refresh_persists_snmp_and_lldp_for_all_snmp_devices(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        old_time = datetime(2025, 5, 1, 12, 0, 0)
        async with session_factory() as session:
            d1 = await _add_device(
                session,
                name="CoreSwitch",
                ip_address="10.0.0.1",
                status={
                    "status": "ONLINE",
                    "fail_count": 0,
                    "sys_name": "OLD-NAME",
                    "sys_contact": "old@example.com",
                    "sys_descr": "old descr",
                    "snmp_custom_data": json.dumps({"Old": "stale"}),
                    "snmp_updated_at": old_time,
                    "lldp_data": json.dumps({"supported": True, "neighbors": [{"name": "OLD"}]}),
                    "lldp_updated_at": old_time,
                },
            )
            d2 = await _add_device(
                session,
                name="EdgeRouter",
                ip_address="10.0.0.2",
                device_type="Router",
                snmp_version="v3",
                enabled=False,
                snmp_community=None,
                snmp_v3_user="user1",
                snmp_v3_auth="auth1",
                snmp_v3_priv="priv1",
            )
            plain = await _add_device(
                session,
                name="Plain",
                ip_address="10.0.0.3",
                snmp_version="None",
                snmp_community=None,
            )
            snapshots = await snmp_refresh.load_snmp_devices(session)

        snmp_payloads = {
            "10.0.0.1": {
                "sys_name": "NEW1",
                "sys_descr": "new descr",
                "serial_number": "SN1",
                "custom_data": json.dumps({"CPU": "10"}),
            },
            "10.0.0.2": {
                "sys_name": "NEW2",
                "sys_contact": "noc@example.com",
                "ap_count": 4,
            },
        }
        lldp_payloads = {
            "10.0.0.1": {"supported": True, "neighbors": [{"name": "PEER1"}]},
            "10.0.0.2": {"supported": False, "neighbors": []},
        }

        async def fake_snmp(**kwargs):
            return snmp_payloads[kwargs["device_ip"]]

        async def fake_lldp(**kwargs):
            return lldp_payloads[kwargs["device_ip"]]

        events = []

        async def publisher(event, payload):
            events.append((event, dict(payload)))

        snmp_mock = AsyncMock(side_effect=fake_snmp)
        lldp_mock = AsyncMock(side_effect=fake_lldp)
        with patch("core.snmp_engine.fetch_snmp_data", new=snmp_mock), \
                patch("core.snmp_engine.fetch_lldp_neighbors", new=lldp_mock):
            started = snmp_refresh.start_bulk_refresh(
                snapshots,
                session_factory=session_factory,
                publisher=publisher,
                concurrency=2,
            )
            assert started["running"] is True
            final = await snmp_refresh.wait_for_bulk_refresh(timeout=5)

        assert final["running"] is False
        assert final["total"] == 2
        assert final["completed"] == 2
        assert final["snmp_updated"] == 2
        assert final["snmp_failed"] == 0
        assert final["lldp_updated"] == 2
        assert final["lldp_failed"] == 0
        assert final["lldp_skipped"] == 0
        assert final["error"] is None
        assert final["duration_s"] is not None and final["duration_s"] >= 0
        assert final["started_at"] and final["finished_at"]

        assert snmp_mock.await_count == 2
        assert lldp_mock.await_count == 2
        snmp_calls = {call.kwargs["device_ip"]: call.kwargs for call in snmp_mock.await_args_list}
        assert snmp_calls["10.0.0.1"]["snmp_version"] == "v2c"
        assert snmp_calls["10.0.0.1"]["community"] == "public"
        assert snmp_calls["10.0.0.2"]["snmp_version"] == "v3"
        assert snmp_calls["10.0.0.2"]["v3_user"] == "user1"

        assert [name for name, _ in events][-1] == "snmp_refresh_complete"
        assert all(name in ("snmp_refresh_progress", "snmp_refresh_complete") for name, _ in events)
        complete_payload = events[-1][1]
        assert complete_payload["running"] is False
        assert complete_payload["snmp_updated"] == 2
        serialized_events = json.dumps([payload for _, payload in events])
        assert "public" not in serialized_events
        assert "auth1" not in serialized_events
        assert "priv1" not in serialized_events

        async with session_factory() as session:
            s1 = await session.get(DeviceStatus, d1)
            assert s1.status == "ONLINE"
            assert s1.sys_name == "NEW1"
            # Fields absent from the new snapshot are cleared, not kept stale.
            assert s1.sys_contact is None
            assert s1.sys_descr == "new descr"
            assert s1.serial_number == "SN1"
            assert json.loads(s1.snmp_custom_data) == {"CPU": "10"}
            assert s1.snmp_updated_at > old_time
            assert json.loads(s1.lldp_data) == {"supported": True, "neighbors": [{"name": "PEER1"}]}
            assert s1.lldp_updated_at > old_time

            s2 = await session.get(DeviceStatus, d2)
            assert s2.status == "UNKNOWN"
            assert s2.fail_count == 0
            assert s2.sys_name == "NEW2"
            assert s2.sys_contact == "noc@example.com"
            assert s2.ap_count == 4
            assert json.loads(s2.lldp_data) == {"supported": False, "neighbors": []}
            assert s2.lldp_updated_at is not None

            assert await session.get(DeviceStatus, plain) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_refresh_isolates_failures_and_keeps_previous_snapshots(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        old_time = datetime(2025, 5, 1, 12, 0, 0)
        old_lldp = {"supported": True, "neighbors": [{"name": "OLD-PEER"}]}
        async with session_factory() as session:
            ids = {}
            for name, ip in (("A", "10.0.0.11"), ("B", "10.0.0.12"), ("C", "10.0.0.13")):
                ids[name] = await _add_device(
                    session,
                    name=name,
                    ip_address=ip,
                    status={
                        "status": "ONLINE",
                        "fail_count": 0,
                        "sys_name": name + "-OLD",
                        "sys_descr": name + " old descr",
                        "snmp_updated_at": old_time,
                        "lldp_data": json.dumps(old_lldp),
                        "lldp_updated_at": old_time,
                    },
                )
            snapshots = await snmp_refresh.load_snmp_devices(session)

        async def fake_snmp(**kwargs):
            ip = kwargs["device_ip"]
            if ip == "10.0.0.11":
                raise RuntimeError("snmp boom s3cret")
            if ip == "10.0.0.12":
                return {"sys_name": "B-NEW", "sys_descr": "B new descr"}
            return None

        async def fake_lldp(**kwargs):
            raise LldpSnmpError("LLDP timed out")

        snmp_mock = AsyncMock(side_effect=fake_snmp)
        lldp_mock = AsyncMock(side_effect=fake_lldp)
        with patch("core.snmp_engine.fetch_snmp_data", new=snmp_mock), \
                patch("core.snmp_engine.fetch_lldp_neighbors", new=lldp_mock):
            snmp_refresh.start_bulk_refresh(
                snapshots,
                session_factory=session_factory,
                concurrency=3,
            )
            final = await snmp_refresh.wait_for_bulk_refresh(timeout=5)

        assert final["running"] is False
        assert final["total"] == 3
        assert final["completed"] == 3
        assert final["snmp_updated"] == 1
        assert final["snmp_failed"] == 2
        assert final["lldp_updated"] == 0
        assert final["lldp_failed"] == 1
        assert final["lldp_skipped"] == 2
        assert final["error"] is None
        # LLDP is only queried for the device whose SNMP fetch succeeded.
        assert [call.kwargs["device_ip"] for call in lldp_mock.await_args_list] == ["10.0.0.12"]

        async with session_factory() as session:
            sa = await session.get(DeviceStatus, ids["A"])
            assert sa.sys_name == "A-OLD"
            assert sa.sys_descr == "A old descr"
            assert sa.snmp_updated_at == old_time
            assert json.loads(sa.lldp_data) == old_lldp
            assert sa.lldp_updated_at == old_time

            sb = await session.get(DeviceStatus, ids["B"])
            assert sb.sys_name == "B-NEW"
            assert sb.sys_descr == "B new descr"
            assert sb.snmp_updated_at > old_time
            # Failed LLDP keeps the previous LLDP snapshot.
            assert json.loads(sb.lldp_data) == old_lldp
            assert sb.lldp_updated_at == old_time

            sc = await session.get(DeviceStatus, ids["C"])
            assert sc.sys_name == "C-OLD"
            assert sc.snmp_updated_at == old_time
            assert json.loads(sc.lldp_data) == old_lldp
            assert sc.lldp_updated_at == old_time
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_refresh_bounds_concurrency(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        snapshots = [
            _snapshot(i, f"10.0.1.{i}")
            for i in range(1, 7)
        ]
        active = 0
        peak = 0

        async def fake_snmp(**kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.03)
                return None
            finally:
                active -= 1

        lldp_mock = AsyncMock()
        with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(side_effect=fake_snmp)), \
                patch("core.snmp_engine.fetch_lldp_neighbors", new=lldp_mock):
            snmp_refresh.start_bulk_refresh(
                snapshots,
                session_factory=session_factory,
                concurrency=2,
            )
            final = await snmp_refresh.wait_for_bulk_refresh(timeout=5)

        assert peak == 2
        assert lldp_mock.await_count == 0
        assert final["total"] == 6
        assert final["completed"] == 6
        assert final["snmp_failed"] == 6
        assert final["lldp_skipped"] == 6
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_refresh_throttles_progress_and_sends_one_complete(tmp_path, monkeypatch):
    engine, session_factory = await _make_db(tmp_path)
    try:
        snapshots = [_snapshot(i, f"10.0.2.{i}") for i in range(1, 5)]
        events = []

        async def publisher(event, payload):
            events.append((event, dict(payload)))

        with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(return_value=None)):
            snmp_refresh.start_bulk_refresh(
                snapshots,
                session_factory=session_factory,
                publisher=publisher,
            )
            await snmp_refresh.wait_for_bulk_refresh(timeout=5)

        # Fast job under the 1s interval emits only the completion event.
        assert [name for name, _ in events] == ["snmp_refresh_complete"]

        snmp_refresh.reset_bulk_refresh_state()
        monkeypatch.setattr(snmp_refresh, "PROGRESS_INTERVAL_SECONDS", 0.0)
        events.clear()
        with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(return_value=None)):
            snmp_refresh.start_bulk_refresh(
                snapshots,
                session_factory=session_factory,
                publisher=publisher,
            )
            final = await snmp_refresh.wait_for_bulk_refresh(timeout=5)

        names = [name for name, _ in events]
        assert names == ["snmp_refresh_progress"] * 3 + ["snmp_refresh_complete"]
        assert [payload["completed"] for name, payload in events if name == "snmp_refresh_progress"] == [1, 2, 3]
        assert events[-1][1]["completed"] == final["completed"] == 4
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_refresh_events_are_delivered_through_sse_queue(tmp_path, monkeypatch):
    from api import stream

    engine, session_factory = await _make_db(tmp_path)
    q = asyncio.Queue(maxsize=256)
    client_id = id(q)
    stream._clients[client_id] = {
        "queue": q,
        "last_activity": time.monotonic(),
        "ip": "127.0.0.1",
    }
    try:
        snapshots = [_snapshot(i, f"10.0.4.{i}") for i in range(1, 5)]
        monkeypatch.setattr(snmp_refresh, "PROGRESS_INTERVAL_SECONDS", 0.0)
        with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(return_value=None)):
            snmp_refresh.start_bulk_refresh(
                snapshots,
                session_factory=session_factory,
                publisher=stream.sse_publisher,
                concurrency=2,
            )
            final = await snmp_refresh.wait_for_bulk_refresh(timeout=5)

        messages = []
        while not q.empty():
            messages.append(q.get_nowait())
        names = [m["event"] for m in messages]
        assert names == ["snmp_refresh_progress"] * 3 + ["snmp_refresh_complete"]
        for message in messages:
            assert "public" not in message["data"]
            payload = json.loads(message["data"])
            assert payload["completed"] >= 1
        assert json.loads(messages[-1]["data"])["completed"] == final["completed"] == 4
        assert stream._clients[client_id]["queue"] is q
    finally:
        stream._clients.pop(client_id, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_refresh_publish_error_does_not_abort_job(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            device_id = await _add_device(session)
            snapshots = await snmp_refresh.load_snmp_devices(session)

        calls = []

        async def broken_publisher(event, payload):
            calls.append(event)
            raise RuntimeError("SSE publisher down")

        with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(return_value={"sys_name": "OK"})), \
                patch(
                    "core.snmp_engine.fetch_lldp_neighbors",
                    new=AsyncMock(return_value={"supported": False, "neighbors": []}),
                ):
            snmp_refresh.start_bulk_refresh(
                snapshots,
                session_factory=session_factory,
                publisher=broken_publisher,
                concurrency=1,
            )
            final = await snmp_refresh.wait_for_bulk_refresh(timeout=5)

        assert calls == ["snmp_refresh_complete"]
        assert final["error"] is None
        assert final["running"] is False
        assert final["snmp_updated"] == 1
        assert final["lldp_updated"] == 1
        async with session_factory() as session:
            status = await session.get(DeviceStatus, device_id)
            assert status.sys_name == "OK"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_all_endpoint_single_flight_and_status(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            await _add_device(session)

        started_evt = asyncio.Event()
        release_evt = asyncio.Event()

        async def slow_snmp(**kwargs):
            started_evt.set()
            await release_evt.wait()
            return {"sys_name": "SLOW-OK"}

        with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(side_effect=slow_snmp)), \
                patch(
                    "core.snmp_engine.fetch_lldp_neighbors",
                    new=AsyncMock(return_value={"supported": False, "neighbors": []}),
                ):
            async with session_factory() as session:
                response = await refresh_all_devices(session=session)
                assert response["started"] is True
                assert response["state"]["running"] is True
                assert response["state"]["total"] == 1

                await asyncio.wait_for(started_evt.wait(), timeout=5)
                conflict = await refresh_all_devices(session=session)
                assert conflict.status_code == 409
                body = json.loads(conflict.body)
                assert "already running" in body["detail"]
                assert body["state"]["running"] is True

                status_now = await read_refresh_all_status()
                assert status_now["running"] is True
                assert status_now["job_id"] == response["state"]["job_id"]

                release_evt.set()
                final = await snmp_refresh.wait_for_bulk_refresh(timeout=5)
                assert final["running"] is False
                assert final["completed"] == 1
                assert final["snmp_updated"] == 1

                status_after = await read_refresh_all_status()
                assert status_after["job_id"] == final["job_id"]
                assert status_after["completed"] == 1
    finally:
        await snmp_refresh.shutdown_bulk_refresh()
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_all_endpoint_without_snmp_devices(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            await _add_device(
                session,
                name="Plain",
                ip_address="10.0.0.99",
                snmp_version="None",
                snmp_community=None,
            )
            response = await refresh_all_devices(session=session)

        assert response["started"] is False
        assert "No SNMP-enabled devices" in response["message"]
        assert response["state"]["running"] is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_shutdown_cancels_running_bulk_refresh_without_complete_event(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        snapshots = [_snapshot(1, "10.0.3.1")]
        started_evt = asyncio.Event()
        never = asyncio.Event()

        async def slow_snmp(**kwargs):
            started_evt.set()
            await never.wait()
            return {"sys_name": "NEVER"}

        events = []

        async def publisher(event, payload):
            events.append(event)

        with patch("core.snmp_engine.fetch_snmp_data", new=AsyncMock(side_effect=slow_snmp)):
            snmp_refresh.start_bulk_refresh(
                snapshots,
                session_factory=session_factory,
                publisher=publisher,
                concurrency=1,
            )
            await asyncio.wait_for(started_evt.wait(), timeout=5)
            await snmp_refresh.shutdown_bulk_refresh()

        state = snmp_refresh.get_bulk_refresh_state()
        assert state["running"] is False
        assert state["finished_at"] is not None
        assert events == []
    finally:
        await engine.dispose()
