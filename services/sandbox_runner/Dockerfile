FROM python:3.12-slim

WORKDIR /app
COPY services/sandbox_runner/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY services/sandbox_runner /app/services/sandbox_runner

ENV PYTHONPATH=/app
EXPOSE 28117

CMD ["uvicorn", "services.sandbox_runner.app.main:app", "--host", "0.0.0.0", "--port", "28117"]
