FROM python:3.12-slim

WORKDIR /app
COPY services/agent_api/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY services/shared /app/services/shared
COPY services/agent_api /app/services/agent_api

ENV PYTHONPATH=/app
EXPOSE 28101

CMD ["uvicorn", "services.agent_api.app.main:app", "--host", "0.0.0.0", "--port", "28101"]
