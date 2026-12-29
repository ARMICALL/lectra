"""Magic-byte media sniffing, path-jail verification, and safe filename/temp cleanup."""

from __future__ import annotations

import hashlib
import re
import shutil
import time
from pathlib import Path

_SAFE_NAME_RE = re.compile(r"[^\w.\-\u0600-\u06ff]+")


class FileSecurityError(ValueError):
    """Raised when an uploaded/fetched file fails safety checks."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def sniff_media_type(header: bytes) -> str | None:
    """Identifies supported audio/video container strictly from leading magic bytes."""
    if len(header) < 4:
        return None
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "wav"
    if header[:3] == b"ID3":
        return "mp3"
    # MPEG Audio frame sync (11 set bits) excluding invalid layer/version combos
    if header[0] == 0xFF and (header[1] & 0xE0) == 0xE0 and (header[1] & 0x06) != 0x00:
        return "mp3"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "mp4"
    if header[:4] == b"OggS":
        return "ogg"
    if header[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if header[:4] == b"fLaC":
        return "flac"
    if header[:6] == b"#!AMR\n" or header[:9] == b"#!AMR-WB\n":
        return "amr"
    if header[:4] == b"FORM" and len(header) >= 12 and header[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    return None


def validate_media_magic_bytes(path: Path) -> str:
    """Validates file exists, is non-empty, and matches a supported media signature."""
    if not path.is_file():
        raise FileSecurityError("INVALID_MEDIA", "File does not exist")
    if path.stat().st_size == 0:
        raise FileSecurityError("INVALID_MEDIA", "File is empty")
    with path.open("rb") as f:
        header = f.read(32)
    kind = sniff_media_type(header)
    if kind is None:
        raise FileSecurityError("INVALID_MEDIA", "Unsupported or invalid media header")
    return kind


def ensure_within_root(candidate: Path, root: Path) -> Path:
    """Prevents path traversal / symlink escapes outside root directory."""
    resolved_root = root.resolve()
    resolved_target = candidate.resolve()
    if not resolved_target.is_relative_to(resolved_root):
        raise FileSecurityError("PATH_TRAVERSAL", "Path escapes allowed root directory")
    return resolved_target


def sanitize_display_filename(name: str | None, fallback: str = "lecture_media") -> str:
    """Sanitizes untrusted filename strictly for safe display/export labels."""
    if not name:
        return fallback
    base = name.replace("\\", "/").split("/")[-1]
    base = base.replace("\r", " ").replace("\n", " ").strip()
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._ ")
    return cleaned[:80] if cleaned else fallback


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_rmtree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


def sweep_orphan_tmp_dirs(tmp_root: Path, max_age_min: int = 60) -> int:
    """Removes stale per-job temp directories older than max_age_min."""
    if not tmp_root.exists():
        return 0
    cutoff = time.time() - max_age_min * 60
    removed = 0
    for child in tmp_root.iterdir():
        try:
            if child.stat().st_mtime < cutoff:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed
