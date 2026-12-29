from pathlib import Path

import pytest

from lectra.security.file_check import (
    FileSecurityError,
    ensure_within_root,
    sanitize_display_filename,
    sniff_media_type,
    validate_media_magic_bytes,
)


@pytest.mark.parametrize(
    "header,expected",
    [
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", "wav"),
        (b"ID3\x04\x00\x00\x00\x00\x00\x00", "mp3"),
        (b"\xff\xfb\x90\x64" + b"\x00" * 16, "mp3"),
        (b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00", "mp4"),
        (b"\x00\x00\x00\x1cftypisom\x00\x00\x02\x00", "mp4"),
        (b"OggS\x00\x02\x00\x00\x00\x00\x00\x00", "ogg"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81", "webm"),
        (b"fLaC\x00\x00\x00\x22", "flac"),
    ],
)
def test_sniff_valid_media_magic_bytes(header: bytes, expected: str):
    assert sniff_media_type(header) == expected


@pytest.mark.parametrize(
    "payload",
    [
        b"<!DOCTYPE html><html>Login required</html>",
        b"<html><body>Please sign in to Sima</body></html>",
        b"\x7fELF\x02\x01\x01\x00",
        b"MZ\x90\x00\x03\x00\x00\x00",
        b"%PDF-1.7\n",
        b"",
        b"abc",
    ],
)
def test_rejects_non_media_magic_bytes(tmp_path: Path, payload: bytes):
    f = tmp_path / "bad.mp3"
    f.write_bytes(payload)
    with pytest.raises(FileSecurityError):
        validate_media_magic_bytes(f)


def test_path_jail_blocks_traversal(tmp_path: Path):
    root = tmp_path / "bot_api"
    root.mkdir()
    good = root / "voice" / "file_1.oga"
    good.parent.mkdir()
    good.write_bytes(b"OggS")
    assert ensure_within_root(good, root) == good.resolve()

    outside = tmp_path / "secret.env"
    outside.write_text("TOKEN=123")
    with pytest.raises(FileSecurityError):
        ensure_within_root(root / ".." / "secret.env", root)


def test_sanitizes_display_filename():
    assert "/" not in sanitize_display_filename("../../evil\nname.mp3")
    assert "\\" not in sanitize_display_filename(r"C:\tmp\lect.mp4")
    assert sanitize_display_filename("   ") == "lecture_media"
