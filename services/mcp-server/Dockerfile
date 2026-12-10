# Read-only MCP Server (services/README.md). Base image pinned by digest (python:3.12-slim, 2026-09-01).
FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY config.py errors.py analytics_client.py schemas.py tools.py resources.py events.py audit.py telemetry.py server.py \
     steering_client.py steering_tools.py ./
COPY resources/ ./resources/
USER 10001
EXPOSE 8080
CMD ["python", "server.py"]
