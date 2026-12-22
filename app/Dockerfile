# syntax=docker/dockerfile:1
FROM python:3.13-slim@sha256:ae14d4ce8771606477a81446e7ef429edd6762305fc50c84507c1041fa8285d1
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv

# Reads scanned PDFs, English only. Without it they come back as `incomplete`.
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1 PYTHONUNBUFFERED=1 PATH=/app/.venv/bin:$PATH
ENV PYTHONFAULTHANDLER=1
# glibc gives each worker thread its own heap and rarely returns it. With 32 cores the app climbed to
# 1.8 GB over 200 batches of 10 pages. Four shared heaps level off near 0.6 GB for about 4% more CPU.
ENV MALLOC_ARENA_MAX=4
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN chmod a+r pyproject.toml uv.lock && uv sync --frozen --no-dev --no-install-project
COPY retrieval ./retrieval
RUN chmod -R a+rX retrieval

RUN useradd --system --uid 10001 --home /data app && mkdir -p /data && chown app /data
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/stats', timeout=4)"
CMD ["uvicorn", "retrieval.server:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--timeout-graceful-shutdown", "10"]
