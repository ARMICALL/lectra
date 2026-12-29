from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from lectra.ingestion.bbb_resolver import (
    BBBPlaybackResolver,
    BBBRecordingRef,
    extract_bbb_ref,
    parse_bbb_metadata_xml,
)
from lectra.ingestion.models import IngestionError, ResolvedMedia
from lectra.ingestion.ytdlp_resolver import YtDlpResolver

_VALID_WEBM = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01" + b"\x00" * 64
_VALID_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
_SAMPLE_MEETING_ID = "183f0bf3a0982a127bdb8161e0c44eb696b3e75c-1700000000000"


def _sample_metadata_xml(
    *,
    meeting_name: str = "ساختمان داده جلسه ۵",
    duration_ms: str = "5400000",
    published: str = "true",
    use_start_end: bool = False,
) -> bytes:
    if use_start_end:
        timing = "<start_time>1700000000000</start_time><end_time>1700003600000</end_time>"
    else:
        timing = f"<playback><duration>{duration_ms}</duration></playback>"
    return (
        f"<?xml version='1.0' encoding='UTF-8'?>"
        f"<recording>"
        f"<id>{_SAMPLE_MEETING_ID}</id>"
        f"<published>{published}</published>"
        f"{timing}"
        f"<meta><meetingName>{meeting_name}</meetingName></meta>"
        f"</recording>"
    ).encode()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}",
            BBBRecordingRef(
                origin="http://vclb3.iaun.ac.ir",
                version="2.3",
                meeting_id=_SAMPLE_MEETING_ID,
                source_domain="vclb3.iaun.ac.ir",
            ),
        ),
        (
            f"https://bbb.uni.ac.ir:8443/playback/presentation/2.0/{_SAMPLE_MEETING_ID}/?meetingId=abc",
            BBBRecordingRef(
                origin="https://bbb.uni.ac.ir:8443",
                version="2.0",
                meeting_id=_SAMPLE_MEETING_ID,
                source_domain="bbb.uni.ac.ir",
            ),
        ),
        (
            f"https://bbb.uni.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}?t=12",
            BBBRecordingRef(
                origin="https://bbb.uni.ac.ir",
                version="2.3",
                meeting_id=_SAMPLE_MEETING_ID,
                source_domain="bbb.uni.ac.ir",
            ),
        ),
        ("https://bbb.uni.ac.ir/playback/presentation/2.3/..bad..", None),
        ("https://bbb.uni.ac.ir/playback/presentation/2.3/ab", None),
        ("https://www.aparat.com/v/mwdbgox", None),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", None),
        (f"file:///playback/presentation/2.3/{_SAMPLE_MEETING_ID}", None),
    ],
)
def test_extract_bbb_ref(url: str, expected: BBBRecordingRef | None):
    assert extract_bbb_ref(url) == expected


def test_parse_bbb_metadata_xml_extracts_title_and_duration():
    meta = parse_bbb_metadata_xml(_SAMPLE_MEETING_ID, _sample_metadata_xml(), max_duration_sec=9000)
    assert meta.meeting_id == _SAMPLE_MEETING_ID
    assert meta.title == "ساختمان داده جلسه ۵"
    assert meta.duration_sec == 5400.0


def test_parse_bbb_metadata_xml_fallbacks_and_limits():
    xml_fallback = (
        b"<recording>"
        b"<start_time>1700000000000</start_time>"
        b"<end_time>1700003600000</end_time>"
        b"<meta><bbb-recording-name>Physics 101</bbb-recording-name></meta>"
        b"</recording>"
    )
    meta = parse_bbb_metadata_xml(_SAMPLE_MEETING_ID, xml_fallback, max_duration_sec=9000)
    assert meta.title == "Physics 101"
    assert meta.duration_sec == 3600.0

    with pytest.raises(IngestionError) as exc:
        parse_bbb_metadata_xml(
            _SAMPLE_MEETING_ID,
            _sample_metadata_xml(duration_ms="9001000"),
            max_duration_sec=9000,
        )
    assert exc.value.code == "TOO_LONG"

    with pytest.raises(IngestionError) as exc:
        parse_bbb_metadata_xml(
            _SAMPLE_MEETING_ID,
            _sample_metadata_xml(published="false"),
            max_duration_sec=9000,
        )
    assert exc.value.code == "FETCH_FAILED"

    xxe = b"<!DOCTYPE foo [<!ENTITY xxe SYSTEM 'file:///etc/passwd'>]><recording/>"
    with pytest.raises(IngestionError) as exc:
        parse_bbb_metadata_xml(_SAMPLE_MEETING_ID, xxe, max_duration_sec=9000)
    assert exc.value.code == "FETCH_FAILED"

    with pytest.raises(IngestionError) as exc:
        parse_bbb_metadata_xml(_SAMPLE_MEETING_ID, b"<broken", max_duration_sec=9000)
    assert exc.value.code == "FETCH_FAILED"


