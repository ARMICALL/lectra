from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from lectra.ingestion.aparat_resolver import (
    AparatApiResolver,
    extract_aparat_uid,
    parse_aparat_api_payload,
    parse_aparat_duration,
)
from lectra.ingestion.models import IngestionError, ResolvedMedia
from lectra.ingestion.ytdlp_resolver import YtDlpResolver
from lectra.security.url_policy import sanitize_log_detail

_VALID_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64


def _sample_payload(**override_attrs):
    attrs = {
        "title": "آموزش ساختار داده - جلسه اول",
        "duration": "241",
        "deleted": False,
        "file_link_all": [
            {
                "profile": "1080p",
                "text": "با کیفیت 1080p",
                "size": "100.75 مگابایت",
                "urls": ["https://cdn.asset.aparat.com/v-1080p.mp4?wmsAuthSign=SECRET1080"],
            },
            {
                "profile": "360p",
                "text": "با کیفیت 360p",
                "size": "13.21 مگابایت",
                "urls": ["https://cdn.asset.aparat.com/v-360p.mp4?wmsAuthSign=SECRET360"],
            },
            {
                "profile": "144p",
                "text": "با کیفیت 144p",
                "size": "3.92 مگابایت",
                "urls": [
                    "https://cdn1.asset.aparat.com/v-144p.mp4?wmsAuthSign=SECRET144A",
                    "https://cdn2.asset.aparat.com/v-144p.mp4?wmsAuthSign=SECRET144B",
                ],
            },
        ],
        "hls_link": "https://www.aparat.com/api/v0/videos/mwdbgox/manifest.m3u8?t=SECRETHLS",
    }
    attrs.update(override_attrs)
    return {"data": {"type": "Video", "attributes": attrs}}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.aparat.com/v/mwdbgox", "mwdbgox"),
        ("https://www.aparat.com/v/mwdbgox/", "mwdbgox"),
        ("https://m.aparat.com/v/AbC_12-x?playlist=99", "AbC_12-x"),
        ("http://aparat.com/embed/mwdbgox", "mwdbgox"),
        ("https://www.aparat.com/video/video/embed/videohash/mwdbgox/vt/frame", "mwdbgox"),
        ("https://www.aparat.com/live/somechannel", None),
        ("https://www.aparat.com/search/python", None),
        ("https://www.youtube.com/watch?v=mwdbgox", None),
        ("file:///v/mwdbgox", None),
    ],
)
def test_extract_aparat_uid(url: str, expected: str | None):
    assert extract_aparat_uid(url) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("241", 241.0),
        (120, 120.0),
        ("04:01", 241.0),
        ("01:02:03", 3723.0),
        ("", None),
        (None, None),
        (True, None),
    ],
)
def test_parse_aparat_duration(raw, expected):
    assert parse_aparat_duration(raw) == expected


def test_parse_aparat_api_payload_selects_lowest_quality_first():
    meta = parse_aparat_api_payload(
        "mwdbgox",
        _sample_payload(),
        max_duration_sec=9000,
        max_filesize_mb=200,
    )
    assert meta.uid == "mwdbgox"
    assert meta.duration_sec == 241.0
    assert meta.title == "آموزش ساختار داده - جلسه اول"
    assert [c.profile for c in meta.candidates] == ["144p", "360p", "1080p"]
    assert len(meta.candidates[0].urls) == 2


def test_parse_aparat_api_payload_prefers_audio_then_mp4_then_hls():
    payload = _sample_payload(
        file_link_all=[
            {"profile": "hls", "urls": ["https://cdn.asset.aparat.com/master.m3u8"]},
            {"profile": "240p", "urls": ["https://cdn.asset.aparat.com/v-240p.mp4"]},
            {"profile": "audio", "urls": ["https://cdn.asset.aparat.com/a.m4a"]},
        ]
    )
    meta = parse_aparat_api_payload("mwdbgox", payload, max_duration_sec=9000, max_filesize_mb=200)
    assert [c.profile for c in meta.candidates] == ["audio", "240p", "hls"]


