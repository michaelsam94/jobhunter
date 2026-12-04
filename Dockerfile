FROM python:3.12-slim-bookworm

ARG INSTALL_CHROME=false
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=UTC

RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb xauth gosu tini fonts-liberation fonts-noto-core fonts-noto-color-emoji ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt \
    && patchright install --with-deps chromium \
    && if [ "$INSTALL_CHROME" = "true" ]; then patchright install --with-deps chrome; fi \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 app && mkdir -p /data && chown -R app:app /data /ms-playwright
COPY . .
RUN chmod +x docker-entrypoint.sh

EXPOSE 8080
HEALTHCHECK --interval=2m --timeout=10s --start-period=2m \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health').status==200 else 1)"

ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]
# Headful Chromium inside a virtual display: noticeably harder to fingerprint than headless.
CMD ["xvfb-run", "-a", "--server-args=-screen 0 1920x1080x24", "python", "-m", "app.main"]
