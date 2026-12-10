FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY adapter.py .
COPY collectors ./collectors
COPY providers ./providers

CMD ["python", "adapter.py"]
