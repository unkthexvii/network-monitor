"""Tests for core/snmp_engine.py -- device type detection and OID matching."""
from __future__ import annotations
import asyncio
import json
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# =====================================================================
#  Helper: replicate the device-type classification logic from
#  fetch_snmp_data so we can verify correctness of every branch.
# =====================================================================

def classify_device(device_type, device_name):
    device_type_clean = (device_type or "").lower()
    return {
        "is_switch": device_type_clean in ["switch", "router", "gateway", "firewall"],
        "is_wlc": bool(
            device_type_clean in ["wireless controller (wlc)", "controller", "access point"]
            or (device_name and "WLC" in str(device_name).upper())
        ),
        "is_ups": device_type_clean == "ups",
        "is_printer": device_type_clean == "printer",
        "is_server": device_type_clean in ["server", "virtual machine", "hypervisor", "storage/nas", "database"],
    }


# -- Device-type classification tests --

class TestDeviceTypeClassification:
    @pytest.mark.parametrize("dtype", ["Switch", "SWITCH", "switch"])
    def test_switch_variants(self, dtype):
        c = classify_device(dtype, None)
        assert c["is_switch"] is True
        assert c["is_wlc"] is False
        assert c["is_ups"] is False
        assert c["is_printer"] is False
        assert c["is_server"] is False

    @pytest.mark.parametrize("dtype", ["Router", "router", "ROUTER"])
    def test_router(self, dtype):
        c = classify_device(dtype, None)
        assert c["is_switch"] is True

    @pytest.mark.parametrize("dtype", ["Gateway", "gateway"])
    def test_gateway(self, dtype):
        c = classify_device(dtype, None)
        assert c["is_switch"] is True

    @pytest.mark.parametrize("dtype", ["Firewall", "firewall"])
    def test_firewall(self, dtype):
        c = classify_device(dtype, None)
        assert c["is_switch"] is True

    @pytest.mark.parametrize("dtype", ["Wireless Controller (WLC)", "wireless controller (wlc)"])
    def test_wlc_full_name(self, dtype):
        c = classify_device(dtype, None)
        assert c["is_wlc"] is True
        assert c["is_switch"] is False

    @pytest.mark.parametrize("dtype", ["Controller", "controller"])
    def test_controller(self, dtype):
        c = classify_device(dtype, None)
        assert c["is_wlc"] is True

    @pytest.mark.parametrize("dtype", ["Access Point", "access point"])
    def test_access_point(self, dtype):
        c = classify_device(dtype, None)
        assert c["is_wlc"] is True

    def test_wlc_in_device_name(self):
        c = classify_device("other", "Building-A WLC-5520")
        assert c["is_wlc"] is True

    def test_wlc_in_device_name_case_insensitive(self):
        c = classify_device(None, "my-wlc-device")
        assert c["is_wlc"] is True

    def test_wlc_no_match_without_wlc(self):
        c = classify_device(None, "Switch-Floor1")
        assert c["is_wlc"] is False

    def test_ups(self):
        c = classify_device("ups", None)
        assert c["is_ups"] is True
        assert c["is_switch"] is False

    def test_printer(self):
        c = classify_device("printer", None)
        assert c["is_printer"] is True
        assert c["is_switch"] is False

    @pytest.mark.parametrize("dtype", ["Server", "server", "Virtual Machine", "Hypervisor", "Storage/NAS", "Database"])
    def test_server_variants(self, dtype):
        c = classify_device(dtype, None)
        assert c["is_server"] is True
        assert c["is_switch"] is False

    def test_none_type(self):
        c = classify_device(None, None)
        assert all(v is False for v in c.values())

    def test_empty_string(self):
        c = classify_device("", None)
        assert all(v is False for v in c.values())

    def test_unknown_type(self):
        c = classify_device("iot-sensor", "Sensor-01")
        assert all(v is False for v in c.values())


# =====================================================================
#  Helper: build mock SNMP varBinds
# =====================================================================

class FakeVarBind:
    def __init__(self, oid, value):
        self._oid = oid
        self._value = value

    def __getitem__(self, idx):
        if idx == 0:
            return self._OidProxy(self._oid)
        if idx == 1:
            return self._ValProxy(self._value)
        raise IndexError(idx)

    class _OidProxy:
        def __init__(self, oid):
            self._oid = oid
        def prettyPrint(self):
            return self._oid

    class _ValProxy:
        def __init__(self, val):
            self._val = val
        def prettyPrint(self):
            return self._val


