FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY pyproject.toml README.md ./
COPY src ./src
COPY --chmod=755 docker-entrypoint.sh /usr/local/bin/travel-ai-start

RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 demo \
    && mkdir /data \
    && chown demo:demo /data \
    && command -v setpriv
USER demo

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import os; from urllib.request import urlopen; urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8000\")}/health', timeout=2).close()"]

ENTRYPOINT ["/usr/local/bin/travel-ai-start"]
