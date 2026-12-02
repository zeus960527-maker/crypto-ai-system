FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 TZ=Asia/Taipei
# lightgbm 需要 libgomp
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY common/ common/
COPY backend/ backend/
COPY diag_signals.py ./diag_signals.py
CMD ["python", "backend/main.py"]