class FakeVarBindTyped:
    def __init__(self, oid, value, class_name="OctetString"):
        self._oid = oid
        self._value = value
        self._class_name = class_name

    def __getitem__(self, idx):
        if idx == 0:
            return _Oid(self._oid)
        if idx == 1:
            return _TypedVal(self._value, self._class_name)
        raise IndexError(idx)


class _Oid:
    def __init__(self, oid):
        self._oid = oid
    def prettyPrint(self):
        return self._oid


class _TypedVal:
    def __init__(self, val, cls_name):
        self._val = val
        self.__class__ = type(cls_name, (), {
            "prettyPrint": lambda self_: self_._val,
            "__name__": cls_name,
        })


def _make_sys_varbinds(**overrides):
    defaults = {
        "1.3.6.1.2.1.1.5.0": "TestDevice",
        "1.3.6.1.2.1.1.1.0": "TestOS 1.0",
        "1.3.6.1.2.1.1.3.0": "1234500",
        "1.3.6.1.2.1.1.4.0": "admin@test.com",
        "1.3.6.1.2.1.1.6.0": "Building A",
    }
    defaults.update(overrides)
    return [FakeVarBind(oid, val) for oid, val in defaults.items()]


def _make_mock_get_cmd(first_response, second_response=None):
    call_count = 0

    async def mock_get_cmd(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            resp = first_response
        else:
            resp = second_response if second_response is not None else first_response
        async def _inner():
            return resp
        return _inner()

    return mock_get_cmd


# =====================================================================
#  Tests for OID matching inside fetch_snmp_data
# =====================================================================

@pytest.mark.asyncio
async def test_fetch_snmp_v2c_basic():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, []),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.1", snmp_version="v2c",
                community="public", device_name="TestSwitch",
            )
    assert result is not None
    assert result["sys_name"] == "TestDevice"
    assert result["sys_descr"] == "TestOS 1.0"
    assert result["sys_contact"] == "admin@test.com"
    assert result["sys_location"] == "Building A"
    assert result["sys_uptime"] is not None


def test_sys_uptime_conversion():
    ticks = 9006100
    seconds = ticks / 100.0
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    assert f"{int(d)}d {int(h):02d}:{int(m):02d}:{int(s):02d}" == "1d 01:01:01"


@pytest.mark.asyncio
async def test_fetch_snmp_v3_auth_priv():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, []),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.2", snmp_version="v3",
                v3_user="admin", v3_auth="authpass", v3_priv="privpass",
            )
    assert result is not None
    assert result["sys_name"] == "TestDevice"


@pytest.mark.asyncio
async def test_fetch_snmp_returns_none_on_bad_version():
    from core.snmp_engine import fetch_snmp_data
    result = await fetch_snmp_data(
        device_ip="10.0.0.3", snmp_version="v1", community="public",
    )
    assert result is None


@pytest.mark.asyncio
async def test_fetch_snmp_returns_none_on_error_indication():
    from core.snmp_engine import fetch_snmp_data
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=("timeout", None, None, []),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.4", snmp_version="v2c", community="public",
            )
    assert result is None


@pytest.mark.asyncio
async def test_fetch_snmp_returns_none_on_error_status():
    from core.snmp_engine import fetch_snmp_data
    error_status = MagicMock()
    error_status.prettyPrint.return_value = "noSuchName"
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, error_status, 0, []),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.5", snmp_version="v2c", community="public",
            )
    assert result is None


@pytest.mark.asyncio
async def test_fetch_snmp_exception_returns_none():
    from core.snmp_engine import fetch_snmp_data
    async def mock_get_cmd(*args, **kwargs):
        raise ConnectionRefusedError("no route to host")
    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.6", snmp_version="v2c", community="public",
            )
    assert result is None


@pytest.mark.asyncio
async def test_none_community_skipped():
    from core.snmp_engine import fetch_snmp_data
    result = await fetch_snmp_data(
        device_ip="10.0.0.24", snmp_version="v2c", community=None,
    )
    assert result is None


@pytest.mark.asyncio
async def test_v3_without_user_skipped():
    from core.snmp_engine import fetch_snmp_data
    result = await fetch_snmp_data(
        device_ip="10.0.0.25", snmp_version="v3", v3_user=None,
    )
    assert result is None


@pytest.mark.asyncio
async def test_switch_extra_oids_requested():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    call_args_log = []
    async def mock_get_cmd(*args, **kwargs):
        call_args_log.append(args)
        async def _inner():
            if len(call_args_log) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [])
        return _inner()
    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.7", snmp_version="v2c",
                community="public", device_type="Switch", device_name="CoreSwitch1",
            )
    assert result is not None
    assert len(call_args_log) == 2
    second_call_oids = call_args_log[1][4:]
    assert len(second_call_oids) == 8  # 4 base + 4 switch


