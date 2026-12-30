"""Application settings loaded from environment / .env."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_LLM_PROVIDER_ORDER = "groq,gemini,freemodel,avalai"


def _parse_key_csv(raw: str) -> list[str]:
    """Splits comma-separated API keys, stripping whitespace and surrounding quotes."""
    out: list[str] = []
    for part in (raw or "").split(","):
        cleaned = part.strip().strip('"').strip("'").strip()
        if cleaned:
            out.append(cleaned)
    return out


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Telegram
    telegram_bot_token: str = ""
    telegram_use_local_api: bool = False
    telegram_local_api_url: str = "http://telegram-bot-api:8081"
    telegram_api_id: str = ""
    telegram_api_hash: str = ""
    local_bot_api_data_root: Path = Path("/var/lib/telegram-bot-api")

    # Split outbound proxy (optional)
    outbound_proxy_url: str = ""
    outbound_proxy_domains: str = (
        "api.telegram.org,"
        "generativelanguage.googleapis.com,api.groq.com,openrouter.ai,freemodel.in"
    )
    allow_vpn_fake_ip: bool = False

    # Shared Content Cache
    content_cache_enabled: bool = True
    content_cache_version: str = "v1"

    # Storage & Limits
    database_path: Path = Path("/data/lectra.db")
    tmp_dir: Path = Path("/tmp/lectra")
    model_dir: Path = Path("/models")
    max_duration_sec: int = 9000
    max_url_filesize_mb: int = 200
    max_upload_public_mb: int = 20
    max_upload_local_mb: int = 200
    max_wav_size_mb: int = 300
    weekly_quota_default: int = 3
    user_cooldown_sec: float = 10.0
    max_concurrent_jobs: int = Field(default=1, ge=1, le=2)
    orphan_tmp_max_age_min: int = 60

    # ASR
    asr_backend: str = "auto"
    tinyasr_bin: Path = Path("/usr/local/bin/tinyasr-cli")
    tinyasr_asr_pack: str = "en-fa.tzf"
    tinyasr_threads: int = Field(default=4, ge=1, le=16)
    tinyasr_chunk_sec: int = Field(default=30, ge=5, le=120)
    asr_timeout_sec: int = 1800
    faster_whisper_model: str = "small"
    groq_whisper_model: str = "whisper-large-v3-turbo"
    groq_whisper_bitrate: str = "24k"
    groq_whisper_max_mb: int = 24
    groq_whisper_chunk_concurrency: int = Field(default=2, ge=1, le=4)

    # Media Download
    ytdlp_concurrent_fragments: int = Field(default=6, ge=1, le=16)

    # LLM Router
    llm_provider_order: str = DEFAULT_LLM_PROVIDER_ORDER
    llm_timeout_sec: float = 45.0
    llm_max_retries: int = Field(default=1, ge=0, le=3)
    llm_max_concurrency: int = Field(default=3, ge=1, le=8)
    llm_chunk_target_tokens: int = 16000
    llm_fallback_chunk_target_tokens: int = 2000
    llm_chunk_overlap_tokens: int = 250
    llm_rate_limit_cooldown_sec: float = 60.0
    llm_groq_pacing_sec: float = 0.6
    gemini_api_keys: str = ""
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_fallback_model: str = "gemini-2.5-flash-lite"
    gemini_timeout_sec: float = 30.0
    avalai_api_key: str = ""
    avalai_base_url: str = "https://api.avalai.ir/v1"
    avalai_model: str = "gpt-5.4-mini"
    avalai_timeout_sec: float = 85.0
    avalai_use_proxy: bool = False
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    groq_timeout_sec: float = 25.0
    openrouter_api_key: str = ""
    openrouter_model: str = "google/gemini-2.0-flash-exp:free"
    openrouter_timeout_sec: float = 35.0
    freemodel_in_api_key: str = ""
    freemodel_base_url: str = "https://freemodel.in/v1"
    freemodel_model: str = "deepseek-v4.1-flash-1017"
    freemodel_chunk_target_tokens: int = 5500
    freemodel_timeout_sec: float = 35.0
    ollama_base_url: str = ""
    ollama_model: str = "qwen2.5:7b"
    # Telemetry & Admin
    admin_user_ids: str = "5242528945"
    llm_pricing_json: str = ""

    # Export
    typst_bin: Path = Path("/usr/local/bin/typst")
    fonts_dir: Path = Path("/app/assets/fonts")
    pdf_template_path: Path = Path("/app/assets/templates/lecture_pdf.typ")
    pdf_timeout_sec: float = 30.0
    export_cache_dir: Path | None = None

    # Telegram Mini App (optional)
    webapp_url: str = ""
    webapp_init_data_max_age_sec: int = 86400

    # Logging
    log_level: str = "INFO"

    @property
    def resolved_export_cache_dir(self) -> Path:
        return self.export_cache_dir or (self.database_path.parent / "exports_cache")

    @property
    def safe_webapp_url(self) -> str:
        raw = self.webapp_url.strip()
        if not raw:
            return ""
        parsed = urlparse(raw)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return ""
        if parsed.username is not None or parsed.password is not None:
            return ""
        return raw

    @property
    def outbound_proxy_domain_tuple(self) -> tuple[str, ...]:
        return tuple(d.strip().lower() for d in self.outbound_proxy_domains.split(",") if d.strip())

    @property
    def gemini_api_key_list(self) -> list[str]:
        """Parses comma-separated keys from GEMINI_API_KEYS and GEMINI_API_KEY (deduped)."""
        parsed: list[str] = []
        seen: set[str] = set()
        for source in (self.gemini_api_keys, self.gemini_api_key):
            for key in _parse_key_csv(source):
                if key not in seen:
                    seen.add(key)
                    parsed.append(key)
        return parsed

    @property
    def admin_user_id_set(self) -> frozenset[int]:
        ids: set[int] = set()
        for tok in self.admin_user_ids.split(","):
            raw = tok.strip()
            if raw.isdigit():
                ids.add(int(raw))
        return frozenset(ids)

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and int(user_id) in self.admin_user_id_set

    @property
    def parsed_llm_pricing(self) -> dict[str, tuple[float, float]]:
        from lectra.llm.telemetry import parse_pricing_overrides

        return parse_pricing_overrides(self.llm_pricing_json)

    @property
    def llm_provider_order_list(self) -> list[str]:
        items = [p.strip().lower() for p in self.llm_provider_order.split(",") if p.strip()]
        return items or [p.strip().lower() for p in DEFAULT_LLM_PROVIDER_ORDER.split(",")]

    @property
    def max_upload_mb(self) -> int:
        return self.max_upload_local_mb if self.telegram_use_local_api else self.max_upload_public_mb

    @property
    def effective_concurrency(self) -> int:
        if self.asr_backend == "faster_whisper":
            return 1
        return self.max_concurrent_jobs
