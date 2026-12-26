"""Tests for api/stream.py — SSE client tracking, heartbeats, and limits."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from api import stream


@pytest.fixture(autouse=True)
def clean_stream_clients():
    stream._clients.clear()
    yield
    stream._clients.clear()


@pytest.mark.asyncio
async def test_idle_client_heartbeat_keeps_client_registered(monkeypatch):
    """A quiet SSE connection must stay registered across idle cleanup sweeps."""
    monkeypatch.setattr(stream, "_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    q = asyncio.Queue()
    client_id = id(q)
    old_activity = time.monotonic() - (stream._CLIENT_TIMEOUT_SECONDS + 100)
    stream._clients[client_id] = {
        "queue": q,
        "last_activity": old_activity,
        "ip": "127.0.0.1",
    }

    gen = stream._event_generator(client_id, q)
    message = await gen.__anext__()

    assert message == {"comment": "heartbeat"}
    assert client_id in stream._clients
    assert stream._clients[client_id]["last_activity"] > old_activity

    await gen.aclose()
    assert client_id not in stream._clients


@pytest.mark.asyncio
async def test_published_event_delivered_and_updates_activity(monkeypatch):
    monkeypatch.setattr(stream, "_HEARTBEAT_INTERVAL_SECONDS", 5)
    q = asyncio.Queue()
    client_id = id(q)
    old_activity = time.monotonic() - 1000
    stream._clients[client_id] = {
        "queue": q,
        "last_activity": old_activity,
        "ip": "127.0.0.1",
    }

    gen = stream._event_generator(client_id, q)
    await stream.sse_publisher("status_change", {"status": "OFFLINE"})
    message = await gen.__anext__()

    assert message["event"] == "status_change"
    assert json.loads(message["data"]) == {"status": "OFFLINE"}
    assert stream._clients[client_id]["last_activity"] > old_activity

    await gen.aclose()
    assert client_id not in stream._clients


@pytest.mark.asyncio
async def test_cleanup_removes_only_stale_clients():
    now = time.monotonic()
    stream._clients[101] = {
        "queue": asyncio.Queue(),
        "last_activity": now,
        "ip": "127.0.0.1",
    }
    stream._clients[102] = {
        "queue": asyncio.Queue(),
        "last_activity": now - stream._CLIENT_TIMEOUT_SECONDS - 1,
        "ip": "127.0.0.2",
    }

    await stream._cleanup_stale_clients()

    assert 101 in stream._clients
    assert 102 not in stream._clients


@pytest.mark.asyncio
async def test_stream_denies_when_server_full(monkeypatch):
    monkeypatch.setattr(stream, "_MAX_TOTAL_CLIENTS", 0)
    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))

    response = await stream.stream(request)
    chunks = [chunk async for chunk in response.body_iterator]

    assert len(chunks) == 1
    assert chunks[0]["event"] == "connection_denied"
    assert json.loads(chunks[0]["data"])["reason"] == "server_full"
    assert stream._clients == {}


@pytest.mark.asyncio
async def test_stream_denies_when_per_ip_limit_reached(monkeypatch):
    monkeypatch.setattr(stream, "_MAX_PER_IP", 1)
    stream._clients[201] = {
        "queue": asyncio.Queue(),
        "last_activity": time.monotonic(),
        "ip": "10.0.0.5",
    }
    request = SimpleNamespace(client=SimpleNamespace(host="10.0.0.5"))

    response = await stream.stream(request)
    chunks = [chunk async for chunk in response.body_iterator]

    assert len(chunks) == 1
    assert chunks[0]["event"] == "connection_denied"
    payload = json.loads(chunks[0]["data"])
    assert payload["reason"] == "too_many_connections"
    assert payload["limit"] == 1
    assert list(stream._clients) == [201]