@pytest.mark.asyncio
async def test_ups_extra_oids_requested():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    call_args_log = []
    async def mock_get_cmd(*args, **kwargs):
        call_args_log.append(args)
        async def _inner():
            if len(call_args_log) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [])
        return _inner()
    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.8", snmp_version="v2c",
                community="public", device_type="UPS",
            )
    assert result is not None
    assert len(call_args_log) == 2
    second_call_oids = call_args_log[1][4:]
    assert len(second_call_oids) == 6  # 4 base + 2 UPS


@pytest.mark.asyncio
async def test_printer_extra_oids_requested():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    call_args_log = []
    async def mock_get_cmd(*args, **kwargs):
        call_args_log.append(args)
        async def _inner():
            if len(call_args_log) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [])
        return _inner()
    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.9", snmp_version="v2c",
                community="public", device_type="Printer",
            )
    assert result is not None
    assert len(call_args_log) == 2
    second_call_oids = call_args_log[1][4:]
    assert len(second_call_oids) == 7  # 4 base + 3 printer


@pytest.mark.asyncio
async def test_server_extra_oids_requested():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    call_args_log = []
    async def mock_get_cmd(*args, **kwargs):
        call_args_log.append(args)
        async def _inner():
            if len(call_args_log) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [])
        return _inner()
    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.10", snmp_version="v2c",
                community="public", device_type="Server",
            )
    assert result is not None
    assert len(call_args_log) == 2
    second_call_oids = call_args_log[1][4:]
    assert len(second_call_oids) == 8  # 4 base + 4 server


@pytest.mark.asyncio
async def test_wlc_extra_oids_requested():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    call_args_log = []
    async def mock_get_cmd(*args, **kwargs):
        call_args_log.append(args)
        async def _inner():
            if len(call_args_log) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [])
        return _inner()
    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.11", snmp_version="v2c",
                community="public", device_type="Wireless Controller (WLC)",
            )
    assert result is not None
    assert len(call_args_log) == 2
    second_call_oids = call_args_log[1][4:]
    # Unknown vendor queries both families: 4 base + 3 Cisco + 4 Aruba scalars
    assert len(second_call_oids) == 11


@pytest.mark.asyncio
async def test_unknown_device_type_only_base_oids():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    call_args_log = []
    async def mock_get_cmd(*args, **kwargs):
        call_args_log.append(args)
        async def _inner():
            if len(call_args_log) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [])
        return _inner()
    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.12", snmp_version="v2c",
                community="public", device_type="iot-sensor",
            )
    assert result is not None
    assert len(call_args_log) == 2
    second_call_oids = call_args_log[1][4:]
    assert len(second_call_oids) == 4  # only base OIDs


# -- OID response-parsing tests --

@pytest.mark.asyncio
async def test_switch_custom_data_parsing():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.2.1.2.1.0", "48"),
        FakeVarBind("1.3.6.1.4.1.9.9.109.1.1.1.1.7.1", "25"),
        FakeVarBind("1.3.6.1.4.1.9.9.48.1.1.1.5.1", "524288"),
        FakeVarBind("1.3.6.1.4.1.9.9.48.1.1.1.6.1", "491520"),
        FakeVarBind("1.3.6.1.4.1.9.9.13.1.3.1.3.1", "38"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.13", snmp_version="v2c",
                community="public", device_type="Switch",
            )
    assert result is not None
    custom = json.loads(result["custom_data"])
    assert custom["Interfaces"] == "48"
    assert custom["CPU 5min %"] == "25"
    assert custom["Mem Used"] == "524288"
    assert custom["Mem Free"] == "491520"
    assert custom["Temperature"] == "38"


@pytest.mark.asyncio
async def test_ups_custom_data_parsing():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.2.1.33.1.2.1.0", "2"),
        FakeVarBind("1.3.6.1.2.1.33.1.2.4.0", "85"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.14", snmp_version="v2c",
                community="public", device_type="UPS",
            )
    assert result is not None
    custom = json.loads(result["custom_data"])
    assert custom["Battery Status"] == "Normal"
    assert custom["Battery Level"] == "85%"


@pytest.mark.asyncio
async def test_ups_battery_status_map():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.2.1.33.1.2.1.0", "4"),
        FakeVarBind("1.3.6.1.2.1.33.1.2.4.0", "5"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.15", snmp_version="v2c",
                community="public", device_type="UPS",
            )
    assert result is not None
    custom = json.loads(result["custom_data"])
    assert custom["Battery Status"] == "Depleted"
    assert custom["Battery Level"] == "5%"


