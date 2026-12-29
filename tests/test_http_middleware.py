"""Tests for static path auth bypass and cache header middleware in main.py."""
import pytest
from starlette.requests import Request
from starlette.responses import Response

import main


def _make_request(method, path):
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_js_and_css_revalidate_instead_of_no_store():
    for path, media in [
        ("/static/app.js", "application/javascript"),
        ("/wall.css", "text/css"),
    ]:
        async def call_next(request, media=media):
            return Response(content=b"x", media_type=media)

        response = await main.add_no_cache_headers(_make_request("GET", path), call_next)
        assert response.headers["cache-control"] == "no-cache"
        assert "pragma" not in response.headers


@pytest.mark.asyncio
async def test_html_and_api_responses_stay_no_store():
    for path, media in [
        ("/dashboard", "text/html; charset=utf-8"),
        ("/wall", "text/html"),
        ("/api/devices", "application/json"),
    ]:
        async def call_next(request, media=media):
            return Response(content=b"x", media_type=media)

        response = await main.add_no_cache_headers(_make_request("GET", path), call_next)
        assert response.headers["cache-control"].startswith("no-store")
        assert response.headers["pragma"] == "no-cache"
