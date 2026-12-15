FROM python:3.12-slim

WORKDIR /app
COPY services/mcp_actions/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY services/shared /app/services/shared
COPY services/mcp_actions /app/services/mcp_actions

ENV PYTHONPATH=/app
EXPOSE 28114

CMD ["uvicorn", "services.mcp_actions.app.server:app", "--host", "0.0.0.0", "--port", "28114"]
