# Read-only LLM Agent (services/README.md). Base image pinned by digest (python:3.12-slim, 2026-09-01).
FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY config.py errors.py model_client.py mcp_client.py prompts.py policy.py evidence.py textnorm.py schemas.py limitations.py confidence.py agent.py telemetry.py app.py response_policy.py playbook_en.py playbook_text_en.json language.py \
     event_store.py event_prompt.py event_listener.py steering_command.py grant.py ./
# The response policy is NOT in the image: ConfigMap llm-agent-response-policy, mounted read-only at /app/config (services/README.md).
COPY ui/ ./ui/
USER 10001
EXPOSE 8080
CMD ["python", "app.py"]
