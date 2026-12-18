FROM python:3.11-slim

# Deno dipakai yt-dlp sebagai JS runtime untuk memecahkan challenge YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# Install ffmpeg secara minimalis agar hemat ruang disk LXC
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /tmp/media_downloader /app/cookies

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)" || exit 1

# 1 worker + 8 threads: sangat hemat RAM (penting untuk LXC 2GB) dan menjaga in-memory job queue tetap sinkron
CMD ["gunicorn", "--worker-class", "gthread", "--workers", "1", "--threads", "8", "--timeout", "120", "--bind", "0.0.0.0:8080", "app:app"]
