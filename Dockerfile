# Hearify — Telegram voice transcriber
#
# No apt-get on purpose: this image builds on a network where deb.debian.org is
# blocked. Nothing from Debian is needed anyway — every runtime dependency ships
# inside its manylinux wheel:
#   - ctranslate2 4.9.1 bundles libgomp in ctranslate2.libs/libgomp-*.so.1.0.0
#     and needs only libstdc++/libgcc_s, which python:3.12-slim already has;
#   - av 16.1.0 bundles FFmpeg, so no system ffmpeg;
#   - onnxruntime (VAD) is a transitive dependency of faster-whisper.
# Wheels are manylinux_2_28, and bookworm ships glibc 2.36.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DB_PATH=/app/data/voice2text.db \
    MODELS_DIR=/app/data/models

WORKDIR /app

# Dependencies first: this layer is cached and rebuilt only when requirements change.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# data/ holds everything stateful and is meant to be a volume:
# DB, models, logs and the healthcheck heartbeat.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/data/models /app/data/tmp \
    && chown -R app:app /app

USER app

# The bot exposes no port, so the healthcheck watches the polling loop instead:
# a background task touches /app/data/heartbeat every 30 s.
HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
    CMD ["python", "-c", "import os,sys,time; p='/app/data/heartbeat'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<120 else 1)"]

CMD ["python", "-m", "app.main"]
