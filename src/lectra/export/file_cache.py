"""Per-user isolated disk cache for lazily generated export files (PDF, DOCX, Anki)."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

_SAFE_PART_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


class ExportFileCache:
    """Stores rendered export artifacts strictly partitioned under u_<user_id>/."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = Path(base_dir)

    def path_for(self, user_id: int, job_id: int, kind: str, ext: str) -> Path:
        if user_id <= 0 or job_id <= 0:
            raise ValueError("user_id and job_id must be positive integers")
        k = kind.strip().lower()
        e = ext.strip().lower().lstrip(".")
        if not _SAFE_PART_RE.match(k) or not _SAFE_PART_RE.match(e):
            raise ValueError("Invalid export cache kind or extension")
        base_resolved = self.base_dir.resolve()
        candidate = (base_resolved / f"u_{user_id}" / f"job_{job_id}_{k}.{e}").resolve()
        if not candidate.is_relative_to(base_resolved):
            raise ValueError("Export cache path escaped base directory")
        return candidate

    def get(self, user_id: int, job_id: int, kind: str, ext: str) -> bytes | None:
        path = self.path_for(user_id, job_id, kind, ext)
        if not path.is_file():
            return None
        try:
            data = path.read_bytes()
            return data if data else None
        except OSError:
            return None

    def put(self, user_id: int, job_id: int, kind: str, ext: str, data: bytes) -> Path:
        path = self.path_for(user_id, job_id, kind, ext)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
        tmp_path = Path(raw_tmp)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp_path, path)
            return path
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
