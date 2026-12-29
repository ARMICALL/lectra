"""URL allowlist, obfuscated-IP/SSRF validation, canonicalization, and log redaction."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlparse

ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_PORTS = frozenset({80, 443})
CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
VPN_FAKE_IP_V4_NET = ipaddress.ip_network("198.18.0.0/15")  # RFC 2544 benchmarking / VPN TUN FakeIP
VPN_FAKE_IP_V6_NET = ipaddress.ip_network("2001:2::/48")  # RFC 5180 benchmarking / VPN TUN FakeIP
BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata.internal",
    }
)
TRACKING_QUERY_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "fbclid",
        "gclid",
        "si",
        "feature",
        "t",
        "pp",
        "ref",
    }
)

_APARAT_RE = re.compile(r"^/v/([A-Za-z0-9_-]+)")


def is_youtube_host(hostname: str) -> bool:
    """Returns True for youtube.com, *.youtube.com (m/music/www), and youtu.be."""
    host = (hostname or "").rstrip(".").lower()
    return host == "youtube.com" or host.endswith(".youtube.com") or host == "youtu.be"


class UrlPolicyError(ValueError):
    """Raised when a URL violates Lectra's security allowlist."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ParsedSafeUrl:
    raw: str
    scheme: str
    hostname: str
    port: int
    path: str


def _parse_obfuscated_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Detects decimal/hex/octal IPv4 literals (e.g. 2130706433, 0x7f000001, 0177.0.0.1)."""
    parts = host.split(".")
    if not (1 <= len(parts) <= 4):
        return None
    nums: list[int] = []
    for part in parts:
        if not part:
            return None
        try:
            if part.startswith(("0x", "0X")):
                val = int(part, 16)
            elif len(part) > 1 and part.startswith("0") and all(c in "01234567" for c in part):
                val = int(part, 8)
            elif part.isdigit():
                val = int(part, 10)
            else:
                return None
        except ValueError:
            return None
        nums.append(val)

    # POSIX inet_aton packing
    if len(nums) == 1:
        packed = nums[0]
        if not (0 <= packed <= 0xFFFFFFFF):
            return None
    elif len(nums) == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            return None
        packed = (nums[0] << 24) | nums[1]
    elif len(nums) == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            return None
        packed = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    else:
        if any(n < 0 or n > 0xFF for n in nums):
            return None
        packed = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    return ipaddress.IPv4Address(packed)


def is_ip_global_safe(ip_str: str, *, allow_vpn_fake_ip: bool = False) -> bool:
    """Returns True ONLY for globally routable public unicast IP addresses.

    When ``allow_vpn_fake_ip`` is True, also permits ONLY RFC 2544 (198.18.0.0/15)
    and RFC 5180 (2001:2::/48) benchmarking ranges used by VPN TUN FakeIP resolvers.
    """
    cleaned = ip_str.strip().strip("[]").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NET:
        return False
    if allow_vpn_fake_ip and (
        (isinstance(ip, ipaddress.IPv4Address) and ip in VPN_FAKE_IP_V4_NET)
        or (isinstance(ip, ipaddress.IPv6Address) and ip in VPN_FAKE_IP_V6_NET)
    ):
        return True
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def is_hostname_blocked(host: str) -> bool:
    lowered = host.rstrip(".").lower()
    if not lowered or lowered in BLOCKED_HOSTNAMES:
        return True
    if lowered.endswith((".local", ".localhost", ".internal", ".home.arpa")):
        return True
    # Check standard IP literal
    try:
        ipaddress.ip_address(lowered.strip("[]"))
        return not is_ip_global_safe(lowered)
    except ValueError:
        pass
    # Check obfuscated IPv4 literal (decimal, hex, octal)
    obf = _parse_obfuscated_ipv4(lowered)
    if obf is not None:
        return not is_ip_global_safe(str(obf))
    return False


def validate_and_parse_url(url: str, allowed_ports: frozenset[int] = ALLOWED_PORTS) -> ParsedSafeUrl:
    """Validates URL scheme, userinfo, port, and literal/blocked hostname."""
    candidate = (url or "").strip()
    if not candidate or len(candidate) > 2048:
        raise UrlPolicyError("INVALID_URL", "URL is empty or too long")
    if any(ord(ch) < 0x20 for ch in candidate):
        raise UrlPolicyError("INVALID_URL", "URL contains control characters")

    parsed = urlparse(candidate)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UrlPolicyError("SSRF_BLOCKED", f"Disallowed scheme: {scheme or 'none'}")
    if parsed.username is not None or parsed.password is not None:
        raise UrlPolicyError("SSRF_BLOCKED", "URL userinfo is not allowed")

    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname:
        raise UrlPolicyError("INVALID_URL", "URL is missing hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UrlPolicyError("INVALID_URL", "Invalid URL port") from exc
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if effective_port not in allowed_ports:
        raise UrlPolicyError("SSRF_BLOCKED", f"Disallowed port: {effective_port}")

    if is_youtube_host(hostname):
        raise UrlPolicyError("YOUTUBE_UNSUPPORTED", "YouTube links are not supported")

    if is_hostname_blocked(hostname):
        raise UrlPolicyError("SSRF_BLOCKED", "Target host is blocked")

    return ParsedSafeUrl(
        raw=candidate,
        scheme=scheme,
        hostname=hostname,
        port=effective_port,
        path=parsed.path or "/",
    )


def canonicalize_url(url: str) -> tuple[str, str]:
    """Returns (canonical_key, sha256_hex) for L1 caching and singleflight deduplication."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").rstrip(".").lower()
    host = host.removeprefix("www.")
    host = host.removeprefix("m.")
    path = parsed.path or "/"
    query_pairs = parse_qsl(parsed.query, keep_blank_values=False)

    # Aparat normalization
    if host == "aparat.com":
        m = _APARAT_RE.match(path)
        if m:
            canon = f"aparat:{m.group(1)}"
            return canon, hashlib.sha256(canon.encode("utf-8")).hexdigest()

    # Generic normalization (strip tracking params & fragments)
    filtered = sorted(
        (k, v) for k, v in query_pairs if k.lower() not in TRACKING_QUERY_PARAMS
    )
    clean_path = path.rstrip("/") or "/"
    canon = f"{parsed.scheme.lower()}://{host}{clean_path}"
    if filtered:
        canon += "?" + urlencode(filtered)
    return canon, hashlib.sha256(canon.encode("utf-8")).hexdigest()


