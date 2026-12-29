import pytest

from lectra.security.url_policy import (
    UrlPolicyError,
    canonicalize_url,
    is_ip_global_safe,
    redact_url_for_log,
    should_use_outbound_proxy,
    validate_and_parse_url,
)


def test_allows_standard_https_and_http_urls():
    parsed = validate_and_parse_url("https://www.aparat.com/v/abc123")
    assert parsed.scheme == "https"
    assert parsed.hostname == "www.aparat.com"
    assert parsed.port == 443


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file.mp4",
        "gopher://127.0.0.1:6379/_INFO",
        "rtmp://example.com/live/stream",
        "javascript:alert(1)",
        "data:text/plain;base64,AAAA",
        "https://user:pass@example.com/video.mp4",
        "https://example.com:8443/video.mp4",
        "http://127.0.0.1/secret",
        "http://localhost/secret",
        "http://[::1]/secret",
        "http://[::ffff:127.0.0.1]/secret",
        "http://2130706433/secret",
        "http://0x7f000001/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/internal",
        "http://10.0.0.5/a.mp4",
        "http://192.168.1.10/a.mp4",
        "http://172.16.0.1/a.mp4",
        "",
        "   ",
        "not-a-url",
    ],
)
def test_rejects_unsafe_urls(bad_url: str):
    with pytest.raises(UrlPolicyError):
        validate_and_parse_url(bad_url)


@pytest.mark.parametrize(
    "ip_str,expected",
    [
        ("93.184.216.34", True),
        ("1.1.1.1", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.5.4", False),
        ("192.168.0.1", False),
        ("169.254.169.254", False),
        ("100.64.0.10", False),
        ("100.127.255.254", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:10.0.0.1", False),
        ("::ffff:169.254.169.254", False),
        ("fe80::1", False),
        ("fc00::1", False),
    ],
)
def test_is_ip_global_safe(ip_str: str, expected: bool):
    assert is_ip_global_safe(ip_str) is expected


@pytest.mark.parametrize(
    "fake_ip",
    [
        "198.18.170.163",
        "198.19.255.254",
        "2001:2::1a2:c294:aaa3",
        "::ffff:198.18.170.163",
    ],
)
def test_vpn_fake_ip_blocked_by_default_and_allowed_when_opted_in(fake_ip: str):
    assert is_ip_global_safe(fake_ip) is False
    assert is_ip_global_safe(fake_ip, allow_vpn_fake_ip=False) is False
    assert is_ip_global_safe(fake_ip, allow_vpn_fake_ip=True) is True


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "127.0.0.1",
        "169.254.169.254",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "fe80::1",
        "fc00::1",
    ],
)
def test_vpn_fake_ip_opt_in_still_blocks_private_loopback_link_local_and_ula(blocked_ip: str):
    assert is_ip_global_safe(blocked_ip, allow_vpn_fake_ip=True) is False


@pytest.mark.parametrize(
    "yt_url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com/shorts/dQw4w9WgXcQ",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
    ],
)
def test_rejects_all_youtube_variants_immediately(yt_url: str):
    with pytest.raises(UrlPolicyError) as exc_info:
        validate_and_parse_url(yt_url)
    assert exc_info.value.code == "YOUTUBE_UNSUPPORTED"


def test_canonicalizes_aparat_variants_identically():
    c1, h1 = canonicalize_url("https://www.aparat.com/v/AbC123?utm_medium=share")
    c2, h2 = canonicalize_url("https://aparat.com/v/AbC123/")
    assert c1 == c2 == "aparat:AbC123"
    assert h1 == h2


def test_redacts_signed_lms_tokens_and_query_secrets():
    raw = "https://sima.uni.ac.ir/recordings/cs101/lecture.mp4?token=SUPER_SECRET_TOKEN&sig=deadbeef"
    redacted = redact_url_for_log(raw)
    assert "SUPER_SECRET_TOKEN" not in redacted
    assert "deadbeef" not in redacted
    assert "sima.uni.ac.ir" in redacted
    assert "/recordings/cs101/lecture.mp4" in redacted


def test_split_outbound_proxy_routing():
    domains = ("api.telegram.org", "generativelanguage.googleapis.com", "api.groq.com")
    assert should_use_outbound_proxy("api.telegram.org", domains) is True
    assert should_use_outbound_proxy("generativelanguage.googleapis.com", domains) is True
    assert should_use_outbound_proxy("www.aparat.com", domains) is False
    assert should_use_outbound_proxy("sima.ut.ac.ir", domains) is False
    assert should_use_outbound_proxy("eviltelegram.org", domains) is False
