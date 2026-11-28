FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 TZ=Asia/Taipei

# 安裝必要的執行環境與系統相依套件
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 複製後端的 requirements.txt 並安裝
COPY crypto-system/backend/requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# 複製共用模組與後端程式碼
COPY crypto-system/common/ common/
COPY crypto-system/backend/ backend/

ENV PYTHONPATH=/app

# 啟動後端主程式
CMD ["python", "backend/main.py"]