@pytest.mark.asyncio
async def test_ups_unknown_battery_code():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.2.1.33.1.2.1.0", "99"),
        FakeVarBind("1.3.6.1.2.1.33.1.2.4.0", "10"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.16", snmp_version="v2c",
                community="public", device_type="UPS",
            )
    assert result is not None
    custom = json.loads(result["custom_data"])
    assert custom["Battery Status"] == "Code 99"


@pytest.mark.asyncio
async def test_printer_custom_data_parsing():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.2.1.43.11.1.1.9.1.1", "42"),
        FakeVarBind("1.3.6.1.2.1.43.10.2.1.4.1.1", "15023"),
        FakeVarBind("1.3.6.1.2.1.43.5.1.1.17.1", "HP-4250"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.17", snmp_version="v2c",
                community="public", device_type="Printer",
            )
    assert result is not None
    custom = json.loads(result["custom_data"])
    assert custom["Toner Level"] == "42%"
    assert custom["Pages Printed"] == "15023"
    assert custom["Printer Name"] == "HP-4250"


@pytest.mark.asyncio
async def test_server_custom_data_parsing():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.2.1.25.3.3.1.2.1", "45"),
        FakeVarBind("1.3.6.1.2.1.25.2.3.1.5.1", "1048576"),
        FakeVarBind("1.3.6.1.2.1.25.2.3.1.6.1", "524288"),
        FakeVarBind("1.3.6.1.2.1.25.2.3.1.4.1", "4096"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.18", snmp_version="v2c",
                community="public", device_type="Server",
            )
    assert result is not None
    custom = json.loads(result["custom_data"])
    assert custom["CPU Load %"] == "45%"
    # hrStorageSize/hrStorageUsed are allocation-unit counts -> bytes
    assert custom["Storage Total"] == str(1048576 * 4096)
    assert custom["Storage Used"] == str(524288 * 4096)
    assert "Storage Allocation Unit" not in custom


@pytest.mark.asyncio
async def test_server_storage_raw_without_allocation_unit():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.2.1.25.3.3.1.2.1", "45"),
        FakeVarBind("1.3.6.1.2.1.25.2.3.1.5.1", "1048576"),
        FakeVarBind("1.3.6.1.2.1.25.2.3.1.6.1", "524288"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.27", snmp_version="v2c",
                community="public", device_type="Server",
            )
    assert result is not None
    custom = json.loads(result["custom_data"])
    # Without an allocation-unit OID, label the raw counts explicitly rather than
    # letting the UI/PDF format allocation units as bytes.
    assert custom["Storage Total"] == "1048576 allocation units"
    assert custom["Storage Used"] == "524288 allocation units"


@pytest.mark.asyncio
async def test_wlc_client_count_and_ap_count():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.12.0", "125"),
        FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.4.0", "8"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.19", snmp_version="v2c",
                community="public", device_type="Wireless Controller (WLC)",
            )
    assert result is not None
    assert result["client_count"] == 125
    assert result["ap_count"] == 8


@pytest.mark.asyncio
async def test_wlc_9800_ap_count_fallback_when_legacy_scalar_missing():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.12.0", "125"),
        FakeVarBindTyped("1.3.6.1.4.1.9.9.618.1.8.4.0", "", class_name="NoSuchObject"),
        FakeVarBind("1.3.6.1.4.1.9.9.513.1.3.35.0", "42"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.29", snmp_version="v2c",
                community="public", device_type="Wireless Controller (WLC)",
            )
    assert result is not None
    assert result["client_count"] == 125
    assert result["ap_count"] == 42


@pytest.mark.asyncio
async def test_wlc_legacy_ap_count_preferred_when_both_present():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.12.0", "10"),
        FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.4.0", "8"),
        FakeVarBind("1.3.6.1.4.1.9.9.513.1.3.35.0", "99"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.30", snmp_version="v2c",
                community="public", device_type="Wireless Controller (WLC)",
            )
    assert result is not None
    assert result["ap_count"] == 8


@pytest.mark.asyncio
async def test_wlc_old_bogus_oids_ignored_and_ap_oid_not_client_count():
    from core.snmp_engine import fetch_snmp_data

    async def mock_next_cmd(*args, **kwargs):
        # Out-of-column row ends the walk with no results
        async def _inner():
            return (None, None, None, [[FakeVarBind("1.3.6.1.4.1.14179.2.1.1.1.39.1", "0")]])
        return _inner()

    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.4.1.14179.2.1.1.1.0", "125"),
        FakeVarBind("1.3.6.1.4.1.14179.2.1.1.1.19", "8"),
        FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.4.0", "7"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )), patch("core.snmp_engine.nextCmd", side_effect=mock_next_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.21", snmp_version="v2c",
                community="public", device_type="Wireless Controller (WLC)",
            )
    assert result is not None
    assert "client_count" not in result
    assert result["ap_count"] == 7