class _FakeContent:
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def iter_chunked(self, _n: int):
        for ch in self._chunks:
            yield ch


class _FakeResponse:
    def __init__(self, status: int, *, headers=None, chunks=None):
        self.status = status
        self.headers = headers or {}
        self.content = _FakeContent(chunks or [])
        self.released = False

    def release(self):
        self.released = True


@pytest.mark.asyncio
async def test_bbb_resolver_prefers_webcams_webm_and_fails_over_to_mp4(tmp_path: Path, monkeypatch):
    resolver = BBBPlaybackResolver(max_duration_sec=9000, max_filesize_mb=200)
    ref = extract_bbb_ref(f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}")
    assert ref is not None
    calls: list[tuple[str, str]] = []

    async def fake_request(self, _session, url: str, proxy_url: str, *, method: str = "GET"):
        assert proxy_url.startswith("http://127.0.0.1:")
        calls.append((method, url))
        if url.endswith("/metadata.xml"):
            return _FakeResponse(200, chunks=[_sample_metadata_xml()]), url
        if url.endswith("/video/webcams.webm"):
            return _FakeResponse(404), url
        if url.endswith("/video/webcams.mp4"):
            if method == "HEAD":
                return _FakeResponse(200, headers={"Content-Type": "video/mp4", "Content-Length": str(len(_VALID_MP4))}), url
            return _FakeResponse(200, headers={"Content-Type": "video/mp4"}, chunks=[_VALID_MP4]), url
        return _FakeResponse(404), url

    monkeypatch.setattr(BBBPlaybackResolver, "_request_with_safe_redirects", fake_request)

    media = await resolver.resolve_and_download(
        f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}",
        ref,
        tmp_path,
    )
    assert media.source_domain == "vclb3.iaun.ac.ir"
    assert media.title == "ساختمان داده جلسه ۵"
    assert media.duration_sec == 5400.0
    assert media.local_path.suffix == ".mp4"
    assert media.local_path.read_bytes() == _VALID_MP4
    assert any(m == "HEAD" and u.endswith("webcams.webm") for m, u in calls)
    assert any(m == "GET" and u.endswith("webcams.mp4") for m, u in calls)
    assert not any("deskshare" in u for _, u in calls)


@pytest.mark.asyncio
async def test_bbb_resolver_falls_back_to_deskshare_when_webcams_missing(tmp_path: Path, monkeypatch):
    resolver = BBBPlaybackResolver(max_duration_sec=9000, max_filesize_mb=200)
    ref = extract_bbb_ref(f"https://bbb.uni.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}")
    assert ref is not None

    async def fake_request(self, _session, url: str, _proxy_url: str, *, method: str = "GET"):
        if url.endswith("/metadata.xml"):
            return _FakeResponse(200, chunks=[_sample_metadata_xml()]), url
        if "video/webcams" in url:
            return _FakeResponse(404), url
        if url.endswith("/deskshare/deskshare.webm"):
            if method == "HEAD":
                return _FakeResponse(405), url  # Exercise skip_probe -> GET
            return _FakeResponse(200, headers={"Content-Type": "video/webm"}, chunks=[_VALID_WEBM]), url
        return _FakeResponse(404), url

    monkeypatch.setattr(BBBPlaybackResolver, "_request_with_safe_redirects", fake_request)

    media = await resolver.resolve_and_download(
        f"https://bbb.uni.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}",
        ref,
        tmp_path,
    )
    assert media.local_path.suffix == ".webm"
    assert media.local_path.read_bytes() == _VALID_WEBM


