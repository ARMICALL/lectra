"""Local 127.0.0.1 SSRF-enforcing HTTP/CONNECT egress proxy for yt-dlp & direct fetches."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import logging
import socket
from typing import Self
from urllib.parse import urlparse

from lectra.security.url_policy import (
    ALLOWED_PORTS,
    is_hostname_blocked,
    is_ip_global_safe,
    redact_url_for_log,
    sanitize_log_detail,
    should_use_outbound_proxy,
)

logger = logging.getLogger(__name__)


class _EgressBlockedError(PermissionError):
    """PermissionError carrying sanitized host/IP/reason for proxy rejection logging."""

    def __init__(self, reason: str, *, host: str = "-", resolved_ip: str = "-") -> None:
        super().__init__(reason)
        self.reason = reason
        self.host = host
        self.resolved_ip = resolved_ip


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
        pass
    finally:
        with contextlib.suppress(OSError):
            writer.close()


def _split_host_port(target: str, default_port: int) -> tuple[str, int]:
    t = target.strip()
    if t.startswith("["):
        end = t.find("]")
        if end == -1:
            raise ValueError("Invalid IPv6 host")
        host = t[1:end]
        rest = t[end + 1 :]
        port = int(rest[1:]) if rest.startswith(":") else default_port
        return host, port
    if ":" in t:
        host, port_str = t.rsplit(":", 1)
        return host, int(port_str)
    return t, default_port


class EgressGuardProxy:
    """Loopback-only HTTP/HTTPS forward proxy that enforces SSRF checks on every hop."""

    def __init__(
        self,
        *,
        allowed_ports: frozenset[int] = ALLOWED_PORTS,
        outbound_proxy_url: str = "",
        outbound_proxy_domains: tuple[str, ...] = (),
        allow_vpn_fake_ip: bool = False,
        connect_timeout_sec: float = 15.0,
    ) -> None:
        self.allowed_ports = allowed_ports
        self.outbound_proxy_url = outbound_proxy_url.strip()
        self.outbound_proxy_domains = outbound_proxy_domains
        self.allow_vpn_fake_ip = allow_vpn_fake_ip
        self.connect_timeout_sec = connect_timeout_sec
        self.host = "127.0.0.1"
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self.host, 0)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def _send_error(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        *,
        include_body: bool = True,
    ) -> None:
        msg = f"Blocked by Lectra egress policy: {reason}\n".encode()
        headers = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(msg)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(headers + (msg if include_body else b""))
        await writer.drain()

    async def _resolve_and_verify_ip(self, host: str, port: int) -> str:
        """Resolves host once and returns a single verified public IP (pins against DNS rebinding)."""
        if is_hostname_blocked(host):
            raise _EgressBlockedError("blocked hostname or IP literal", host=host)
        try:
            ip = ipaddress.ip_address(host.strip("[]"))
            if not is_ip_global_safe(str(ip)):
                raise _EgressBlockedError("non-global IP literal", host=host, resolved_ip=str(ip))
            return str(ip)
        except ValueError:
            pass

        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            raise _EgressBlockedError("DNS resolution returned no addresses", host=host)
        ips = [info[4][0] for info in infos]
        for addr in ips:
            if not is_ip_global_safe(addr, allow_vpn_fake_ip=self.allow_vpn_fake_ip):
                raise _EgressBlockedError(
                    "resolved address is not globally routable",
                    host=host,
                    resolved_ip=addr,
                )
        return ips[0]

    async def _open_upstream(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bool]:
        """Returns (reader, writer, via_upstream_http_proxy)."""
        # Always enforce hostname & literal-IP SSRF checks even when split proxy is enabled.
        if is_hostname_blocked(host):
            raise _EgressBlockedError("blocked hostname or IP literal", host=host)

        use_upstream = bool(self.outbound_proxy_url) and should_use_outbound_proxy(
            host, self.outbound_proxy_domains
        )
        if use_upstream:
            up = urlparse(self.outbound_proxy_url)
            if up.scheme not in {"http", "https"} or not up.hostname:
                raise _EgressBlockedError(
                    "only HTTP/HTTPS outbound_proxy_url supported by guard",
                    host=host,
                )
            up_port = up.port or (443 if up.scheme == "https" else 80)
            r, w = await asyncio.wait_for(
                asyncio.open_connection(up.hostname, up_port),
                timeout=self.connect_timeout_sec,
            )
            return r, w, True

        pinned_ip = await self._resolve_and_verify_ip(host, port)
        r, w = await asyncio.wait_for(
            asyncio.open_connection(pinned_ip, port),
            timeout=self.connect_timeout_sec,
        )
        return r, w, False

    def _upstream_proxy_auth_header(self) -> bytes:
        up = urlparse(self.outbound_proxy_url)
        if up.username is None:
            return b""
        creds = f"{up.username}:{up.password or ''}".encode()
        return b"Proxy-Authorization: Basic " + base64.b64encode(creds) + b"\r\n"

    async def _handle_client(
        self, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter
    ) -> None:
        method = ""
        try:
            req_line = await asyncio.wait_for(client_r.readline(), timeout=10.0)
            if not req_line:
                return
            parts = req_line.decode("latin-1").strip().split(" ")
            if len(parts) < 3:
                await self._send_error(client_w, 400, "Bad Request")
                return
            method, target, version = parts[0].upper(), parts[1], parts[2]
            include_body = method != "HEAD"

            headers: list[bytes] = []
            while True:
                hline = await asyncio.wait_for(client_r.readline(), timeout=10.0)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                if len(headers) > 128:
                    await self._send_error(client_w, 400, "Too Many Headers", include_body=include_body)
                    return
                headers.append(hline)

            if method == "CONNECT":
                await self._handle_connect(target, client_r, client_w)
            else:
                await self._handle_http(method, target, version, headers, client_r, client_w)
        except _EgressBlockedError as exc:
            logger.warning(
                "EgressGuardProxy rejected request (403): host=%s ip=%s reason=%s",
                sanitize_log_detail(exc.host, max_len=128),
                sanitize_log_detail(exc.resolved_ip, max_len=64),
                sanitize_log_detail(exc.reason, max_len=200),
            )
            await self._send_error(client_w, 403, "Forbidden", include_body=method != "HEAD")
        except PermissionError as exc:
            logger.warning(
                "EgressGuardProxy rejected request (403): host=- ip=- reason=%s",
                sanitize_log_detail(str(exc), max_len=200),
            )
            await self._send_error(client_w, 403, "Forbidden", include_body=method != "HEAD")
        except (ValueError, UnicodeDecodeError):
            await self._send_error(client_w, 400, "Bad Request", include_body=method != "HEAD")
        except (TimeoutError, OSError):
            with contextlib.suppress(OSError):
                await self._send_error(client_w, 502, "Bad Gateway", include_body=method != "HEAD")
        finally:
            with contextlib.suppress(OSError):
                client_w.close()
                await client_w.wait_closed()

    async def _handle_connect(
        self, target: str, client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter
    ) -> None:
        host, port = _split_host_port(target, 443)
        if port not in self.allowed_ports:
            raise _EgressBlockedError(f"disallowed port {port}", host=host)
        up_r, up_w, via_proxy = await self._open_upstream(host, port)
        try:
            if via_proxy:
                req = (
                    f"CONNECT {host}:{port} HTTP/1.1\r\n"
                    f"Host: {host}:{port}\r\n"
                ).encode("latin-1") + self._upstream_proxy_auth_header() + b"\r\n"
                up_w.write(req)
                await up_w.drain()
                resp_line = await asyncio.wait_for(up_r.readline(), timeout=self.connect_timeout_sec)
                while True:
                    hl = await asyncio.wait_for(up_r.readline(), timeout=10.0)
                    if not hl or hl in (b"\r\n", b"\n"):
                        break
                if b" 200" not in resp_line:
                    await self._send_error(client_w, 502, "Upstream Proxy Rejected")
                    return

            client_w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_w.drain()
            await asyncio.gather(_relay(client_r, up_w), _relay(up_r, client_w))
        finally:
            with contextlib.suppress(OSError):
                up_w.close()

    async def _handle_http(
        self,
        method: str,
        target: str,
        version: str,
        headers: list[bytes],
        client_r: asyncio.StreamReader,
        client_w: asyncio.StreamWriter,
    ) -> None:
        parsed = urlparse(target)
        if parsed.scheme.lower() != "http" or not parsed.hostname:
            raise _EgressBlockedError(
                "only absolute http URLs allowed in forward mode",
                host=redact_url_for_log(target),
            )
        if parsed.username is not None or parsed.password is not None:
            raise _EgressBlockedError("userinfo forbidden", host=parsed.hostname)
        host = parsed.hostname
        port = parsed.port or 80
        if port not in self.allowed_ports:
            raise _EgressBlockedError(f"disallowed port {port}", host=host)

        up_r, up_w, via_proxy = await self._open_upstream(host, port)
        try:
            if via_proxy:
                req_target = target
            else:
                req_target = parsed.path or "/"
                if parsed.query:
                    req_target += "?" + parsed.query

            out_headers = [
                h
                for h in headers
                if not h.lower().startswith((b"proxy-", b"connection:"))
            ]
            if via_proxy:
                auth = self._upstream_proxy_auth_header()
                if auth:
                    out_headers.append(auth)
            out_headers.append(b"Connection: close\r\n")

            up_w.write(f"{method} {req_target} {version}\r\n".encode("latin-1"))
            for h in out_headers:
                up_w.write(h)
            up_w.write(b"\r\n")
            await up_w.drain()
            await asyncio.gather(_relay(client_r, up_w), _relay(up_r, client_w))
        finally:
            with contextlib.suppress(OSError):
                up_w.close()
