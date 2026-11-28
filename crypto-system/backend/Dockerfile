# 使用官方 Python 輕量映像檔
FROM python:3.10-slim

# 設定工作目錄
WORKDIR /app

# 安裝系統層級相依套件（解決 LightGBM 需要的 libgomp1 與編譯工具）
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libgomp1 \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# 複製並安裝 Python 依賴套件
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# 複製後端程式碼至容器中
COPY . .

# 啟動指令（假設你的主程式使用 uvicorn 運行 main.py 中的 app）
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