@pytest.mark.asyncio
async def test_bbb_resolver_auth_error_and_size_caps(tmp_path: Path, monkeypatch):
    resolver = BBBPlaybackResolver(max_duration_sec=9000, max_filesize_mb=1)
    ref = extract_bbb_ref(f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}")
    assert ref is not None

    async def fake_auth_meta(self, _session, url: str, _proxy_url: str, *, method: str = "GET"):
        return _FakeResponse(403), url

    monkeypatch.setattr(BBBPlaybackResolver, "_request_with_safe_redirects", fake_auth_meta)
    with pytest.raises(IngestionError) as exc:
        await resolver.resolve_and_download(
            f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}",
            ref,
            tmp_path,
        )
    assert exc.value.code == "LMS_AUTH_REQUIRED"

    async def fake_oversized_stream(self, _session, url: str, _proxy_url: str, *, method: str = "GET"):
        if url.endswith("/metadata.xml"):
            return _FakeResponse(200, chunks=[_sample_metadata_xml()]), url
        if url.endswith("/video/webcams.webm"):
            if method == "HEAD":
                return _FakeResponse(200, headers={"Content-Type": "video/webm"}), url
            return (
                _FakeResponse(
                    200,
                    headers={"Content-Type": "video/webm"},
                    chunks=[_VALID_WEBM, b"\x00" * (1024 * 1024 + 10)],
                ),
                url,
            )
        return _FakeResponse(404), url

    monkeypatch.setattr(BBBPlaybackResolver, "_request_with_safe_redirects", fake_oversized_stream)
    with pytest.raises(IngestionError) as exc:
        await resolver.resolve_and_download(
            f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}",
            ref,
            tmp_path,
        )
    assert exc.value.code == "TOO_LARGE_URL"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_bbb_resolver_blocks_ssrf_redirect():
    resolver = BBBPlaybackResolver()

    class _RedirectSession:
        async def request(self, method: str, url: str, proxy: str, allow_redirects: bool):
            assert allow_redirects is False
            return _FakeResponse(302, headers={"Location": "http://127.0.0.1:8080/internal.webm"})

    with pytest.raises(IngestionError) as exc:
        await resolver._request_with_safe_redirects(
            _RedirectSession(),  # type: ignore[arg-type]
            f"http://vclb3.iaun.ac.ir/presentation/{_SAMPLE_MEETING_ID}/metadata.xml",
            "http://127.0.0.1:9999",
        )
    assert exc.value.code == "SSRF_BLOCKED"


