FROM python:3.12-slim

WORKDIR /app

# Install CPU-only PyTorch + sentence-transformers + FastAPI/Uvicorn
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.6.0+cpu \
    && pip install --no-cache-dir \
        sentence-transformers==3.4.1 \
        fastapi==0.115.12 \
        uvicorn==0.34.0

COPY server.py /app/server.py

ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    MODEL_PATH=/models/paraphrase-multilingual-MiniLM-L12-v2 \
    SERVED_MODEL_NAME=embed

EXPOSE 8000

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
