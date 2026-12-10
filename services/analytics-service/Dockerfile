FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY clients.py traces.py semantics.py analyzers.py app.py config.py cache.py catalog.py models.py redact.py \
    metrics_analyzer.py log_analyzer.py correlation.py internal_metrics.py nwdaf_analyzer.py \
    anomaly_config.py anomaly_engine.py anomaly_state.py baseline.py registration.py capabilities.py incident_store.py playbooks.py observations.py steering.py ./
COPY config/ ./config/
COPY contract/ ./contract/
USER 10001
EXPOSE 8080
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