@pytest.mark.asyncio
async def test_ytdlp_resolver_dispatches_bbb_urls(tmp_path: Path):
    resolver = YtDlpResolver()
    expected = ResolvedMedia(
        local_path=tmp_path / "source.webm",
        title="BBB Lecture",
        duration_sec=120.0,
        source_domain="vclb3.iaun.ac.ir",
        is_public_url=True,
    )
    resolver._bbb.resolve_and_download = AsyncMock(return_value=expected)  # type: ignore[method-assign]
    resolver._run = AsyncMock()  # type: ignore[method-assign]

    url = f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}"
    res = await resolver.resolve_and_download(url, tmp_path)
    assert res is expected
    resolver._bbb.resolve_and_download.assert_awaited_once()
    resolver._run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    ["text/html", "video/webm", "audio/webm", "application/octet-stream", None],
)
async def test_bbb_resolver_plain_http_webm_via_proxy(
    tmp_path: Path, monkeypatch, content_type: str | None
):
    import aiohttp.web

    from lectra.ingestion import bbb_resolver as bbb_mod
    from lectra.security import egress_proxy as proxy_mod

    meta_xml = _sample_metadata_xml()
    real_webm = b"\x1a\x45\xdf\xa3\x95\xbf\x84\x70\x49\x5f\x2d\x42\x82\x84\x77\x65" + b"\x00" * 64

    async def handle_meta(_req: aiohttp.web.Request) -> aiohttp.web.Response:
        return aiohttp.web.Response(status=200, body=meta_xml, content_type="application/xml")

    async def handle_webm(req: aiohttp.web.Request) -> aiohttp.web.Response:
        headers: dict[str, str] = {}
        if content_type is not None:
            headers["Content-Type"] = content_type
        if req.method == "HEAD":
            headers["Content-Length"] = str(len(real_webm))
            return aiohttp.web.Response(status=200, headers=headers)
        return aiohttp.web.Response(status=200, body=real_webm, headers=headers)

    app = aiohttp.web.Application()
    app.router.add_get(f"/presentation/{_SAMPLE_MEETING_ID}/metadata.xml", handle_meta)
    app.router.add_route("*", f"/presentation/{_SAMPLE_MEETING_ID}/video/webcams.webm", handle_webm)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    orig_init = proxy_mod.EgressGuardProxy.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["allowed_ports"] = frozenset({80, 443, port})
        orig_init(self, *args, **kwargs)

    async def fake_resolve(_self, _host: str, _p: int) -> str:
        return "127.0.0.1"

    monkeypatch.setattr(proxy_mod.EgressGuardProxy, "__init__", patched_init)
    monkeypatch.setattr(proxy_mod.EgressGuardProxy, "_resolve_and_verify_ip", fake_resolve)
    orig_validate = bbb_mod.validate_and_parse_url
    monkeypatch.setattr(
        bbb_mod,
        "validate_and_parse_url",
        lambda u, allowed_ports=frozenset({80, 443}): orig_validate(u, frozenset({80, 443, port})),
    )

    try:
        page_url = f"http://vclb3.example.ir:{port}/playback/presentation/2.3/{_SAMPLE_MEETING_ID}"
        ref = extract_bbb_ref(page_url)
        assert ref is not None
        resolver = BBBPlaybackResolver(max_duration_sec=9000, max_filesize_mb=200)
        media = await resolver.resolve_and_download(page_url, ref, tmp_path)
        assert media.local_path.suffix == ".webm"
        assert media.local_path.read_bytes() == real_webm
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_bbb_resolver_logs_rejected_candidates_and_blocks_real_html(
    tmp_path: Path, monkeypatch, caplog
):
    import logging

    resolver = BBBPlaybackResolver(max_duration_sec=9000, max_filesize_mb=200)
    ref = extract_bbb_ref(f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}")
    assert ref is not None

    async def fake_request(self, _session, url: str, _proxy_url: str, *, method: str = "GET"):
        if url.endswith("/metadata.xml"):
            return _FakeResponse(200, chunks=[_sample_metadata_xml()]), url
        if url.endswith("/video/webcams.webm"):
            if method == "HEAD":
                return (
                    _FakeResponse(200, headers={"Content-Type": "text/html", "Content-Length": "512"}),
                    url,
                )
            return (
                _FakeResponse(
                    200,
                    headers={"Content-Type": "text/html", "Content-Length": "512"},
                    chunks=[b"<!DOCTYPE html><html><body>Login</body></html>"],
                ),
                url,
            )
        return (
            _FakeResponse(404, headers={"Content-Type": "text/plain", "Content-Length": "9"}),
            url,
        )

    monkeypatch.setattr(BBBPlaybackResolver, "_request_with_safe_redirects", fake_request)
    with (
        caplog.at_level(logging.WARNING, logger="lectra.ingestion.bbb_resolver"),
        pytest.raises(IngestionError) as exc,
    ):
        await resolver.resolve_and_download(
            f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}",
            ref,
            tmp_path,
        )
    assert exc.value.code == "FETCH_FAILED"
    assert list(tmp_path.iterdir()) == []
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "candidate=video/webcams.webm" in log_text
    assert "content_type='text/html'" in log_text
    assert "content_length=512" in log_text
    assert "candidate=video/webcams.mp4 status=404" in log_text


@pytest.mark.asyncio
async def test_bbb_resolver_head_oversized_raises_too_large_immediately(tmp_path: Path, monkeypatch):
    resolver = BBBPlaybackResolver(max_duration_sec=9000, max_filesize_mb=10)
    ref = extract_bbb_ref(f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}")
    assert ref is not None
    calls: list[str] = []

    async def fake_request(self, _session, url: str, _proxy_url: str, *, method: str = "GET"):
        calls.append(f"{method} {url}")
        if url.endswith("/metadata.xml"):
            return _FakeResponse(200, chunks=[_sample_metadata_xml()]), url
        return (
            _FakeResponse(
                200,
                headers={"Content-Type": "video/webm", "Content-Length": str(50 * 1024 * 1024)},
            ),
            url,
        )

    monkeypatch.setattr(BBBPlaybackResolver, "_request_with_safe_redirects", fake_request)
    with pytest.raises(IngestionError) as exc:
        await resolver.resolve_and_download(
            f"http://vclb3.iaun.ac.ir/playback/presentation/2.3/{_SAMPLE_MEETING_ID}",
            ref,
            tmp_path,
        )
    assert exc.value.code == "TOO_LARGE_URL"
    assert not any("webcams.mp4" in c or "deskshare" in c for c in calls)
