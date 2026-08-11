FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SESSION_STORAGE_DIR=/app/runtime/sessions

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml main.py ./
COPY material_agent ./material_agent

RUN addgroup --system app && adduser --system --ingroup app app \
    && mkdir -p /app/runtime/sessions /app/log \
    && chown -R app:app /app

USER app
EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health/live', timeout=3)"

# 文件会话存储只支持单 Worker；改用 Redis/数据库后再横向扩容。
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1"]
