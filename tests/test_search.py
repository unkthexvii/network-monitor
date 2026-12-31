"""Tests for MAC/IP/metadata device search and the global search endpoint."""
from __future__ import annotations

import json

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.devices import compact_mac_query, read_device, read_devices_paginated
from api.search import global_search
from database.models import Base, Device, DeviceStatus


async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "search.db").as_posix()
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, session_factory


async def _add_device(session, name, ip, device_type="Server", status=None, **overrides):
    data = {
        "name": name,
        "ip_address": ip,
        "device_type": device_type,
        "snmp_version": "None",
    }
    data.update(overrides)
    device = Device(**data)
    session.add(device)
    await session.flush()
    if status is not None:
        session.add(DeviceStatus(device_id=device.id, **status))
    await session.commit()
    return device.id


async def _paginate_search(session, search, **extra):
    params = {
        "page": 1, "limit": 50, "status": None, "search": search,
        "subnet": None, "device_type": None,
    }
    params.update(extra)
    result = await read_devices_paginated(session=session, **params)
    return result["items"], result["total"]


def test_compact_mac_query_rules():
    assert compact_mac_query("aa:bb:cc:dd:ee:ff") == "aabbccddeeff"
    assert compact_mac_query("AA-BB-CC-DD-EE-FF") == "aabbccddeeff"
    assert compact_mac_query("aabb.ccdd.eeff") == "aabbccddeeff"
    assert compact_mac_query("0011.2233.4455") == "001122334455"
    assert compact_mac_query("001122334455") == "001122334455"
    assert compact_mac_query("aa:bb") == "aabb"
    assert compact_mac_query("11:22:33:44:55:66") == "112233445566"
    # IPv4 addresses and short digit runs are never treated as MAC fragments.
    assert compact_mac_query("10.0.0.1") is None
    assert compact_mac_query("192.168.1.254") is None
    assert compact_mac_query("1234") is None
    assert compact_mac_query("12345") is None
    # Non-MAC text (letters outside hex, %, etc.) is excluded.
    assert compact_mac_query("core-sw") is None
    assert compact_mac_query("100%_node") is None
    assert compact_mac_query("C9300-48P") is None
    assert compact_mac_query("") is None
    assert compact_mac_query(None) is None


# ── Device list search (/api/devices/paginated) ──────────────────────────


