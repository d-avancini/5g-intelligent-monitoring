# steering-controller: the AF of the lab's traffic steering from the chat (steering/README.md), the only
# component that calls the NEF.
# Base image pinned by digest (python:3.12-slim, 2026-09-01), as the other lab services.
FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY config.py catalog.py store.py clients.py grant.py control.py app.py ./
# The catalog (ConfigMap traffic-steering-catalog), the MCP token and the chat-grant key (Secrets) are mounted, never baked in.
USER 10001
EXPOSE 8080
CMD ["python", "app.py"]