@pytest.mark.asyncio
async def test_wlc_client_count_table_walk_fallback():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    walk_calls = []

    async def mock_next_cmd(*args, **kwargs):
        walk_calls.append(args)
        rows = [
            ("1.3.6.1.4.1.14179.2.1.1.1.38.1", "30"),
            ("1.3.6.1.4.1.14179.2.1.1.1.38.2", "20"),
            ("1.3.6.1.4.1.14179.2.1.1.1.39.1", "999"),
        ]
        oid, val = rows[min(len(walk_calls) - 1, len(rows) - 1)]

        async def _inner():
            return (None, None, None, [[FakeVarBind(oid, val)]])
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, []),
    )), patch("core.snmp_engine.nextCmd", side_effect=mock_next_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.20", snmp_version="v2c",
                community="public", device_type="Wireless Controller (WLC)",
            )
    assert result is not None
    assert result["client_count"] == 50
    assert len(walk_calls) == 3


@pytest.mark.asyncio
async def test_wlc_scalar_client_count_skips_table_walk():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.12.0", "12"),
    ]
    walk_calls = []

    async def record_next_cmd(*args, **kwargs):
        walk_calls.append(args)

        async def _inner():
            return (None, None, None, [])
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )), patch("core.snmp_engine.nextCmd", side_effect=record_next_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.28", snmp_version="v2c",
                community="public", device_type="Wireless Controller (WLC)",
            )
    assert result is not None
    assert result["client_count"] == 12
    assert walk_calls == []


@pytest.mark.asyncio
async def test_wlc_cisco_vendor_queries_only_cisco_scalars():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds(**{"1.3.6.1.2.1.1.1.0": "Cisco Controller"})
    call_args_log = []

    async def mock_get_cmd(*args, **kwargs):
        call_args_log.append(args)
        async def _inner():
            if len(call_args_log) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [
                FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.12.0", "125"),
                FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.4.0", "8"),
            ])
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.31", snmp_version="v2c",
                community="public", device_type="Wireless Controller (WLC)",
            )
    assert result is not None
    assert len(call_args_log) == 2
    assert len(call_args_log[1][4:]) == 7  # 4 base + 3 Cisco WLC scalars
    assert result["client_count"] == 125
    assert result["ap_count"] == 8


@pytest.mark.asyncio
async def test_wlc_aruba_controller_scalars_preferred():
    from core import snmp_engine as se
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds(**{"1.3.6.1.2.1.1.1.0": "ArubaOS (MODEL: 7210) Aruba 3600"})
    call_args_log = []

    async def mock_get_cmd(*args, **kwargs):
        call_args_log.append(args)
        async def _inner():
            if len(call_args_log) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [
                FakeVarBind(se.SNMP_OID_WLC_AP_COUNT_ARUBA_WLAN, "12"),
                FakeVarBind(se.SNMP_OID_WLC_CLIENT_COUNT_ARUBA_WLAN, "34"),
                FakeVarBind(se.SNMP_OID_WLC_AP_COUNT_ARUBA_SWITCH, "99"),
                FakeVarBind(se.SNMP_OID_WLC_CLIENT_COUNT_ARUBA_SWITCH, "88"),
            ])
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            with patch("core.snmp_engine.nextCmd") as mock_next:
                with patch("core.snmp_engine.bulkCmd") as mock_bulk:
                    result = await fetch_snmp_data(
                        device_ip="10.0.0.32", snmp_version="v2c",
                        community="public", device_type="Wireless Controller (WLC)",
                    )
    assert result is not None
    assert len(call_args_log) == 2
    assert len(call_args_log[1][4:]) == 8  # 4 base + 4 Aruba scalars
    assert result["ap_count"] == 12
    assert result["client_count"] == 34
    mock_next.assert_not_called()
    mock_bulk.assert_not_called()


