FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 TZ=Asia/Taipei

# 安裝編譯工具、LightGBM 運行依賴及時區資料
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libgomp1 \
    libpq-dev \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先複製 requirements.txt 並安裝相依套件（利用 Docker 快取加速後續建置）
COPY backend/requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# 複製共用模組與後端程式碼
COPY common/ common/
COPY backend/ backend/

# 啟動後端主程式
CMD ["python", "backend/main.py"]
