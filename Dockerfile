# filmlog Discord bot. The database lives in Supabase (FILMLOG_DATABASE_URL), so the container holds no data.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY filmlog ./filmlog
RUN pip install ".[postgres,discord]"

RUN useradd --create-home --uid 10001 filmlog
USER filmlog

CMD ["filmlog", "bot"]
