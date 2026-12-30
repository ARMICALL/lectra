PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    telegram_id         INTEGER PRIMARY KEY,
    username            TEXT,
    first_name          TEXT,
    role                TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
    weekly_quota_limit  INTEGER NOT NULL DEFAULT 3,
    weekly_used         INTEGER NOT NULL DEFAULT 0,
    quota_window_start  TEXT NOT NULL,
    is_banned           INTEGER NOT NULL DEFAULT 0 CHECK (is_banned IN (0, 1)),
    clean_chat_mode     TEXT NOT NULL DEFAULT 'smart'
                        CHECK (clean_chat_mode IN ('smart', 'auto_1m', 'auto_5m', 'manual')),
    created_at          TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transcripts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    audio_sha256        TEXT NOT NULL,
    scope_owner_id      INTEGER,
    canonical_url_hash  TEXT,
    source_domain       TEXT,
    title               TEXT,
    duration_sec        REAL NOT NULL,
    detected_lang       TEXT NOT NULL,
    lang_confidence     REAL,
    asr_backend         TEXT NOT NULL,
    asr_model           TEXT NOT NULL,
    transcript_sha256   TEXT NOT NULL,
    plain_text          TEXT NOT NULL,
    segments_json       TEXT NOT NULL,
    word_count          INTEGER NOT NULL,
    processing_ms       INTEGER NOT NULL,
    created_at          TEXT NOT NULL,
    FOREIGN KEY (scope_owner_id) REFERENCES users(telegram_id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_transcripts_public_audio
    ON transcripts(audio_sha256, asr_model) WHERE scope_owner_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_transcripts_private_audio
    ON transcripts(audio_sha256, asr_model, scope_owner_id) WHERE scope_owner_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_transcripts_canonical_url
    ON transcripts(canonical_url_hash) WHERE canonical_url_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS artifacts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    cache_key           TEXT NOT NULL UNIQUE,
    transcript_id       INTEGER NOT NULL,
    task_mode           TEXT NOT NULL CHECK (task_mode IN (
                            'key_points', 'translation_fa', 'si_digest', 'exam_points'
                        )),
    prompt_version      TEXT NOT NULL,
    target_lang         TEXT NOT NULL DEFAULT 'fa',
    provider            TEXT NOT NULL,
    model_id            TEXT NOT NULL,
    content_md          TEXT NOT NULL,
    content_json        TEXT,
    input_tokens        INTEGER,
    output_tokens       INTEGER,
    latency_ms          INTEGER,
    created_at          TEXT NOT NULL,
    FOREIGN KEY (transcript_id) REFERENCES transcripts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_artifacts_transcript_mode
    ON artifacts(transcript_id, task_mode);

CREATE TABLE IF NOT EXISTS jobs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id             INTEGER NOT NULL,
    chat_id             INTEGER NOT NULL,
    progress_message_id INTEGER,
    source_type         TEXT NOT NULL CHECK (source_type IN ('url', 'upload')),
    source_domain       TEXT,
    canonical_url_hash  TEXT,
    source_label        TEXT,
    telegram_file_id    TEXT,
    state               TEXT NOT NULL CHECK (state IN (
                            'QUEUED', 'RESOLVING', 'NORMALIZING',
                            'TRANSCRIBING', 'PROCESSING_LLM',
                            'COMPLETED', 'FAILED', 'CANCELLED'
                        )),
    cache_hit_level     INTEGER NOT NULL DEFAULT 0 CHECK (cache_hit_level IN (0, 1, 2)),
    transcript_id       INTEGER,
    error_code          TEXT,
    error_detail_safe   TEXT,
    retry_count         INTEGER NOT NULL DEFAULT 0,
    quota_charged       INTEGER NOT NULL DEFAULT 0 CHECK (quota_charged IN (0, 1)),
    created_at          TEXT NOT NULL,
    started_at          TEXT,
    finished_at         TEXT,
    updated_at          TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(telegram_id) ON DELETE CASCADE,
    FOREIGN KEY (transcript_id) REFERENCES transcripts(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_user_created ON jobs(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_jobs_inflight_url
    ON jobs(canonical_url_hash, state) WHERE canonical_url_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS study_artifacts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    transcript_id   INTEGER NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('quiz', 'cheat_sheet', 'anki')),
    content_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE(transcript_id, kind),
    FOREIGN KEY (transcript_id) REFERENCES transcripts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_study_artifacts_transcript_kind
    ON study_artifacts(transcript_id, kind);

CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(
    transcript_id UNINDEXED,
    title,
    summary,
    plain_text,
    tokenize='unicode61 remove_diacritics 0'
);

CREATE TABLE IF NOT EXISTS content_cache (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    cache_key         TEXT NOT NULL,
    pipeline_version  TEXT NOT NULL,
    source_title      TEXT,
    duration_sec      REAL NOT NULL DEFAULT 0.0,
    language          TEXT NOT NULL DEFAULT 'fa',
    transcript_text   TEXT NOT NULL,
    transcript_json   TEXT NOT NULL,
    summary_json      TEXT NOT NULL DEFAULT '{}',
    hit_count         INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    last_hit_at       TEXT,
    UNIQUE(cache_key, pipeline_version)
);

CREATE INDEX IF NOT EXISTS idx_content_cache_lookup
    ON content_cache(cache_key, pipeline_version);

CREATE TABLE IF NOT EXISTS tracked_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('panel', 'status', 'artifact', 'qa', 'user_input')),
    delete_at   TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE(chat_id, message_id),
    FOREIGN KEY (user_id) REFERENCES users(telegram_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tracked_messages_user_role
    ON tracked_messages(user_id, role);
CREATE INDEX IF NOT EXISTS idx_tracked_messages_due
    ON tracked_messages(delete_at) WHERE delete_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS llm_usage_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER,
    job_id        INTEGER,
    transcript_id INTEGER,
    task_mode     TEXT NOT NULL,
    provider      TEXT NOT NULL,
    model_id      TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    est_cost_usd  REAL NOT NULL DEFAULT 0.0,
    latency_ms    INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_logs_job ON llm_usage_logs(job_id);
CREATE INDEX IF NOT EXISTS idx_llm_usage_logs_provider ON llm_usage_logs(provider, model_id);
CREATE INDEX IF NOT EXISTS idx_llm_usage_logs_user ON llm_usage_logs(user_id);

CREATE TABLE IF NOT EXISTS user_quotas (
    user_id              INTEGER PRIMARY KEY,
    daily_limit_override INTEGER,
    is_blocked           INTEGER NOT NULL DEFAULT 0 CHECK (is_blocked IN (0, 1)),
    updated_at           TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(telegram_id) ON DELETE CASCADE
);
