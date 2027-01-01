"""Tests for MAC/IP/metadata device search."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.devices import compact_mac_query, read_devices_paginated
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
