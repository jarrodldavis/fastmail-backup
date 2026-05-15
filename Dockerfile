FROM python:3.12.8-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY docker-entrypoint.sh ./docker-entrypoint.sh
COPY src ./src
COPY tests ./tests

RUN python -m pip install --upgrade pip \
    && python -m pip install ".[dev]" \
    && chmod +x /app/docker-entrypoint.sh

VOLUME ["/export"]

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["--help"]
