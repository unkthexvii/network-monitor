"""Tests for on-demand LLDP-MIB neighbor fetch, API endpoint and helpers."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.devices import refresh_device_lldp
from core import snmp_engine as se
from core.snmp_engine import (
    LldpSnmpError,
    _lldp_identifier_text,
    _lldp_man_addr_from_suffix,
    _pick_man_addr,
    fetch_lldp_neighbors,
)
from database.models import Base, Device, DeviceStatus


class FakeVarBind:
    def __init__(self, oid, value):
        self._oid = oid
        self._value = value

    def __getitem__(self, idx):
        if idx == 0:
            return self._OidProxy(self._oid)
        if idx == 1:
            return self._value
        raise IndexError(idx)

    class _OidProxy:
        def __init__(self, oid):
            self._oid = oid

        def prettyPrint(self):
            return self._oid


class RawOctets:
    """OctetString carrying raw bytes (LLDP ids, management addresses, ...)."""

    def __init__(self, raw: bytes):
        self.raw = raw

    def prettyPrint(self):
        return "0x" + self.raw.hex()

    def asOctets(self):
        return self.raw


class NoSuchInstance:
    pass


class NoSuchObject:
    pass


class FakeErrorStatus:
    def __init__(self, text):
        self.text = text

    def prettyPrint(self):
        return self.text


def _col(column, rows):
    """One GETBULK response for a single column walk (ends outside column)."""
    response = [[FakeVarBind(f"{column}.{suffix}", val)] for suffix, val in rows]
    response.append([FakeVarBind(column + "0.0", "1")])
    return response


def _probe(varbind=None, error_status=None, error_indication=None, oid=None):
    calls = []

    async def mock_get_cmd(*args, **kwargs):
        calls.append(args)

        async def _inner():
            binds = []
            if varbind is not None:
                binds.append(FakeVarBind(oid or se.SNMP_OID_LLDP_LOC_CHASSIS_ID, varbind))
            return (error_indication, error_status, 0, binds)

        return _inner()

    return mock_get_cmd, calls


def _bulk(sequence, error_indication=None):
    calls = []

    async def mock_bulk_cmd(*args, **kwargs):
        idx = len(calls)
        calls.append(args)
        response = sequence[idx] if idx < len(sequence) else _col("9.9.9", [])
        indication = error_indication

        async def _inner():
            return (indication, None, None, response)

        return _inner()

    return mock_bulk_cmd, calls


async def _run_fetch(bulk_responses, probe_varbind="local-chassis",
                     probe_error_status=None, probe_error_indication=None,
                     bulk_error_indication=None, **kwargs):
    mock_get, get_calls = _probe(
        probe_varbind, probe_error_status, probe_error_indication,
    )
    mock_bulk, bulk_calls = _bulk(bulk_responses, bulk_error_indication)
    with patch.object(se, "getCmd", new=mock_get), \
            patch.object(se, "bulkCmd", new=mock_bulk), \
            patch.object(se, "_build_snmp_auth_data", return_value="auth") as auth_mock:
        result = await fetch_lldp_neighbors(
            "10.0.0.10", "v2c", community="public", engine=object(), **kwargs,
        )
    return result, get_calls, bulk_calls, auth_mock


# ── Helper decoding ──────────────────────────────────────────────────────

def test_lldp_identifier_text_decodes_mac_and_network_addresses():
    mac_raw = RawOctets(bytes([0x00, 0x11, 0x22, 0x33, 0x44, 0x55]))
    assert _lldp_identifier_text(4, mac_raw, mac_subtype=4, network_subtype=5) == "00:11:22:33:44:55"
    assert _lldp_identifier_text(None, mac_raw, mac_subtype=4, network_subtype=5) is None
    assert _lldp_identifier_text(4, RawOctets(b"\x00" * 6), mac_subtype=4, network_subtype=5) is None

    # networkAddress: IANA address-family octet + address, or bare address.
    assert _lldp_identifier_text(
        5, RawOctets(b"\x01\x0a\x00\x01\x05"), mac_subtype=4, network_subtype=5
    ) == "10.0.1.5"
    assert _lldp_identifier_text(
        5, RawOctets(b"\x0a\x00\x01\x05"), mac_subtype=4, network_subtype=5
    ) == "10.0.1.5"
    ipv6 = bytes.fromhex("20010db8000000000000000000000001")
    assert _lldp_identifier_text(
        5, RawOctets(b"\x02" + ipv6), mac_subtype=4, network_subtype=5
    ) == "2001:db8::1"
    assert _lldp_identifier_text(
        5, RawOctets(ipv6), mac_subtype=4, network_subtype=5
    ) == "2001:db8::1"
    # Unknown family / malformed lengths are undecodable, never raw text.
    assert _lldp_identifier_text(
        5, RawOctets(b"\x03\x01\x02"), mac_subtype=4, network_subtype=5
    ) is None
    assert _lldp_identifier_text(
        5, RawOctets(b"\x01\x0a\x00"), mac_subtype=4, network_subtype=5
    ) is None

    # Text identifier subtypes are passed through as stripped text.
    assert _lldp_identifier_text(7, " GigabitEthernet1/0/1 ", mac_subtype=4, network_subtype=5) == "GigabitEthernet1/0/1"
    assert _lldp_identifier_text(7, "   ", mac_subtype=4, network_subtype=5) is None
    assert _lldp_identifier_text(7, None, mac_subtype=4, network_subtype=5) is None


def test_lldp_man_addr_from_suffix_parses_index_variants():
    # Index layout: timeMark.localPortNum.remIndex.manAddrSubtype.manAddr
    # IPv4 with the length-prefixed (non-IMPLIED) octet string index.
    assert _lldp_man_addr_from_suffix((0, 1, 1, 1, 4, 10, 0, 1, 5)) == "10.0.1.5"
    # Bare IPv4 (no length prefix).
    assert _lldp_man_addr_from_suffix((0, 1, 1, 1, 10, 0, 1, 5)) == "10.0.1.5"
    ipv6 = (0x20, 0x01, 0x0d, 0xb8) + (0,) * 11 + (1,)
    assert _lldp_man_addr_from_suffix((0, 1, 1, 2, 16) + ipv6) == "2001:db8::1"
    assert _lldp_man_addr_from_suffix((0, 1, 1, 2) + ipv6) == "2001:db8::1"
    mac = (0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF)
    assert _lldp_man_addr_from_suffix((0, 1, 1, 6, 6) + mac) == "AA:BB:CC:DD:EE:FF"
    assert _lldp_man_addr_from_suffix((0, 1, 1, 6) + mac) == "AA:BB:CC:DD:EE:FF"

    # Unsupported subtypes, short suffixes and wrong lengths return None.
    assert _lldp_man_addr_from_suffix((0, 1, 1, 3, 4, 1, 2, 3, 4)) is None
    assert _lldp_man_addr_from_suffix((0, 1, 1, 1)) is None
    assert _lldp_man_addr_from_suffix((0, 1, 1, 1, 4, 10, 0)) is None
    assert _lldp_man_addr_from_suffix(()) is None
    assert _lldp_man_addr_from_suffix(None) is None


def test_pick_man_addr_prefers_ipv4():
    assert _pick_man_addr(None) is None
    assert _pick_man_addr([]) is None
    assert _pick_man_addr(["2001:db8::1"]) == "2001:db8::1"
    assert _pick_man_addr(["2001:db8::1", "10.0.0.1", "10.0.0.2"]) == "10.0.0.1"
    assert _pick_man_addr(["AA:BB:CC:DD:EE:FF", "10.0.0.1"]) == "10.0.0.1"


# ── fetch_lldp_neighbors ─────────────────────────────────────────────────

def _lldp_table_responses():
    """GETBULK responses in the exact column order fetch_lldp_neighbors walks."""
    ipv6 = bytes.fromhex("20010db8000000000000000000000001")
    return [
        # 1. lldpRemSysName
        _col(se.SNMP_OID_LLDP_REM_SYS_NAME, [
            ("0.1.1", "core-sw1"),
            ("0.2.1", "edge-sw2"),
        ]),
        # 2. lldpRemChassisIdSubtype
        _col(se.SNMP_OID_LLDP_REM_CHASSIS_ID_SUBTYPE, [("0.1.1", "4"), ("0.2.1", "5")]),
        # 3. lldpRemChassisId
        _col(se.SNMP_OID_LLDP_REM_CHASSIS_ID, [
            ("0.1.1", RawOctets(bytes([0x00, 0x11, 0x22, 0x33, 0x44, 0x55]))),
            ("0.2.1", RawOctets(bytes([1, 10, 10, 1, 2]))),
        ]),
        # 4. lldpRemPortIdSubtype
        _col(se.SNMP_OID_LLDP_REM_PORT_ID_SUBTYPE, [("0.1.1", "5"), ("0.2.1", "3")]),
        # 5. lldpRemPortId
        _col(se.SNMP_OID_LLDP_REM_PORT_ID, [
            ("0.1.1", "GigabitEthernet1/0/1"),
            ("0.2.1", RawOctets(bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF]))),
        ]),
        # 6. lldpRemPortDesc
        _col(se.SNMP_OID_LLDP_REM_PORT_DESC, [("0.1.1", "GigabitEthernet1/0/1"), ("0.2.1", "to-server")]),
        # 7. lldpRemSysDesc
        _col(se.SNMP_OID_LLDP_REM_SYS_DESC, [
            ("0.1.1", "Cisco IOS Software, C3750X"),
            ("0.2.1", "Linux host 6.1"),
        ]),
        # 8. lldpLocPortDesc
        _col(se.SNMP_OID_LLDP_LOC_PORT_DESC, [("1", ""), ("2", "eth0")]),
        # 9. lldpLocPortIdSubtype
        _col(se.SNMP_OID_LLDP_LOC_PORT_ID_SUBTYPE, [("1", "5"), ("2", "5")]),
        # 10. lldpLocPortId
        _col(se.SNMP_OID_LLDP_LOC_PORT_ID, [("1", "GigabitEthernet1/0/1"), ("2", "eth0")]),
        # 11. lldpRemManAddrIfSubtype (index: timeMark.localPort.remIndex.subtype.addr)
        _col(se.SNMP_OID_LLDP_REM_MAN_ADDR_IF_SUBTYPE, [
            ("0.1.1.1.4.10.0.1.5", "2"),
            ("0.1.1.2.16." + ".".join(str(b) for b in ipv6), "2"),
            # Bare IPv4 index (no length prefix) for neighbor B.
            ("0.2.1.1.10.0.2.5", "2"),
        ]),
    ]


@pytest.mark.asyncio
async def test_fetch_lldp_neighbors_parses_remote_table():
    result, get_calls, bulk_calls, auth_mock = await _run_fetch(_lldp_table_responses())

    assert result["supported"] is True
    neighbors = result["neighbors"]
    assert [n["name"] for n in neighbors] == ["edge-sw2", "core-sw1"]
    assert len(get_calls) == 1
    assert len(bulk_calls) == 11
    auth_mock.assert_called_once_with("10.0.0.10", "v2c", "public", None, None, None)

    # Neighbor A: local port falls back to lldpLocPortId when desc is empty;
    # IPv4 management address preferred over IPv6; remote port desc/id.
    core = neighbors[1]
    assert core == {
        "local_port": "GigabitEthernet1/0/1",
        "local_port_num": 1,
        "name": "core-sw1",
        "ip_address": "10.0.1.5",
        "port": "GigabitEthernet1/0/1",
        "port_description": "GigabitEthernet1/0/1",
        "chassis_id": "00:11:22:33:44:55",
        "description": "Cisco IOS Software, C3750X",
    }
    # Neighbor B: local port description wins, remote port description wins,
    # networkAddress chassis id decoded from length-prefixed bytes.
    edge = neighbors[0]
    assert edge["local_port"] == "eth0"
    assert edge["local_port_num"] == 2
    assert edge["ip_address"] == "10.0.2.5"
    assert edge["port"] == "to-server"
    assert edge["port_description"] == "to-server"
    assert edge["chassis_id"] == "10.10.1.2"
    assert edge["description"] == "Linux host 6.1"


@pytest.mark.asyncio
async def test_fetch_lldp_neighbors_supported_with_no_neighbors():
    responses = [_col(se.SNMP_OID_LLDP_REM_SYS_NAME, [])]
    result, _get_calls, bulk_calls, _auth = await _run_fetch(responses)

    assert result == {"supported": True, "neighbors": []}
    assert len(bulk_calls) == 1


@pytest.mark.asyncio
async def test_fetch_lldp_neighbors_unsupported_agent():
    responses = [_col(se.SNMP_OID_LLDP_REM_SYS_NAME, [])]
    # v2c agent answers GET with NoSuchInstance and has no remote table.
    result, _get_calls, bulk_calls, _auth = await _run_fetch(
        responses, probe_varbind=NoSuchInstance(),
    )
    assert result == {"supported": False, "neighbors": []}
    assert len(bulk_calls) == 1

    # SNMP error-status noSuchName for the probe is also "not implemented".
    result, _get_calls, bulk_calls, _auth = await _run_fetch(
        responses, probe_varbind=None,
        probe_error_status=FakeErrorStatus("noSuchName"),
    )
    assert result == {"supported": False, "neighbors": []}

    # Probe answered with a NoSuchObject varbind.
    result, _get_calls, _bulk_calls, _auth = await _run_fetch(
        responses, probe_varbind=NoSuchObject(),
    )
    assert result == {"supported": False, "neighbors": []}


@pytest.mark.asyncio
async def test_fetch_lldp_neighbors_proceeds_when_only_remote_table_exists():
    # Some agents fail/omit lldpLocChassisId but still expose the remote table.
    responses = [
        _col(se.SNMP_OID_LLDP_REM_SYS_NAME, [("0.5.1", "partial-switch")]),
    ]
    result, _get_calls, bulk_calls, _auth = await _run_fetch(
        responses, probe_varbind=NoSuchObject(),
    )
    assert result["supported"] is True
    assert len(result["neighbors"]) == 1
    neighbor = result["neighbors"][0]
    assert neighbor["name"] == "partial-switch"
    assert neighbor["local_port"] == "Port 5"
    assert neighbor["ip_address"] is None
    assert neighbor["chassis_id"] is None
    assert neighbor["port"] is None
    # 1 sysName walk (doubles as the table probe) + 10 remaining columns.
    assert len(bulk_calls) == 11


@pytest.mark.asyncio
async def test_fetch_lldp_neighbors_walk_error_is_not_reported_as_empty():
    probe_get, _get_calls = _probe("local-chassis")
    mock_bulk, _bulk_calls = _bulk(
        [_col(se.SNMP_OID_LLDP_REM_SYS_NAME, [])],
        error_indication=RuntimeError("RequestTimedOut"),
    )
    with patch.object(se, "getCmd", new=probe_get), \
            patch.object(se, "bulkCmd", new=mock_bulk), \
            patch.object(se, "_build_snmp_auth_data", return_value="auth"):
        with pytest.raises(LldpSnmpError) as exc_info:
            await fetch_lldp_neighbors("10.0.0.10", "v2c", community="public", engine=object())
    assert "did not complete the SNMP query" in str(exc_info.value)
    assert "RequestTimedOut" in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "probe_kwargs, expected_fragment",
    [
        ({"probe_error_indication": RuntimeError("RequestTimedOut")}, "did not respond to SNMP"),
        ({"probe_varbind": None, "probe_error_status": FakeErrorStatus("authorizationError")},
         "rejected the SNMP request"),
    ],
)
async def test_fetch_lldp_neighbors_probe_errors_raise(probe_kwargs, expected_fragment):
    with pytest.raises(LldpSnmpError) as exc_info:
        await _run_fetch([], **probe_kwargs)
    assert expected_fragment in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_lldp_neighbors_transport_exception_raises():
    async def boom(*args, **kwargs):
        raise OSError("network unreachable")

    with patch.object(se, "getCmd", new=boom), \
            patch.object(se, "_build_snmp_auth_data", return_value="auth"):
        with pytest.raises(LldpSnmpError) as exc_info:
            await fetch_lldp_neighbors("10.0.0.10", "v2c", community="public", engine=object())
    assert "did not respond to SNMP" in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_lldp_neighbors_requires_complete_snmp_credentials():
    with pytest.raises(LldpSnmpError) as exc_info:
        await fetch_lldp_neighbors("10.0.0.10", "None")
    assert "SNMP is not enabled" in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_lldp_neighbors_forwards_v3_credentials():
    responses = [_col(se.SNMP_OID_LLDP_REM_SYS_NAME, [])]
    result, _get_calls, _bulk_calls, auth_mock = await _run_fetch(
        responses, v3_user="snmpuser", v3_auth="authpass", v3_priv="privpass",
    )
    assert result == {"supported": True, "neighbors": []}
    auth_mock.assert_called_once_with(
        "10.0.0.10", "v2c", "public", "snmpuser", "authpass", "privpass",
    )


# ── API endpoint ─────────────────────────────────────────────────────────

async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "lldp.db").as_posix()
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


@pytest.mark.asyncio
async def test_refresh_lldp_persists_snapshot_and_creates_status_row(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            dev_id = await _add_device(session)
            payload = {
                "supported": True,
                "neighbors": [{
                    "local_port": "Gi1/0/1", "local_port_num": 1,
                    "name": "uplink-sw", "ip_address": "10.0.0.2",
                    "port": "Gi0/1", "port_description": "Gi0/1",
                    "chassis_id": "00:11:22:33:44:55",
                    "description": "Cisco IOS",
                }],
            }
            mock_fetch = AsyncMock(return_value=payload)
            with patch("core.snmp_engine.fetch_lldp_neighbors", new=mock_fetch):
                resp = await refresh_device_lldp(dev_id, session=session)

            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.10", snmp_version="v2c", community="public",
                v3_user=None, v3_auth=None, v3_priv=None,
            )
            assert resp["message"] == "LLDP neighbors updated"
            assert resp["elapsed_s"] >= 0
            assert resp["device"]["lldp_data"] == payload
            assert resp["device"]["lldp_updated_at"].endswith("+00:00")

        async with session_factory() as session:
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == dev_id)
            )).scalar_one()
            assert status.status == "UNKNOWN"
            assert status.fail_count == 0
            assert json.loads(status.lldp_data) == payload
            assert status.lldp_updated_at is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_lldp_v3_unsupported_and_preserves_status(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            dev_id = await _add_device(
                session,
                status={"status": "ONLINE", "fail_count": 0},
                snmp_version="v3", snmp_community=None,
                snmp_v3_user="snmpuser", snmp_v3_auth="authpass", snmp_v3_priv="privpass",
            )
            mock_fetch = AsyncMock(return_value={"supported": False, "neighbors": []})
            with patch("core.snmp_engine.fetch_lldp_neighbors", new=mock_fetch):
                resp = await refresh_device_lldp(dev_id, session=session)

            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.10", snmp_version="v3", community=None,
                v3_user="snmpuser", v3_auth="authpass", v3_priv="privpass",
            )
            assert "does not expose LLDP-MIB" in resp["message"]
            assert resp["device"]["lldp_data"] == {"supported": False, "neighbors": []}
            assert resp["device"]["status"] == "ONLINE"

        async with session_factory() as session:
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == dev_id)
            )).scalar_one()
            assert json.loads(status.lldp_data) == {"supported": False, "neighbors": []}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "side_effect, expected_fragment",
    [
        (LldpSnmpError("Device did not respond to SNMP"), "Device did not respond to SNMP"),
        (RuntimeError("boom s3cret"), "LLDP refresh failed"),
        (None, "LLDP refresh failed"),
        ("not-a-dict", "LLDP refresh failed"),
    ],
)
async def test_refresh_lldp_failure_keeps_previous_snapshot(
    tmp_path, side_effect, expected_fragment,
):
    engine, session_factory = await _make_db(tmp_path)
    try:
        old_time = datetime(2025, 5, 1, 12, 0, 0)
        old_snapshot = {"supported": True, "neighbors": [{"name": "OLD-SW"}]}
        async with session_factory() as session:
            dev_id = await _add_device(
                session,
                status={
                    "status": "ONLINE", "fail_count": 0,
                    "lldp_data": json.dumps(old_snapshot),
                    "lldp_updated_at": old_time,
                },
            )
            if isinstance(side_effect, Exception):
                mock_fetch = AsyncMock(side_effect=side_effect)
            else:
                mock_fetch = AsyncMock(return_value=side_effect)
            with patch("core.snmp_engine.fetch_lldp_neighbors", new=mock_fetch):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_lldp(dev_id, session=session)
            assert exc_info.value.status_code == 502
            assert expected_fragment in exc_info.value.detail
            assert "previous LLDP snapshot kept" in exc_info.value.detail
            assert "s3cret" not in exc_info.value.detail

        async with session_factory() as session:
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == dev_id)
            )).scalar_one()
            assert json.loads(status.lldp_data) == old_snapshot
            assert status.lldp_updated_at == old_time
            assert status.status == "ONLINE"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_lldp_rejects_missing_and_non_snmp_devices(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            plain_id = await _add_device(
                session, ip_address="10.0.0.30", snmp_version="None", snmp_community=None,
            )
            mock_fetch = AsyncMock()
            with patch("core.snmp_engine.fetch_lldp_neighbors", new=mock_fetch):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_lldp(plain_id, session=session)
                assert exc_info.value.status_code == 400
                assert "SNMP is not enabled" in exc_info.value.detail

                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_lldp(999999, session=session)
                assert exc_info.value.status_code == 404
            mock_fetch.assert_not_awaited()
    finally:
        await engine.dispose()