@pytest.mark.asyncio
async def test_wlc_aruba_switch_scalars_fallback():
    from core import snmp_engine as se
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds(**{"1.3.6.1.2.1.1.1.0": "ArubaOS (MODEL: 7010)"})

    async def mock_get_cmd(*args, **kwargs):
        async def _inner():
            if len(args) > 5:
                return (None, None, None, [
                    FakeVarBindTyped(se.SNMP_OID_WLC_AP_COUNT_ARUBA_WLAN, "", class_name="NoSuchObject"),
                    FakeVarBindTyped(se.SNMP_OID_WLC_CLIENT_COUNT_ARUBA_WLAN, "", class_name="NoSuchObject"),
                    FakeVarBind(se.SNMP_OID_WLC_AP_COUNT_ARUBA_SWITCH, "15"),
                    FakeVarBind(se.SNMP_OID_WLC_CLIENT_COUNT_ARUBA_SWITCH, "77"),
                ])
            return (None, None, None, sys_binds)
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.33", snmp_version="v2c",
                community="public", device_type="Controller",
            )
    assert result is not None
    assert result["ap_count"] == 15
    assert result["client_count"] == 77


@pytest.mark.asyncio
async def test_wlc_aruba_instant_table_counts_fallback():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds(**{"1.3.6.1.2.1.1.1.0": "ArubaOS (MODEL: IAP-365)"})
    get_calls = []

    async def mock_get_cmd(*args, **kwargs):
        get_calls.append(args)
        async def _inner():
            if len(get_calls) == 1:
                return (None, None, None, sys_binds)
            return (None, None, None, [])
        return _inner()

    bulk_rows = [
        # aiClientTable aiClientName rows (2 clients)
        [
            [FakeVarBind("1.3.6.1.4.1.14823.2.3.3.1.2.4.1.5.1", "client-one")],
            [FakeVarBind("1.3.6.1.4.1.14823.2.3.3.1.2.4.1.5.2", "client-two")],
        ],
        # Next column ends the client table walk
        [[FakeVarBind("1.3.6.1.4.1.14823.2.3.3.1.2.4.1.6.1", "Android")]],
        # aiAccessPointTable aiAPName rows (3 APs)
        [
            [FakeVarBind("1.3.6.1.4.1.14823.2.3.3.1.2.1.1.2.1", "AP-1")],
            [FakeVarBind("1.3.6.1.4.1.14823.2.3.3.1.2.1.1.2.2", "AP-2")],
            [FakeVarBind("1.3.6.1.4.1.14823.2.3.3.1.2.1.1.2.3", "AP-3")],
        ],
        # End of MIB view ends the AP table walk
        [[FakeVarBindTyped("1.3.6.1.4.1.14823.2.3.3.1.2.1.1.2.4", "", class_name="EndOfMibView")]],
    ]
    bulk_calls = []

    async def mock_bulk_cmd(*args, **kwargs):
        idx = len(bulk_calls)
        bulk_calls.append(args)
        async def _inner():
            return (None, None, None, bulk_rows[idx])
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            with patch("core.snmp_engine.nextCmd") as mock_next:
                with patch("core.snmp_engine.bulkCmd", side_effect=mock_bulk_cmd):
                    result = await fetch_snmp_data(
                        device_ip="10.0.0.34", snmp_version="v2c",
                        community="public", device_type="Access Point",
                    )
    assert result is not None
    assert result["client_count"] == 2
    assert result["ap_count"] == 3
    assert len(bulk_calls) == 4
    mock_next.assert_not_called()


@pytest.mark.asyncio
async def test_wlc_cisco_batch_error_status_retries_oids_and_uses_ap_table_fallback():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds(**{"1.3.6.1.2.1.1.1.0": "Cisco Controller"})
    error_status = MagicMock()
    error_status.prettyPrint.return_value = "noSuchName"
    get_calls = []

    async def mock_get_cmd(*args, **kwargs):
        get_calls.append(args)
        idx = len(get_calls)
        async def _inner():
            if idx == 1:
                return (None, None, None, sys_binds)
            if idx == 2:
                return (None, error_status, 1, [])
            # Per-OID retries in request order:
            # 3 ifNumber, 4 serial, 5 model, 6 chassis name,
            # 7 client count, 8 AP count, 9 9800 AP count
            if idx == 3:
                return (None, None, None, [FakeVarBind("1.3.6.1.2.1.2.1.0", "48")])
            if idx == 4:
                return (None, None, None, [FakeVarBind("1.3.6.1.2.1.47.1.1.1.1.11.1", "SN-OLD-4402")])
            if idx == 7:
                return (None, None, None, [FakeVarBind("1.3.6.1.4.1.9.9.618.1.8.12.0", "64")])
            return (None, error_status, 1, [])
        return _inner()

    # bsnAPTable bsnAPOperationStatus rows: two associated + one disassociating,
    # then the next column sentinel ends the walk.
    bulk_rows = [
        [
            [FakeVarBind("1.3.6.1.4.1.14179.2.2.1.1.6.0.1.2.3.4", "1")],
            [FakeVarBind("1.3.6.1.4.1.14179.2.2.1.1.6.0.2.3.4.5", "1")],
            [FakeVarBind("1.3.6.1.4.1.14179.2.2.1.1.6.0.3.3.4.5", "2")],
            [FakeVarBind("1.3.6.1.4.1.14179.2.2.1.1.7.0.1.2.3.4", "1")],
        ],
    ]
    bulk_calls = []

    async def mock_bulk_cmd(*args, **kwargs):
        idx = len(bulk_calls)
        bulk_calls.append(args)
        async def _inner():
            return (None, None, None, bulk_rows[idx])
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            with patch("core.snmp_engine.bulkCmd", side_effect=mock_bulk_cmd):
                result = await fetch_snmp_data(
                    device_ip="10.0.0.35", snmp_version="v2c",
                    community="public", device_type="Wireless Controller (WLC)",
                )
    assert result is not None
    assert len(get_calls) == 9  # sys + batch + 7 individual retries
    assert len(bulk_calls) == 1
    assert result["serial_number"] == "SN-OLD-4402"
    assert result["client_count"] == 64
    assert result["ap_count"] == 2
    custom = json.loads(result["custom_data"])
    assert custom["Interfaces"] == "48"


