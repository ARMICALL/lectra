"""Unit tests for Render-compatible optional aiohttp health server."""

from __future__ import annotations

import aiohttp
import pytest

from lectra.__main__ import parse_health_port, start_health_server


def test_parse_health_port():
    assert parse_health_port(None) is None
    assert parse_health_port("") is None
    assert parse_health_port("   ") is None
    assert parse_health_port("10000") == 10000
    assert parse_health_port(" 8080 ") == 8080
    assert parse_health_port("0") is None
    assert parse_health_port("70000") is None
    assert parse_health_port("abc") is None


@pytest.mark.asyncio
async def test_health_server_responds_200_and_cleans_up():
    runner = await start_health_server(0, host="127.0.0.1")
    try:
        site = next(iter(runner.sites))
        port = site._server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession() as session:
            for path in ("/health", "/"):
                async with session.get(f"http://127.0.0.1:{port}{path}") as resp:
                    assert resp.status == 200
                    assert await resp.json() == {"status": "ok"}
    finally:
        await runner.cleanup()

    # Confirm socket is closed after graceful cleanup
    with pytest.raises(aiohttp.ClientConnectorError):
        async with aiohttp.ClientSession() as session, session.get(
            f"http://127.0.0.1:{port}/health"
        ):
            pass
