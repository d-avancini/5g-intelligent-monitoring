# Core-agnostic consumer (services/README.md): a CLI that reads only analytics-service /v1/observations/*.
# Base image pinned by digest (python:3.12-slim, 2026-09-01, the same as mcp-server).
FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY consumer/ ./consumer/
USER 10001
ENTRYPOINT ["python", "-m", "consumer"]
