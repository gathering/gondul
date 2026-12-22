# syntax=docker/dockerfile:1
# Gondul API (FastAPI). Serves /api for the frontend; reads from Redis + Postgres.
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Dependencies first, so source changes don't invalidate this layer
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project

COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

RUN useradd --system --uid 1000 --no-create-home gondul
USER gondul

EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/openapi.json', timeout=2)"]

# Run migrations with: docker compose run --rm migrate  (or override CMD with `alembic upgrade head`)
CMD ["fastapi", "run", "app/main.py", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