def test_parse_aparat_api_payload_falls_back_to_hls_link():
    payload = _sample_payload(file_link_all=[], file_link="")
    meta = parse_aparat_api_payload("mwdbgox", payload, max_duration_sec=9000, max_filesize_mb=200)
    assert len(meta.candidates) == 1
    assert meta.candidates[0].is_hls is True
    assert meta.candidates[0].profile == "hls_link"


def test_parse_aparat_api_payload_enforces_duration_size_live_deleted_ssrf():
    with pytest.raises(IngestionError) as exc:
        parse_aparat_api_payload("mwdbgox", _sample_payload(duration="9001"), max_duration_sec=9000, max_filesize_mb=200)
    assert exc.value.code == "TOO_LONG"

    with pytest.raises(IngestionError) as exc:
        parse_aparat_api_payload("mwdbgox", _sample_payload(), max_duration_sec=9000, max_filesize_mb=2)
    assert exc.value.code == "TOO_LARGE_URL"

    with pytest.raises(IngestionError) as exc:
        parse_aparat_api_payload("mwdbgox", _sample_payload(is_live=True), max_duration_sec=9000, max_filesize_mb=200)
    assert exc.value.code == "LIVE_STREAM_UNSUPPORTED"

    with pytest.raises(IngestionError) as exc:
        parse_aparat_api_payload("mwdbgox", _sample_payload(deleted="1"), max_duration_sec=9000, max_filesize_mb=200)
    assert exc.value.code == "FETCH_FAILED"

    ssrf_payload = _sample_payload(
        file_link_all=[{"profile": "144p", "urls": ["http://127.0.0.1:8080/internal.mp4"]}],
        hls_link="",
    )
    with pytest.raises(IngestionError) as exc:
        parse_aparat_api_payload("mwdbgox", ssrf_payload, max_duration_sec=9000, max_filesize_mb=200)
    assert exc.value.code == "SSRF_BLOCKED"


class _FakeContent:
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    async def iter_chunked(self, _n: int):
        for ch in self._chunks:
            yield ch


class _FakeResponse:
    def __init__(self, status: int, *, json_data=None, headers=None, chunks=None):
        self.status = status
        self._json_data = json_data
        self.headers = headers or {}
        self.content = _FakeContent(chunks or [])
        self.released = False

    async def json(self, content_type=None):
        return self._json_data

    def release(self):
        self.released = True


@pytest.mark.asyncio
async def test_aparat_resolver_picks_lowest_mp4_and_fails_over_mirror(tmp_path: Path, monkeypatch):
    resolver = AparatApiResolver(max_duration_sec=9000, max_filesize_mb=200)
    requested: list[str] = []

    async def fake_fetch(self, _session, url: str, proxy_url: str):
        assert proxy_url.startswith("http://127.0.0.1:")
        requested.append(url)
        if "/api/fa/v1/video/video/show/videohash/mwdbgox" in url:
            return _FakeResponse(200, json_data=_sample_payload()), url
        if "cdn1.asset.aparat.com/v-144p.mp4" in url:
            return _FakeResponse(503), url
        return (
            _FakeResponse(
                200,
                headers={"Content-Type": "video/mp4", "Content-Length": str(len(_VALID_MP4))},
                chunks=[_VALID_MP4],
            ),
            url,
        )

    monkeypatch.setattr(AparatApiResolver, "_fetch_with_safe_redirects", fake_fetch)

    media = await resolver.resolve_and_download("https://www.aparat.com/v/mwdbgox", "mwdbgox", tmp_path)
    assert media.source_domain == "aparat.com"
    assert media.duration_sec == 241.0
    assert media.local_path.exists()
    assert media.local_path.read_bytes() == _VALID_MP4
    assert any("cdn1.asset.aparat.com/v-144p.mp4" in u for u in requested)
    assert any("cdn2.asset.aparat.com/v-144p.mp4" in u for u in requested)
    assert not any("1080p" in u for u in requested)


