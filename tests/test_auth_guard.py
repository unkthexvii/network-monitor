"""Tests for the auth_guard middleware in main.py.

Per-device ping stats must remain readable in lock/read-only mode and for
unauthenticated clients so the Ping Stats panel keeps working, while mutating
endpoints stay blocked.
"""
import pytest
from unittest.mock import AsyncMock, patch
from starlette.requests import Request

import main


def _make_request(method, path, headers=None):
    raw_headers = []
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": raw_headers,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }
    return Request(scope)


def _call_next_ok(called):
    async def _call_next(request):
        called.append(request.method)
        return "ok"

    return _call_next


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/", "/dashboard", "/wall", "/static/app.js", "/style.css", "/favicon.ico"])
@pytest.mark.parametrize("readonly", [True, False])
async def test_non_api_paths_bypass_auth_and_readonly(path, readonly):
    called = []
    readonly_mock = AsyncMock(return_value=readonly)

    with patch.object(main, "get_readonly_from_db", new=readonly_mock):
        response = await main.auth_guard(_make_request("GET", path), _call_next_ok(called))

    assert response == "ok"
    assert called == ["GET"]
    readonly_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("readonly", [True, False])
async def test_device_stats_public_in_readonly_and_unauthenticated(method, readonly):
    called = []
    request = _make_request(method, "/api/devices/42/stats")

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=readonly)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response == "ok"
    assert called == [method]


@pytest.mark.asyncio
async def test_device_stats_with_query_string_path_is_public():
    called = []
    # Request.url.path excludes the query string; include it in raw scope anyway.
    request = _make_request("GET", "/api/devices/7/stats")
    assert request.url.path == "/api/devices/7/stats"

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=True)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response == "ok"
    assert called == ["GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("readonly", [True, False])
async def test_device_aps_public_in_readonly_and_unauthenticated(method, readonly):
    called = []
    request = _make_request(method, "/api/devices/42/aps")

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=readonly)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response == "ok"
    assert called == [method]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/devices/stats",
        "/api/devices/abc/stats",
        "/api/devices/1/stats/extra",
        "/api/devices/1/snmp",
        "/api/devices/1/statsx",
        "/api/devices/abc/aps",
        "/api/devices/1/apsx",
        "/api/devices/42",
        "/api/devices/refresh-all",
        "/api/search",
    ],
)
async def test_non_stats_device_paths_blocked_in_readonly(path):
    called = []
    request = _make_request("GET", path)

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=True)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response.status_code == 403
    assert response.body == b'{"detail":"Read-only mode active"}'
    assert called == []


@pytest.mark.asyncio
async def test_snmp_refresh_post_blocked_in_readonly_even_when_authenticated():
    called = []
    token = main.session_store.create()
    request = _make_request(
        "POST",
        "/api/devices/9/snmp/refresh",
        headers={"Authorization": f"Bearer {token}"},
    )

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=True)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response.status_code == 403
    assert called == []
    main.session_store.revoke(token)


@pytest.mark.asyncio
async def test_snmp_refresh_post_requires_auth_when_unlocked():
    called = []
    request = _make_request("POST", "/api/devices/9/snmp/refresh")

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response.status_code == 401
    assert called == []


@pytest.mark.asyncio
async def test_unauthenticated_non_public_device_get_returns_401():
    called = []
    request = _make_request("GET", "/api/devices/9/snmp")

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response.status_code == 401
    assert called == []


@pytest.mark.asyncio
async def test_snmp_refresh_post_allowed_when_authenticated_and_unlocked():
    called = []
    token = main.session_store.create()
    request = _make_request(
        "POST",
        "/api/devices/9/snmp/refresh",
        headers={"Authorization": f"Bearer {token}"},
    )

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response == "ok"
    assert called == ["POST"]
    main.session_store.revoke(token)


@pytest.mark.asyncio
async def test_refresh_all_get_requires_auth_when_unlocked():
    called = []
    request = _make_request("GET", "/api/devices/refresh-all")

    with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
        response = await main.auth_guard(request, _call_next_ok(called))

    assert response.status_code == 401
    assert called == []


@pytest.mark.asyncio
async def test_refresh_all_get_allowed_when_authenticated_and_unlocked():
    called = []
    token = main.session_store.create()
    request = _make_request(
        "GET",
        "/api/devices/refresh-all",
        headers={"Authorization": f"Bearer {token}"},
    )

    try:
        with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
            response = await main.auth_guard(request, _call_next_ok(called))
    finally:
        main.session_store.revoke(token)

    assert response == "ok"
    assert called == ["GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path",
    [
        ("PUT", "/api/devices/9"),
    ],
)
async def test_device_update_including_mute_is_auth_guarded(method, path):
    """Muting/unmuting goes through PUT /api/devices/{id} and must stay a
    mutating, authenticated action (blocked in read-only mode)."""
    called = []
    token = main.session_store.create()
    try:
        request = _make_request(method, path, headers={"Authorization": f"Bearer {token}"})
        with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=True)):
            response = await main.auth_guard(request, _call_next_ok(called))
        assert response.status_code == 403
        assert called == []

        request = _make_request(method, path)
        with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
            response = await main.auth_guard(request, _call_next_ok(called))
        assert response.status_code == 401
        assert called == []

        request = _make_request(method, path, headers={"Authorization": f"Bearer {token}"})
        with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
            response = await main.auth_guard(request, _call_next_ok(called))
        assert response == "ok"
        assert called == [method]
    finally:
        main.session_store.revoke(token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/devices/wlc/aps",
        "/api/devices/wlc/import",
        "/api/devices/9/clients/refresh",
        "/api/devices/9/lldp/refresh",
        "/api/devices/refresh-all",
    ],
)
async def test_wlc_endpoints_blocked_in_readonly_and_require_auth_when_unlocked(path):
    called = []
    token = main.session_store.create()
    try:
        request = _make_request("POST", path, headers={"Authorization": f"Bearer {token}"})
        with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=True)):
            response = await main.auth_guard(request, _call_next_ok(called))
        assert response.status_code == 403
        assert called == []

        request = _make_request("POST", path)
        with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
            response = await main.auth_guard(request, _call_next_ok(called))
        assert response.status_code == 401
        assert called == []

        request = _make_request("POST", path, headers={"Authorization": f"Bearer {token}"})
        with patch.object(main, "get_readonly_from_db", new=AsyncMock(return_value=False)):
            response = await main.auth_guard(request, _call_next_ok(called))
        assert response == "ok"
        assert called == ["POST"]
    finally:
        main.session_store.revoke(token)


def test_public_get_path_helper():
    assert main._is_public_get_path("/api/devices/1/stats") is True
    assert main._is_public_get_path("/api/devices/123456/stats") is True
    assert main._is_public_get_path("/api/devices/1/stats/") is False
    assert main._is_public_get_path("/api/devices/abc/stats") is False
    assert main._is_public_get_path("/api/devices") is True
    assert main._is_public_get_path("/api/devices/paginated") is True
    assert main._is_public_get_path("/api/devices/42") is False
    assert main._is_public_get_path("/api/devices/42/extra") is False
    assert main._is_public_get_path("/api/devices/refresh-all") is False
    assert main._is_public_get_path("/api/search") is False
    assert main._is_public_get_path("/api/search/extra") is False
