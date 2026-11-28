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
```[cite: 1]

---

### 步驟二：清除 Google Cloud Run 中的「來源根目錄」設定
因為 Dockerfile 已經移到了整包專案的最外層，Cloud Build 就能直接在根目錄找到它：
1. 回到 Google Cloud Run 建立服務的設定頁面。
2. 找到 **來源儲存庫的根目錄 (Directory)** 這個欄位。
3. **請將該欄位完全清空（保持空白）**，不要填寫任何文字。
4. 點擊建立或儲存，就能順利通過編譯並完成部署[cite: 1]。
