FROM python:3.12-slim

# ffmpeg remuxes the HLS segments to MP4; curl is used by the healthcheck; tzdata makes TZ work
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

ENV DATABASE_URL=sqlite:////data/watchlakon.db \
    COVER_CACHE=/data/covers \
    LIBRARY_PATH=/tv \
    TEMP_PATH=/downloads \
    CHECK_INTERVAL_HOURS=6 \
    PUID=1000 \
    PGID=1000 \
    PYTHONUNBUFFERED=1

# /data = database + cover cache, /tv = finished episodes (Plex), /downloads = in progress
RUN mkdir -p /data /tv /downloads && chmod 777 /data /tv /downloads
VOLUME ["/data", "/tv", "/downloads"]

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -fs http://localhost:8000/api/settings > /dev/null || exit 1

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
