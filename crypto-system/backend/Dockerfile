FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 TZ=Asia/Taipei

WORKDIR /app

# 僅安裝 LightGBM 所需的輕量系統執行庫，避開複雜編譯
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# 先複製 requirements.txt 並安裝 Python 套件
COPY backend/requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# 複製共用模組與後端程式碼
COPY common/ common/
COPY backend/ backend/

ENV PYTHONPATH=/app

# 啟動後端主程式
CMD ["python", "backend/main.py"]