def test_wlc_vendor_detection():
    from core.snmp_engine import _detect_wlc_vendor
    assert _detect_wlc_vendor("Cisco Controller") == "cisco"
    assert _detect_wlc_vendor("Cisco IOS Software, C9800 Software") == "cisco"
    assert _detect_wlc_vendor("ArubaOS (MODEL: 7210)") == "aruba"
    assert _detect_wlc_vendor("Aruba Instant IAP-365") == "aruba"
    assert _detect_wlc_vendor("Linux 5.10") is None
    assert _detect_wlc_vendor(None, "My-Aruba-365") == "aruba"


def test_snmp_oids_include_instances_and_correct_wlc_scalars():
    from core import snmp_engine as se
    assert se.SNMP_OID_SYSNAME.endswith(".0")
    assert se.SNMP_OID_SYSDESCR.endswith(".0")
    assert se.SNMP_OID_SYSUPTIME.endswith(".0")
    assert se.SNMP_OID_SYSCONTACT.endswith(".0")
    assert se.SNMP_OID_SYSLOCATION.endswith(".0")
    assert se.SNMP_OID_WLC_CLIENT_COUNT == "1.3.6.1.4.1.9.9.618.1.8.12.0"
    assert se.SNMP_OID_WLC_AP_COUNT == "1.3.6.1.4.1.9.9.618.1.8.4.0"
    assert se.SNMP_OID_WLC_AP_COUNT_9800 == "1.3.6.1.4.1.9.9.513.1.3.35.0"
    assert se.SNMP_OID_WLC_PER_WLAN_CLIENTS == "1.3.6.1.4.1.14179.2.1.1.1.38"
    assert se.SNMP_OID_WLC_CISCO_AP_STATUS == "1.3.6.1.4.1.14179.2.2.1.1.6"
    assert se.SNMP_OID_WLC_AP_COUNT_ARUBA_WLAN == "1.3.6.1.4.1.14823.2.2.1.5.2.1.1.0"
    assert se.SNMP_OID_WLC_CLIENT_COUNT_ARUBA_WLAN == "1.3.6.1.4.1.14823.2.2.1.5.2.1.2.0"
    assert se.SNMP_OID_WLC_AP_COUNT_ARUBA_SWITCH == "1.3.6.1.4.1.14823.2.2.1.1.3.1.0"
    assert se.SNMP_OID_WLC_CLIENT_COUNT_ARUBA_SWITCH == "1.3.6.1.4.1.14823.2.2.1.1.3.2.0"
    assert se.SNMP_OID_WLC_ARUBA_IAP_AP_NAME == "1.3.6.1.4.1.14823.2.3.3.1.2.1.1.2"
    assert se.SNMP_OID_WLC_ARUBA_IAP_CLIENT_NAME == "1.3.6.1.4.1.14823.2.3.3.1.2.4.1.5"


@pytest.mark.asyncio
async def test_nasobject_value_skipped():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBindTyped("1.3.6.1.2.1.2.1.0", "bad", class_name="NoSuchObject"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.22", snmp_version="v2c",
                community="public", device_type="Server",
            )
    assert result is not None
    assert "custom_data" not in result