@pytest.mark.asyncio
async def test_aparat_resolver_enforces_content_length_and_streaming_limit(tmp_path: Path, monkeypatch):
    resolver = AparatApiResolver(max_duration_sec=9000, max_filesize_mb=1)
    small_payload = _sample_payload(
        file_link_all=[{"profile": "144p", "urls": ["https://cdn.asset.aparat.com/v-144p.mp4"]}]
    )

    async def fake_oversized_header(self, _session, url: str, _proxy_url: str):
        if "/api/fa/v1/" in url:
            return _FakeResponse(200, json_data=small_payload), url
        return _FakeResponse(200, headers={"Content-Type": "video/mp4", "Content-Length": str(2 * 1024 * 1024)}), url

    monkeypatch.setattr(AparatApiResolver, "_fetch_with_safe_redirects", fake_oversized_header)
    with pytest.raises(IngestionError) as exc:
        await resolver.resolve_and_download("https://www.aparat.com/v/mwdbgox", "mwdbgox", tmp_path)
    assert exc.value.code == "TOO_LARGE_URL"

    async def fake_oversized_stream(self, _session, url: str, _proxy_url: str):
        if "/api/fa/v1/" in url:
            return _FakeResponse(200, json_data=small_payload), url
        return (
            _FakeResponse(
                200,
                headers={"Content-Type": "video/mp4"},
                chunks=[_VALID_MP4, b"\x00" * (1024 * 1024 + 10)],
            ),
            url,
        )

    monkeypatch.setattr(AparatApiResolver, "_fetch_with_safe_redirects", fake_oversized_stream)
    with pytest.raises(IngestionError) as exc:
        await resolver.resolve_and_download("https://www.aparat.com/v/mwdbgox", "mwdbgox", tmp_path)
    assert exc.value.code == "TOO_LARGE_URL"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_aparat_resolver_blocks_ssrf_redirect(tmp_path: Path):
    resolver = AparatApiResolver()

    class _RedirectSession:
        async def get(self, url: str, proxy: str, allow_redirects: bool):
            assert allow_redirects is False
            return _FakeResponse(302, headers={"Location": "http://127.0.0.1:8080/latest/meta-data"})

    with pytest.raises(IngestionError) as exc:
        await resolver._fetch_with_safe_redirects(
            _RedirectSession(),  # type: ignore[arg-type]
            "https://cdn.asset.aparat.com/v-144p.mp4",
            "http://127.0.0.1:9999",
        )
    assert exc.value.code == "SSRF_BLOCKED"


@pytest.mark.asyncio
async def test_ytdlp_resolver_dispatches_aparat_and_falls_back_otherwise(tmp_path: Path, caplog):
    resolver = YtDlpResolver()
    expected = ResolvedMedia(
        local_path=tmp_path / "source.mp4",
        title="OK",
        duration_sec=10.0,
        source_domain="aparat.com",
        is_public_url=True,
    )
    resolver._aparat.resolve_and_download = AsyncMock(return_value=expected)  # type: ignore[method-assign]
    resolver._run = AsyncMock(return_value=(1, b"", b"ERROR: failed https://example.com/v?token=SUPERSECRET"))  # type: ignore[method-assign]

    res = await resolver.resolve_and_download("https://www.aparat.com/v/mwdbgox", tmp_path)
    assert res is expected
    resolver._aparat.resolve_and_download.assert_awaited_once()
    resolver._run.assert_not_awaited()

    with caplog.at_level(logging.WARNING), pytest.raises(IngestionError) as exc:
        await resolver.resolve_and_download("https://example.com/video?token=SUPERSECRET", tmp_path)
    assert exc.value.code == "FETCH_FAILED"
    resolver._run.assert_awaited_once()
    log_text = " ".join(r.message for r in caplog.records)
    assert "SUPERSECRET" not in log_text
    assert "?[redacted]" in log_text


def test_sanitize_log_detail_redacts_secrets_and_truncates():
    raw = (
        "Failed fetching https://cdn.asset.aparat.com/v.mp4?wmsAuthSign=MYSECRET\n"
        "Authorization: Bearer abcdef123456 token=TOKVAL 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 "
        + ("x" * 500)
    )
    safe = sanitize_log_detail(raw, max_len=200)
    assert "MYSECRET" not in safe
    assert "abcdef123456" not in safe
    assert "TOKVAL" not in safe
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in safe
    assert "\n" not in safe
    assert len(safe) <= 200
    assert safe.endswith("...")
