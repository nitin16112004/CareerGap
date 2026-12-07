FROM python:3.15-slim

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

ENV AI_SERVICE_PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "if [ \"$AI_PROVIDER_SMOKE_TEST\" = true ]; then python -m app.provider_smoke & fi; exec uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-${AI_SERVICE_PORT:-8000}}\" --no-access-log"]
