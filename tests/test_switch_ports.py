"""Tests for the on-demand switch port MAC table (BRIDGE-MIB / Q-BRIDGE-MIB)."""
from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.devices import refresh_device_switch_ports
from core import snmp_engine as se
from core.snmp_engine import (
    SwitchPortsSnmpError,
    _group_fdb_rows,
    _ipv4_from_trailing_octets,
    _mac_from_trailing_octets,
    _natural_port_key,
    _pick_ipv4,
    fetch_switch_port_macs,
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


class IntVal:
    def __init__(self, value):
        self.value = value

    def prettyPrint(self):
        return str(self.value)


class MacVal:
    def __init__(self, text):
        self.text = text

    def prettyPrint(self):
        return self.text


class NoSuchInstance:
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


def _probe(varbind=None, error_status=None, error_indication=None):
    async def mock_get_cmd(*args, **kwargs):
        async def _inner():
            binds = []
            if varbind is not None:
                binds.append(FakeVarBind(se.SNMP_OID_DOT1D_BASE_NUM_PORTS, varbind))
            return (error_indication, error_status, 0, binds)

        return _inner()

    return mock_get_cmd


def _bulk(sequence, error_indication=None):
    calls = []

    async def mock_bulk_cmd(*args, **kwargs):
        idx = len(calls)
        calls.append(args)
        response = sequence[idx] if idx < len(sequence) else _col("9.9.9", [])

        async def _inner():
            return (error_indication, None, None, response)

        return _inner()

    return mock_bulk_cmd, calls


async def _run_fetch(sequence, probe_varbind=None, probe_error_status=None,
                     probe_error_indication=None, bulk_error_indication=None,
                     bulk_mock=None, **kwargs):
    mock_get = _probe(probe_varbind, probe_error_status, probe_error_indication)
    if bulk_mock is None:
        mock_bulk, calls = _bulk(sequence, bulk_error_indication)
    else:
        mock_bulk, calls = bulk_mock
    with patch.object(se, "getCmd", new=mock_get), \
            patch.object(se, "bulkCmd", new=mock_bulk), \
            patch.object(se, "_build_snmp_auth_data", return_value="auth") as auth_mock:
        result = await fetch_switch_port_macs(
            "10.0.0.10", "v2c", community="public", engine=object(), **kwargs,
        )
    return result, calls, auth_mock


# ── Pure helpers ─────────────────────────────────────────────────────────


def test_mac_from_trailing_octets_handles_bridge_and_qbridge_indexes():
    # BRIDGE-MIB dot1dTpFdbTable index: 6-octet MAC.
    assert _mac_from_trailing_octets((170, 187, 204, 221, 238, 1)) == "AA:BB:CC:DD:EE:01"
    # Q-BRIDGE-MIB dot1qTpFdbTable index: dot1qFdbId + 6-octet MAC.
    assert _mac_from_trailing_octets((7, 170, 187, 204, 221, 238, 1)) == "AA:BB:CC:DD:EE:01"
    # Multicast (LSB of first octet set), all-zero and truncated indexes are rejected.
    assert _mac_from_trailing_octets((1, 0, 94, 0, 0, 1)) is None
    assert _mac_from_trailing_octets((0, 0, 0, 0, 0, 0)) is None
    assert _mac_from_trailing_octets((1, 2, 3)) is None
    assert _mac_from_trailing_octets((1, 2, 3, 999, 0, 1)) is None
    assert _mac_from_trailing_octets(()) is None


def test_ipv4_from_trailing_octets():
    assert _ipv4_from_trailing_octets((101, 10, 0, 0, 5)) == "10.0.0.5"
    assert _ipv4_from_trailing_octets((10, 0, 0, 5)) == "10.0.0.5"
    assert _ipv4_from_trailing_octets((101, 0, 0, 0, 0)) is None
    assert _ipv4_from_trailing_octets((101, 10, 0, 0, 999)) is None
    assert _ipv4_from_trailing_octets((1, 2)) is None


def test_pick_ipv4_is_deterministic_lowest_address():
    assert _pick_ipv4(None) is None
    assert _pick_ipv4(set()) is None
    assert _pick_ipv4({"10.0.0.9", "10.0.0.10", "10.0.0.2"}) == "10.0.0.2"


def test_natural_port_key_sorts_ports_naturally():
    names = ["Gi1/0/10", "Gi1/0/2", "Gi1/0/1", "Te1/1/1"]
    assert sorted(names, key=_natural_port_key) == [
        "Gi1/0/1", "Gi1/0/2", "Gi1/0/10", "Te1/1/1",
    ]


def test_group_fdb_rows_dedupes_and_skips_invalid_ports():
    rows = [
        ((1, 170, 187, 204, 221, 238, 1), IntVal(1)),
        ((2, 170, 187, 204, 221, 238, 1), IntVal(1)),  # same MAC in another VLAN
        ((1, 170, 187, 204, 221, 238, 2), IntVal(0)),  # CPU/self port
        ((1, 1, 0, 94, 0, 0, 1), IntVal(1)),  # multicast
        ((1, 170, 187, 204, 221, 238, 3), IntVal(None)),  # non-numeric port
        ((1, 170, 187, 204, 221, 238, 4), IntVal(2)),
    ]
    grouped = _group_fdb_rows(rows, {1: 101, 2: 102})
    by_if = {entry["if_index"]: entry for entry in grouped.values()}
    assert set(by_if) == {101, 102}
    assert by_if[101]["macs"] == {"AA:BB:CC:DD:EE:01"}
    assert by_if[102]["macs"] == {"AA:BB:CC:DD:EE:04"}


def test_group_fdb_rows_does_not_guess_ifindex_when_map_missing():
    rows = [((170, 187, 204, 221, 238, 1), IntVal(7))]
    empty_map = _group_fdb_rows(rows, {})
    assert [entry["if_index"] for entry in empty_map.values()] == [None]
    assert [entry["port_num"] for entry in empty_map.values()] == [7]
    # Without any map (None) the bridge port number is used as index.
    no_map = _group_fdb_rows(rows, None)
    assert [entry["if_index"] for entry in no_map.values()] == [7]


# ── SNMP fetch ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_qbridge_with_names_oper_and_arp():
    fdb_rows = [
        # fdbId 1, multicast MAC -> skipped
        ("1.1.0.94.0.0.1", IntVal(1)),
        ("1.170.187.204.221.238.1", IntVal(1)),  # AA:BB:CC:DD:EE:01 on bridge port 1
        ("1.170.187.204.221.238.2", IntVal(2)),  # AA:BB:CC:DD:EE:02 on bridge port 2
        ("1.170.187.204.221.238.3", IntVal(0)),  # CPU port -> skipped
        ("1.170.187.204.221.238.4", IntVal(2)),  # AA:BB:CC:DD:EE:04 on bridge port 2
        ("1.170.187.204.221.238.5", IntVal(3)),  # AA:BB:CC:DD:EE:05 on bridge port 3
        ("2.170.187.204.221.238.1", IntVal(1)),  # same MAC in VLAN 2 -> deduped
    ]
    sequence = [
        _col(se.SNMP_OID_DOT1Q_TP_FDB_PORT, fdb_rows),
        _col(se.SNMP_OID_DOT1D_BASE_PORT_IFINDEX, [("1", IntVal(101)), ("2", IntVal(102)), ("3", IntVal(103))]),
        _col(se.SNMP_OID_IF_NAME, [("101", "Gi1/0/1"), ("102", "Gi1/0/2"), ("103", "Gi1/0/10")]),
        _col(se.SNMP_OID_IF_DESCR, [
            ("101", "GigabitEthernet1/0/1"), ("102", "GigabitEthernet1/0/2"), ("103", "GigabitEthernet1/0/10"),
        ]),
        _col(se.SNMP_OID_IF_ALIAS, [("101", "uplink to core"), ("102", ""), ("103", "printer")]),
        _col(se.SNMP_OID_IF_OPER_STATUS, [("101", IntVal(1)), ("102", IntVal(2)), ("103", IntVal(1))]),
        _col(se.SNMP_OID_IP_NET_TO_MEDIA_PHYS_ADDRESS, [
            ("101.0.0.0.0", MacVal("aa:bb:cc:dd:ee:05")),  # 0.0.0.0 ignored
            ("101.10.0.0.5", MacVal("aa:bb:cc:dd:ee:01")),
            ("200.10.0.0.9", MacVal("aa:bb:cc:dd:ee:02")),  # ARP on another interface -> MAC fallback
        ]),
    ]
    result, calls, auth_mock = await _run_fetch(sequence, probe_varbind=IntVal(24))

    auth_mock.assert_called_once_with("10.0.0.10", "v2c", "public", None, None, None)
    assert len(calls) == 7
    assert result["supported"] is True
    assert result["source"] == "qbridge"
    assert result["total_macs"] == 4
    assert result["truncated"] is False

    ports = result["ports"]
    assert [p["name"] for p in ports] == ["Gi1/0/1", "Gi1/0/2", "Gi1/0/10"]
    assert ports[0] == {
        "if_index": 101, "name": "Gi1/0/1", "description": "uplink to core",
        "oper_status": "up", "mac_count": 1, "macs_truncated": False,
        "macs": [{"mac": "AA:BB:CC:DD:EE:01", "ip_address": "10.0.0.5"}],
    }
    assert ports[1]["if_index"] == 102
    assert ports[1]["description"] is None
    assert ports[1]["oper_status"] == "down"
    assert ports[1]["mac_count"] == 2
    assert ports[1]["macs"] == [
        {"mac": "AA:BB:CC:DD:EE:02", "ip_address": "10.0.0.9"},
        {"mac": "AA:BB:CC:DD:EE:04", "ip_address": None},
    ]
    assert ports[2]["name"] == "Gi1/0/10"
    assert ports[2]["macs"] == [{"mac": "AA:BB:CC:DD:EE:05", "ip_address": None}]


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_falls_back_to_bridge_mib():
    sequence = [
        _col(se.SNMP_OID_DOT1Q_TP_FDB_PORT, []),
        _col(se.SNMP_OID_DOT1D_TP_FDB_PORT, [
            ("170.187.204.221.238.10", IntVal(5)),
            ("170.187.204.221.238.11", IntVal(6)),
        ]),
        _col(se.SNMP_OID_DOT1D_BASE_PORT_IFINDEX, [("5", IntVal(205)), ("6", IntVal(206))]),
        _col(se.SNMP_OID_IF_NAME, [("205", "Fa0/5"), ("206", "Fa0/6")]),
        _col(se.SNMP_OID_IF_DESCR, []),
        _col(se.SNMP_OID_IF_ALIAS, []),
        _col(se.SNMP_OID_IF_OPER_STATUS, [("205", IntVal(1)), ("206", IntVal(2))]),
        _col(se.SNMP_OID_IP_NET_TO_MEDIA_PHYS_ADDRESS, []),
    ]
    result, calls, _auth = await _run_fetch(sequence, probe_varbind=IntVal(8))

    assert result["supported"] is True
    assert result["source"] == "bridge"
    assert result["total_macs"] == 2
    assert [p["name"] for p in result["ports"]] == ["Fa0/5", "Fa0/6"]
    assert result["ports"][0]["macs"] == [{"mac": "AA:BB:CC:DD:EE:0A", "ip_address": None}]
    assert result["ports"][1]["oper_status"] == "down"
    assert len(calls) == 8


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_without_bridge_mib_is_unsupported():
    result, calls, _auth = await _run_fetch([], probe_varbind=NoSuchInstance())
    assert result == {
        "supported": False, "source": None, "total_macs": 0,
        "truncated": False, "ports": [],
    }
    # Only the Q-BRIDGE and BRIDGE FDB columns are walked; no enrichment.
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_nosuchname_probe_treated_as_unsupported():
    result, _calls, _auth = await _run_fetch(
        [], probe_error_status=FakeErrorStatus("NoSuchName"),
    )
    assert result["supported"] is False
    assert result["ports"] == []


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_bridge_present_but_empty_fdb():
    sequence = [
        _col(se.SNMP_OID_DOT1Q_TP_FDB_PORT, []),
        _col(se.SNMP_OID_DOT1D_TP_FDB_PORT, []),
    ]
    result, _calls, _auth = await _run_fetch(sequence, probe_varbind=IntVal(24))
    assert result["supported"] is True
    assert result["source"] is None
    assert result["ports"] == []
    assert result["total_macs"] == 0


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_probe_timeout_raises():
    with pytest.raises(SwitchPortsSnmpError) as exc_info:
        await _run_fetch([], probe_error_indication="RequestTimedOut")
    assert "did not respond to SNMP" in str(exc_info.value)
    assert "RequestTimedOut" in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_probe_rejected_raises():
    with pytest.raises(SwitchPortsSnmpError) as exc_info:
        await _run_fetch([], probe_error_status=FakeErrorStatus("AuthorizationError"))
    assert "rejected the SNMP request" in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_fdb_walk_failure_raises():
    with pytest.raises(SwitchPortsSnmpError) as exc_info:
        await _run_fetch(
            [], probe_varbind=IntVal(24), bulk_error_indication="RequestTimedOut",
        )
    assert "did not complete the SNMP query" in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_enrichment_failures_are_tolerated():
    calls = []
    fdb_col = _col(se.SNMP_OID_DOT1Q_TP_FDB_PORT, [
        ("1.170.187.204.221.238.1", IntVal(1)),
    ])
    base_col = _col(se.SNMP_OID_DOT1D_BASE_PORT_IFINDEX, [("1", IntVal(101))])

    async def mock_bulk_cmd(*args, **kwargs):
        idx = len(calls)
        calls.append(args)

        async def _inner():
            if idx == 0:
                return (None, None, None, fdb_col)
            if idx == 1:
                return (None, None, None, base_col)
            return ("RequestTimedOut", None, None, [])

        return _inner()

    result, _calls, _auth = await _run_fetch(
        [], probe_varbind=IntVal(24), bulk_mock=(mock_bulk_cmd, calls),
    )
    assert result["supported"] is True
    assert result["source"] == "qbridge"
    assert len(calls) == 7
    port = result["ports"][0]
    # Names/aliases/status/ARP could not be read, but the FDB snapshot survives.
    assert port["if_index"] == 101
    assert port["name"] == "Port 1"
    assert port["description"] is None
    assert port["oper_status"] is None
    assert port["macs"] == [{"mac": "AA:BB:CC:DD:EE:01", "ip_address": None}]


@pytest.mark.asyncio
async def test_fetch_switch_port_macs_requires_snmp_credentials():
    with pytest.raises(SwitchPortsSnmpError) as exc_info:
        await fetch_switch_port_macs("10.0.0.10", "None", community=None, engine=object())
    assert "SNMP is not enabled" in str(exc_info.value)


# ── API endpoint ─────────────────────────────────────────────────────────


async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "switch_ports.db").as_posix()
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
async def test_refresh_switch_ports_persists_snapshot_and_creates_status_row(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            dev_id = await _add_device(session)
            payload = {
                "supported": True,
                "source": "qbridge",
                "total_macs": 1,
                "truncated": False,
                "ports": [{
                    "if_index": 101, "name": "Gi1/0/1", "description": "uplink",
                    "oper_status": "up", "mac_count": 1, "macs_truncated": False,
                    "macs": [{"mac": "AA:BB:CC:DD:EE:01", "ip_address": "10.0.0.5"}],
                }],
            }
            mock_fetch = AsyncMock(return_value=payload)
            with patch("core.snmp_engine.fetch_switch_port_macs", new=mock_fetch):
                resp = await refresh_device_switch_ports(dev_id, session=session)

            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.10", snmp_version="v2c", community="public",
                v3_user=None, v3_auth=None, v3_priv=None,
            )
            assert resp["message"] == "Switch port MAC table updated"
            assert resp["elapsed_s"] >= 0
            assert resp["device"]["switch_ports_data"] == payload
            assert resp["device"]["switch_ports_updated_at"].endswith("+00:00")

        async with session_factory() as session:
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == dev_id)
            )).scalar_one()
            assert status.status == "UNKNOWN"
            assert status.fail_count == 0
            assert json.loads(status.switch_ports_data) == payload
            assert status.switch_ports_updated_at is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_switch_ports_unsupported_and_sanitizes_payload(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            dev_id = await _add_device(
                session,
                status={"status": "ONLINE", "fail_count": 0},
                snmp_version="v3", snmp_community=None,
                snmp_v3_user="snmpuser", snmp_v3_auth="authpass", snmp_v3_priv="privpass",
            )
            mock_fetch = AsyncMock(return_value={
                "supported": False, "source": "qbridge", "total_macs": 5,
                "truncated": True, "ports": [{"name": "should-not-be-stored"}],
            })
            with patch("core.snmp_engine.fetch_switch_port_macs", new=mock_fetch):
                resp = await refresh_device_switch_ports(dev_id, session=session)

            mock_fetch.assert_awaited_once_with(
                device_ip="10.0.0.10", snmp_version="v3", community=None,
                v3_user="snmpuser", v3_auth="authpass", v3_priv="privpass",
            )
            assert "does not expose bridge MIB" in resp["message"]
            assert resp["device"]["switch_ports_data"] == {
                "supported": False, "source": None, "total_macs": 0,
                "truncated": False, "ports": [],
            }
            assert resp["device"]["status"] == "ONLINE"

            # Supported data with malformed fields is normalized before storage.
            mock_fetch = AsyncMock(return_value={
                "supported": True, "source": "bogus", "total_macs": "not-a-number",
                "ports": "not-a-list",
            })
            with patch("core.snmp_engine.fetch_switch_port_macs", new=mock_fetch):
                resp = await refresh_device_switch_ports(dev_id, session=session)
            assert resp["device"]["switch_ports_data"] == {
                "supported": True, "source": None, "total_macs": 0,
                "truncated": False, "ports": [],
            }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "side_effect, expected_fragment",
    [
        (SwitchPortsSnmpError("Device did not respond to SNMP"), "Device did not respond to SNMP"),
        (RuntimeError("boom s3cret"), "Switch port refresh failed"),
        (None, "Switch port refresh failed"),
        ("not-a-dict", "Switch port refresh failed"),
    ],
)
async def test_refresh_switch_ports_failure_keeps_previous_snapshot(
    tmp_path, side_effect, expected_fragment,
):
    engine, session_factory = await _make_db(tmp_path)
    try:
        old_time = datetime(2025, 5, 1, 12, 0, 0)
        old_snapshot = {"supported": True, "source": "bridge", "ports": [{"name": "OLD"}]}
        async with session_factory() as session:
            dev_id = await _add_device(
                session,
                status={
                    "status": "ONLINE", "fail_count": 0,
                    "switch_ports_data": json.dumps(old_snapshot),
                    "switch_ports_updated_at": old_time,
                },
            )
            if isinstance(side_effect, Exception):
                mock_fetch = AsyncMock(side_effect=side_effect)
            else:
                mock_fetch = AsyncMock(return_value=side_effect)
            with patch("core.snmp_engine.fetch_switch_port_macs", new=mock_fetch):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_switch_ports(dev_id, session=session)
            assert exc_info.value.status_code == 502
            assert expected_fragment in exc_info.value.detail
            assert "previous switch port snapshot kept" in exc_info.value.detail
            assert "s3cret" not in exc_info.value.detail

        async with session_factory() as session:
            status = (await session.execute(
                select(DeviceStatus).where(DeviceStatus.device_id == dev_id)
            )).scalar_one()
            assert json.loads(status.switch_ports_data) == old_snapshot
            assert status.switch_ports_updated_at == old_time
            assert status.status == "ONLINE"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_switch_ports_rejects_missing_and_non_snmp_devices(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            plain_id = await _add_device(
                session, ip_address="10.0.0.30", snmp_version="None", snmp_community=None,
            )
            mock_fetch = AsyncMock()
            with patch("core.snmp_engine.fetch_switch_port_macs", new=mock_fetch):
                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_switch_ports(plain_id, session=session)
                assert exc_info.value.status_code == 400
                assert "SNMP is not enabled" in exc_info.value.detail

                with pytest.raises(HTTPException) as exc_info:
                    await refresh_device_switch_ports(999999, session=session)
                assert exc_info.value.status_code == 404
            mock_fetch.assert_not_awaited()
    finally:
        await engine.dispose()
