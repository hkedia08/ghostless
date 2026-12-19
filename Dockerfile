FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    JOBOS_LIVE_INDEX=1 \
    PORT=8765

WORKDIR /app

COPY requirements.txt requirements-saas.txt ./
# Account libraries are installed but stay inactive until SAAS_* is fully configured (docs/accounts.md).
RUN pip install --no-cache-dir -r requirements.txt -r requirements-saas.txt \
    && useradd --create-home --shell /bin/sh jobos

COPY jobos ./jobos
COPY feeds ./feeds
RUN mkdir -p /app/state /app/reports && chown -R jobos:jobos /app

USER jobos

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8765\")}/livez', timeout=3)"

CMD ["sh", "-c", "python -m jobos serve --host 0.0.0.0 --port ${PORT:-8765}"]
