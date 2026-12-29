# Lectra — Security-First Lecture Assistant (Telegram Bot + Mini App)

![UI Language: Persian RTL](https://img.shields.io/badge/UI-Persian%20RTL-0ea5e9)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776ab)
![Rust Sidecar](https://img.shields.io/badge/ASR-Rust%20tinyasr--cli-dea584)
![License: MIT](https://img.shields.io/badge/License-MIT-16a34a)

Lectra is a fast, low-cost, security-first **Telegram Bot + Telegram Mini App ("Lectra Study Hub")** that turns recorded university classes (BigBlueButton/LMS recordings, Aparat, direct media or HLS/`m3u8` URLs, and uploaded voice/audio/video files) into accurate transcripts, Persian translations, structured study notes, interactive quizzes, flashcards, and editable exports.

> **معرفی کوتاه (فارسی):** **لکترا** یک دستیار هوشمند و امن برای دانشجویان است که فایل‌های صوتی/ویدئویی یا لینک کلاس‌های ضبط‌شده (BigBlueButton، آپارات و لینک مستقیم رسانه) را به متن دقیق، ترجمه فارسی، خلاصه اجرایی، تقلب‌نامه شب امتحان، کوییز تعاملی، فلش‌کارت Anki و خروجی PDF/Word راست‌به‌چپ تبدیل می‌کند — هم در محیط چت تلگرام و هم در مینی‌اپ **Lectra Study Hub** با فونت وزیرمتن.

## Core Features

### Telegram Bot (`aiogram` 3.x, Persian RTL)
- **App-like interactive menus:** In-place `edit_message_text` navigation across Main Menu, 2-step New Processing wizard, Quota & Stats dashboard (with progress bar & reset countdown), paginated History, 3-step Guide, and About/Privacy.
- **Zero-friction ingestion:** Send or forward a supported link or media file at any time without opening the menu. Cancel (`لغو عملیات`) stops processing atomically, refunds quota exactly once, and returns straight to the Main Menu without stale worker edits overwriting it.
- **Smart transcription & translation:** Isolated Rust `tinyasr-cli` sidecar (`en-fa.tzf` / `fa.tzf` INT4 Zipformer + Silero VAD + `tinylid` + `tinypar`) with automatic Persian translation for non-Persian lectures and `faster-whisper` fallback support.
- **Interactive study tools:**
  - **Native Telegram Quiz:** 5 Persian MCQs sent via `bot.send_poll(..., type="quiz", is_anonymous=False)` with explanations and strict poll-limit validation.
  - **Exam Cheat Sheet (`تقلب‌نامه شب امتحان`):** High-yield definitions, formulas, exam traps, and comparisons.
  - **Chat with Lecture:** Grounded Q&A session (30-min TTL, rolling 3-turn memory, cooldown rate limit) that passes URLs, uploads, and `/commands` through without hijacking.
- **Global full-text search (`/search`):** SQLite **FTS5** search across titles, summaries, and transcripts with query sanitization, highlighted Persian snippets, and direct jump buttons.
- **Rich exports:** `.txt`, `.md`, `.srt` subtitles, **sandboxed Persian RTL `.pdf`** (`Typst` + bundled `Vazirmatn`), **editable RTL `.docx`** (`python-docx` with `w:bidi`/`w:rtl`), and **Anki `.csv`** (`utf-8-sig` BOM).
- **Two-level + study artifact cache:** SQLite WAL caches public canonical URL/audio transcripts (private uploads stay user-scoped), LLM artifacts (`transcript_hash + prompt_version + task_mode`), and shared `study_artifacts` (`quiz`, `cheat_sheet`, `anki`).

### Lectra Study Hub (Telegram Mini App)
- **Zero-build RTL mobile-first SPA:** Vanilla `index.html`, `styles.css`, and modular `app.js` / `views.js` served by FastAPI — no Node/npm toolchain required.
- **Native Telegram integration:** Self-hosted bundled `Vazirmatn` fonts (`/fonts/*`), light/dark theme variables mapped to `Telegram.WebApp.themeParams`, `BackButton`, `HapticFeedback`, and `?job=<job_id>` deep-links straight from bot cards.
- **Library + 5-tab Study View:** Quota progress bar, live debounced FTS5 search, artifact badges, **Summary**, **Cheat Sheet**, interactive **MCQ Quiz** (instant green/red reveal + score + retry), **3D flip Flashcards**, and grounded **Q&A Chat**.

## Architecture

```mermaid
flowchart LR
    TG["Telegram User\n(Bot Chat & Mini App)"] --> Bot["aiogram 3.x Bot\n(Interactive Menus, Queue, Progress)"]
    TG -->|"HTTPS WebAppInfo"| Tunnel["Optional: cloudflared\n(--profile tunnel / tunnel-named)"]
    Tunnel -->|"http://webapp:8000"| API["FastAPI webapp\n(HMAC-SHA256 initData + Static RTL SPA)"]

    Bot <-->|"Shared /data volume\n(WAL + busy_timeout=5000)"| DB[("SQLite WAL + FTS5\n(L1/L2 Cache, study_artifacts)")]
    API <-->|"Shared /data volume"| DB

    subgraph Ingestion ["Hardened Ingestion Layer"]
        Proxy["EgressGuardProxy\n(127.0.0.1 SSRF + IP Pinning)"]
        Resolver["BBB / Aparat / yt-dlp Resolver\n(Pre-flight Caps)"]
        FFmpeg["FFmpeg Normalizer\n(16 kHz Mono PCM16 WAV)"]
    end

    Bot --> Resolver --> Proxy
    Resolver --> FFmpeg

    subgraph ASR ["Isolated ASR Sidecar"]
        RustCLI["tinyasr-cli (Rust Release Binary)\nINT4 Zipformer + Silero VAD + tinylid"]
    end

    FFmpeg -->|"WAV deleted after ASR"| RustCLI
    RustCLI -->|"Strict JSON + stderr JSONL"| Bot

    subgraph Synthesis ["LLM & Exports"]
        Router["LLMRouter (Map-Reduce + Failover)\nGemini -> Groq -> OpenRouter -> Ollama"]
        Exports["Typst PDF · python-docx · Anki CSV · SRT/MD/TXT"]
    end

    Bot --> Router --> Exports
    API --> Router
```

## Security Highlights

| Layer | Control |
| --- | --- |
| **Telegram Mini App Auth** | Every `/api/*` endpoint (except `/api/health`) validates `X-Telegram-Init-Data` via official HMAC-SHA256 (`WebAppData`), rejects duplicate keys, uses `hmac.compare_digest`, enforces 24h `auth_date` freshness, and fails closed (`401`) if missing, tampered, or expired. |
| **Strict Per-User Isolation** | Every SQLite query, FTS5 search, history card, artifact export, quiz/chat session, and Mini App endpoint enforces `user_id` ownership (`404` / alert denial on cross-user access). Private uploads are scoped to `scope_owner_id`. |
| **CSP & HTTP Security Headers** | `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and strict CSP (`font-src 'self'`, `object-src 'none'`, `frame-ancestors https://web.telegram.org https://*.telegram.org`). Safe DOM rendering (`textContent`, zero raw `innerHTML` with untrusted content). |
| **SSRF URL Policy & Egress Proxy** | `http`/`https` allowlist, allowed ports, blocking loopback/private/link-local/CGNAT IPs (including obfuscated IPv4 and IPv4-mapped IPv6), DNS-pinning `EgressGuardProxy`, and optional split proxy routing (`OUTBOUND_PROXY_URL`) keeping `.ir` / `aparat.com` / LMS traffic direct. |
| **Typst JSON Sandboxing** | Untrusted lecture text is passed strictly via `data.json` to a read-only template compiled with `--root <sandbox>` and `--ignore-system-fonts` (bundled `Vazirmatn` only), neutralizing template/file-read injection. |
| **Prompt & Log Hygiene** | XML-delimited untrusted transcript framing defends LLM calls against spoken prompt injection; signed LMS query tokens and secrets are redacted from logs. Temporary downloads, WAV files, and `.docx` exports are deleted immediately after use. |
| **Container Hardening** | Non-root user (`uid=10001`), `cap_drop: ALL`, `no-new-privileges:true`, `noexec,nosuid,nodev` `tmpfs` at `/tmp/lectra`, read-only model mount (`./models:/models:ro`), and memory/CPU limits. |

## Quick Start (Docker Compose)

### 1. Configure Environment

```bash
cp .env.example .env
```

Set at least `TELEGRAM_BOT_TOKEN` (from `@BotFather`) and one LLM key (e.g., `GEMINI_API_KEY`; optional failover via `GROQ_API_KEY`, `OPENROUTER_API_KEY`, or `OLLAMA_BASE_URL`).

### 2. Download & Verify ASR Models

Downloads SHA-256-verified INT4 assets from `TelegramMessenger/TinyASR` (`en-fa.tzf`, `fa.tzf`, `silero_vad.onnx`, `tinylid.bin`, `tinypar.tpar`):

```bash
python scripts/download_models.py --dest ./models
```

For a minimal bilingual (`en-fa`) pack:

```bash
python scripts/download_models.py --dest ./models --packs en-fa silero_vad tinylid tinypar
```

### 3. Start Bot + Mini App Backend

```bash
docker compose up --build -d
```

- Bot runs in default Public Bot API mode (`<= 20 MB` direct uploads, `<= 200 MB` URL downloads).
- Mini App API (`webapp`) binds to `127.0.0.1:8000` and shares the `lectra_data` SQLite WAL volume with `bot`.

### 4. Expose the Mini App via Free HTTPS Tunnel (Optional)

Telegram requires HTTPS for Mini App URLs. Two zero-cost Cloudflare Tunnel profiles are included:

- **Quick TryCloudflare URL (no account needed):**
  ```bash
  docker compose --profile tunnel up --build -d
  docker compose logs tunnel
  ```
  Copy the generated `https://*.trycloudflare.com` URL into `WEBAPP_URL` in `.env`, then restart the bot:
  ```bash
  docker compose up -d bot
  ```

- **Permanent named tunnel (custom domain):**
  Set `CLOUDFLARE_TUNNEL_TOKEN` and `WEBAPP_URL` in `.env`, then run:
  ```bash
  docker compose --profile tunnel-named up --build -d
  ```

### 5. Optional: Self-Hosted Local Bot API (`200 MB+` direct uploads)

Set `TELEGRAM_USE_LOCAL_API=true`, `TELEGRAM_API_ID`, and `TELEGRAM_API_HASH` in `.env`, then run:

```bash
docker compose --profile local-bot-api up --build -d
```

## Running Tests & Checks

```bash
ruff check .
pytest
cargo test --manifest-path rust/tinyasr-cli/Cargo.toml
```

Latest verified suite: **`222` Python tests passing** (`205` unit + `17` integration), `ruff check .` passing with zero errors, and `4` Rust sidecar unit tests passing.

## Project Structure

```text
lectra/
├── assets/
│   ├── fonts/                  # Bundled Vazirmatn Regular/Bold TTF (SIL OFL 1.1)
│   └── templates/              # Read-only lecture_pdf.typ (data.json binding)
├── rust/
│   ├── tinyasr-cli/            # Isolated streaming ASR CLI sidecar (JSON + JSONL)
│   └── vendor/tinyasr/         # Pinned dkaraush/tinyasr source (Apache-2.0)
├── scripts/
│   └── download_models.py      # SHA-256-verified model downloader
├── src/lectra/
│   ├── asr/                    # STTAdapter, TinyASRAdapter, FasterWhisperAdapter
│   ├── bot/                    # aiogram handlers, interactive menus, study tools, search, exports
│   ├── db/                     # SQLite WAL schema, FTS5 search, migrations, repository
│   ├── export/                 # Formatters, sandboxed Typst PDF, RTL python-docx, Anki CSV
│   ├── ingestion/              # BBB, Aparat, yt-dlp resolver, direct fetcher, FFmpeg normalizer
│   ├── llm/                    # Schemas, prompt-injection guards, chunker, providers, LLMRouter
│   ├── security/               # URL/SSRF policy, EgressGuardProxy, magic-byte & rate limits
│   ├── webapp/                 # FastAPI backend, HMAC-SHA256 initData auth, RTL static SPA
│   └── worker/                 # Async queue (atomic cancel) and state-machine pipeline
├── tests/                      # Unit and integration suites (222 tests)
├── Dockerfile
└── docker-compose.yml
```

## License & Third-Party Attribution

- **Lectra:** Released under the [MIT License](LICENSE).
- **`dkaraush/tinyasr`** (vendored at `rust/vendor/tinyasr/`, commit `c2e03f26442ab2e4b9e14c3919a85eede2f86d84`): **`Apache-2.0`**.
- **`Vazirmatn`** font (`assets/fonts/`): **SIL Open Font License 1.1** (`assets/fonts/OFL.txt`).
- **`Typst`** static musl binary (`v0.15.1`): **Apache-2.0** (downloaded during Docker image build).