@pytest.mark.asyncio
async def test_paginated_search_matches_mac_ip_and_metadata(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            await _add_device(
                session, "CoreSW", "10.0.0.1", "Switch",
                status={
                    "status": "ONLINE", "sys_name": "core-sw-1",
                    "serial_number": "FDO1234567",
                },
                vendor="Cisco", model="C9300-48P", remark="Closet B",
            )
            await _add_device(
                session, "AP-Lobby", "10.0.0.50", "Access Point",
                status={"status": "ONLINE", "serial_number": "FCW9999"},
                ap_mac="aa:bb:cc:dd:ee:ff",
                ap_ethernet_mac="AA-BB-CC-DD-EE-00",
            )
            await _add_device(session, "100%_Node", "10.0.0.99", "Server")
            # Compact MAC contains the digit run '10001'; an IP search for
            # '10.0.0.1' must not match it as a MAC fragment.
            await _add_device(
                session, "OddMac", "10.0.0.60", "Access Point",
                ap_mac="aa:bb:10:00:1c:cc",
            )

            cases = [
                ("10.0.0.1", ["CoreSW"]),
                ("10.0.0.6", ["OddMac"]),
                ("core-sw-1", ["CoreSW"]),
                ("FDO1234567", ["CoreSW"]),
                ("C9300", ["CoreSW"]),
                ("cisco", ["CoreSW"]),
                ("closet b", ["CoreSW"]),
                ("10.0.0.50", ["AP-Lobby"]),
                ("ap-lobby", ["AP-Lobby"]),
                ("FCW9999", ["AP-Lobby"]),
                ("aabbccddeeff", ["AP-Lobby"]),
                ("AA:BB:CC:DD:EE:FF", ["AP-Lobby"]),
                ("aa-bb-cc-dd-ee-ff", ["AP-Lobby"]),
                ("aabb.ccdd.ee00", ["AP-Lobby"]),
                ("AA:BB:CC:DD:EE:00", ["AP-Lobby"]),
                ("aa-bb-cc", ["AP-Lobby"]),
                ("100%_node", ["100%_Node"]),
                ("%", ["100%_Node"]),
                ("_", ["100%_Node"]),
                ("does-not-exist", []),
            ]
            for query, expected_names in cases:
                items, total = await _paginate_search(session, query)
                names = [item["name"] for item in items]
                assert names == expected_names, f"query {query!r} matched {names}"
                assert total == len(expected_names)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_paginated_search_mac_fragment_ignores_separator_styles(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            await _add_device(
                session, "AP-1", "10.0.0.2", "Access Point",
                ap_mac="aa:bb:cc:dd:ee:01",
            )
            await _add_device(
                session, "AP-2", "10.0.0.3", "Access Point",
                ap_mac="aa-bb-cc-dd-ee-02",
            )
            # Digits separated by ':' are not a MAC fragment when separators are
            # stripped inconsistently across the query (still safe substring match).
            items, _total = await _paginate_search(session, "aabb.ccdd.ee01")
            assert [item["name"] for item in items] == ["AP-1"]
            items, _total = await _paginate_search(session, "AABBCCDDEE02")
            assert [item["name"] for item in items] == ["AP-2"]
            items, _total = await _paginate_search(session, "cc:dd:ee")
            assert sorted(item["name"] for item in items) == ["AP-1", "AP-2"]
            # Non-MAC queries never match MAC columns by accident.
            items, _total = await _paginate_search(session, "AP-")
            assert len(items) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_read_device_endpoint_returns_device_and_404(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            dev_id = await _add_device(
                session, "SW1", "10.0.0.1", "Switch",
                status={"status": "ONLINE", "snmp_custom_data": "{}"},
            )
            data = await read_device(dev_id, session=session)
            assert data["id"] == dev_id
            assert data["name"] == "SW1"
            assert data["switch_ports_data"] is None
            assert data["switch_ports_updated_at"] is None

            with pytest.raises(HTTPException) as exc_info:
                await read_device(999999, session=session)
            assert exc_info.value.status_code == 404
    finally:
        await engine.dispose()


# ── Global search (/api/search) ──────────────────────────────────────────


async def _seed_global_search(session):
    wlc_id = await _add_device(
        session, "WLC-1", "10.0.1.1", "Wireless Controller (WLC)",
        status={"status": "ONLINE"},
    )
    clients_data = {
        "supported": True,
        "clients": [
            {
                "mac": "11:22:33:44:55:66", "ip_address": "10.5.5.5",
                "username": "jdoe", "ssid": "Corp-WiFi",
            },
            {
                "mac": "11:22:33:44:55:77", "ip_address": None,
                "username": None, "ssid": "Corp-WiFi",
            },
        ],
    }
    cdp_data = {
        "supported": True,
        "neighbors": [{
            "name": "sw-cdp", "ip_address": "10.0.2.22", "port": "Gi1/0/48",
            "platform": "Cisco IOS", "version": "15.2", "local_interface": 2,
        }],
    }
    ap_id = await _add_device(
        session, "AP-Lobby", "10.0.1.50", "Access Point",
        status={
            "status": "ONLINE", "ap_clients_data": json.dumps(clients_data),
            "ap_cdp_data": json.dumps(cdp_data),
        },
        wlc_device_id=wlc_id, ap_mac="AA:AA:AA:AA:AA:AA",
    )

    switch_data = {
        "supported": True, "source": "qbridge", "total_macs": 2,
        "truncated": False,
        "ports": [
            {
                "if_index": 101, "name": "Gi1/0/5", "description": "desk port",
                "oper_status": "up", "mac_count": 2, "macs_truncated": False,
                "macs": [
                    {"mac": "AA:BB:CC:DD:EE:99", "ip_address": "10.0.5.9"},
                    {"mac": "AA:BB:CC:DD:EE:98", "ip_address": None},
                ],
            },
            {
                "if_index": 102, "name": "Gi1/0/6", "description": None,
                "oper_status": "down", "mac_count": 0, "macs_truncated": False,
                "macs": [],
            },
        ],
    }
    sw_id = await _add_device(
        session, "SW-Core", "10.0.2.1", "Switch",
        status={"status": "ONLINE", "switch_ports_data": json.dumps(switch_data)},
    )

    lldp_data = {
        "supported": True,
        "neighbors": [{
            "local_port": "Gi0/0/1", "local_port_num": 1, "name": "uplink-core",
            "ip_address": "10.0.3.2", "port": "Gi0/1",
            "port_description": "Gi0/1", "chassis_id": "00:11:22:33:44:55",
            "description": "Cisco IOS XE",
        }],
    }
    rtr_id = await _add_device(
        session, "Edge-RTR", "10.0.3.1", "Router",
        status={"status": "ONLINE", "lldp_data": json.dumps(lldp_data)},
    )

    # Unsupported snapshots must never produce results.
    await _add_device(
        session, "Plain", "10.0.4.1", "Server",
        status={
            "status": "ONLINE",
            "lldp_data": json.dumps({
                "supported": False, "neighbors": [{"name": "ghost-neighbor"}],
            }),
            "ap_clients_data": json.dumps({
                "supported": False, "clients": [{"mac": "DE:AD:BE:EF:00:01", "username": "ghost"}],
            }),
            "switch_ports_data": json.dumps({
                "supported": False,
                "ports": [{"name": "GhostPort", "macs": [{"mac": "DE:AD:BE:EF:00:02"}]}],
            }),
            "ap_cdp_data": "not-json",
        },
    )
    return {"wlc_id": wlc_id, "ap_id": ap_id, "sw_id": sw_id, "rtr_id": rtr_id}


@pytest.mark.asyncio
async def test_global_search_matches_clients_ports_and_neighbors(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            ids = await _seed_global_search(session)
            ap_id, wlc_id, sw_id, rtr_id = ids["ap_id"], ids["wlc_id"], ids["sw_id"], ids["rtr_id"]

            # AP clients: username, SSID, IP and MAC with any separator style.
            for query in ("jdoe", "10.5.5.5", "11:22:33:44:55:66",
                          "112233445566", "1122.3344.5566"):
                data = await global_search(q=query, limit=50, session=session)
                assert data["totals"]["clients"] == 1, query
                client = data["clients"][0]
                assert client["mac"] == "11:22:33:44:55:66"
                assert client["ip_address"] == "10.5.5.5"
                assert client["username"] == "jdoe"
                assert client["ssid"] == "Corp-WiFi"
                assert client["device_id"] == ap_id
                assert client["device_name"] == "AP-Lobby"
                assert client["device_ip"] == "10.0.1.50"
                assert client["wlc_device_id"] == wlc_id
                assert data["totals"]["devices"] == 0
                assert data["totals"]["switch_ports"] == 0
                assert data["totals"]["neighbors"] == 0

            data = await global_search(q="corp-wifi", limit=50, session=session)
            assert sorted(c["mac"] for c in data["clients"]) == [
                "11:22:33:44:55:66", "11:22:33:44:55:77",
            ]

            # Switch port MAC table: MAC, IP, port name and port description.
            data = await global_search(q="10.0.5.9", limit=50, session=session)
            assert data["totals"]["switch_ports"] == 1
            entry = data["switch_ports"][0]
            assert entry["mac"] == "AA:BB:CC:DD:EE:99"
            assert entry["ip_address"] == "10.0.5.9"
            assert entry["port"] == "Gi1/0/5"
            assert entry["port_description"] == "desk port"
            assert entry["oper_status"] == "up"
            assert entry["device_id"] == sw_id
            assert entry["device_name"] == "SW-Core"

            for query in ("aabbccddee99", "AA:BB:CC:DD:EE:99", "aabb.ccdd.ee99"):
                data = await global_search(q=query, limit=50, session=session)
                assert data["totals"]["switch_ports"] == 1, query
                assert data["switch_ports"][0]["mac"] == "AA:BB:CC:DD:EE:99"

            data = await global_search(q="aa-bb-cc-dd-ee-98", limit=50, session=session)
            assert data["totals"]["switch_ports"] == 1
            assert data["switch_ports"][0]["ip_address"] is None

            data = await global_search(q="desk port", limit=50, session=session)
            assert data["totals"]["switch_ports"] == 2
            assert {e["mac"] for e in data["switch_ports"]} == {
                "AA:BB:CC:DD:EE:99", "AA:BB:CC:DD:EE:98",
            }

            data = await global_search(q="Gi1/0/5", limit=50, session=session)
            assert data["totals"]["switch_ports"] == 2

            # LLDP neighbors: name, IP, chassis MAC and description.
            for query in ("uplink-core", "10.0.3.2", "001122334455", "00:11:22:33:44:55"):
                data = await global_search(q=query, limit=50, session=session)
                assert data["totals"]["neighbors"] == 1, query
                neighbor = data["neighbors"][0]
                assert neighbor["protocol"] == "LLDP"
                assert neighbor["name"] == "uplink-core"
                assert neighbor["ip_address"] == "10.0.3.2"
                assert neighbor["local_port"] == "Gi0/0/1"
                assert neighbor["port"] == "Gi0/1"
                assert neighbor["chassis_id"] == "00:11:22:33:44:55"
                assert neighbor["device_id"] == rtr_id
                assert neighbor["device_name"] == "Edge-RTR"

            # CDP neighbor stored on the AP.
            data = await global_search(q="sw-cdp", limit=50, session=session)
            assert data["totals"]["neighbors"] == 1
            cdp = data["neighbors"][0]
            assert cdp["protocol"] == "CDP"
            assert cdp["name"] == "sw-cdp"
            assert cdp["ip_address"] == "10.0.2.22"
            assert cdp["local_port"] == "Interface 2"
            assert cdp["port"] == "Gi1/0/48"
            assert cdp["device_id"] == ap_id

            # Free text shared by the LLDP description and CDP platform.
            data = await global_search(q="Cisco IOS", limit=50, session=session)
            assert data["totals"]["neighbors"] == 2
            assert {n["protocol"] for n in data["neighbors"]} == {"LLDP", "CDP"}

            # Unsupported snapshots (and malformed JSON) never match.
            for query in ("ghost-neighbor", "DE:AD:BE:EF:00:01", "DEADBEEF0001",
                          "ghost", "GhostPort", "DE:AD:BE:EF:00:02"):
                data = await global_search(q=query, limit=50, session=session)
                assert data["totals"] == {
                    "devices": 0, "clients": 0, "switch_ports": 0, "neighbors": 0,
                }, query
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_global_search_device_section_and_limit(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            ids = await _seed_global_search(session)
            data = await global_search(q="  aabbccddee99  ", limit=1, session=session)
            assert data["query"] == "aabbccddee99"
            assert data["totals"]["switch_ports"] == 1
            assert len(data["switch_ports"]) == 1

            # Device fields (name, IP, MAC, serial, sys_name) go to "devices".
            data = await global_search(q="AP-Lobby", limit=50, session=session)
            assert data["totals"]["devices"] == 1
            dev = data["devices"][0]
            assert dev["id"] == ids["ap_id"]
            assert dev["name"] == "AP-Lobby"
            assert dev["ip_address"] == "10.0.1.50"
            assert dev["device_type"] == "Access Point"
            assert dev["enabled"] is True
            assert dev["status"] == "ONLINE"
            assert dev["ap_mac"] == "AA:AA:AA:AA:AA:AA"
            assert dev["wlc_device_id"] == ids["wlc_id"]

            data = await global_search(q="AAAA.AAAA.AAAA", limit=50, session=session)
            assert [d["name"] for d in data["devices"]] == ["AP-Lobby"]

            # Limit is applied per category while totals keep the full count.
            data = await global_search(q="Gi1/0/5", limit=1, session=session)
            assert data["totals"]["switch_ports"] == 2
            assert len(data["switch_ports"]) == 1

            # Empty / whitespace query returns empty sections without touching rows.
            for empty in ("", "   "):
                data = await global_search(q=empty, limit=50, session=session)
                assert data["devices"] == []
                assert data["clients"] == []
                assert data["switch_ports"] == []
                assert data["neighbors"] == []
                assert data["totals"] == {
                    "devices": 0, "clients": 0, "switch_ports": 0, "neighbors": 0,
                }
    finally:
        await engine.dispose()
