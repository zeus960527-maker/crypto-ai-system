FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 TZ=Asia/Taipei

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY backend/requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY common/ common/
COPY backend/ backend/
COPY diag_signals.py ./diag_signals.py

ENV PYTHONPATH=/app

CMD ["python", "backend/main.py"]
