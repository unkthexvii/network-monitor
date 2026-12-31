"""Tests for per-AP WLC SNMP table walkers (Import APs from WLC / client counts)."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import snmp_engine as se
from core.snmp_engine import (
    WlcSnmpError,
    _detect_wlc_platform,
    _snmp_ip_to_str,
    fetch_wlc_access_points,
    fetch_wlc_ap_client_count,
    fetch_wlc_ap_details,
    normalize_mac_address,
)


class FakeVarBind:
    def __init__(self, oid, value):
        self._oid = oid
        self._value = value

    def __getitem__(self, idx):
        if idx == 0:
            return self._OidProxy(self._oid)
        if idx == 1:
            # Like PySNMP, hand back the value object itself (str/int/IpAddress/...).
            return self._value
        raise IndexError(idx)

    class _OidProxy:
        def __init__(self, oid):
            self._oid = oid

        def prettyPrint(self):
            return self._oid


class RawOctets:
    """Mimics an OctetString carrying raw bytes (e.g. InetAddress value)."""

    def __init__(self, raw: bytes):
        self.raw = raw

    def prettyPrint(self):
        return "0x" + self.raw.hex()

    def asOctets(self):
        return self.raw


class FakeIpAddress:
    """Mimics PySNMP IpAddress (prettyPrint returns a dotted quad)."""

    def __init__(self, ip: str):
        self.ip = ip

    def prettyPrint(self):
        return self.ip

    def asOctets(self):
        return bytes(int(part) for part in self.ip.split("."))


class FakeMac:
    """Mimics PySNMP MacAddress (prettyPrint returns colon-separated hex)."""

    def __init__(self, text: str):
        self.text = text

    def prettyPrint(self):
        return self.text

    def asOctets(self):
        return bytes(int(part, 16) for part in self.text.split(":"))


def _col(column, rows):
    """One GETBULK response for a single column walk.

    Rows use OID suffixes relative to the column. A trailing OID outside the
    column ends the walk in the same batch (same shape as a real agent).
    """
    response = [[FakeVarBind(f"{column}.{suffix}", val)] for suffix, val in rows]
    response.append([FakeVarBind(column + "0.0", "1")])
    return response


def _sys_get_cmd(sys_descr="Cisco Controller", sys_name="WLC"):
    async def mock_get_cmd(*args, **kwargs):
        async def _inner():
            return (None, None, None, [
                FakeVarBind(se.SNMP_OID_SYSDESCR, sys_descr),
                FakeVarBind(se.SNMP_OID_SYSNAME, sys_name),
            ])
        return _inner()

    return mock_get_cmd


def _bulk_sequence(responses):
    calls = []

    async def mock_bulk_cmd(*args, **kwargs):
        idx = len(calls)
        calls.append(args)
        response = responses[idx] if idx < len(responses) else []
        async def _inner():
            return (None, None, None, response)
        return _inner()

    return mock_bulk_cmd, calls


def _aireos_responses():
    # SNMP table rows are returned in OID-index order.
    return [
        _col(se.SNMP_OID_AIREOS_AP_NAME, [
            ("0.0.0.0.0.3", "AP-Down"),
            ("0.17.34.51.68.85", "AP-Lobby"),
            ("170.187.204.221.238.255", "AP-Warehouse"),
        ]),
        _col(se.SNMP_OID_AIREOS_AP_IP, [
            ("0.0.0.0.0.3", FakeIpAddress("10.0.0.53")),
            ("0.17.34.51.68.85", FakeIpAddress("10.0.0.51")),
            ("170.187.204.221.238.255", FakeIpAddress("0.0.0.0")),
        ]),
        _col(se.SNMP_OID_AIREOS_AP_MODEL, [
            ("0.0.0.0.0.3", "AIR-AP2802I-B-K9"),
            ("0.17.34.51.68.85", "AIR-AP3802I-B-K9"),
            ("170.187.204.221.238.255", "AIR-AP2802I-B-K9"),
        ]),
        _col(se.SNMP_OID_AIREOS_AP_SERIAL, [
            ("0.0.0.0.0.3", "FOC333"),
            ("0.17.34.51.68.85", "FOC111"),
            ("170.187.204.221.238.255", "FOC222"),
        ]),
        _col(se.SNMP_OID_AIREOS_AP_ETHERNET_MAC, [
            ("0.0.0.0.0.3", FakeMac("00:11:22:33:44:03")),
            ("0.17.34.51.68.85", FakeMac("aa:bb:cc:00:00:01")),
            ("170.187.204.221.238.255", RawOctets(bytes([0xAA, 0xBB, 0xCC, 0x00, 0x00, 0x02]))),
        ]),
        _col(se.SNMP_OID_AIREOS_AP_OPER_STATUS, [
            ("0.0.0.0.0.3", "2"),
            ("0.17.34.51.68.85", "1"),
            ("170.187.204.221.238.255", "1"),
        ]),
        _col(se.SNMP_OID_AIREOS_AP_LOAD_CLIENTS, [
            ("0.0.0.0.0.3.0", "9"),
            ("0.17.34.51.68.85.0", "3"),
            ("0.17.34.51.68.85.1", "4"),
            ("170.187.204.221.238.255.0", "0"),
        ]),
        _col(se.SNMP_OID_AIREOS_AP_GROUP, [
            ("0.0.0.0.0.3", "Group-Down"),
            ("0.17.34.51.68.85", "Lobby-Group"),
            ("170.187.204.221.238.255", ""),  # empty = no AP group override
        ]),
        _col(se.SNMP_OID_AIREOS_AP_UPTIME, [
            ("0.0.0.0.0.3", "100"),
            ("0.17.34.51.68.85", "120181500"),  # 13d 21:50:15
            ("170.187.204.221.238.255", "8640000"),  # 1d 00:00:00
        ]),
    ]


def test_aireos_client_count_oid_matches_mib():
    # AIRESPACE-WIRELESS-MIB: bsnAPIfLoadParametersTable ::= { bsnAP 13 },
    # entry .1, bsnAPIfLoadNumOfClients .4 (index: bsnAPDot3MacAddress + slot).
    assert se.SNMP_OID_AIREOS_AP_LOAD_CLIENTS == "1.3.6.1.4.1.14179.2.2.13.1.4"


def test_ap_group_and_uptime_oids_match_mibs():
    # AIRESPACE-WIRELESS-MIB bsnAPGroupVlanName (bsnAPEntry 30)
    assert se.SNMP_OID_AIREOS_AP_GROUP == "1.3.6.1.4.1.14179.2.2.1.1.30"
    # CISCO-LWAPP-AP-MIB cLApUpTime (cLApEntry 6); also exposed by some AireOS
    assert se.SNMP_OID_AIREOS_AP_UPTIME == "1.3.6.1.4.1.9.9.513.1.1.1.1.6"
    assert se.SNMP_OID_IOSXE_AP_UPTIME == "1.3.6.1.4.1.9.9.513.1.1.1.1.6"
    # cLApSiteTagName (cLApEntry 104): 9800 AP-group equivalent
    assert se.SNMP_OID_IOSXE_AP_GROUP == "1.3.6.1.4.1.9.9.513.1.1.1.1.104"
    # WLSX-WLAN-MIB wlanAPGroupName (.4) and wlanAPUpTime (.12)
    assert se.SNMP_OID_ARUBAOS_AP_GROUP == "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.4"
    assert se.SNMP_OID_ARUBAOS_AP_UPTIME == "1.3.6.1.4.1.14823.2.2.1.5.2.1.4.1.12"
    # AI-AP-MIB aiAPUptime (aiAccessPointEntry 9)
    assert se.SNMP_OID_ARUBA_IAP_AP_UPTIME == "1.3.6.1.4.1.14823.2.3.3.1.2.1.1.9"


def test_format_ticks_uptime():
    assert se._format_ticks_uptime("120181500") == "13d 21:50:15"
    assert se._format_ticks_uptime("0") == "0d 00:00:00"
    assert se._format_ticks_uptime("5990") == "0d 00:00:59"
    assert se._format_ticks_uptime("6000") == "0d 00:01:00"
    assert se._format_ticks_uptime("8640000") == "1d 00:00:00"
    assert se._format_ticks_uptime(None) is None
    assert se._format_ticks_uptime("not-ticks") is None
    assert se._format_ticks_uptime("-100") is None


def test_ap_ethernet_mac_and_cdp_oids_match_mibs():
    # AIRESPACE-WIRELESS-MIB bsnAPEthernetMacAddress (bsnAPEntry .33)
    assert se.SNMP_OID_AIREOS_AP_ETHERNET_MAC == "1.3.6.1.4.1.14179.2.2.1.1.33"
    # CISCO-LWAPP-AP-MIB cLApIfMacAddress (cLApEntry .2)
    assert se.SNMP_OID_IOSXE_AP_IF_MAC == "1.3.6.1.4.1.9.9.513.1.1.1.1.2"
    # CISCO-LWAPP-CDP-MIB clcCdpApCacheTable entry columns
    assert se.SNMP_OID_CDP_AP_CACHE_LOCAL_INTERFACE == "1.3.6.1.4.1.9.9.623.1.3.1.1.5"
    assert se.SNMP_OID_CDP_AP_CACHE_NEIGH_NAME == "1.3.6.1.4.1.9.9.623.1.3.1.1.6"
    assert se.SNMP_OID_CDP_AP_CACHE_NEIGH_ADDR_TYPE == "1.3.6.1.4.1.9.9.623.1.3.1.1.7"
    assert se.SNMP_OID_CDP_AP_CACHE_NEIGH_ADDR == "1.3.6.1.4.1.9.9.623.1.3.1.1.8"
    assert se.SNMP_OID_CDP_AP_CACHE_NEIGH_INTERFACE == "1.3.6.1.4.1.9.9.623.1.3.1.1.9"
    assert se.SNMP_OID_CDP_AP_CACHE_NEIGH_VERSION == "1.3.6.1.4.1.9.9.623.1.3.1.1.10"
    assert se.SNMP_OID_CDP_AP_CACHE_PLATFORM == "1.3.6.1.4.1.9.9.623.1.3.1.1.12"


def test_client_table_oids_match_mibs():
    # AIRESPACE-WIRELESS-MIB: bsnMobileStationTable ::= { bsnMobileStation 1 }
    # where bsnMobileStation is 1.3.6.1.4.1.14179.2.1.4 -> table 2.1.4.1,
    # entry .1, columns .2 IP, .3 username, .4 AP radio MAC, .7 SSID.
    assert se.SNMP_OID_AIREOS_CLIENT_IP == "1.3.6.1.4.1.14179.2.1.4.1.2"
    assert se.SNMP_OID_AIREOS_CLIENT_USERNAME == "1.3.6.1.4.1.14179.2.1.4.1.3"
    assert se.SNMP_OID_AIREOS_CLIENT_AP_MAC == "1.3.6.1.4.1.14179.2.1.4.1.4"
    assert se.SNMP_OID_AIREOS_CLIENT_SSID == "1.3.6.1.4.1.14179.2.1.4.1.7"
    # CISCO-LWAPP-DOT11-CLIENT-MIB cldcClientTable (9.9.599.1.3.1), entry .1
    assert se.SNMP_OID_IOSXE_CLIENT_AP_MAC == "1.3.6.1.4.1.9.9.599.1.3.1.1.8"
    assert se.SNMP_OID_IOSXE_CLIENT_IP == "1.3.6.1.4.1.9.9.599.1.3.1.1.10"
    assert se.SNMP_OID_IOSXE_CLIENT_USERNAME == "1.3.6.1.4.1.9.9.599.1.3.1.1.27"
    assert se.SNMP_OID_IOSXE_CLIENT_SSID == "1.3.6.1.4.1.9.9.599.1.3.1.1.28"


def test_snmp_mac_to_str_formats_values_and_rejects_zero():
    assert se._snmp_mac_to_str(FakeMac("aa:bb:cc:dd:ee:ff")) == "AA:BB:CC:DD:EE:FF"
    assert se._snmp_mac_to_str(RawOctets(bytes([0, 17, 34, 51, 68, 85]))) == "00:11:22:33:44:55"
    assert se._snmp_mac_to_str("aabb.ccdd.eeff") == "AA:BB:CC:DD:EE:FF"
    assert se._snmp_mac_to_str(FakeMac("00:00:00:00:00:00")) is None
    assert se._snmp_mac_to_str(RawOctets(bytes(6))) is None
    assert se._snmp_mac_to_str(None) is None
    assert se._snmp_mac_to_str(FakeMac("not-a-mac")) is None


def test_normalize_mac_address_formats():
    assert normalize_mac_address("00:11:22:33:44:55") == "00:11:22:33:44:55"
    assert normalize_mac_address("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    assert normalize_mac_address("aabb.ccdd.eeff") == "AA:BB:CC:DD:EE:FF"
    assert normalize_mac_address("aabbccddeeff") == "AA:BB:CC:DD:EE:FF"
    assert normalize_mac_address("0.17.34.51.68.85") == "00:11:22:33:44:55"
    assert normalize_mac_address("") is None
    assert normalize_mac_address(None) is None
    assert normalize_mac_address("not-a-mac") is None
    assert normalize_mac_address("00:11:22:33:44") is None
    assert normalize_mac_address("300.1.2.3.4.5") is None


def test_snmp_ip_to_str_formats_ipv4_only():
    assert _snmp_ip_to_str(FakeIpAddress("10.1.2.3")) == "10.1.2.3"
    assert _snmp_ip_to_str(RawOctets(bytes([10, 1, 2, 3]))) == "10.1.2.3"
    assert _snmp_ip_to_str(RawOctets(bytes(range(16)))) is None
    assert _snmp_ip_to_str(FakeIpAddress("not-an-ip")) is None


def test_detect_wlc_platform_hints():
    assert _detect_wlc_platform("Cisco Controller") == "aireos"
    assert _detect_wlc_platform("Cisco IOS Software, C9800 Software") == "iosxe"
    assert _detect_wlc_platform("ArubaOS (MODEL: 7210)") == "arubaos"
    assert _detect_wlc_platform("ArubaOS (MODEL: IAP-365)") == "aruba_instant"
    assert _detect_wlc_platform("Linux 5.10") is None


@pytest.mark.asyncio
async def test_wlc_identity_uses_single_oid_gets_and_tolerates_sysname_failure():
    get_calls = []

    async def mock_get_cmd(*args, **kwargs):
        get_calls.append(args)
        requested = repr(args[4])
        async def _inner():
            if se.SNMP_OID_SYSDESCR in requested:
                return (None, None, None, [FakeVarBind(se.SNMP_OID_SYSDESCR, "Cisco Controller")])
            return ("RequestTimedOut", None, None, [])
        return _inner()

    bulk, calls = _bulk_sequence(_aireos_responses())
    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        aps = await fetch_wlc_access_points("10.0.0.10", "v2c", community="public")

    # One varbind per GET (no multi-OID batch), sysDescr first then sysName.
    assert len(get_calls) == 2
    assert len(get_calls[0]) == 5  # engine, auth, target, context, one ObjectType
    assert se.SNMP_OID_SYSDESCR in repr(get_calls[0][4])
    assert se.SNMP_OID_SYSNAME not in repr(get_calls[0][4])
    assert se.SNMP_OID_SYSNAME in repr(get_calls[1][4])
    # sysDescr alone ("Cisco Controller") still hints AireOS, so its table is first.
    assert len(calls) == 9
    assert [ap["name"] for ap in aps] == ["AP-Lobby", "AP-Warehouse"]


@pytest.mark.asyncio
async def test_fetch_wlc_aps_aireos_filters_and_joins_clients():
    bulk, calls = _bulk_sequence(_aireos_responses())
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("Cisco Controller")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        aps = await fetch_wlc_access_points("10.0.0.10", "v2c", community="public")

    assert len(calls) == 9
    assert [ap["mac"] for ap in aps] == ["00:11:22:33:44:55", "AA:BB:CC:DD:EE:FF"]
    assert aps[0] == {
        "mac": "00:11:22:33:44:55",
        "ethernet_mac": "AA:BB:CC:00:00:01",
        "name": "AP-Lobby",
        "ip_address": "10.0.0.51",
        "model": "AIR-AP3802I-B-K9",
        "serial_number": "FOC111",
        "client_count": 7,  # slot 0: 3 + slot 1: 4
        "ap_group": "Lobby-Group",
        "ap_uptime": "13d 21:50:15",
    }
    # L2-mode AP returns 0.0.0.0, which is not a usable monitoring IP.
    assert aps[1]["ip_address"] is None
    # Ethernet MAC from a plain octet-string value is normalized too.
    assert aps[1]["ethernet_mac"] == "AA:BB:CC:00:00:02"
    # A reported 0 is a real zero, not "unavailable".
    assert aps[1]["client_count"] == 0
    # An empty bsnAPGroupVlanName means no group override -> unavailable.
    assert aps[1]["ap_group"] is None
    assert aps[1]["ap_uptime"] == "1d 00:00:00"
    # The disassociating AP (status 2) and its 9 clients are excluded.
    assert all(ap["name"] != "AP-Down" for ap in aps)


@pytest.mark.asyncio
async def test_fetch_wlc_aps_iosxe_fallback_and_ip_formats():
    sys_descr = "Linux 5.10"  # no platform hint -> AireOS probed first, then IOS-XE
    responses = [
        _col(se.SNMP_OID_AIREOS_AP_NAME, []),  # AireOS table absent
        _col(se.SNMP_OID_IOSXE_AP_NAME, [
            ("0.17.34.51.68.85", "AP-9800-1"),
            ("0.17.34.51.68.102", "AP-9800-2"),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_INET_TYPE, [
            ("0.17.34.51.68.85", "1"),   # INET-ADDRESS-MIB ipv4(1)
            ("0.17.34.51.68.102", "2"),  # INET-ADDRESS-MIB ipv6(2)
        ]),
        _col(se.SNMP_OID_IOSXE_AP_INET_ADDR, [
            ("0.17.34.51.68.85", RawOctets(bytes([10, 0, 0, 61]))),
            ("0.17.34.51.68.102", RawOctets(bytes(range(16)))),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_IF_MAC, [
            ("0.17.34.51.68.85", FakeMac("aa:bb:cc:dd:ee:85")),
            ("0.17.34.51.68.102", FakeMac("aa:bb:cc:dd:ee:86")),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_ACTIVE_CLIENTS, [
            ("0.17.34.51.68.85", "0"),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_GROUP, [
            ("0.17.34.51.68.85", "Site-Corp"),
            ("0.17.34.51.68.102", "default-site-tag"),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_UPTIME, [
            ("0.17.34.51.68.85", "43200000"),  # 5d 00:00:00
        ]),
    ]
    bulk, calls = _bulk_sequence(responses)
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd(sys_descr)), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        aps = await fetch_wlc_access_points("10.0.0.11", "v2c", community="public")

    assert len(calls) == 8
    assert aps == [
        {
            "mac": "00:11:22:33:44:55",
            "ethernet_mac": "AA:BB:CC:DD:EE:85",
            "name": "AP-9800-1",
            "ip_address": "10.0.0.61",
            "model": None,
            "serial_number": None,
            "client_count": 0,
            "ap_group": "Site-Corp",
            "ap_uptime": "5d 00:00:00",
        },
        {
            "mac": "00:11:22:33:44:66",
            "ethernet_mac": "AA:BB:CC:DD:EE:86",
            "name": "AP-9800-2",
            "ip_address": None,  # IPv6 address type is skipped
            "model": None,
            "serial_number": None,
            "client_count": None,  # no client row -> unavailable
            "ap_group": "default-site-tag",
            "ap_uptime": None,  # no uptime row -> unavailable
        },
    ]


def _arubaos_responses():
    return [
        _col(se.SNMP_OID_ARUBAOS_AP_NAME, [
            ("0.17.34.51.68.85", "AP-Aruba-1"),
            ("0.17.34.51.68.102", "AP-Aruba-Down"),
            ("0.17.34.51.68.103", "AP-Aruba-NoClients"),
        ]),
        _col(se.SNMP_OID_ARUBAOS_AP_IP, [
            ("0.17.34.51.68.85", FakeIpAddress("10.0.0.71")),
            ("0.17.34.51.68.102", FakeIpAddress("10.0.0.72")),
            ("0.17.34.51.68.103", FakeIpAddress("10.0.0.73")),
        ]),
        _col(se.SNMP_OID_ARUBAOS_AP_MODEL_NAME, [
            ("0.17.34.51.68.85", "AP-535"),
            ("0.17.34.51.68.102", "AP-535"),
            ("0.17.34.51.68.103", "AP-515"),
        ]),
        _col(se.SNMP_OID_ARUBAOS_AP_SERIAL, [
            ("0.17.34.51.68.85", "CNDH111"),
            ("0.17.34.51.68.102", "CNDH222"),
            ("0.17.34.51.68.103", "CNDH333"),
        ]),
        _col(se.SNMP_OID_ARUBAOS_AP_STATUS, [
            ("0.17.34.51.68.85", "1"),
            ("0.17.34.51.68.102", "2"),
            ("0.17.34.51.68.103", "1"),
        ]),
        _col(se.SNMP_OID_ARUBAOS_AP_RADIO_CLIENTS, [
            ("0.17.34.51.68.85.0", "5"),
            ("0.17.34.51.68.85.1", "2"),
            ("0.17.34.51.68.102.0", "8"),
        ]),
        _col(se.SNMP_OID_ARUBAOS_AP_GROUP, [
            ("0.17.34.51.68.85", "Campus-APs"),
            ("0.17.34.51.68.103", "Campus-APs"),
        ]),
        _col(se.SNMP_OID_ARUBAOS_AP_UPTIME, [
            ("0.17.34.51.68.85", "7200000"),  # 20:00:00
            ("0.17.34.51.68.103", "100"),
        ]),
    ]


@pytest.mark.asyncio
async def test_fetch_wlc_aps_arubaos_sums_radios_and_filters_down():
    bulk, calls = _bulk_sequence(_arubaos_responses())
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("ArubaOS (MODEL: 7210)")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        aps = await fetch_wlc_access_points("10.0.0.12", "v2c", community="public")

    assert len(calls) == 8
    assert [ap["mac"] for ap in aps] == ["00:11:22:33:44:55", "00:11:22:33:44:67"]
    assert aps[0] == {
        "mac": "00:11:22:33:44:55",
        "ethernet_mac": "00:11:22:33:44:55",  # Aruba indexes APs by Ethernet MAC
        "name": "AP-Aruba-1",
        "ip_address": "10.0.0.71",
        "model": "AP-535",
        "serial_number": "CNDH111",
        "client_count": 7,
        "ap_group": "Campus-APs",
        "ap_uptime": "0d 20:00:00",
    }
    assert aps[1]["name"] == "AP-Aruba-NoClients"
    assert aps[1]["client_count"] is None
    assert aps[1]["ap_group"] == "Campus-APs"
    assert aps[1]["ap_uptime"] == "0d 00:00:01"


@pytest.mark.asyncio
async def test_fetch_wlc_aps_aruba_instant_handles_missing_status_rows():
    responses = [
        _col(se.SNMP_OID_WLC_ARUBA_IAP_AP_NAME, [
            ("0.17.34.51.68.85", "IAP-Down"),
            ("0.17.34.51.68.102", "IAP-Up"),
            ("0.17.34.51.68.103", ""),
        ]),
        _col(se.SNMP_OID_ARUBA_IAP_AP_IP, [
            ("0.17.34.51.68.85", FakeIpAddress("10.0.0.81")),
            ("0.17.34.51.68.102", FakeIpAddress("10.0.0.82")),
            ("0.17.34.51.68.103", FakeIpAddress("10.0.0.83")),
        ]),
        _col(se.SNMP_OID_ARUBA_IAP_AP_MODEL_NAME, [
            ("0.17.34.51.68.85", "AP-315"),
            ("0.17.34.51.68.102", "AP-315"),
            ("0.17.34.51.68.103", "AP-305"),
        ]),
        _col(se.SNMP_OID_ARUBA_IAP_AP_SERIAL, [
            ("0.17.34.51.68.85", "S1"),
            ("0.17.34.51.68.102", "S2"),
            ("0.17.34.51.68.103", "S3"),
        ]),
        _col(se.SNMP_OID_ARUBA_IAP_AP_STATUS, [
            ("0.17.34.51.68.85", "2"),
            ("0.17.34.51.68.102", "1"),
            # no status row for the third AP -> included
        ]),
        _col(se.SNMP_OID_ARUBA_IAP_RADIO_CLIENTS, [
            ("0.17.34.51.68.85.0", "6"),
            ("0.17.34.51.68.102.0", "4"),
            ("0.17.34.51.68.102.1", "0"),
        ]),
        _col(se.SNMP_OID_ARUBA_IAP_AP_UPTIME, [
            ("0.17.34.51.68.85", "600"),
            ("0.17.34.51.68.102", "9006100"),  # 1d 01:01:01
        ]),
    ]
    bulk, calls = _bulk_sequence(responses)
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("ArubaOS (MODEL: IAP-365)")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        aps = await fetch_wlc_access_points("10.0.0.13", "v2c", community="public")

    assert len(calls) == 7
    assert [ap["name"] for ap in aps] == ["IAP-Up", "00:11:22:33:44:67"]
    assert aps[0]["client_count"] == 4
    assert aps[0]["serial_number"] == "S2"
    # Empty AP name falls back to the MAC; missing status row does not exclude it.
    assert aps[0]["ethernet_mac"] == "00:11:22:33:44:66"
    assert aps[0]["ap_uptime"] == "1d 01:01:01"
    # Aruba Instant has no per-AP group column.
    assert aps[0]["ap_group"] is None
    assert aps[1]["ethernet_mac"] == "00:11:22:33:44:67"
    assert aps[1]["client_count"] is None
    assert aps[1]["ap_uptime"] is None
    assert aps[1]["ip_address"] == "10.0.0.83"
    assert aps[1]["model"] == "AP-305"


@pytest.mark.asyncio
async def test_fetch_wlc_access_points_requires_credentials():
    with patch("core.snmp_engine.getCmd") as mock_get:
        with pytest.raises(WlcSnmpError) as exc_info:
            await fetch_wlc_access_points("10.0.0.10", "v2c", community=None)
    assert "credentials are incomplete" in str(exc_info.value)
    mock_get.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_wlc_access_points_timeout_raises_clear_error():
    async def mock_get_cmd(*args, **kwargs):
        async def _inner():
            return ("RequestTimedOut", None, None, [])
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        with pytest.raises(WlcSnmpError) as exc_info:
            await fetch_wlc_access_points("10.0.0.10", "v2c", community="public")
    assert "did not respond" in str(exc_info.value)
    assert "RequestTimedOut" in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_wlc_access_points_transport_exception_includes_reason():
    with patch("core.snmp_engine.getCmd", side_effect=OSError("network unreachable")), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        with pytest.raises(WlcSnmpError) as exc_info:
            await fetch_wlc_access_points("10.0.0.10", "v2c", community="public")
    assert "did not respond" in str(exc_info.value)
    assert "network unreachable" in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_wlc_access_points_error_status_raises_clear_error():
    error_status = MagicMock()
    error_status.prettyPrint.return_value = "authorizationError"

    async def mock_get_cmd(*args, **kwargs):
        async def _inner():
            return (None, error_status, 0, [])
        return _inner()

    with patch("core.snmp_engine.getCmd", side_effect=mock_get_cmd), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        with pytest.raises(WlcSnmpError) as exc_info:
            await fetch_wlc_access_points("10.0.0.10", "v2c", community="public")
    assert "rejected the SNMP request" in str(exc_info.value)
    assert "authorizationError" in str(exc_info.value)


@pytest.mark.asyncio
async def test_fetch_wlc_access_points_tries_all_tables_then_errors():
    bulk, calls = _bulk_sequence([[], [], [], []])
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("Linux 5.10")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        with pytest.raises(WlcSnmpError) as exc_info:
            await fetch_wlc_access_points("10.0.0.10", "v2c", community="public")
    assert "No supported WLC access-point table" in str(exc_info.value)
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_fetch_wlc_ap_client_count_returns_real_zero_and_none():
    mock_fetch = AsyncMock(return_value=[{"mac": "AA:BB:CC:DD:EE:FF", "client_count": 0}])
    with patch("core.snmp_engine.fetch_wlc_access_points", new=mock_fetch):
        count = await fetch_wlc_ap_client_count(
            "10.0.0.10", "v2c", "aa-bb-cc-dd-ee-ff", community="public",
        )
    assert count == 0
    mock_fetch.assert_awaited_once_with(
        "10.0.0.10", "v2c", community="public",
        v3_user=None, v3_auth=None, v3_priv=None, engine=None,
    )

    with patch("core.snmp_engine.fetch_wlc_access_points", new=AsyncMock(return_value=[{"mac": "AA:BB:CC:DD:EE:FF", "client_count": None}])):
        assert await fetch_wlc_ap_client_count("10.0.0.10", "v2c", "AA:BB:CC:DD:EE:FF", community="public") is None

    with patch("core.snmp_engine.fetch_wlc_access_points", new=AsyncMock(return_value=[])):
        assert await fetch_wlc_ap_client_count("10.0.0.10", "v2c", "AA:BB:CC:DD:EE:FF", community="public") is None


@pytest.mark.asyncio
async def test_fetch_wlc_ap_client_count_invalid_mac_skips_query():
    mock_fetch = AsyncMock()
    with patch("core.snmp_engine.fetch_wlc_access_points", new=mock_fetch):
        assert await fetch_wlc_ap_client_count("10.0.0.10", "v2c", "bogus", community="public") is None
    mock_fetch.assert_not_awaited()


def _cdp_responses(entries):
    """Build the seven CDP cache column walks from (index, fields) entries."""
    columns = [
        (se.SNMP_OID_CDP_AP_CACHE_NEIGH_NAME, "name"),
        (se.SNMP_OID_CDP_AP_CACHE_LOCAL_INTERFACE, "local_interface"),
        (se.SNMP_OID_CDP_AP_CACHE_NEIGH_ADDR_TYPE, "addr_type"),
        (se.SNMP_OID_CDP_AP_CACHE_NEIGH_ADDR, "addr"),
        (se.SNMP_OID_CDP_AP_CACHE_NEIGH_INTERFACE, "port"),
        (se.SNMP_OID_CDP_AP_CACHE_PLATFORM, "platform"),
        (se.SNMP_OID_CDP_AP_CACHE_NEIGH_VERSION, "version"),
    ]
    return [
        _col(oid, [(suffix, item[key]) for suffix, item in entries if key in item])
        for oid, key in columns
    ]


@pytest.mark.asyncio
async def test_fetch_wlc_cdp_neighbors_joins_columns_and_filters_by_ap():
    ok_key = "0.17.34.51.68.85.1"
    other_key = "0.17.34.51.68.102.1"
    responses = _cdp_responses([
        (ok_key, {
            "name": "CORE-SW1", "local_interface": "5", "addr_type": "1",
            "addr": RawOctets(bytes([10, 0, 0, 2])), "port": "GigabitEthernet1/0/12",
            "platform": "cisco WS-C3750X-48P", "version": "Cisco IOS Software, C3750X",
        }),
        (other_key, {
            "name": "OTHER-SW", "local_interface": "7", "addr_type": "1",
            "addr": RawOctets(bytes([10, 0, 0, 3])), "port": "GigabitEthernet1/0/13",
            "platform": "cisco WS-C2960", "version": "Cisco IOS Software, C2960",
        }),
    ])
    bulk, calls = _bulk_sequence(responses)
    auth_data = se._build_snmp_auth_data("10.0.0.10", "v2c", community="public")
    with patch("core.snmp_engine.bulkCmd", side_effect=bulk):
        neighbors = await se._fetch_wlc_cdp_neighbors(
            MagicMock(), auth_data, "10.0.0.10", target_mac="00:11:22:33:44:55",
        )

    assert len(calls) == 7
    assert neighbors == [{
        "name": "CORE-SW1",
        "ip_address": "10.0.0.2",
        "port": "GigabitEthernet1/0/12",
        "platform": "cisco WS-C3750X-48P",
        "version": "Cisco IOS Software, C3750X",
        "local_interface": 5,
    }]


def _client_responses(entries, platform):
    """Build the four client column walks from (client_mac_suffix, fields) entries."""
    if platform == "aireos":
        oids = (
            se.SNMP_OID_AIREOS_CLIENT_AP_MAC,
            se.SNMP_OID_AIREOS_CLIENT_IP,
            se.SNMP_OID_AIREOS_CLIENT_USERNAME,
            se.SNMP_OID_AIREOS_CLIENT_SSID,
        )
    else:
        oids = (
            se.SNMP_OID_IOSXE_CLIENT_AP_MAC,
            se.SNMP_OID_IOSXE_CLIENT_IP,
            se.SNMP_OID_IOSXE_CLIENT_USERNAME,
            se.SNMP_OID_IOSXE_CLIENT_SSID,
        )
    columns = [
        (oids[0], "ap_mac"),
        (oids[1], "ip"),
        (oids[2], "username"),
        (oids[3], "ssid"),
    ]
    return [
        _col(oid, [(suffix, item[key]) for suffix, item in entries if key in item])
        for oid, key in columns
    ]


def _iosxe_responses():
    return [
        _col(se.SNMP_OID_IOSXE_AP_NAME, [
            ("0.17.34.51.68.85", "AP-9800-1"),
            ("0.17.34.51.68.102", "AP-9800-2"),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_INET_TYPE, [
            ("0.17.34.51.68.85", "1"),
            ("0.17.34.51.68.102", "1"),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_INET_ADDR, [
            ("0.17.34.51.68.85", RawOctets(bytes([10, 0, 0, 61]))),
            ("0.17.34.51.68.102", RawOctets(bytes([10, 0, 0, 62]))),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_IF_MAC, [
            ("0.17.34.51.68.85", FakeMac("aa:bb:cc:dd:ee:85")),
            ("0.17.34.51.68.102", FakeMac("aa:bb:cc:dd:ee:86")),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_ACTIVE_CLIENTS, [
            ("0.17.34.51.68.85", "2"),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_GROUP, [
            ("0.17.34.51.68.85", "Site-HQ"),
            ("0.17.34.51.68.102", "Site-HQ"),
        ]),
        _col(se.SNMP_OID_IOSXE_AP_UPTIME, [
            ("0.17.34.51.68.85", "259200000"),  # 30d 00:00:00
            ("0.17.34.51.68.102", "360000"),  # 1h 00:00
        ]),
    ]


@pytest.mark.asyncio
async def test_fetch_wlc_ap_details_includes_ethernet_mac_and_cdp():
    cdp_key = "0.17.34.51.68.85.1"
    cdp = _cdp_responses([
        (cdp_key, {
            "name": "CORE-SW1", "local_interface": "3", "addr_type": "1",
            "addr": FakeIpAddress("10.0.0.2"), "port": "Gi1/0/12",
            "platform": "Cisco Catalyst 3750X", "version": "15.2(4)E",
        }),
    ])
    client = _client_responses([
        ("170.187.204.221.238.1", {
            "ap_mac": FakeMac("00:11:22:33:44:55"),
            "ip": FakeIpAddress("10.0.0.100"),
            "username": "alice",
            "ssid": "Corp",
        }),
    ], "aireos")
    bulk, calls = _bulk_sequence(_aireos_responses() + client + cdp)
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("Cisco Controller")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        details = await fetch_wlc_ap_details(
            "10.0.0.10", "v2c", "00:11:22:33:44:55", community="public",
        )

    # 9 AireOS AP columns + 4 client columns + 7 CDP cache columns
    assert len(calls) == 20
    assert details == {
        "mac": "00:11:22:33:44:55",
        "ethernet_mac": "AA:BB:CC:00:00:01",
        "client_count": 7,
        "ap_group": "Lobby-Group",
        "ap_uptime": "13d 21:50:15",
        "clients_supported": True,
        "clients": [{
            "mac": "AA:BB:CC:DD:EE:01",
            "ip_address": "10.0.0.100",
            "username": "alice",
            "ssid": "Corp",
        }],
        "cdp_supported": True,
        "cdp_neighbors": [{
            "name": "CORE-SW1",
            "ip_address": "10.0.0.2",
            "port": "Gi1/0/12",
            "platform": "Cisco Catalyst 3750X",
            "version": "15.2(4)E",
            "local_interface": 3,
        }],
    }


@pytest.mark.asyncio
async def test_fetch_wlc_ap_details_lists_clients_and_filters_by_ap():
    client = _client_responses([
        ("0.17.34.51.68.153", {
            "ap_mac": FakeMac("00:11:22:33:44:55"),
            "ip": FakeIpAddress("10.0.0.100"),
            "ssid": "Guest",
        }),
        ("170.187.204.221.238.1", {
            "ap_mac": FakeMac("00:11:22:33:44:55"),
            "ip": FakeIpAddress("0.0.0.0"),
            "username": "alice",
            "ssid": "Corp",
        }),
        ("170.187.204.221.238.119", {
            "ap_mac": FakeMac("AA:BB:CC:DD:EE:02"),  # other AP -> excluded
            "ip": FakeIpAddress("10.0.0.103"),
            "ssid": "Corp",
        }),
    ], "aireos")
    responses = _aireos_responses() + client + [[]]  # CDP cache primary column absent
    bulk, calls = _bulk_sequence(responses)
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("Cisco Controller")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        details = await fetch_wlc_ap_details(
            "10.0.0.10", "v2c", "00:11:22:33:44:55", community="public",
        )

    assert len(calls) == 14  # 9 AP + 4 client + 1 empty CDP primary walk
    assert details["ap_group"] == "Lobby-Group"
    assert details["ap_uptime"] == "13d 21:50:15"
    assert details["clients_supported"] is True
    assert details["clients"] == [
        {
            "mac": "00:11:22:33:44:99",
            "ip_address": "10.0.0.100",
            "username": None,
            "ssid": "Guest",
        },
        {
            "mac": "AA:BB:CC:DD:EE:01",
            "ip_address": None,  # 0.0.0.0 means the controller does not know the IP
            "username": "alice",
            "ssid": "Corp",
        },
    ]
    assert details["client_count"] == 7
    assert details["cdp_supported"] is True
    assert details["cdp_neighbors"] == []


@pytest.mark.asyncio
async def test_fetch_wlc_ap_details_iosxe_lists_clients():
    client = _client_responses([
        ("0.17.34.51.68.200", {
            "ap_mac": FakeMac("00:11:22:33:44:55"),
            "ip": RawOctets(bytes([10, 0, 0, 200])),
            "username": "bob",
            "ssid": "Corp",
        }),
        ("0.17.34.51.68.201", {
            "ap_mac": FakeMac("00:11:22:33:44:66"),  # other AP -> excluded
            "ip": RawOctets(bytes([10, 0, 0, 201])),
            "ssid": "Corp",
        }),
    ], "iosxe")
    responses = _iosxe_responses() + client + [[]]  # CDP cache primary column absent
    bulk, calls = _bulk_sequence(responses)
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("Cisco IOS Software, C9800")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        details = await fetch_wlc_ap_details(
            "10.0.0.11", "v2c", "00:11:22:33:44:55", community="public",
        )

    assert len(calls) == 12  # 7 IOS-XE AP columns + 4 client columns + 1 empty CDP walk
    assert details["ethernet_mac"] == "AA:BB:CC:DD:EE:85"
    assert details["ap_group"] == "Site-HQ"
    assert details["ap_uptime"] == "30d 00:00:00"
    assert details["clients_supported"] is True
    assert details["clients"] == [{
        "mac": "00:11:22:33:44:C8",
        "ip_address": "10.0.0.200",
        "username": "bob",
        "ssid": "Corp",
    }]
    assert details["cdp_supported"] is True
    assert details["cdp_neighbors"] == []


@pytest.mark.asyncio
async def test_fetch_wlc_ap_details_aruba_marks_cdp_unsupported():
    bulk, calls = _bulk_sequence(_arubaos_responses())
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("ArubaOS (MODEL: 7210)")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        details = await fetch_wlc_ap_details(
            "10.0.0.12", "v2c", "00:11:22:33:44:55", community="public",
        )

    assert len(calls) == 8  # Aruba columns only; client list and CDP cache are never walked
    assert details == {
        "mac": "00:11:22:33:44:55",
        "ethernet_mac": "00:11:22:33:44:55",
        "client_count": 7,
        "ap_group": "Campus-APs",
        "ap_uptime": "0d 20:00:00",
        "clients_supported": False,
        "clients": [],
        "cdp_supported": False,
        "cdp_neighbors": [],
    }


@pytest.mark.asyncio
async def test_fetch_wlc_ap_details_handles_absent_cdp_table():
    # Both client and CDP primary columns absent -> one probe walk each.
    responses = _aireos_responses() + [[]] + [[]]
    bulk, calls = _bulk_sequence(responses)
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("Cisco Controller")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        details = await fetch_wlc_ap_details(
            "10.0.0.10", "v2c", "00:11:22:33:44:55", community="public",
        )

    assert len(calls) == 11  # 9 AP columns + empty client primary + empty CDP primary walk
    assert details["clients_supported"] is True
    assert details["clients"] == []
    assert details["cdp_supported"] is True
    assert details["cdp_neighbors"] == []
    assert details["client_count"] == 7
    assert details["ap_group"] == "Lobby-Group"
    assert details["ap_uptime"] == "13d 21:50:15"


@pytest.mark.asyncio
async def test_fetch_wlc_ap_details_returns_none_for_missing_ap():
    bulk, calls = _bulk_sequence(_aireos_responses())
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("Cisco Controller")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        details = await fetch_wlc_ap_details(
            "10.0.0.10", "v2c", "00:11:22:33:44:99", community="public",
        )

    assert details is None
    assert len(calls) == 9  # no client/CDP walk when the AP is not listed


@pytest.mark.asyncio
async def test_fetch_wlc_ap_details_includes_disassociated_ap():
    # Import preview excludes down APs, but refreshing an already-linked AP
    # that is currently disassociated (status 2) must still resolve its row.
    responses = _aireos_responses() + [[]] + [[]]
    bulk, calls = _bulk_sequence(responses)
    with patch("core.snmp_engine.getCmd", side_effect=_sys_get_cmd("Cisco Controller")), \
            patch("core.snmp_engine.bulkCmd", side_effect=bulk), \
            patch("core.snmp_engine.get_snmp_engine", new=AsyncMock(return_value=MagicMock())):
        details = await fetch_wlc_ap_details(
            "10.0.0.10", "v2c", "00:00:00:00:00:03", community="public",
        )

    assert len(calls) == 11  # 9 AP columns + empty client/CDP primary walks
    assert details is not None
    assert details["mac"] == "00:00:00:00:00:03"
    assert details["ethernet_mac"] == "00:11:22:33:44:03"
    assert details["ap_group"] == "Group-Down"
    assert details["ap_uptime"] is not None
    assert details["clients_supported"] is True
    assert details["clients"] == []
    assert details["cdp_supported"] is True
