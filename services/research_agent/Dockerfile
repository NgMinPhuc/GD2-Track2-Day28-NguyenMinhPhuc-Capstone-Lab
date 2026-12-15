FROM python:3.12-slim

WORKDIR /app
COPY services/research_agent/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY services/shared /app/services/shared
COPY services/research_agent /app/services/research_agent

ENV PYTHONPATH=/app
EXPOSE 28111

CMD ["uvicorn", "services.research_agent.app.main:app", "--host", "0.0.0.0", "--port", "28111"]