@pytest.mark.asyncio
async def test_serial_number_parsed():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    extra_binds = [
        FakeVarBind("1.3.6.1.2.1.47.1.1.1.1.11.1", "SN12345"),
        FakeVarBind("1.3.6.1.2.1.47.1.1.1.1.13.1", "WS-C3750"),
        FakeVarBind("1.3.6.1.2.1.47.1.1.1.1.7.1", "Switch01"),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, extra_binds),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.23", snmp_version="v2c",
                community="public", device_type="Switch",
            )
    assert result is not None
    assert result["serial_number"] == "SN12345"
    custom = json.loads(result["custom_data"])
    assert custom["Model Name"] == "WS-C3750"
    assert custom["Chassis Name"] == "Switch01"


@pytest.mark.asyncio
async def test_extra_oid_error_returns_base_result():
    from core.snmp_engine import fetch_snmp_data
    sys_binds = _make_sys_varbinds()
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=("timeout", None, None, []),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.26", snmp_version="v2c",
                community="public", device_type="Switch",
            )
    assert result is not None
    assert result["sys_name"] == "TestDevice"
    assert "custom_data" not in result


# =====================================================================
#  OCTET STRING text decoding (multi-line / non-ASCII sysDescr)
# =====================================================================

class _OctetValue:
    """Simulates PySNMP OctetString: prettyPrint() hexifies non-printable bytes."""

    def __init__(self, raw: bytes):
        self._raw = raw

    def asOctets(self):
        return self._raw

    def prettyPrint(self):
        return "0x" + self._raw.hex()


class _OctetVarBind:
    def __init__(self, oid, raw: bytes):
        self._oid = oid
        self._value = _OctetValue(raw)

    def __getitem__(self, idx):
        if idx == 0:
            return _Oid(self._oid)
        if idx == 1:
            return self._value
        raise IndexError(idx)


def test_snmp_value_to_str_decodes_multiline_octet_string():
    from core.snmp_engine import _snmp_value_to_str
    raw = b"Cisco IOS Software, C2960 Software\r\nCopyright (c) 1986-2009 by Cisco Systems\r\nCompiled Mon 09-Mar-09"
    val = _OctetValue(raw)
    # Confirm the simulation reproduces the prettyPrint() hex dump bug.
    assert val.prettyPrint().startswith("0x")
    text = _snmp_value_to_str(val)
    assert text == raw.decode("utf-8")
    assert "\r\n" in text
    assert not text.startswith("0x")


def test_snmp_value_to_str_utf8_and_cp1252_fallbacks():
    from core.snmp_engine import _snmp_value_to_str
    assert _snmp_value_to_str(_OctetValue("Café switch – Floor 2".encode("utf-8"))) == "Café switch – Floor 2"
    # CP1252 byte 0xE9 is invalid UTF-8; decoder must fall back to CP1252.
    assert _snmp_value_to_str(_OctetValue("Café switch".encode("cp1252"))) == "Café switch"
    # Integer-like objects without asOctets() keep using prettyPrint().
    assert _snmp_value_to_str(FakeVarBind("1.3.6.1.2.1.1.3.0", "12345")[1]) == "12345"


@pytest.mark.asyncio
async def test_fetch_snmp_multiline_descr_is_not_hexified():
    from core.snmp_engine import fetch_snmp_data
    descr_raw = b"Cisco IOS Software, C2960 Software\r\nCopyright (c) 1986-2009 by Cisco Systems\r\nCompiled Mon 09-Mar-09"
    sys_binds = [
        FakeVarBind("1.3.6.1.2.1.1.5.0", "ACC-SW-01"),
        _OctetVarBind("1.3.6.1.2.1.1.1.0", descr_raw),
        FakeVarBind("1.3.6.1.2.1.1.3.0", "1234500"),
        _OctetVarBind("1.3.6.1.2.1.1.4.0", b"noc@example.com"),
        _OctetVarBind("1.3.6.1.2.1.1.6.0", "Floor 2 – Rack A".encode("utf-8")),
    ]
    with patch("core.snmp_engine.getCmd", side_effect=_make_mock_get_cmd(
        first_response=(None, None, None, sys_binds),
        second_response=(None, None, None, []),
    )):
        with patch("core.snmp_engine.get_snmp_engine", return_value=MagicMock()):
            result = await fetch_snmp_data(
                device_ip="10.0.0.36", snmp_version="v2c",
                community="public", device_type="Switch",
            )
    assert result is not None
    assert result["sys_descr"] == descr_raw.decode("utf-8")
    assert not result["sys_descr"].startswith("0x")
    assert result["sys_name"] == "ACC-SW-01"
    assert result["sys_contact"] == "noc@example.com"
    assert result["sys_location"] == "Floor 2 – Rack A"