_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_BOT_TOKEN_RE = re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[^\s,;'\"]+")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(authorization|token|wmsauthsign|api[_-]?key|password|cookie)\s*([:=])\s*([^\s,;'\"]+)"
)


def redact_url_for_log(url: str) -> str:
    """Strips query strings, fragments, and userinfo so signed LMS tokens never leak."""
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        scheme = (parsed.scheme or "").lower()
        path = parsed.path or "/"
        if not host:
            return "[invalid-url]"
        suffix = "?[redacted]" if parsed.query else ""
        return f"{scheme}://{host}{path}{suffix}"
    except ValueError:
        return "[invalid-url]"


def sanitize_log_detail(text: str, max_len: int = 400) -> str:
    """Redacts URL query secrets, tokens, and collapses whitespace for safe log output."""
    if not text:
        return ""
    cleaned = _URL_IN_TEXT_RE.sub(lambda m: redact_url_for_log(m.group(0)), text)
    cleaned = _BOT_TOKEN_RE.sub("[redacted-token]", cleaned)
    cleaned = _BEARER_RE.sub(r"\1 [redacted]", cleaned)
    cleaned = _SECRET_KV_RE.sub(r"\1\2[redacted]", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def should_use_outbound_proxy(hostname: str, proxy_domains: tuple[str, ...]) -> bool:
    """Exact domain or subdomain match for split outbound proxy routing."""
    host = hostname.rstrip(".").lower()
    for domain in proxy_domains:
        d = domain.strip().lower().lstrip(".")
        if not d:
            continue
        if host == d or host.endswith(f".{d}"):
            return True
    return False
