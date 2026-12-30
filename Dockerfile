FROM debian:trixie-slim

LABEL org.opencontainers.image.source="https://github.com/b11015006/TrueNAS-browser" \
      org.opencontainers.image.title="TrueNAS browser"

# openbox: without a window manager, pop-up windows (sign-in) can't get the keyboard.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      chromium xvfb openbox x11vnc novnc python3-aiohttp ca-certificates fonts-noto-cjk tzdata && \
    rm -rf /var/lib/apt/lists/*

COPY app/policy.json /etc/chromium/policies/managed/apps.json
COPY app/browser.py app/index.html /app/
RUN groupadd -g 568 app && useradd -u 568 -g 568 -d /tmp/home app && install -d -o 568 -g 568 /profiles

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp/home
USER 568:568
# 8001: API for other apps, never published. 8002: page and screens, for the portal only.
EXPOSE 8001 8002

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/healthz', timeout=3).close()"]

CMD ["python3", "/app/browser.py"]
