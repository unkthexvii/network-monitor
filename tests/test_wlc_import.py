"""Tests for Import APs from WLC and on-demand per-AP client count refresh."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.devices import (
    MAX_WLC_AP_IMPORT,
    WlcApImportItem,
    WlcApImportRequest,
    WlcApPreviewRequest,
    import_wlc_access_points,
    preview_wlc_access_points,
    read_device_aps,
    refresh_device_clients,
)
from core.snmp_engine import WlcSnmpError
from database.models import Base, Device, DeviceStatus
from database.repository import delete_device


async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "wlc_import.db").as_posix()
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
    }
    data.update(overrides)
    device = Device(**data)
    session.add(device)
    await session.flush()
    session.add(DeviceStatus(device_id=device.id, status="ONLINE", fail_count=0))
    await session.commit()
    return device.id


def _ap(mac, ip, name="AP-1", **extra):
    data = {
        "mac": mac,
        "name": name,
        "ip_address": ip,
        "model": "AIR-AP3802I-B-K9",
        "serial_number": "FOC123",
        "client_count": 4,
    }
    data.update(extra)
    return data


def _import_req(aps, **overrides):
    data = {
        "wlc_ip": "10.0.0.5",
        "wlc_name": "WLC-Main",
        "snmp_version": "v2c",
        "snmp_community": "public",
        "site": "HQ",
        "location": "Floor 1",
        "rack": "R1",
        "aps": [WlcApImportItem(**ap) for ap in aps],
    }
    data.update(overrides)
    return WlcApImportRequest(**data)


# ── Preview ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_marks_aps_already_monitored_by_ip_or_mac(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            await _add_device(session, ip_address="10.0.0.51")  # same IP as AP 1
            await _add_device(session, ip_address="10.0.0.99", ap_mac="aa:bb:cc:dd:ee:02")  # same MAC as AP 2
            aps = [
                {"mac": "00:11:22:33:44:01", "ethernet_mac": "AA:BB:CC:DD:EE:01",
                 "name": "AP-1", "ip_address": "10.0.0.51",
                 "model": "M1", "serial_number": "S1", "client_count": 3,
                 "ap_group": "Lobby-Group", "ap_uptime": "13d 21:50:15"},
                {"mac": "AA:BB:CC:DD:EE:02", "name": "AP-2", "ip_address": "10.0.0.52",
                 "model": "M2", "serial_number": "S2", "client_count": 0,
                 "ap_group": None, "ap_uptime": None},
                {"mac": "00:11:22:33:44:03", "name": "AP-3", "ip_address": "10.0.0.53",
                 "model": "M3", "serial_number": "S3", "client_count": None,
                 "ap_group": "Lobby-Group", "ap_uptime": None},
            ]
            mock_fetch = AsyncMock(return_value=aps)
            with patch("core.snmp_engine.fetch_wlc_access_points", new=mock_fetch):
                resp = await preview_wlc_access_points(
                    WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v2c", snmp_community="public"),
                    session=session,
                )

            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.5", snmp_version="v2c", community="public",
                v3_user=None, v3_auth=None, v3_priv=None,
            )
            result = {ap["name"]: ap for ap in resp["aps"]}
            assert result["AP-1"]["already_monitored"] is True
            assert result["AP-2"]["already_monitored"] is True
            assert result["AP-3"]["already_monitored"] is False
            assert result["AP-3"]["existing_device_id"] is None
            # Ethernet MAC (separate from the controller lookup MAC) is passed through.
            assert result["AP-1"]["ethernet_mac"] == "AA:BB:CC:DD:EE:01"
            assert result["AP-2"].get("ethernet_mac") is None
            # Real zero survives, unavailable stays None.
            assert result["AP-2"]["client_count"] == 0
            assert result["AP-3"]["client_count"] is None
            # AP group / uptime are passed through as reported by the controller.
            assert result["AP-1"]["ap_group"] == "Lobby-Group"
            assert result["AP-1"]["ap_uptime"] == "13d 21:50:15"
            assert result["AP-2"]["ap_group"] is None
            assert result["AP-2"]["ap_uptime"] is None
            assert result["AP-3"]["ap_group"] == "Lobby-Group"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preview_reports_existing_access_point_linkability(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            wlc_id = await _add_device(
                session, ip_address="10.0.0.5", name="WLC-Main",
                device_type="Wireless Controller (WLC)",
            )
            other_wlc_id = await _add_device(
                session, ip_address="10.0.0.6", name="WLC-Other",
                device_type="Wireless Controller (WLC)",
            )
            await _add_device(
                session, ip_address="10.0.0.51", name="AP-Linked-By-IP",
                device_type="Access Point",
            )
            await _add_device(
                session, ip_address="10.0.0.99", name="AP-Linked-By-Mac",
                device_type="Access Point", ap_mac="aa:bb:cc:dd:ee:03",
            )
            await _add_device(session, ip_address="10.0.0.52", name="Switch-At-Ap-Ip")
            await _add_device(
                session, ip_address="10.0.0.53", name="AP-Other-WLC",
                device_type="Access Point", wlc_device_id=other_wlc_id,
            )
            await _add_device(
                session, ip_address="10.0.0.54", name="AP-Same-WLC",
                device_type="Access Point", wlc_device_id=wlc_id,
            )
            await _add_device(
                session, ip_address="10.0.0.55", name="AP-Conflicting-Mac",
                device_type="Access Point", ap_mac="00:11:22:33:44:99",
            )
            controller_aps = [
                {"mac": "00:11:22:33:44:01", "name": "AP-By-IP", "ip_address": "10.0.0.51"},
                {"mac": "00:11:22:33:44:02", "name": "AP-At-Switch-Ip", "ip_address": "10.0.0.52"},
                {"mac": "AA:BB:CC:DD:EE:03", "name": "AP-By-Mac", "ip_address": "10.0.0.56"},
                {"mac": "00:11:22:33:44:04", "name": "AP-Other-Wlc", "ip_address": "10.0.0.53"},
                {"mac": "00:11:22:33:44:05", "name": "AP-Same-Wlc", "ip_address": "10.0.0.54"},
                {"mac": "00:11:22:33:44:06", "name": "AP-Bad-Mac", "ip_address": "10.0.0.55"},
                {"mac": "00:11:22:33:44:07", "name": "AP-Brand-New", "ip_address": "10.0.0.57"},
            ]
            with patch("core.snmp_engine.fetch_wlc_access_points",
                       new=AsyncMock(return_value=controller_aps)):
                resp = await preview_wlc_access_points(
                    WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v2c",
                                        snmp_community="public"),
                    session=session,
                )

            result = {ap["name"]: ap for ap in resp["aps"]}
            by_ip = result["AP-By-IP"]
            assert by_ip["already_monitored"] is True
            assert by_ip["existing_device_name"] == "AP-Linked-By-IP"
            assert by_ip["existing_device_type"] == "Access Point"
            assert by_ip["linkable"] is True
            assert by_ip["skip_reason"] is None

            at_switch = result["AP-At-Switch-Ip"]
            assert at_switch["already_monitored"] is True
            assert at_switch["existing_device_type"] == "Switch"
            assert at_switch["linkable"] is False
            assert at_switch["skip_reason"] == "not_access_point"

            by_mac = result["AP-By-Mac"]
            assert by_mac["already_monitored"] is True
            assert by_mac["existing_device_name"] == "AP-Linked-By-Mac"
            assert by_mac["linkable"] is True

            other = result["AP-Other-Wlc"]
            assert other["already_monitored"] is True
            assert other["linkable"] is False
            assert other["skip_reason"] == "linked_to_other_wlc"

            same = result["AP-Same-Wlc"]
            assert same["linkable"] is True
            assert same["skip_reason"] is None

            bad_mac = result["AP-Bad-Mac"]
            assert bad_mac["already_monitored"] is True
            assert bad_mac["linkable"] is False
            assert bad_mac["skip_reason"] == "mac_conflict"

            brand_new = result["AP-Brand-New"]
            assert brand_new["already_monitored"] is False
            assert brand_new["existing_device_id"] is None
            assert brand_new["existing_device_name"] is None
            assert brand_new["existing_device_type"] is None
            assert brand_new["linkable"] is False
            assert brand_new["skip_reason"] is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preview_requires_snmp_credentials(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            mock_fetch = AsyncMock()
            with patch("core.snmp_engine.fetch_wlc_access_points", new=mock_fetch):
                with pytest.raises(HTTPException) as exc_info:
                    await preview_wlc_access_points(
                        WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v2c", snmp_community="  "),
                        session=session,
                    )
                assert exc_info.value.status_code == 400
                assert "Community string" in exc_info.value.detail
                with pytest.raises(HTTPException) as exc_info:
                    await preview_wlc_access_points(
                        WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v3"),
                        session=session,
                    )
                assert exc_info.value.status_code == 400
                assert "v3 username" in exc_info.value.detail
            mock_fetch.assert_not_awaited()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preview_with_blank_credentials_reuses_saved_wlc_snmp_settings(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            await _add_device(
                session, ip_address="10.0.0.5", name="WLC-Main",
                device_type="Wireless Controller (WLC)", snmp_version="v3",
                snmp_community=None, snmp_v3_user="snmpuser",
                snmp_v3_auth="authpass", snmp_v3_priv="privpass",
            )
            aps = [{"mac": "00:11:22:33:44:01", "name": "AP-1", "ip_address": "10.0.0.51",
                    "model": "M1", "serial_number": "S1", "client_count": 2}]
            mock_fetch = AsyncMock(return_value=aps)
            with patch("core.snmp_engine.fetch_wlc_access_points", new=mock_fetch):
                resp = await preview_wlc_access_points(
                    WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v2c", snmp_community=""),
                    session=session,
                )

            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.5", snmp_version="v3", community=None,
                v3_user="snmpuser", v3_auth="authpass", v3_priv="privpass",
            )
            assert len(resp["aps"]) == 1
            assert "privpass" not in str(resp)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preview_trims_whitespace_around_community(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            mock_fetch = AsyncMock(return_value=[])
            with patch("core.snmp_engine.fetch_wlc_access_points", new=mock_fetch):
                await preview_wlc_access_points(
                    WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v2c",
                                        snmp_community="  public \n"),
                    session=session,
                )
            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.5", snmp_version="v2c", community="public",
                v3_user=None, v3_auth=None, v3_priv=None,
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preview_failure_hints_saved_credentials_without_leaking_them(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            await _add_device(
                session, ip_address="10.0.0.5", name="WLC-Main",
                device_type="Wireless Controller (WLC)", snmp_version="v2c",
                snmp_community="saved-secret",
            )
            with patch(
                "core.snmp_engine.fetch_wlc_access_points",
                new=AsyncMock(side_effect=WlcSnmpError("WLC did not respond to SNMP (RequestTimedOut)")),
            ):
                with pytest.raises(HTTPException) as exc_info:
                    await preview_wlc_access_points(
                        WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v2c",
                                            snmp_community="typed-secret"),
                        session=session,
                    )
            assert exc_info.value.status_code == 502
            assert "did not respond" in exc_info.value.detail
            assert "leave the SNMP credentials blank" in exc_info.value.detail
            assert "typed-secret" not in exc_info.value.detail
            assert "saved-secret" not in exc_info.value.detail
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preview_maps_snmp_errors_to_502_and_never_leaks_community(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            with patch(
                "core.snmp_engine.fetch_wlc_access_points",
                new=AsyncMock(side_effect=WlcSnmpError("WLC did not respond to SNMP")),
            ):
                with pytest.raises(HTTPException) as exc_info:
                    await preview_wlc_access_points(
                        WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v2c", snmp_community="s3cret"),
                        session=session,
                    )
            assert exc_info.value.status_code == 502
            assert "did not respond" in exc_info.value.detail
            assert "s3cret" not in exc_info.value.detail

            with patch(
                "core.snmp_engine.fetch_wlc_access_points",
                new=AsyncMock(side_effect=RuntimeError("boom s3cret")),
            ):
                with pytest.raises(HTTPException) as exc_info:
                    await preview_wlc_access_points(
                        WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="v2c", snmp_community="s3cret"),
                        session=session,
                    )
            assert exc_info.value.status_code == 502
            assert "s3cret" not in exc_info.value.detail
    finally:
        await engine.dispose()


def test_wlc_request_validation_rejects_bad_ip_and_version():
    with pytest.raises(Exception):
        WlcApPreviewRequest(wlc_ip="not-an-ip", snmp_version="v2c", snmp_community="public")
    with pytest.raises(Exception):
        WlcApPreviewRequest(wlc_ip="10.0.0.5", snmp_version="None", snmp_community="public")
    with pytest.raises(Exception):
        WlcApImportItem(mac="AA:BB:CC:DD:EE:FF", ip_address="10.0.0.9", client_count=-1)
    # AP group / uptime from the preview are length-limited before import.
    with pytest.raises(Exception):
        WlcApImportItem(mac="AA:BB:CC:DD:EE:FF", ip_address="10.0.0.9", ap_group="x" * 129)
    with pytest.raises(Exception):
        WlcApImportItem(mac="AA:BB:CC:DD:EE:FF", ip_address="10.0.0.9", ap_uptime="x" * 65)


# ── Import ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_import_creates_wlc_and_linked_ping_only_aps(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            req = _import_req([
                _ap("00:11:22:33:44:01", "10.0.0.51", name="AP-Lobby", client_count=0,
                    ethernet_mac="aa-bb-cc-dd-ee-f1", ap_group="Lobby-Group", ap_uptime="13d 21:50:15"),
                _ap("aa-bb-cc-dd-ee-02", "10.0.0.52", name="AP-Warehouse", client_count=None, serial_number=None,
                    ap_group="", ap_uptime=""),
            ])
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()) as mock_refresh:
                resp = await import_wlc_access_points(req, session=session)
            mock_refresh.assert_awaited_once()

            assert resp == {
                "message": "2 access point(s) imported",
                "wlc_device_id": resp["wlc_device_id"],
                "wlc_created": True,
                "added_count": 2,
                "linked_count": 0,
                "skipped_count": 0,
            }
            # Credentials are never echoed in the response.
            assert "public" not in str(resp)

            wlc = await session.get(Device, resp["wlc_device_id"])
            assert wlc.ip_address == "10.0.0.5"
            assert wlc.name == "WLC-Main"
            assert wlc.device_type == "Wireless Controller (WLC)"
            assert wlc.snmp_version == "v2c"
            assert wlc.snmp_community == "public"
            assert (wlc.site, wlc.location, wlc.rack) == ("HQ", "Floor 1", "R1")

            aps = (await session.execute(
                select(Device).where(Device.wlc_device_id == wlc.id).order_by(Device.id)
            )).scalars().all()
            assert len(aps) == 2
            for ap, mac in zip(aps, ["00:11:22:33:44:01", "AA:BB:CC:DD:EE:02"]):
                assert ap.device_type == "Access Point"
                assert ap.snmp_version == "None"
                assert ap.snmp_community is None
                assert ap.ap_mac == mac
                assert ap.enabled is True
                assert ap.check_interval == 120
                assert (ap.site, ap.location, ap.rack) == ("HQ", "Floor 1", "R1")
            assert [ap.ap_ethernet_mac for ap in aps] == ["AA:BB:CC:DD:EE:F1", None]
            assert [ap.ap_group for ap in aps] == ["Lobby-Group", None]

            st_lobby = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == aps[0].id)
            )).scalar_one()
            # Zero is stored as a real snapshot with a fetch time.
            assert st_lobby.client_count == 0
            assert st_lobby.client_count_updated_at is not None
            assert st_lobby.serial_number == "FOC123"
            assert st_lobby.ap_uptime == "13d 21:50:15"

            st_wh = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == aps[1].id)
            )).scalar_one()
            assert st_wh.client_count is None
            assert st_wh.client_count_updated_at is None
            assert st_wh.serial_number is None
            assert st_wh.ap_uptime is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_uptime_only_still_records_snapshot_time(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            req = _import_req([
                _ap("00:11:22:33:44:01", "10.0.0.51", client_count=None,
                    ap_group="  Lobby-Group  ", ap_uptime=" 0d 01:00:00 "),
            ])
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)
            ap = (await session.execute(
                select(Device).where(Device.wlc_device_id == resp["wlc_device_id"])
            )).scalars().one()
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap.id)
            )).scalar_one()
            assert ap.ap_group == "Lobby-Group"
            assert status.ap_uptime == "0d 01:00:00"
            assert status.client_count is None
            assert status.client_count_updated_at is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_links_existing_access_point_and_preserves_user_fields(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            old_time = datetime(2025, 1, 1, 12, 0, 0)
            ap_id = await _add_device(
                session,
                name="AP-Old-Name",
                ip_address="10.0.0.51",
                device_type="Access Point",
                site="Branch",
                location="Closet",
                rack="R9",
                remark="keep me",
                enabled=False,
                check_interval=300,
                snmp_version="None",
                model=None,
            )
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            status.status = "ONLINE"
            status.client_count = 99
            status.client_count_updated_at = old_time
            status.serial_number = "KEEP-SERIAL"
            await session.commit()

            req = _import_req([
                _ap("aa-bb-cc-dd-ee-01", "10.0.0.51", name="AP-Controller-Name",
                    ethernet_mac="aa-bb-cc-dd-ee-f1", ap_group="Lobby-Group",
                    ap_uptime="13d 21:50:15", client_count=4, serial_number="FOC123"),
            ])
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)

            assert resp["added_count"] == 0
            assert resp["linked_count"] == 1
            assert resp["skipped_count"] == 0
            assert resp["message"] == "0 access point(s) imported, 1 existing linked"

            wlc = await session.get(Device, resp["wlc_device_id"])
            ap = await session.get(Device, ap_id)
            # Identity, linkage and controller-reported metadata are updated.
            assert ap.wlc_device_id == wlc.id
            assert ap.ap_mac == "AA:BB:CC:DD:EE:01"
            assert ap.ap_ethernet_mac == "AA:BB:CC:DD:EE:F1"
            assert ap.ap_group == "Lobby-Group"
            assert ap.model == "AIR-AP3802I-B-K9"
            # User-owned monitoring settings and import site fields are preserved.
            assert ap.name == "AP-Old-Name"
            assert ap.ip_address == "10.0.0.51"
            assert (ap.site, ap.location, ap.rack) == ("Branch", "Closet", "R9")
            assert ap.remark == "keep me"
            assert ap.enabled is False
            assert ap.check_interval == 300
            assert ap.snmp_version == "None"
            assert ap.device_type == "Access Point"

            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            assert status.status == "ONLINE"
            assert status.client_count == 4
            assert status.client_count_updated_at > old_time
            assert status.ap_uptime == "13d 21:50:15"
            # An existing serial number is not overwritten.
            assert status.serial_number == "KEEP-SERIAL"

            # The existing AP was linked, not duplicated.
            all_devices = (await session.execute(select(Device))).scalars().all()
            assert len(all_devices) == 2
            assert [d.id for d in all_devices if d.device_type == "Access Point"] == [ap_id]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_link_creates_missing_status_row(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            ap_id = await _add_device(
                session, name="AP-No-Status", ip_address="10.0.0.51",
                device_type="Access Point",
            )
            # Simulate a legacy device row without a status snapshot.
            await session.execute(
                DeviceStatus.__table__.delete().where(DeviceStatus.device_id == ap_id)
            )
            await session.commit()

            req = _import_req([
                _ap("00:11:22:33:44:01", "10.0.0.51", client_count=0,
                    ap_uptime="1d 00:00:00", serial_number="FOC123"),
            ])
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)

            assert resp["linked_count"] == 1
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            assert status.status == "UNKNOWN"
            assert status.client_count == 0
            assert status.client_count_updated_at is not None
            assert status.ap_uptime == "1d 00:00:00"
            assert status.serial_number == "FOC123"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_skips_unlinkable_existing_devices(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            other_wlc_id = await _add_device(
                session, ip_address="10.0.0.6", name="WLC-Other",
                device_type="Wireless Controller (WLC)",
            )
            switch_id = await _add_device(session, ip_address="10.0.0.52", name="Switch")
            other_ap_id = await _add_device(
                session, ip_address="10.0.0.53", name="AP-Other-WLC",
                device_type="Access Point", wlc_device_id=other_wlc_id,
                ap_mac="00:11:22:33:44:33",
            )
            conflict_ap_id = await _add_device(
                session, ip_address="10.0.0.54", name="AP-Conflict",
                device_type="Access Point", ap_mac="00:11:22:33:44:99",
            )
            # Matched by MAC, but its controller-reported address is owned by
            # an unrelated non-AP device, so it must not be moved there.
            move_ap_id = await _add_device(
                session, ip_address="10.0.0.96", name="AP-Move",
                device_type="Access Point", ap_mac="00:11:22:33:44:06",
            )
            owner_id = await _add_device(session, ip_address="10.0.0.56", name="Core-Switch")

            req = _import_req([
                _ap("00:11:22:33:44:02", "10.0.0.52", name="AP-At-Switch-Ip"),
                _ap("00:11:22:33:44:03", "10.0.0.53", name="AP-Other-Wlc"),
                _ap("00:11:22:33:44:04", "10.0.0.54", name="AP-Conflict"),
                _ap("00:11:22:33:44:06", "10.0.0.56", name="AP-Move-Conflict"),
                _ap("00:11:22:33:44:07", "10.0.0.57", name="AP-New"),
            ])
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)

            assert resp["added_count"] == 1
            assert resp["linked_count"] == 0
            assert resp["skipped_count"] == 4
            assert resp["message"] == "1 access point(s) imported"

            switch = await session.get(Device, switch_id)
            assert switch.wlc_device_id is None and switch.ap_mac is None
            other_ap = await session.get(Device, other_ap_id)
            assert other_ap.wlc_device_id == other_wlc_id
            assert other_ap.ap_mac == "00:11:22:33:44:33"
            conflict_ap = await session.get(Device, conflict_ap_id)
            assert conflict_ap.wlc_device_id is None
            assert conflict_ap.ap_mac == "00:11:22:33:44:99"
            move_ap = await session.get(Device, move_ap_id)
            assert move_ap.wlc_device_id is None
            assert move_ap.ip_address == "10.0.0.96"
            owner = await session.get(Device, owner_id)
            assert owner.ip_address == "10.0.0.56" and owner.wlc_device_id is None

            wlc = await session.get(Device, resp["wlc_device_id"])
            auto_linked = (await session.execute(
                select(Device).where(Device.wlc_device_id == wlc.id)
            )).scalars().all()
            assert [(d.name, d.ip_address) for d in auto_linked] == [("AP-New", "10.0.0.57")]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_refreshes_ap_already_linked_to_same_wlc(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            old_time = datetime(2025, 1, 1, 12, 0, 0)
            wlc_id, ap_id = await _seed_linked_ap(
                session,
                ap_overrides={"name": "AP-Custom", "ap_mac": "00:11:22:33:44:55"},
                client_count=7, updated_at=old_time,
            )
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            status.serial_number = "OLD-SERIAL"
            await session.commit()

            req = _import_req([
                _ap("00:11:22:33:44:55", "10.0.0.51", name="AP-Controller", client_count=0,
                    ap_group="New-Group", ap_uptime="1d 00:00:00", serial_number="NEW-SERIAL"),
            ], snmp_community="")
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)

            assert resp["wlc_created"] is False
            assert resp["wlc_device_id"] == wlc_id
            assert resp["added_count"] == 0
            assert resp["linked_count"] == 1
            assert resp["skipped_count"] == 0
            assert len((await session.execute(select(Device))).scalars().all()) == 2

            ap = await session.get(Device, ap_id)
            assert ap.name == "AP-Custom"
            assert ap.wlc_device_id == wlc_id
            assert ap.ap_group == "New-Group"
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            assert status.client_count == 0
            assert status.client_count_updated_at > old_time
            assert status.ap_uptime == "1d 00:00:00"
            assert status.serial_number == "OLD-SERIAL"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_relocation_frees_old_ip_for_new_ap(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            ap_id = await _add_device(
                session, ip_address="10.0.0.60", name="AP-Move",
                device_type="Access Point", ap_mac="00:11:22:33:44:10",
            )
            req = _import_req([
                # Matched by radio MAC: the controller reports a new address,
                # so the existing AP moves and its previous IP becomes free.
                _ap("00:11:22:33:44:10", "10.0.0.51", name="AP-Move"),
                _ap("00:11:22:33:44:11", "10.0.0.60", name="AP-Takes-Old-Ip"),
            ])
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)

            assert resp["added_count"] == 1
            assert resp["linked_count"] == 1
            assert resp["skipped_count"] == 0
            wlc_id = resp["wlc_device_id"]
            ap = await session.get(Device, ap_id)
            assert ap.ip_address == "10.0.0.51"
            assert ap.wlc_device_id == wlc_id
            new_ap = (await session.execute(
                select(Device).where(Device.name == "AP-Takes-Old-Ip")
            )).scalars().one()
            assert new_ap.ip_address == "10.0.0.60"
            assert new_ap.wlc_device_id == wlc_id
            assert new_ap.ap_mac == "00:11:22:33:44:11"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_into_existing_wlc_skips_duplicates_and_wlc_ip(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            wlc_id = await _add_device(
                session, ip_address="10.0.0.5", name="Existing-WLC",
                device_type="Wireless Controller (WLC)", snmp_version="v2c", snmp_community="old",
            )
            await _add_device(session, ip_address="10.0.0.52", ap_mac="AA:BB:CC:DD:EE:02")
            req = _import_req([
                _ap("00:11:22:33:44:01", "10.0.0.51", name="AP-New"),
                _ap("00:11:22:33:44:09", "10.0.0.52", name="AP-DupIp"),
                _ap("aa:bb:cc:dd:ee:02", "10.0.0.53", name="AP-DupMac"),
                _ap("00:11:22:33:44:01", "10.0.0.54", name="AP-DupInRequest"),
                _ap("00:11:22:33:44:05", "10.0.0.5", name="AP-IsWlcIp"),
                _ap("not-a-mac", "10.0.0.55", name="AP-BadMac"),
            ])
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)

            assert resp["wlc_created"] is False
            assert resp["wlc_device_id"] == wlc_id
            assert resp["added_count"] == 1
            assert resp["skipped_count"] == 5

            wlc = await session.get(Device, wlc_id)
            assert wlc.snmp_community == "public"  # credentials updated in place
            assert wlc.name == "Existing-WLC"

            imported = (await session.execute(
                select(Device).where(Device.wlc_device_id == wlc_id)
            )).scalars().all()
            assert [d.name for d in imported] == ["AP-New"]
            assert len((await session.execute(select(Device))).scalars().all()) == 3
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_with_blank_credentials_keeps_saved_wlc_snmp_settings(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            wlc_id = await _add_device(
                session, ip_address="10.0.0.5", name="Existing-WLC",
                device_type="Wireless Controller (WLC)",
                snmp_version="v2c", snmp_community="saved-community",
            )
            req = _import_req(
                [_ap("00:11:22:33:44:01", "10.0.0.51")],
                snmp_version="v2c", snmp_community="",
            )
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)

            assert resp["wlc_created"] is False
            assert resp["wlc_device_id"] == wlc_id
            assert resp["added_count"] == 1
            wlc = await session.get(Device, wlc_id)
            assert wlc.snmp_version == "v2c"
            assert wlc.snmp_community == "saved-community"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_blank_credentials_without_existing_device_is_rejected(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            req = _import_req(
                [_ap("00:11:22:33:44:01", "10.0.0.51")],
                snmp_version="v2c", snmp_community="  ",
            )
            with pytest.raises(HTTPException) as exc_info:
                await import_wlc_access_points(req, session=session)
            assert exc_info.value.status_code == 400
            assert "Community string is required" in exc_info.value.detail
            assert (await session.execute(select(Device))).scalars().all() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_v3_stores_v3_fields_and_never_community(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            req = _import_req(
                [_ap("00:11:22:33:44:01", "10.0.0.51")],
                snmp_version="v3",
                snmp_community="should-not-be-stored",
                snmp_v3_user="snmpuser",
                snmp_v3_auth="authpass123",
                snmp_v3_priv="privpass123",
            )
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                resp = await import_wlc_access_points(req, session=session)
            wlc = await session.get(Device, resp["wlc_device_id"])
            assert wlc.snmp_version == "v3"
            assert wlc.snmp_community is None
            assert wlc.snmp_v3_user == "snmpuser"
            assert wlc.snmp_v3_auth == "authpass123"
            assert wlc.snmp_v3_priv == "privpass123"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_validates_selection_and_limit(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            with patch("api.devices.device_cache.refresh_from_db", new=AsyncMock()):
                with pytest.raises(HTTPException) as exc_info:
                    await import_wlc_access_points(_import_req([]), session=session)
                assert exc_info.value.status_code == 400

                too_many = [
                    _ap(f"00:11:22:33:{i // 256:02X}:{i % 256:02X}", f"10.0.{i // 254}.{i % 254 + 1}")
                    for i in range(MAX_WLC_AP_IMPORT + 1)
                ]
                with pytest.raises(HTTPException) as exc_info:
                    await import_wlc_access_points(_import_req(too_many), session=session)
                assert exc_info.value.status_code == 400
                assert "Maximum 500" in exc_info.value.detail

            assert (await session.execute(select(Device))).scalars().all() == []
    finally:
        await engine.dispose()


# ── On-demand AP client refresh ──────────────────────────────────────────


async def _seed_linked_ap(session, *, wlc_overrides=None, ap_overrides=None,
                          client_count=None, updated_at=None):
    wlc_data = {
        "name": "WLC-Main", "ip_address": "10.0.0.5",
        "device_type": "Wireless Controller (WLC)",
        "snmp_version": "v2c", "snmp_community": "public",
    }
    wlc_data.update(wlc_overrides or {})
    wlc = Device(**wlc_data)
    session.add(wlc)
    await session.flush()
    ap_data = {
        "name": "AP-Lobby", "ip_address": "10.0.0.51",
        "device_type": "Access Point", "snmp_version": "None",
        "wlc_device_id": wlc.id, "ap_mac": "00:11:22:33:44:55",
    }
    ap_data.update(ap_overrides or {})
    ap = Device(**ap_data)
    session.add(ap)
    await session.flush()
    session.add(DeviceStatus(
        device_id=ap.id, status="ONLINE", fail_count=0,
        client_count=client_count, client_count_updated_at=updated_at,
    ))
    session.add(DeviceStatus(device_id=wlc.id, status="ONLINE", fail_count=0))
    await session.commit()
    return wlc.id, ap.id


@pytest.mark.asyncio
async def test_refresh_clients_persists_zero_and_uses_linked_wlc_credentials(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            _wlc_id, ap_id = await _seed_linked_ap(
                session, client_count=7, updated_at=datetime(2025, 1, 1, 12, 0, 0),
            )
            mock_fetch = AsyncMock(return_value={
                "mac": "00:11:22:33:44:55",
                "ethernet_mac": "aa:bb:cc:dd:ee:01",
                "client_count": 0,
                "ap_group": " Lobby-Group ",
                "ap_uptime": "13d 21:50:15",
                "clients_supported": True,
                "clients": [{
                    "mac": "AA:BB:CC:DD:EE:01", "ip_address": "10.0.0.100",
                    "username": "alice", "ssid": "Corp",
                }],
                "cdp_supported": True,
                "cdp_neighbors": [{
                    "name": "CORE-SW1", "ip_address": "10.0.0.2", "port": "Gi1/0/12",
                    "platform": "Cisco Catalyst 3750X", "version": "15.2(4)E",
                    "local_interface": 3,
                }],
            })
            with patch("core.snmp_engine.fetch_wlc_ap_details", new=mock_fetch):
                resp = await refresh_device_clients(ap_id, session=session)

            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.5", snmp_version="v2c", ap_mac="00:11:22:33:44:55",
                community="public", v3_user=None, v3_auth=None, v3_priv=None,
            )
            assert resp["message"] == "AP details updated"
            assert resp["elapsed_s"] >= 0
            assert resp["device"]["client_count"] == 0
            assert resp["device"]["ap_ethernet_mac"] == "AA:BB:CC:DD:EE:01"
            assert resp["device"]["ap_group"] == "Lobby-Group"
            assert resp["device"]["ap_uptime"] == "13d 21:50:15"
            assert resp["device"]["ap_clients_data"] == {
                "supported": True,
                "clients": [{
                    "mac": "AA:BB:CC:DD:EE:01", "ip_address": "10.0.0.100",
                    "username": "alice", "ssid": "Corp",
                }],
            }
            assert resp["device"]["ap_cdp_data"]["supported"] is True
            assert resp["device"]["ap_cdp_data"]["neighbors"][0]["name"] == "CORE-SW1"
            assert resp["device"]["client_count_updated_at"].endswith("+00:00")
            fetched_at = datetime.fromisoformat(resp["device"]["client_count_updated_at"])
            assert fetched_at > datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

        async with session_factory() as session:
            persisted = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            assert persisted.client_count == 0
            assert persisted.client_count_updated_at > datetime(2025, 1, 1, 12, 0, 0)
            assert persisted.ap_uptime == "13d 21:50:15"
            clients_snapshot = json.loads(persisted.ap_clients_data)
            assert clients_snapshot["supported"] is True
            assert clients_snapshot["clients"][0]["username"] == "alice"
            cdp_snapshot = json.loads(persisted.ap_cdp_data)
            assert cdp_snapshot["neighbors"][0]["name"] == "CORE-SW1"
            persisted_ap = await session.get(Device, ap_id)
            assert persisted_ap.ap_ethernet_mac == "AA:BB:CC:DD:EE:01"
            assert persisted_ap.ap_group == "Lobby-Group"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_clients_keeps_group_clears_uptime_when_unreported(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            _wlc_id, ap_id = await _seed_linked_ap(
                session,
                ap_overrides={"ap_group": "Old-Group"},
                client_count=3, updated_at=datetime(2025, 1, 1, 12, 0, 0),
            )
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            status.ap_uptime = "1d 00:00:00"
            await session.commit()

            mock_fetch = AsyncMock(return_value={
                "mac": "00:11:22:33:44:55",
                "ethernet_mac": None,
                "client_count": 3,
                "ap_group": None,
                "ap_uptime": None,
                "clients_supported": False,
                "clients": [],
                "cdp_supported": False,
                "cdp_neighbors": [],
            })
            with patch("core.snmp_engine.fetch_wlc_ap_details", new=mock_fetch):
                resp = await refresh_device_clients(ap_id, session=session)

            # A platform/firmware without the group/uptime columns degrades gracefully.
            assert resp["device"]["ap_group"] == "Old-Group"
            assert resp["device"]["ap_uptime"] is None
            assert resp["device"]["ap_clients_data"] == {"supported": False, "clients": []}

        async with session_factory() as session:
            persisted = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            assert persisted.ap_uptime is None
            assert json.loads(persisted.ap_clients_data) == {"supported": False, "clients": []}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_clients_supports_v3_linked_wlc(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            _wlc_id, ap_id = await _seed_linked_ap(
                session,
                wlc_overrides={
                    "snmp_version": "v3", "snmp_community": None,
                    "snmp_v3_user": "snmpuser", "snmp_v3_auth": "authpass",
                    "snmp_v3_priv": "privpass",
                },
            )
            mock_fetch = AsyncMock(return_value={
                "mac": "00:11:22:33:44:55",
                "ethernet_mac": None,
                "client_count": 12,
                "ap_group": None,
                "ap_uptime": None,
                "clients_supported": False,
                "clients": [],
                "cdp_supported": False,
                "cdp_neighbors": [],
            })
            with patch("core.snmp_engine.fetch_wlc_ap_details", new=mock_fetch):
                resp = await refresh_device_clients(ap_id, session=session)
            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.5", snmp_version="v3", ap_mac="00:11:22:33:44:55",
                community=None, v3_user="snmpuser", v3_auth="authpass", v3_priv="privpass",
            )
            assert resp["device"]["client_count"] == 12
            assert resp["device"]["ap_ethernet_mac"] is None
            assert resp["device"]["ap_cdp_data"] == {"supported": False, "neighbors": []}
            assert resp["device"]["ap_clients_data"] == {"supported": False, "clients": []}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "side_effect, expected_fragment",
    [
        (WlcSnmpError("WLC did not respond to SNMP"), "WLC did not respond to SNMP"),
        (RuntimeError("boom s3cret"), "AP detail refresh failed"),
        (None, "did not report this AP"),
    ],
)
async def test_refresh_clients_failure_keeps_previous_snapshot(tmp_path, side_effect, expected_fragment):
    engine, session_factory = await _make_db(tmp_path)
    try:
        old_time = datetime(2025, 5, 1, 12, 0, 0)
        async with session_factory() as session:
            _wlc_id, ap_id = await _seed_linked_ap(
                session, ap_overrides={"ap_group": "Old-Group"},
                client_count=7, updated_at=old_time,
            )
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            status.ap_uptime = "13d 21:50:15"
            status.ap_cdp_data = json.dumps({"supported": True, "neighbors": [{"name": "OLD-SW"}]})
            status.ap_clients_data = json.dumps({"supported": True, "clients": [{"mac": "AA:BB:CC:DD:EE:01"}]})
            await session.commit()
            if isinstance(side_effect, Exception):
                mock_fetch = AsyncMock(side_effect=side_effect)
            else:
                mock_fetch = AsyncMock(return_value=side_effect)
            with patch("core.snmp_engine.fetch_wlc_ap_details", new=mock_fetch):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_clients(ap_id, session=session)
            assert exc_info.value.status_code == 502
            assert expected_fragment in exc_info.value.detail
            assert "previous AP details kept" in exc_info.value.detail
            assert "s3cret" not in exc_info.value.detail

        async with session_factory() as session:
            persisted = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == ap_id)
            )).scalar_one()
            assert persisted.client_count == 7
            assert persisted.client_count_updated_at == old_time
            assert persisted.ap_uptime == "13d 21:50:15"
            assert json.loads(persisted.ap_cdp_data)["neighbors"][0]["name"] == "OLD-SW"
            assert json.loads(persisted.ap_clients_data)["clients"][0]["mac"] == "AA:BB:CC:DD:EE:01"
            persisted_ap = await session.get(Device, ap_id)
            assert persisted_ap.ap_group == "Old-Group"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_clients_rejects_unlinked_and_missing_devices(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            plain_id = await _add_device(session, ip_address="10.0.0.30", name="PlainSwitch")
            no_snmp_wlc_id, ap_no_snmp_id = await _seed_linked_ap(
                session,
                wlc_overrides={
                    "ip_address": "10.0.0.6", "snmp_version": "None", "snmp_community": None,
                },
                ap_overrides={"ip_address": "10.0.0.56", "ap_mac": "00:11:22:33:44:66"},
            )
            dangling_wlc_id, dangling_ap_id = await _seed_linked_ap(
                session,
                wlc_overrides={"ip_address": "10.0.0.7"},
                ap_overrides={"ip_address": "10.0.0.57", "ap_mac": "00:11:22:33:44:77"},
            )
            dangling_ap = await session.get(Device, dangling_ap_id)
            dangling_ap.wlc_device_id = 999999
            await session.commit()

            mock_fetch = AsyncMock(return_value=None)
            with patch("core.snmp_engine.fetch_wlc_ap_details", new=mock_fetch):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_clients(plain_id, session=session)
                assert exc_info.value.status_code == 400
                assert "not linked" in exc_info.value.detail

                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_clients(ap_no_snmp_id, session=session)
                assert exc_info.value.status_code == 400
                assert "SNMP is not enabled" in exc_info.value.detail

                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_clients(dangling_ap_id, session=session)
                assert exc_info.value.status_code == 400
                assert "no longer exists" in exc_info.value.detail

                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_clients(999999, session=session)
                assert exc_info.value.status_code == 404

            mock_fetch.assert_not_awaited()
            assert no_snmp_wlc_id and dangling_wlc_id
    finally:
        await engine.dispose()


# ── Linked AP listing for device detail ──────────────────────────────────


@pytest.mark.asyncio
async def test_read_device_aps_lists_only_linked_aps_sorted_by_name(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            wlc = Device(name="WLC-Main", ip_address="10.0.0.5", device_type="Wireless Controller (WLC)")
            other_wlc = Device(name="WLC-Branch", ip_address="10.0.0.6", device_type="Wireless Controller (WLC)")
            session.add_all([wlc, other_wlc])
            await session.flush()

            ap_caps = Device(
                name="AP-2", ip_address="10.0.0.52", device_type="Access Point",
                wlc_device_id=wlc.id, ap_mac="00:11:22:33:44:52",
            )
            ap_lower = Device(
                name="ap-1", ip_address="10.0.0.51", device_type="Access Point",
                wlc_device_id=wlc.id, ap_mac="00:11:22:33:44:51",
                ap_ethernet_mac="AA:BB:CC:DD:EE:51", ap_group="Lobby-Group",
            )
            ap_other = Device(
                name="AP-Branch", ip_address="10.0.0.61", device_type="Access Point",
                wlc_device_id=other_wlc.id, ap_mac="00:11:22:33:44:61",
            )
            ap_unlinked = Device(
                name="AP-Unlinked", ip_address="10.0.0.60", device_type="Access Point",
            )
            session.add_all([ap_caps, ap_lower, ap_other, ap_unlinked])
            await session.flush()
            session.add_all([
                DeviceStatus(device_id=wlc.id, status="ONLINE", fail_count=0),
                DeviceStatus(device_id=other_wlc.id, status="ONLINE", fail_count=0),
                DeviceStatus(
                    device_id=ap_caps.id, status="OFFLINE", fail_count=1,
                ),
                DeviceStatus(
                    device_id=ap_lower.id, status="ONLINE", fail_count=0,
                    client_count=5, client_count_updated_at=datetime(2025, 2, 1, 12, 0, 0),
                    ap_uptime="13d 21:50:15",
                    ap_cdp_data=json.dumps({
                        "supported": True,
                        "neighbors": [{"name": "CORE-SW1", "ip_address": "10.0.0.2"}],
                    }),
                    ap_clients_data=json.dumps({
                        "supported": True,
                        "clients": [{"mac": "AA:BB:CC:DD:EE:01", "ip_address": "10.0.0.100",
                                     "username": "alice", "ssid": "Corp"}],
                    }),
                ),
                DeviceStatus(device_id=ap_other.id, status="ONLINE", fail_count=0),
                DeviceStatus(device_id=ap_unlinked.id, status="ONLINE", fail_count=0),
            ])
            await session.commit()

            resp = await read_device_aps(wlc.id, session=session)
            assert resp["device_id"] == wlc.id
            assert resp["count"] == 2
            # Case-insensitive name ordering; only APs linked to this WLC.
            assert [ap["name"] for ap in resp["aps"]] == ["ap-1", "AP-2"]
            first, second = resp["aps"]
            assert first["status"] == "ONLINE"
            assert first["client_count"] == 5
            assert first["client_count_updated_at"].endswith("+00:00")
            assert first["wlc_device_id"] == wlc.id
            assert first["ap_mac"] == "00:11:22:33:44:51"
            assert first["ap_ethernet_mac"] == "AA:BB:CC:DD:EE:51"
            assert first["ap_group"] == "Lobby-Group"
            assert first["ap_uptime"] == "13d 21:50:15"
            assert first["ap_cdp_data"]["neighbors"][0]["name"] == "CORE-SW1"
            assert first["ap_clients_data"]["supported"] is True
            assert first["ap_clients_data"]["clients"][0]["username"] == "alice"
            assert second["status"] == "OFFLINE"
            assert second["client_count"] is None
            assert second["ap_ethernet_mac"] is None
            assert second["ap_group"] is None
            assert second["ap_uptime"] is None
            assert second["ap_cdp_data"] is None
            assert second["ap_clients_data"] is None

            with pytest.raises(HTTPException) as exc_info:
                await read_device_aps(999999, session=session)
            assert exc_info.value.status_code == 404
    finally:
        await engine.dispose()


# ── WLC deletion unlinks imported APs ────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_wlc_unlinks_imported_aps(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            wlc_id, ap_id = await _seed_linked_ap(session)
            await delete_device(session, wlc_id)

            assert await session.get(Device, wlc_id) is None
            ap = await session.get(Device, ap_id)
            assert ap is not None
            assert ap.wlc_device_id is None
            # AP keeps its MAC for future re-linking, but can no longer refresh.
            assert ap.ap_mac == "00:11:22:33:44:55"

            with patch("core.snmp_engine.fetch_wlc_ap_details", new=AsyncMock()) as mock_fetch:
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_clients(ap_id, session=session)
            assert exc_info.value.status_code == 400
            mock_fetch.assert_not_awaited()
    finally:
        await engine.dispose()


# ── Auto-migration on existing databases ─────────────────────────────────


@pytest.mark.asyncio
async def test_init_db_migrates_wlc_columns_on_existing_database(tmp_path):
    db_path = tmp_path / "legacy.db"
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
            from sqlalchemy import text
            device_cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(devices)"))).fetchall()}
            status_cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(device_status)"))).fetchall()}
        assert {"wlc_device_id", "ap_mac", "ap_ethernet_mac", "ap_group"} <= device_cols
        assert "client_count_updated_at" in status_cols
        assert "ap_uptime" in status_cols
        assert "ap_cdp_data" in status_cols
        assert "ap_clients_data" in status_cols
        assert "lldp_data" in status_cols
        assert "lldp_updated_at" in status_cols
        assert "switch_ports_data" in status_cols
        assert "switch_ports_updated_at" in status_cols
        # Idempotent: a second run adds nothing and does not raise.
        await db_session.init_db()
    finally:
        db_session.engine = original_engine
        await async_engine.dispose()
