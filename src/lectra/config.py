"""Application settings loaded from environment / .env."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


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
        "generativelanguage.googleapis.com,api.groq.com,openrouter.ai"
    )
    allow_vpn_fake_ip: bool = False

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
    asr_backend: str = "tinyasr_cli"
    tinyasr_bin: Path = Path("/usr/local/bin/tinyasr-cli")
    tinyasr_asr_pack: str = "en-fa.tzf"
    tinyasr_threads: int = Field(default=4, ge=1, le=16)
    tinyasr_chunk_sec: int = Field(default=30, ge=5, le=120)
    asr_timeout_sec: int = 1800
    faster_whisper_model: str = "small"

    # LLM Router
    llm_provider_order: str = "gemini,groq,openrouter,ollama"
    llm_timeout_sec: float = 90.0
    llm_chunk_target_tokens: int = 16000
    llm_fallback_chunk_target_tokens: int = 4500
    llm_chunk_overlap_tokens: int = 250
    gemini_api_key: str = ""
    gemini_model: str = "gemini-helium"
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    openrouter_api_key: str = ""
    openrouter_model: str = "google/gemini-2.0-flash-exp:free"
    ollama_base_url: str = ""
    ollama_model: str = "qwen2.5:7b"

    # Export
    typst_bin: Path = Path("/usr/local/bin/typst")
    fonts_dir: Path = Path("/app/assets/fonts")
    pdf_template_path: Path = Path("/app/assets/templates/lecture_pdf.typ")
    pdf_timeout_sec: float = 30.0

    # Telegram Mini App (optional)
    webapp_url: str = ""
    webapp_init_data_max_age_sec: int = 86400

    # Logging
    log_level: str = "INFO"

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
    def llm_provider_order_list(self) -> list[str]:
        return [p.strip().lower() for p in self.llm_provider_order.split(",") if p.strip()]

    @property
    def max_upload_mb(self) -> int:
        return self.max_upload_local_mb if self.telegram_use_local_api else self.max_upload_public_mb

    @property
    def effective_concurrency(self) -> int:
        if self.asr_backend == "faster_whisper":
            return 1
        return self.max_concurrent_jobs
