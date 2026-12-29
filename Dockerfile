# Multi-stage Dockerfile for Lectra (Telegram-Bot-only lecture assistant)
# Stage 1: Build isolated Rust tinyasr-cli sidecar (edition = "2024" + stabilized AVX-512 / target_feature_11)
FROM rust:1-slim-bookworm AS rust-builder
WORKDIR /build
COPY rust/ ./rust/
RUN cargo test --manifest-path ./rust/tinyasr-cli/Cargo.toml \
    && cargo build --release --manifest-path ./rust/tinyasr-cli/Cargo.toml

# Stage 2: Fetch static Typst binary for sandboxed Persian RTL PDF export
FROM debian:bookworm-slim AS typst-fetcher
ARG TYPST_VERSION=v0.15.1
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates xz-utils \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL "https://github.com/typst/typst/releases/download/${TYPST_VERSION}/typst-x86_64-unknown-linux-musl.tar.xz" -o /tmp/typst.tar.xz \
    && tar -xJf /tmp/typst.tar.xz -C /tmp \
    && mv "/tmp/typst-x86_64-unknown-linux-musl/typst" /usr/local/bin/typst \
    && chmod 0755 /usr/local/bin/typst \
    && rm -rf /tmp/typst*

# Stage 3: Minimal Python 3.12 runtime
FROM python:3.12-slim-bookworm AS runtime
ARG YTDLP_CHANNEL=nightly

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --system --uid 10001 --create-home --shell /usr/sbin/nologin lectra

WORKDIR /app

COPY --from=rust-builder /build/rust/tinyasr-cli/target/release/tinyasr-cli /usr/local/bin/tinyasr-cli
COPY --from=typst-fetcher /usr/local/bin/typst /usr/local/bin/typst
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
RUN chmod 0755 /usr/local/bin/tinyasr-cli /usr/local/bin/typst /usr/local/bin/deno

COPY pyproject.toml ./
COPY src/ ./src/
COPY assets/ ./assets/
COPY scripts/ ./scripts/

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir . \
    && if [ "$YTDLP_CHANNEL" = "nightly" ]; then \
         pip install --no-cache-dir --upgrade --pre "yt-dlp[default]"; \
       else \
         pip install --no-cache-dir --upgrade "yt-dlp[default]"; \
       fi

RUN mkdir -p /data /models /tmp/lectra \
    && chown -R lectra:lectra /data /tmp/lectra /app

USER lectra

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATABASE_PATH=/data/lectra.db \
    TMP_DIR=/tmp/lectra \
    MODEL_DIR=/models \
    TINYASR_BIN=/usr/local/bin/tinyasr-cli \
    TYPST_BIN=/usr/local/bin/typst \
    FONTS_DIR=/app/assets/fonts \
    PDF_TEMPLATE_PATH=/app/assets/templates/lecture_pdf.typ

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "lectra"]
