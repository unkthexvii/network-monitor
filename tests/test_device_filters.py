"""Tests for device management list filters."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.devices import read_devices_paginated
from database.models import Base, Device


async def _make_db(tmp_path):
    db_url = "sqlite+aiosqlite:///" + (tmp_path / "filters.db").as_posix()
    engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, session_factory


async def _paginate(session, **filters):
    params = {
        "page": 1,
        "limit": 10,
        "status": None,
        "search": None,
        "subnet": None,
        "device_type": None,
    }
    params.update(filters)
    return await read_devices_paginated(session=session, **params)


@pytest.mark.asyncio
async def test_paginated_devices_filters_by_device_type(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            session.add_all([
                Device(name="SW1", ip_address="10.0.0.1", device_type="Switch"),
                Device(name="SW2", ip_address="10.0.0.2", device_type="Switch"),
                Device(name="SRV1", ip_address="10.0.0.3", device_type="Server"),
                Device(name="WLC1", ip_address="10.0.0.4", device_type="Wireless Controller (WLC)"),
            ])
            await session.commit()

            res = await _paginate(session, device_type="Switch")
            assert res["total"] == 2
            assert {d["name"] for d in res["items"]} == {"SW1", "SW2"}
            assert all(d["device_type"] == "Switch" for d in res["items"])

            res = await _paginate(session, device_type="all")
            assert res["total"] == 4

            res = await _paginate(session, device_type="Wireless Controller (WLC)")
            assert res["total"] == 1
            assert res["items"][0]["name"] == "WLC1"

            res = await _paginate(session, device_type="Nonexistent")
            assert res["total"] == 0
            assert res["items"] == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_paginated_devices_type_filter_combines_with_search(tmp_path):
    engine, session_factory = await _make_db(tmp_path)
    try:
        async with session_factory() as session:
            session.add_all([
                Device(name="Core-SW1", ip_address="10.0.0.1", device_type="Switch"),
                Device(name="Edge-SW1", ip_address="10.0.0.2", device_type="Switch"),
                Device(name="Core-SRV", ip_address="10.0.0.3", device_type="Server"),
            ])
            await session.commit()

            res = await _paginate(session, device_type="Switch", search="Core")
            assert res["total"] == 1
            assert res["items"][0]["name"] == "Core-SW1"
    finally:
        await engine.dispose()
