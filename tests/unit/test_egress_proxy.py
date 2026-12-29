import aiohttp
import aiohttp.web
import pytest

from lectra.security.egress_proxy import EgressGuardProxy


async def _start_local_dummy_server() -> tuple[aiohttp.web.AppRunner, int]:
    state: dict[str, int] = {"port": 0}

    async def secret(request: aiohttp.web.Request) -> aiohttp.web.Response:
        return aiohttp.web.Response(text="SECRET_METADATA")

    async def redirect_to_loopback(request: aiohttp.web.Request) -> aiohttp.web.Response:
        raise aiohttp.web.HTTPFound(f"http://127.0.0.1:{state['port']}/secret")

    app = aiohttp.web.Application()
    app.router.add_get("/secret", secret)
    app.router.add_get("/redir", redirect_to_loopback)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    state["port"] = port
    return runner, port


@pytest.mark.asyncio
async def test_proxy_blocks_loopback_http_get():
    runner, target_port = await _start_local_dummy_server()
    try:
        async with (
            EgressGuardProxy() as proxy,
            aiohttp.ClientSession() as session,
            session.get(
                f"http://127.0.0.1:{target_port}/secret",
                proxy=proxy.url,
            ) as resp,
        ):
            assert resp.status == 403
            body = await resp.text()
            assert "SECRET_METADATA" not in body
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_proxy_blocks_decimal_and_mapped_ipv6_loopback():
    runner, target_port = await _start_local_dummy_server()
    try:
        async with EgressGuardProxy() as proxy, aiohttp.ClientSession() as session:
            for target in [
                f"http://2130706433:{target_port}/secret",
                f"http://0x7f000001:{target_port}/secret",
                "http://169.254.169.254/latest/meta-data/",
                f"http://[::1]:{target_port}/secret",
                f"http://[::ffff:127.0.0.1]:{target_port}/secret",
            ]:
                async with session.get(target, proxy=proxy.url) as resp:
                    assert resp.status == 403, f"expected 403 for {target}, got {resp.status}"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_proxy_blocks_connect_tunnel_to_private_targets():
    async with EgressGuardProxy() as proxy:
        reader, writer = await asyncio_open(proxy.host, proxy.port)
        writer.write(b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n")
        await writer.drain()
        line = await reader.readline()
        writer.close()
        await writer.wait_closed()
        assert b"403" in line


@pytest.mark.asyncio
async def test_proxy_blocks_internal_target_even_when_upstream_proxy_set():
    async with EgressGuardProxy(
        outbound_proxy_url="http://127.0.0.1:9",
        outbound_proxy_domains=("youtube.com",),
    ) as proxy, aiohttp.ClientSession() as session, session.get(
        "http://169.254.169.254/latest/meta-data/",
        proxy=proxy.url,
    ) as resp:
        assert resp.status == 403


@pytest.mark.asyncio
async def test_proxy_blocks_fake_ip_by_default_and_logs_warning(monkeypatch, caplog):
    import asyncio
    import logging
    import socket

    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host, port, type=0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.170.163", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:2::1a2:c294:aaa3", port, 0, 0)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)

    with caplog.at_level(logging.WARNING, logger="lectra.security.egress_proxy"):
        async with (
            EgressGuardProxy() as proxy,
            aiohttp.ClientSession() as session,
            session.get("http://www.aparat.com/api/fa/v1/video", proxy=proxy.url) as resp,
        ):
            assert resp.status == 403

    warn_text = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert "host=www.aparat.com" in warn_text
    assert "ip=198.18.170.163" in warn_text
    assert "not globally routable" in warn_text


