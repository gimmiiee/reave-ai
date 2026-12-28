FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/app/data

# ffmpeg converts Fish Audio output to raw 16 kHz PCM; ca-certificates verifies the SIP TLS server.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN groupadd --gid 10001 jarvis \
 && useradd --uid 10001 --gid jarvis --no-create-home --shell /usr/sbin/nologin jarvis \
 && mkdir -p /app/data \
 && chown -R jarvis:jarvis /app

USER jarvis
VOLUME ["/app/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8080/health > /dev/null || exit 1

CMD ["python", "-m", "app.main"]
