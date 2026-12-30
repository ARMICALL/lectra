"""Async SQLite (WAL mode) repository for users, jobs, transcripts, and artifacts."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from lectra.security.rate_limit import current_week_window_start

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
INFLIGHT_STATES = ("QUEUED", "RESOLVING", "NORMALIZING", "TRANSCRIBING", "PROCESSING_LLM")
TERMINAL_STATES = ("COMPLETED", "FAILED", "CANCELLED")
VALID_CLEAN_CHAT_MODES = ("smart", "auto_1m", "auto_5m", "manual")
VALID_MESSAGE_ROLES = ("panel", "status", "artifact", "qa", "user_input")
_FTS_RESERVED = frozenset({"and", "or", "not", "near"})
_FTS_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_fts5_query(raw: str, max_tokens: int = 8) -> str:
    """Normalizes Persian chars and quotes tokens so FTS5 syntax errors cannot happen."""
    if not raw:
        return ""
    cleaned = _CTRL_RE.sub(" ", raw)
    cleaned = cleaned.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in _FTS_TOKEN_RE.findall(cleaned):
        low = tok.lower()
        if low in _FTS_RESERVED or low in seen:
            continue
        seen.add(low)
        # Double-quoted prefix token: safe against quotes/operators/punctuation
        tokens.append(f'"{tok}"*')
        if len(tokens) >= max_tokens:
            break
    return " ".join(tokens)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def compute_sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_l2_cache_key(
    transcript_sha256: str,
    prompt_version: str,
    task_mode: str,
    target_lang: str = "fa",
) -> str:
    raw = f"{transcript_sha256}|{prompt_version}|{task_mode}|{target_lang}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Repository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Repository is not initialized")
        return self._conn

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL;")
        await self._conn.execute("PRAGMA synchronous = NORMAL;")
        await self._conn.execute("PRAGMA busy_timeout = 5000;")
        await self._conn.execute("PRAGMA foreign_keys = ON;")
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        await self._conn.executescript(schema_sql)
        await self._conn.execute("PRAGMA foreign_keys = ON;")
        await self._migrate_study_artifacts_allow_anki()
        await self._migrate_users_clean_chat_mode()
        await self._backfill_transcripts_fts()
        await self._conn.commit()

    async def _migrate_users_clean_chat_mode(self) -> None:
        """Idempotently adds users.clean_chat_mode for legacy databases."""
        async with self.conn.execute("PRAGMA table_info(users)") as cur:
            cols = {str(r[1]) for r in await cur.fetchall()}
        if "clean_chat_mode" in cols:
            return
        await self.conn.execute(
            "ALTER TABLE users ADD COLUMN clean_chat_mode TEXT NOT NULL DEFAULT 'smart'"
        )

    async def _migrate_study_artifacts_allow_anki(self) -> None:
        """Upgrades legacy study_artifacts CHECK constraint to include 'anki' without losing rows."""
        async with self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'study_artifacts'"
        ) as cur:
            row = await cur.fetchone()
        if row is None or not row[0]:
            return
        create_sql = str(row[0]).lower()
        if "'anki'" in create_sql:
            return
        await self.conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            await self.conn.executescript(
                """
                CREATE TABLE study_artifacts_new (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    transcript_id   INTEGER NOT NULL,
                    kind            TEXT NOT NULL CHECK (kind IN ('quiz', 'cheat_sheet', 'anki')),
                    content_json    TEXT NOT NULL,
                    created_at      TEXT NOT NULL,
                    UNIQUE(transcript_id, kind),
                    FOREIGN KEY (transcript_id) REFERENCES transcripts(id) ON DELETE CASCADE
                );
                INSERT INTO study_artifacts_new (id, transcript_id, kind, content_json, created_at)
                SELECT id, transcript_id, kind, content_json, created_at FROM study_artifacts;
                DROP TABLE study_artifacts;
                ALTER TABLE study_artifacts_new RENAME TO study_artifacts;
                CREATE INDEX IF NOT EXISTS idx_study_artifacts_transcript_kind
                    ON study_artifacts(transcript_id, kind);
                """
            )
        finally:
            await self.conn.execute("PRAGMA foreign_keys = ON;")

    async def _backfill_transcripts_fts(self) -> None:
        """Idempotently indexes any transcripts missing from transcripts_fts."""
        async with self.conn.execute(
            """
            SELECT t.id
            FROM transcripts t
            WHERE NOT EXISTS (
                SELECT 1 FROM transcripts_fts f WHERE CAST(f.transcript_id AS INTEGER) = t.id
            )
            """
        ) as cur:
            missing_ids = [int(r[0]) for r in await cur.fetchall()]
        for tid in missing_ids:
            await self.upsert_transcript_fts(tid)

    async def upsert_transcript_fts(self, transcript_id: int) -> None:
        """Syncs a transcript's title, latest key_points summary, and plain_text into FTS5."""
        async with self.conn.execute(
            """
            SELECT
                t.id,
                COALESCE(t.title, ''),
                COALESCE((
                    SELECT a.content_md FROM artifacts a
                    WHERE a.transcript_id = t.id AND a.task_mode = 'key_points'
                    ORDER BY a.id DESC LIMIT 1
                ), ''),
                COALESCE(t.plain_text, '')
            FROM transcripts t
            WHERE t.id = ?
            """,
            (transcript_id,),
        ) as cur:
            row = await cur.fetchone()
        await self.conn.execute(
            "DELETE FROM transcripts_fts WHERE CAST(transcript_id AS INTEGER) = ?",
            (transcript_id,),
        )
        if row is not None:
            await self.conn.execute(
                """
                INSERT INTO transcripts_fts (transcript_id, title, summary, plain_text)
                VALUES (?, ?, ?, ?)
                """,
                (str(row[0]), str(row[1]), str(row[2]), str(row[3])),
            )
        await self.conn.commit()

    async def search_user_lectures(
        self,
        user_id: int,
        raw_query: str,
        *,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Full-text searches strictly within user_id's COMPLETED lectures."""
        match_expr = sanitize_fts5_query(raw_query)
        if not match_expr:
            return []
        safe_limit = max(1, min(20, limit))
        async with self.conn.execute(
            """
            WITH matched AS (
                SELECT
                    CAST(transcripts_fts.transcript_id AS INTEGER) AS tid,
                    snippet(transcripts_fts, -1, char(1), char(2), '…', 18) AS snippet_text,
                    bm25(transcripts_fts) AS rank
                FROM transcripts_fts
                WHERE transcripts_fts MATCH ?
            ),
            user_jobs AS (
                SELECT
                    transcript_id,
                    MAX(id) AS job_id,
                    MAX(finished_at) AS finished_at,
                    MAX(created_at) AS created_at
                FROM jobs
                WHERE user_id = ? AND state = 'COMPLETED' AND transcript_id IS NOT NULL
                GROUP BY transcript_id
            )
            SELECT
                uj.job_id,
                j.source_label,
                uj.finished_at,
                uj.created_at,
                t.id AS transcript_id,
                t.title,
                t.duration_sec,
                t.detected_lang,
                m.snippet_text,
                m.rank,
                EXISTS (
                    SELECT 1 FROM study_artifacts sa
                    WHERE sa.transcript_id = t.id AND sa.kind = 'quiz'
                ) AS has_quiz,
                EXISTS (
                    SELECT 1 FROM study_artifacts sa
                    WHERE sa.transcript_id = t.id AND sa.kind = 'cheat_sheet'
                ) AS has_cheat_sheet,
                EXISTS (
                    SELECT 1 FROM study_artifacts sa
                    WHERE sa.transcript_id = t.id AND sa.kind = 'anki'
                ) AS has_anki
            FROM matched m
            JOIN user_jobs uj ON uj.transcript_id = m.tid
            JOIN jobs j ON j.id = uj.job_id
            JOIN transcripts t ON t.id = m.tid
            ORDER BY m.rank ASC, uj.finished_at DESC, uj.job_id DESC
            LIMIT ?
            """,
            (match_expr, user_id, safe_limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def fetch_scalar(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        async with self.conn.execute(query, params) as cur:
            row = await cur.fetchone()
            return None if row is None else row[0]

    # --- Users & Quota ---

    async def upsert_user(
        self,
        telegram_id: int,
        username: str | None = None,
        first_name: str | None = None,
        default_quota: int = 3,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        window = current_week_window_start()
        await self.conn.execute(
            """
            INSERT INTO users (
                telegram_id, username, first_name, weekly_quota_limit,
                weekly_used, quota_window_start, created_at, last_seen_at
            ) VALUES (?, ?, ?, ?, 0, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_seen_at = excluded.last_seen_at
            """,
            (telegram_id, username, first_name, default_quota, window, now, now),
        )
        await self.conn.commit()
        user = await self.get_user(telegram_id)
        assert user is not None
        return user

    async def get_user(self, telegram_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def _roll_quota_window_if_needed(self, telegram_id: int) -> None:
        window = current_week_window_start()
        await self.conn.execute(
            """
            UPDATE users
            SET weekly_used = 0, quota_window_start = ?
            WHERE telegram_id = ? AND quota_window_start < ?
            """,
            (window, telegram_id, window),
        )

    async def try_reserve_quota(self, telegram_id: int) -> tuple[bool, int]:
        """Atomically reserves 1 quota unit, honoring user_quotas overrides and block flag."""
        qo = await self.get_user_quota_override(telegram_id)
        if qo is not None and int(qo.get("is_blocked") or 0) == 1:
            return False, 0
        if qo is not None and qo.get("daily_limit_override") is not None:
            daily_limit = int(qo["daily_limit_override"])
            if daily_limit < 0:
                # -1 means unlimited override
                return True, 999999
            used_today = await self.count_user_jobs_today(telegram_id)
            if used_today >= daily_limit:
                return False, 0
            return True, max(0, daily_limit - used_today - 1)

        await self._roll_quota_window_if_needed(telegram_id)
        cur = await self.conn.execute(
            """
            UPDATE users
            SET weekly_used = weekly_used + 1
            WHERE telegram_id = ? AND is_banned = 0 AND weekly_used < weekly_quota_limit
            """,
            (telegram_id,),
        )
        await self.conn.commit()
        user = await self.get_user(telegram_id)
        remaining = 0 if user is None else max(0, int(user["weekly_quota_limit"]) - int(user["weekly_used"]))
        return (cur.rowcount == 1, remaining)

    async def refund_quota(self, telegram_id: int) -> None:
        await self.conn.execute(
            "UPDATE users SET weekly_used = MAX(0, weekly_used - 1) WHERE telegram_id = ?",
            (telegram_id,),
        )
        await self.conn.commit()

    async def cancel_job_atomic(self, job_id: int, user_id: int) -> bool:
        """Atomically cancels an in-flight job and refunds quota at most once."""
        placeholders = ",".join("?" for _ in INFLIGHT_STATES)
        now = _utc_now_iso()
        async with self.conn.execute(
            "SELECT quota_charged FROM jobs WHERE id = ? AND user_id = ? LIMIT 1",
            (job_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return False
        was_charged = int(row[0] or 0) == 1
        upd = await self.conn.execute(
            f"""
            UPDATE jobs
            SET state = 'CANCELLED', quota_charged = 0, finished_at = ?, updated_at = ?
            WHERE id = ? AND user_id = ? AND state IN ({placeholders})
            """,
            (now, now, job_id, user_id, *INFLIGHT_STATES),
        )
        transitioned = upd.rowcount == 1
        if transitioned and was_charged:
            await self.conn.execute(
                "UPDATE users SET weekly_used = MAX(0, weekly_used - 1) WHERE telegram_id = ?",
                (user_id,),
            )
        await self.conn.commit()
        return transitioned

    async def get_user_dashboard_stats(self, telegram_id: int) -> dict[str, Any] | None:
        """Returns rolled quota figures and job counts for a user's dashboard."""
        await self._roll_quota_window_if_needed(telegram_id)
        await self.conn.commit()
        user = await self.get_user(telegram_id)
        if user is None:
            return None
        placeholders = ",".join("?" for _ in INFLIGHT_STATES)
        async with self.conn.execute(
            f"""
            SELECT
                COALESCE(SUM(CASE WHEN state IN ({placeholders}) THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN state = 'COMPLETED' THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN state = 'FAILED' THEN 1 ELSE 0 END), 0)
            FROM jobs
            WHERE user_id = ?
            """,
            (*INFLIGHT_STATES, telegram_id),
        ) as cur:
            row = await cur.fetchone()
        active_jobs, completed_jobs, failed_jobs = (
            (int(row[0]), int(row[1]), int(row[2])) if row else (0, 0, 0)
        )
        limit = int(user["weekly_quota_limit"])
        used = int(user["weekly_used"])
        return {
            "weekly_quota_limit": limit,
            "weekly_used": used,
            "remaining": max(0, limit - used),
            "quota_window_start": str(user["quota_window_start"]),
            "active_jobs": active_jobs,
            "completed_jobs": completed_jobs,
            "failed_jobs": failed_jobs,
        }

    async def list_user_completed_jobs(
        self,
        user_id: int,
        *,
        limit: int = 5,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Returns (paginated completed jobs, total completed count) strictly scoped to user_id."""
        safe_limit = max(1, min(50, limit))
        safe_offset = max(0, offset)
        total_raw = await self.fetch_scalar(
            "SELECT COUNT(*) FROM jobs WHERE user_id = ? AND state = 'COMPLETED'",
            (user_id,),
        )
        total = int(total_raw or 0)
        if total == 0 or safe_offset >= total:
            return [], total
        async with self.conn.execute(
            """
            SELECT
                j.id,
                j.source_type,
                j.source_domain,
                j.source_label,
                j.finished_at,
                j.created_at,
                j.transcript_id,
                t.title,
                t.duration_sec,
                t.detected_lang,
                EXISTS (
                    SELECT 1 FROM artifacts a
                    WHERE a.transcript_id = j.transcript_id AND a.task_mode = 'key_points'
                ) AS has_llm,
                EXISTS (
                    SELECT 1 FROM study_artifacts sa
                    WHERE sa.transcript_id = j.transcript_id AND sa.kind = 'quiz'
                ) AS has_quiz,
                EXISTS (
                    SELECT 1 FROM study_artifacts sa
                    WHERE sa.transcript_id = j.transcript_id AND sa.kind = 'cheat_sheet'
                ) AS has_cheat_sheet,
                EXISTS (
                    SELECT 1 FROM study_artifacts sa
                    WHERE sa.transcript_id = j.transcript_id AND sa.kind = 'anki'
                ) AS has_anki
            FROM jobs j
            LEFT JOIN transcripts t ON t.id = j.transcript_id
            WHERE j.user_id = ? AND j.state = 'COMPLETED'
            ORDER BY j.finished_at DESC, j.id DESC
            LIMIT ? OFFSET ?
            """,
            (user_id, safe_limit, safe_offset),
        ) as cur:
            items = [dict(r) for r in await cur.fetchall()]
        return items, total

    async def get_user_job_detail(self, user_id: int, job_id: int) -> dict[str, Any] | None:
        """Loads a single job detail strictly owned by user_id."""
        async with self.conn.execute(
            """
            SELECT
                j.id,
                j.user_id,
                j.source_type,
                j.source_domain,
                j.source_label,
                j.state,
                j.finished_at,
                j.created_at,
                j.transcript_id,
                t.title,
                t.duration_sec,
                t.detected_lang,
                t.word_count,
                EXISTS (
                    SELECT 1 FROM artifacts a
                    WHERE a.transcript_id = j.transcript_id AND a.task_mode = 'key_points'
                ) AS has_llm,
                EXISTS (
                    SELECT 1 FROM artifacts a
                    WHERE a.transcript_id = j.transcript_id AND a.task_mode = 'translation_fa'
                ) AS has_translation
            FROM jobs j
            LEFT JOIN transcripts t ON t.id = j.transcript_id
            WHERE j.id = ? AND j.user_id = ?
            LIMIT 1
            """,
            (job_id, user_id),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    # --- Transcripts (L1 Cache) ---

    async def save_transcript(
        self,
        *,
        audio_sha256: str,
        scope_owner_id: int | None,
        canonical_url_hash: str | None,
        source_domain: str | None,
        title: str | None,
        duration_sec: float,
        detected_lang: str,
        lang_confidence: float | None,
        asr_backend: str,
        asr_model: str,
        plain_text: str,
        segments_json: str,
        word_count: int,
        processing_ms: int,
    ) -> int:
        existing = await self.find_transcript_by_audio(
            audio_sha256, asr_model, owner_id=scope_owner_id
        )
        if existing is not None:
            return int(existing["id"])
        transcript_sha = compute_sha256_text(plain_text)
        cur = await self.conn.execute(
            """
            INSERT INTO transcripts (
                audio_sha256, scope_owner_id, canonical_url_hash, source_domain,
                title, duration_sec, detected_lang, lang_confidence,
                asr_backend, asr_model, transcript_sha256, plain_text,
                segments_json, word_count, processing_ms, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                audio_sha256,
                scope_owner_id,
                canonical_url_hash,
                source_domain,
                title,
                duration_sec,
                detected_lang,
                lang_confidence,
                asr_backend,
                asr_model,
                transcript_sha,
                plain_text,
                segments_json,
                word_count,
                processing_ms,
                _utc_now_iso(),
            ),
        )
        await self.conn.commit()
        tid = int(cur.lastrowid)
        await self.upsert_transcript_fts(tid)
        return tid

    async def get_transcript(self, transcript_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM transcripts WHERE id = ?", (transcript_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def find_transcript_by_audio(
        self, audio_sha256: str, asr_model: str, owner_id: int | None
    ) -> dict[str, Any] | None:
        if owner_id is None:
            query = (
                "SELECT * FROM transcripts "
                "WHERE audio_sha256 = ? AND asr_model = ? AND scope_owner_id IS NULL LIMIT 1"
            )
            params: tuple[Any, ...] = (audio_sha256, asr_model)
        else:
            query = (
                "SELECT * FROM transcripts "
                "WHERE audio_sha256 = ? AND asr_model = ? AND scope_owner_id = ? LIMIT 1"
            )
            params = (audio_sha256, asr_model, owner_id)
        async with self.conn.execute(query, params) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def find_transcript_by_url_hash(
        self, canonical_url_hash: str, asr_model: str
    ) -> dict[str, Any] | None:
        async with self.conn.execute(
            """
            SELECT * FROM transcripts
            WHERE canonical_url_hash = ? AND asr_model = ? AND scope_owner_id IS NULL
            ORDER BY id DESC LIMIT 1
            """,
            (canonical_url_hash, asr_model),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    # --- Artifacts (L2 Cache) ---

    async def find_artifact(self, cache_key: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM artifacts WHERE cache_key = ? LIMIT 1", (cache_key,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_artifact_for_transcript(
        self, transcript_id: int, task_mode: str
    ) -> dict[str, Any] | None:
        async with self.conn.execute(
            """
            SELECT * FROM artifacts
            WHERE transcript_id = ? AND task_mode = ?
            ORDER BY id DESC LIMIT 1
            """,
            (transcript_id, task_mode),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def save_artifact(
        self,
        *,
        cache_key: str,
        transcript_id: int,
        task_mode: str,
        prompt_version: str,
        target_lang: str,
        provider: str,
        model_id: str,
        content_md: str,
        content_json: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        latency_ms: int | None = None,
    ) -> int:
        await self.conn.execute(
            """
            INSERT INTO artifacts (
                cache_key, transcript_id, task_mode, prompt_version, target_lang,
                provider, model_id, content_md, content_json,
                input_tokens, output_tokens, latency_ms, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO NOTHING
            """,
            (
                cache_key,
                transcript_id,
                task_mode,
                prompt_version,
                target_lang,
                provider,
                model_id,
                content_md,
                content_json,
                input_tokens,
                output_tokens,
                latency_ms,
                _utc_now_iso(),
            ),
        )
        await self.conn.commit()
        if task_mode == "key_points":
            await self.upsert_transcript_fts(transcript_id)
        row = await self.find_artifact(cache_key)
        assert row is not None
        return int(row["id"])

    # --- Study Artifacts (Quiz / Cheat Sheet Cache) ---

    async def get_study_artifact(
        self, transcript_id: int, kind: str
    ) -> dict[str, Any] | None:
        async with self.conn.execute(
            """
            SELECT * FROM study_artifacts
            WHERE transcript_id = ? AND kind = ?
            LIMIT 1
            """,
            (transcript_id, kind),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_study_artifacts_map(self, transcript_id: int) -> dict[str, str]:
        async with self.conn.execute(
            "SELECT kind, content_json FROM study_artifacts WHERE transcript_id = ?",
            (transcript_id,),
        ) as cur:
            rows = await cur.fetchall()
        return {str(r[0]): str(r[1]) for r in rows}

    async def save_study_artifact(
        self, transcript_id: int, kind: str, content_json: str
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO study_artifacts (transcript_id, kind, content_json, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(transcript_id, kind) DO UPDATE SET
                content_json = excluded.content_json,
                created_at = excluded.created_at
            """,
            (transcript_id, kind, content_json, _utc_now_iso()),
        )
        await self.conn.commit()

    # --- Jobs ---

    async def create_job(
        self,
        user_id: int,
        chat_id: int,
        source_type: str,
        source_domain: str | None,
        canonical_url_hash: str | None,
        source_label: str | None,
        quota_charged: bool = False,
        telegram_file_id: str | None = None,
    ) -> int:
        now = _utc_now_iso()
        cur = await self.conn.execute(
            """
            INSERT INTO jobs (
                user_id, chat_id, source_type, source_domain, canonical_url_hash,
                source_label, telegram_file_id, state, quota_charged,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?)
            """,
            (
                user_id,
                chat_id,
                source_type,
                source_domain,
                canonical_url_hash,
                source_label,
                telegram_file_id,
                1 if quota_charged else 0,
                now,
                now,
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def get_job(self, job_id: int) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def has_active_job(self, user_id: int) -> bool:
        placeholders = ",".join("?" for _ in INFLIGHT_STATES)
        val = await self.fetch_scalar(
            f"SELECT 1 FROM jobs WHERE user_id = ? AND state IN ({placeholders}) LIMIT 1",
            (user_id, *INFLIGHT_STATES),
        )
        return val is not None

    async def set_progress_message_id(self, job_id: int, message_id: int) -> None:
        await self.conn.execute(
            "UPDATE jobs SET progress_message_id = ?, updated_at = ? WHERE id = ?",
            (message_id, _utc_now_iso(), job_id),
        )
        await self.conn.commit()

    async def clear_telegram_file_id(self, job_id: int) -> None:
        await self.conn.execute(
            "UPDATE jobs SET telegram_file_id = NULL, updated_at = ? WHERE id = ?",
            (_utc_now_iso(), job_id),
        )
        await self.conn.commit()

    async def update_job_state(
        self,
        job_id: int,
        state: str,
        *,
        transcript_id: int | None = None,
        cache_hit_level: int | None = None,
        error_code: str | None = None,
        error_detail_safe: str | None = None,
    ) -> None:
        now = _utc_now_iso()
        fields = ["state = ?", "updated_at = ?"]
        params: list[Any] = [state, now]
        if state == "RESOLVING":
            fields.append("started_at = COALESCE(started_at, ?)")
            params.append(now)
        if state in TERMINAL_STATES:
            fields.append("finished_at = ?")
            params.append(now)
        if transcript_id is not None:
            fields.append("transcript_id = ?")
            params.append(transcript_id)
        if cache_hit_level is not None:
            fields.append("cache_hit_level = ?")
            params.append(cache_hit_level)
        if error_code is not None:
            fields.append("error_code = ?")
            params.append(error_code)
        if error_detail_safe is not None:
            fields.append("error_detail_safe = ?")
            params.append(error_detail_safe[:500])
        params.append(job_id)
        await self.conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", params)
        await self.conn.commit()

    async def recover_stale_jobs(self) -> list[dict[str, Any]]:
        """Marks orphaned in-flight jobs after abrupt shutdown as FAILED and refunds quota."""
        placeholders = ",".join("?" for _ in INFLIGHT_STATES)
        async with self.conn.execute(
            f"SELECT * FROM jobs WHERE state IN ({placeholders})", INFLIGHT_STATES
        ) as cur:
            stale = [dict(r) for r in await cur.fetchall()]
        now = _utc_now_iso()
        for job in stale:
            await self.conn.execute(
                """
                UPDATE jobs
                SET state = 'FAILED', error_code = 'SERVER_RESTARTED',
                    error_detail_safe = 'Process restarted while job was running',
                    finished_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, job["id"]),
            )
            if job.get("quota_charged"):
                await self.refund_quota(int(job["user_id"]))
        await self.conn.commit()
        return stale

    # --- Shared Content Cache (Copy-on-Hit Per-User Isolation) ---

    async def get_content_cache(
        self, cache_key: str, pipeline_version: str
    ) -> dict[str, Any] | None:
        async with self.conn.execute(
            """
            SELECT * FROM content_cache
            WHERE cache_key = ? AND pipeline_version = ?
            LIMIT 1
            """,
            (cache_key, pipeline_version),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def upsert_content_cache(
        self,
        *,
        cache_key: str,
        pipeline_version: str,
        source_title: str | None,
        duration_sec: float,
        language: str,
        transcript_text: str,
        transcript_json: str,
        summary_json: str,
    ) -> None:
        now = _utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO content_cache (
                cache_key, pipeline_version, source_title, duration_sec, language,
                transcript_text, transcript_json, summary_json, hit_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(cache_key, pipeline_version) DO UPDATE SET
                source_title = excluded.source_title,
                duration_sec = excluded.duration_sec,
                language = excluded.language,
                transcript_text = excluded.transcript_text,
                transcript_json = excluded.transcript_json,
                summary_json = excluded.summary_json
            """,
            (
                cache_key,
                pipeline_version,
                source_title,
                duration_sec,
                language,
                transcript_text,
                transcript_json,
                summary_json,
                now,
            ),
        )
        await self.conn.commit()

    async def record_content_cache_hit(
        self, cache_key: str, pipeline_version: str
    ) -> int:
        now = _utc_now_iso()
        await self.conn.execute(
            """
            UPDATE content_cache
            SET hit_count = hit_count + 1, last_hit_at = ?
            WHERE cache_key = ? AND pipeline_version = ?
            """,
            (now, cache_key, pipeline_version),
        )
        await self.conn.commit()
        val = await self.fetch_scalar(
            "SELECT hit_count FROM content_cache WHERE cache_key = ? AND pipeline_version = ?",
            (cache_key, pipeline_version),
        )
        return int(val or 0)

    async def clone_from_content_cache(
        self,
        *,
        user_id: int,
        chat_id: int,
        source_type: str,
        source_domain: str,
        source_label: str,
        cache_row: dict[str, Any],
        existing_job_id: int | None = None,
    ) -> tuple[int, int, dict[str, Any] | None, bool]:
        """Clones shared cache entry into private per-user job, transcript, artifacts, and FTS5."""
        from lectra.cache.content_cache import hash_copy_audio_sha
        from lectra.export.formatter import artifact_to_markdown

        cache_key = str(cache_row["cache_key"])
        version = str(cache_row["pipeline_version"])
        now = _utc_now_iso()

        if existing_job_id is not None:
            job_id = existing_job_id
        else:
            job_id = await self.create_job(
                user_id=user_id,
                chat_id=chat_id,
                source_type=source_type,
                source_domain=source_domain,
                canonical_url_hash=None,
                source_label=source_label,
                quota_charged=False,
            )

        plain_text = str(cache_row.get("transcript_text") or "")
        segments_json = str(cache_row.get("transcript_json") or "[]")
        lang = str(cache_row.get("language") or "fa")
        duration = float(cache_row.get("duration_sec") or 0.0)
        title = str(cache_row.get("source_title") or source_label or f"جلسه #{job_id}")
        copy_sha = hash_copy_audio_sha(cache_key, version, user_id, job_id)
        word_count = len(plain_text.split())

        transcript_id = await self.save_transcript(
            audio_sha256=copy_sha,
            scope_owner_id=user_id,
            canonical_url_hash=None,
            source_domain=source_domain,
            title=title,
            duration_sec=duration,
            detected_lang=lang,
            lang_confidence=1.0,
            asr_backend="content-cache",
            asr_model=version,
            plain_text=plain_text,
            segments_json=segments_json,
            word_count=word_count,
            processing_ms=0,
        )

        try:
            bundle = json.loads(str(cache_row.get("summary_json") or "{}"))
        except json.JSONDecodeError:
            bundle = {}

        kp_json: dict[str, Any] | None = None
        has_llm = False
        t_sha = compute_sha256_text(plain_text)

        for mode in ("key_points", "exam_points", "si_digest", "translation_fa"):
            mode_data = bundle.get(mode)
            if not isinstance(mode_data, dict):
                continue
            if mode == "key_points":
                kp_json = mode_data
                has_llm = True
            base_key = compute_l2_cache_key(t_sha, version, mode, "fa")
            salted_key = compute_sha256_text(f"{base_key}:t{transcript_id}")
            await self.save_artifact(
                cache_key=salted_key,
                transcript_id=transcript_id,
                task_mode=mode,
                prompt_version=version,
                target_lang="fa",
                provider="content-cache",
                model_id=version,
                content_md=artifact_to_markdown(mode, mode_data),
                content_json=json.dumps(mode_data, ensure_ascii=False),
            )

        for kind in ("quiz", "cheat_sheet", "anki"):
            study_data = bundle.get(kind)
            if isinstance(study_data, dict):
                await self.save_study_artifact(
                    transcript_id, kind, json.dumps(study_data, ensure_ascii=False)
                )

        await self.conn.execute(
            """
            UPDATE jobs
            SET state = 'COMPLETED', transcript_id = ?, cache_hit_level = 2,
                quota_charged = 0, finished_at = ?, updated_at = ?
            WHERE id = ? AND user_id = ?
            """,
            (transcript_id, now, now, job_id, user_id),
        )
        await self.conn.commit()
        return job_id, transcript_id, kp_json, has_llm

    async def delete_user_job(self, user_id: int, job_id: int) -> bool:
        """Strictly deletes a user's job and their private cloned transcript + FTS5 entry."""
        job = await self.get_job(job_id)
        if job is None or int(job["user_id"]) != user_id:
            return False
        tid = job.get("transcript_id")
        await self.conn.execute("DELETE FROM jobs WHERE id = ? AND user_id = ?", (job_id, user_id))
        if tid is not None:
            tid_i = int(tid)
            t_row = await self.get_transcript(tid_i)
            if t_row is not None and t_row.get("scope_owner_id") == user_id:
                refs = await self.fetch_scalar(
                    "SELECT COUNT(*) FROM jobs WHERE transcript_id = ?", (tid_i,)
                )
                if int(refs or 0) == 0:
                    await self.conn.execute(
                        "DELETE FROM transcripts_fts WHERE CAST(transcript_id AS INTEGER) = ?",
                        (tid_i,),
                    )
                    await self.conn.execute(
                        "DELETE FROM transcripts WHERE id = ? AND scope_owner_id = ?",
                        (tid_i, user_id),
                    )
        await self.conn.commit()
        return True

    # --- Clean Chat Preferences & Tracked Ephemeral Messages ---

    async def get_clean_chat_mode(self, user_id: int) -> str:
        async with self.conn.execute(
            "SELECT clean_chat_mode FROM users WHERE telegram_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None or not row[0]:
            return "smart"
        mode = str(row[0]).strip().lower()
        return mode if mode in VALID_CLEAN_CHAT_MODES else "smart"

    async def set_clean_chat_mode(self, user_id: int, mode: str) -> str:
        norm = (mode or "").strip().lower()
        if norm not in VALID_CLEAN_CHAT_MODES:
            raise ValueError(f"Unsupported clean_chat_mode: {mode}")
        now = _utc_now_iso()
        await self.conn.execute(
            "UPDATE users SET clean_chat_mode = ?, last_seen_at = ? WHERE telegram_id = ?",
            (norm, now, user_id),
        )
        await self.conn.commit()
        return norm

    async def track_message(
        self,
        *,
        user_id: int,
        chat_id: int,
        message_id: int,
        role: str,
        delete_at: str | None = None,
    ) -> None:
        if role not in VALID_MESSAGE_ROLES:
            raise ValueError(f"Unsupported message role: {role}")
        now = _utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO tracked_messages (user_id, chat_id, message_id, role, delete_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                user_id = excluded.user_id,
                role = excluded.role,
                delete_at = excluded.delete_at
            """,
            (user_id, chat_id, message_id, role, delete_at, now),
        )
        await self.conn.commit()

    async def get_tracked_message(self, chat_id: int, message_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM tracked_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def list_tracked_message_ids(
        self,
        user_id: int,
        chat_id: int,
        *,
        roles: tuple[str, ...] | list[str] | None = None,
    ) -> list[int]:
        if roles:
            placeholders = ",".join("?" for _ in roles)
            query = (
                f"SELECT message_id FROM tracked_messages "
                f"WHERE user_id = ? AND chat_id = ? AND role IN ({placeholders}) "
                f"ORDER BY id ASC"
            )
            params: tuple[Any, ...] = (user_id, chat_id, *roles)
        else:
            query = (
                "SELECT message_id FROM tracked_messages "
                "WHERE user_id = ? AND chat_id = ? ORDER BY id ASC"
            )
            params = (user_id, chat_id)
        async with self.conn.execute(query, params) as cur:
            return [int(r[0]) for r in await cur.fetchall()]

    async def delete_tracked_records(self, chat_id: int, message_ids: list[int]) -> None:
        if not message_ids:
            return
        placeholders = ",".join("?" for _ in message_ids)
        await self.conn.execute(
            f"DELETE FROM tracked_messages WHERE chat_id = ? AND message_id IN ({placeholders})",
            (chat_id, *message_ids),
        )
        await self.conn.commit()

    async def list_due_tracked_messages(
        self, now_iso: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT id, user_id, chat_id, message_id, role, delete_at
            FROM tracked_messages
            WHERE delete_at IS NOT NULL AND delete_at <= ?
            ORDER BY delete_at ASC
            LIMIT ?
            """,
            (now_iso, max(1, limit)),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # --- LLM Token & Cost Telemetry ---

    async def record_llm_usage(
        self,
        *,
        task_mode: str,
        provider: str,
        model_id: str,
        input_tokens: int,
        output_tokens: int,
        est_cost_usd: float,
        latency_ms: int = 0,
        user_id: int | None = None,
        job_id: int | None = None,
        transcript_id: int | None = None,
    ) -> None:
        now = _utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO llm_usage_logs (
                user_id, job_id, transcript_id, task_mode, provider, model_id,
                input_tokens, output_tokens, est_cost_usd, latency_ms, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                job_id,
                transcript_id,
                task_mode,
                provider,
                model_id,
                max(0, int(input_tokens or 0)),
                max(0, int(output_tokens or 0)),
                max(0.0, float(est_cost_usd or 0.0)),
                max(0, int(latency_ms or 0)),
                now,
            ),
        )
        await self.conn.commit()

    async def get_job_usage_totals(self, job_id: int) -> dict[str, Any]:
        async with self.conn.execute(
            """
            SELECT
                COUNT(*) AS calls,
                COALESCE(SUM(input_tokens), 0) AS in_tok,
                COALESCE(SUM(output_tokens), 0) AS out_tok,
                COALESCE(SUM(est_cost_usd), 0.0) AS est_cost_usd
            FROM llm_usage_logs
            WHERE job_id = ?
            """,
            (job_id,),
        ) as cur:
            row = await cur.fetchone()
        async with self.conn.execute(
            """
            SELECT provider, model_id
            FROM llm_usage_logs
            WHERE job_id = ?
            ORDER BY id DESC LIMIT 1
            """,
            (job_id,),
        ) as cur:
            last = await cur.fetchone()
        return {
            "calls": int(row["calls"]) if row else 0,
            "in_tok": int(row["in_tok"]) if row else 0,
            "out_tok": int(row["out_tok"]) if row else 0,
            "est_cost_usd": float(row["est_cost_usd"]) if row else 0.0,
            "provider": str(last["provider"]) if last else "none",
            "model_id": str(last["model_id"]) if last else "none",
        }

    async def get_usage_report(self, *, user_id: int | None = None) -> dict[str, Any]:
        where = "WHERE user_id = ?" if user_id is not None else ""
        params: tuple[Any, ...] = (user_id,) if user_id is not None else ()
        async with self.conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_calls,
                COUNT(DISTINCT transcript_id) AS lectures,
                COALESCE(SUM(input_tokens), 0) AS total_in,
                COALESCE(SUM(output_tokens), 0) AS total_out,
                COALESCE(SUM(est_cost_usd), 0.0) AS total_cost
            FROM llm_usage_logs
            {where}
            """,
            params,
        ) as cur:
            totals = await cur.fetchone()

        async with self.conn.execute(
            f"""
            SELECT
                provider,
                model_id,
                COUNT(*) AS calls,
                COALESCE(SUM(input_tokens), 0) AS in_tok,
                COALESCE(SUM(output_tokens), 0) AS out_tok,
                COALESCE(SUM(est_cost_usd), 0.0) AS cost_usd
            FROM llm_usage_logs
            {where}
            GROUP BY provider, model_id
            ORDER BY cost_usd DESC, calls DESC
            """,
            params,
        ) as cur:
            by_provider = [dict(r) for r in await cur.fetchall()]

        lectures = int(totals["lectures"]) if totals else 0
        total_in = int(totals["total_in"]) if totals else 0
        total_out = int(totals["total_out"]) if totals else 0
        total_cost = float(totals["total_cost"]) if totals else 0.0
        denom = lectures if lectures > 0 else 1
        return {
            "total_calls": int(totals["total_calls"]) if totals else 0,
            "lectures": lectures,
            "total_in": total_in,
            "total_out": total_out,
            "total_cost_usd": total_cost,
            "avg_in_per_lecture": round(total_in / denom) if lectures > 0 else 0,
            "avg_out_per_lecture": round(total_out / denom) if lectures > 0 else 0,
            "avg_cost_per_lecture": (total_cost / denom) if lectures > 0 else 0.0,
            "by_provider": by_provider,
        }

    # --- Per-User Quota Overrides & Admin Audit Queries ---

    async def get_user_quota_override(self, user_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM user_quotas WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def set_user_limit_override(
        self, user_id: int, daily_limit_override: int | None
    ) -> None:
        now = _utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO user_quotas (user_id, daily_limit_override, is_blocked, updated_at)
            VALUES (?, ?, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                daily_limit_override = excluded.daily_limit_override,
                updated_at = excluded.updated_at
            """,
            (user_id, daily_limit_override, now),
        )
        await self.conn.commit()

    async def set_user_blocked(self, user_id: int, is_blocked: bool) -> None:
        now = _utc_now_iso()
        flag = 1 if is_blocked else 0
        await self.conn.execute(
            """
            INSERT INTO user_quotas (user_id, daily_limit_override, is_blocked, updated_at)
            VALUES (?, NULL, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                is_blocked = excluded.is_blocked,
                updated_at = excluded.updated_at
            """,
            (user_id, flag, now),
        )
        await self.conn.execute(
            "UPDATE users SET is_banned = ?, last_seen_at = ? WHERE telegram_id = ?",
            (flag, now, user_id),
        )
        await self.conn.commit()

    async def count_user_jobs_today(self, user_id: int) -> int:
        day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        val = await self.fetch_scalar(
            """
            SELECT COUNT(*) FROM jobs
            WHERE user_id = ? AND created_at >= ? AND state NOT IN ('CANCELLED', 'FAILED')
            """,
            (user_id, day_start),
        )
        return int(val or 0)

    async def list_recent_users(self, limit: int = 10) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT
                u.telegram_id,
                u.username,
                u.first_name,
                u.last_seen_at,
                u.is_banned,
                q.daily_limit_override,
                COALESCE(q.is_blocked, 0) AS is_blocked,
                (SELECT COUNT(*) FROM jobs j WHERE j.user_id = u.telegram_id) AS job_count
            FROM users u
            LEFT JOIN user_quotas q ON q.user_id = u.telegram_id
            ORDER BY u.last_seen_at DESC
            LIMIT ?
            """,
            (max(1, limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def list_recent_jobs_admin(self, limit: int = 12) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT
                j.id,
                j.user_id,
                j.source_type,
                j.source_label,
                j.state,
                j.created_at,
                COALESCE(SUM(l.input_tokens), 0) AS in_tok,
                COALESCE(SUM(l.output_tokens), 0) AS out_tok,
                COALESCE(SUM(l.est_cost_usd), 0.0) AS est_cost_usd
            FROM jobs j
            LEFT JOIN llm_usage_logs l ON l.job_id = j.id
            GROUP BY j.id
            ORDER BY j.id DESC
            LIMIT ?
            """,
            (max(1, limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_usage_by_user(self, limit: int = 10) -> list[dict[str, Any]]:
        async with self.conn.execute(
            """
            SELECT
                l.user_id,
                u.username,
                u.first_name,
                COUNT(*) AS calls,
                COALESCE(SUM(l.input_tokens), 0) AS in_tok,
                COALESCE(SUM(l.output_tokens), 0) AS out_tok,
                COALESCE(SUM(l.est_cost_usd), 0.0) AS cost_usd
            FROM llm_usage_logs l
            LEFT JOIN users u ON u.telegram_id = l.user_id
            WHERE l.user_id IS NOT NULL
            GROUP BY l.user_id
            ORDER BY cost_usd DESC, in_tok DESC
            LIMIT ?
            """,
            (max(1, limit),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_admin_user_inspection(self, user_id: int) -> dict[str, Any] | None:
        user = await self.get_user(user_id)
        if user is None:
            return None
        qo = await self.get_user_quota_override(user_id)
        jobs_today = await self.count_user_jobs_today(user_id)
        total_jobs = int(
            await self.fetch_scalar("SELECT COUNT(*) FROM jobs WHERE user_id = ?", (user_id,)) or 0
        )
        usage = await self.get_usage_report(user_id=user_id)
        async with self.conn.execute(
            """
            SELECT id, source_type, source_label, state, created_at
            FROM jobs
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 5
            """,
            (user_id,),
        ) as cur:
            recent_jobs = [dict(r) for r in await cur.fetchall()]
        return {
            "user": user,
            "override": qo,
            "jobs_today": jobs_today,
            "total_jobs": total_jobs,
            "usage": usage,
            "recent_jobs": recent_jobs,
        }