@pytest.mark.asyncio
async def test_proxy_fake_ip_opt_in_allows_fake_ranges_only(monkeypatch):
    import asyncio
    import socket

    loop = asyncio.get_running_loop()
    resolved_map: dict[str, list[tuple]] = {
        "fake-v4.aparat.com": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.170.163", 443))],
        "fake-v6.aparat.com": [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:2::1a2:c294:aaa3", 443, 0, 0))],
        "bad-loop.example.com": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
        "bad-meta.example.com": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
        "bad-rfc1918.example.com": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))],
        "bad-v6-loop.example.com": [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))],
        "bad-v6-ll.example.com": [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1", 443, 0, 0))],
    }

    async def fake_getaddrinfo(host, port, type=0):
        return resolved_map[host]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)

    default_proxy = EgressGuardProxy(allow_vpn_fake_ip=False)
    for host in ("fake-v4.aparat.com", "fake-v6.aparat.com"):
        with pytest.raises(PermissionError):
            await default_proxy._resolve_and_verify_ip(host, 443)

    opt_in_proxy = EgressGuardProxy(allow_vpn_fake_ip=True)
    assert await opt_in_proxy._resolve_and_verify_ip("fake-v4.aparat.com", 443) == "198.18.170.163"
    assert await opt_in_proxy._resolve_and_verify_ip("fake-v6.aparat.com", 443) == "2001:2::1a2:c294:aaa3"

    for bad_host in (
        "bad-loop.example.com",
        "bad-meta.example.com",
        "bad-rfc1918.example.com",
        "bad-v6-loop.example.com",
        "bad-v6-ll.example.com",
    ):
        with pytest.raises(PermissionError):
            await opt_in_proxy._resolve_and_verify_ip(bad_host, 443)


@pytest.mark.asyncio
async def test_proxy_forwards_plain_http_head_and_get_with_nonzero_content_length():
    webm_bytes = b"\x1a\x45\xdf\xa3\x95\xbf\x84\x70\x49\x5f\x2d\x42\x82\x84\x77\x65" + b"\x00" * 64

    async def handle_webm(request: aiohttp.web.Request) -> aiohttp.web.Response:
        if request.method == "HEAD":
            return aiohttp.web.Response(
                status=200,
                headers={"Content-Type": "video/webm", "Content-Length": "33268832"},
            )
        return aiohttp.web.Response(
            status=200,
            body=webm_bytes,
            headers={"Content-Type": "video/webm"},
        )

    app = aiohttp.web.Application()
    app.router.add_route("*", "/presentation/abc/video/webcams.webm", handle_webm)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    proxy = EgressGuardProxy(allowed_ports=frozenset({80, 443, port}))

    async def fake_resolve(_host: str, _p: int) -> str:
        return "127.0.0.1"

    proxy._resolve_and_verify_ip = fake_resolve  # type: ignore[method-assign]
    await proxy.start()
    try:
        url = f"http://bbb.example.ir:{port}/presentation/abc/video/webcams.webm"
        async with aiohttp.ClientSession(trust_env=False) as session:
            async with session.request("HEAD", url, proxy=proxy.url, allow_redirects=False) as resp:
                assert resp.status == 200
                assert resp.headers.get("Content-Type") == "video/webm"
                assert resp.headers.get("Content-Length") == "33268832"
                assert await resp.read() == b""
            async with session.request("GET", url, proxy=proxy.url, allow_redirects=False) as resp:
                assert resp.status == 200
                assert await resp.read() == webm_bytes
    finally:
        await proxy.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_proxy_blocked_head_returns_403_with_empty_body():
    runner, target_port = await _start_local_dummy_server()
    try:
        async with (
            EgressGuardProxy() as proxy,
            aiohttp.ClientSession(trust_env=False) as session,
            session.request(
                "HEAD",
                f"http://127.0.0.1:{target_port}/secret",
                proxy=proxy.url,
                allow_redirects=False,
            ) as resp,
        ):
            assert resp.status == 403
            assert await resp.read() == b""
    finally:
        await runner.cleanup()


async def asyncio_open(host: str, port: int):
    import asyncio

    return await asyncio.open_connection(host, port)
