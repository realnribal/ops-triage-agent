FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CHECKPOINT_DB_PATH=/app/data/checkpoints.db \
    CHROMA_DB_PATH=/app/data/chroma \
    RUNBOOKS_DIR=/app/runbooks \
    LLM_BASE_URL=https://router.huggingface.co/v1 \
    LLM_MODEL=deepseek-ai/DeepSeek-V4.1-Flash

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY runbooks ./runbooks
RUN pip install .

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os,urllib.request,sys; port=os.environ.get('PORT','8000'); sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{port}/health').status == 200 else 1)"

# Render injects PORT. Default 8000 keeps local docker compose unchanged.
CMD ["sh", "-c", "uvicorn ops_triage.api.app:app --host 0.0.0.0 --port ${PORT:-8000}"]
