"""Download and SHA-256-verify TinyASR model packs from HuggingFace."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import shutil
import sys
import urllib.request
from pathlib import Path

BASE_URL = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/main"

# Verified HuggingFace LFS SHA-256 digests (TelegramMessenger/TinyASR @ main)
MODELS: dict[str, tuple[str, str, str]] = {
    # key: (remote_rel_path, extracted_filename, sha256_of_gz)
    "en-fa": (
        "models/en-fa.tzf.gz",
        "en-fa.tzf",
        "026ec5da9f9eede7619f2c18e1fe2766a389dd6368f998572d2edc7cb9e36411",
    ),
    "fa": (
        "models/fa.tzf.gz",
        "fa.tzf",
        "88dce8f9af55e337f325834222808017fe5764a35e5a8ac52375b4779808e71f",
    ),
    "silero_vad": (
        "models/silero_vad.onnx.gz",
        "silero_vad.onnx",
        "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13",
    ),
    "tinylid": (
        "models/tinylid.bin.gz",
        "tinylid.bin",
        "40237963d6012b31ac8a62a3efe887f0a1a1a07ed6dd99bf0b3e48b739029876",
    ),
    "tinypar": (
        "models/tinypar.tpar.gz",
        "tinypar.tpar",
        "cc84c450dd4e4fd84932e09f1e4154cced22ce2026a2e949d26ceeca072a4d50",
    ),
}

DEFAULT_PACKS = ("en-fa", "fa", "silero_vad", "tinylid", "tinypar")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_and_extract(key: str, dest_dir: Path, keep_gz: bool = False) -> None:
    rel_path, extracted_name, expected_sha = MODELS[key]
    extracted_path = dest_dir / extracted_name
    if extracted_path.exists() and extracted_path.stat().st_size > 0:
        print(f"[skip] {extracted_path} already exists")
        return

    gz_path = dest_dir / Path(rel_path).name
    url = f"{BASE_URL}/{rel_path}"
    print(f"[download] {url} -> {gz_path}")
    req = urllib.request.Request(url, headers={"User-Agent": "lectra-model-fetch/0.1"})
    tmp_gz = gz_path.with_suffix(gz_path.suffix + ".part")
    with urllib.request.urlopen(req, timeout=120) as resp, tmp_gz.open("wb") as out:
        shutil.copyfileobj(resp, out)

    actual_sha = sha256_file(tmp_gz)
    if actual_sha != expected_sha:
        tmp_gz.unlink(missing_ok=True)
        raise RuntimeError(
            f"SHA-256 mismatch for {key}: expected {expected_sha}, got {actual_sha}"
        )
    tmp_gz.replace(gz_path)

    tmp_out = extracted_path.with_suffix(extracted_path.suffix + ".part")
    with gzip.open(gz_path, "rb") as src, tmp_out.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    tmp_out.replace(extracted_path)
    if not keep_gz:
        gz_path.unlink(missing_ok=True)
    print(f"[ok] {extracted_path} ({extracted_path.stat().st_size:,} bytes)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch verified TinyASR models")
    parser.add_argument("--dest", type=Path, default=Path("./models"))
    parser.add_argument("--packs", nargs="*", default=list(DEFAULT_PACKS), choices=sorted(MODELS))
    parser.add_argument("--keep-gz", action="store_true")
    args = parser.parse_args()
    args.dest.mkdir(parents=True, exist_ok=True)
    for key in args.packs:
        download_and_extract(key, args.dest, keep_gz=args.keep_gz)
    return 0


if __name__ == "__main__":
    sys.exit(main())
