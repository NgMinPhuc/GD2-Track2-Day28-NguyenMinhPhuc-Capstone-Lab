FROM python:3.12-slim

WORKDIR /app
COPY services/mcp_knowledge/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY services/shared /app/services/shared
COPY services/mcp_knowledge /app/services/mcp_knowledge

ENV PYTHONPATH=/app
EXPOSE 28113

CMD ["uvicorn", "services.mcp_knowledge.app.server:app", "--host", "0.0.0.0", "--port", "28113"]
