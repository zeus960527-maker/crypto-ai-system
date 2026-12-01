# 加密貨幣 AI 策略系統（前後端分離版）

```
common/      前後端共用（無 Streamlit）：策略核心、帳號/金鑰加解密、交易所 API、資料庫
backend/     伺服器 24 小時常駐：K 線抓取、訊號掃描、自動下單+持倉守護、Discord 通知
frontend/    Streamlit 畫面（可繼續放 Streamlit Cloud）：只負責登入、設定、看圖
```

| 以前 | 現在 |
|---|---|
| `okx_fetcher.py` / `eth.py` / `xau.py`（三支幾乎相同） | `backend/fetcher.py`（一支，12 條執行緒） |
| `okx_signal_scanner.py`（Streamlit + UptimeRobot 保活） | `backend/notifier.py` |
| `APP.py` 裡的背景下單 / 持倉守護執行緒 | `backend/trade_worker.py` |
| zeus 帳號開著網頁才會寫入訊號 | `backend/signal_service.py`（不需任何人登入） |
| `btc_chart.py` / `eth_chart.py` / `xau_chart.py`（各 1200 行） | `common/strategy_core.py`（一份）+ `frontend/chart_ui.py` |

## 一、部署後端（擇一）

### A. Docker（最簡單）
```bash
git clone <你的 repo> crypto-system && cd crypto-system
cp .env.example .env && nano .env        # 填 SUPABASE_DB_URL、APP_SECRET_KEY、DISCORD_WEBHOOK_URL
docker compose up -d --build
docker compose logs -f backend
```
更新程式：`git pull && docker compose up -d --build`

### B. systemd（直接跑在 VPS 上）
```bash
sudo useradd -r -m crypto
sudo git clone <你的 repo> /opt/crypto-system && cd /opt/crypto-system
sudo python3 -m venv .venv && sudo .venv/bin/pip install -r backend/requirements.txt
sudo cp .env.example .env && sudo nano .env && sudo chmod 600 .env
sudo chown -R crypto:crypto /opt/crypto-system
sudo cp backend/deploy/crypto-backend.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now crypto-backend
journalctl -u crypto-backend -f
```

## 二、前端
- Streamlit Cloud：Main file path 設 `frontend/APP.py`；Secrets 填 `SUPABASE_DB_URL`、`APP_SECRET_KEY`。
- `background.png`、`hacker_icon.png` 要放在 `frontend/` 目錄內（程式用 APP.py 所在資料夾找圖）。
- 本機測試：`pip install -r frontend/requirements.txt && streamlit run frontend/APP.py`

## 三、環境變數
| 變數 | 說明 |
|---|---|
| `SUPABASE_DB_URL` | 前後端都要。密碼含特殊字元要 URL 編碼（`@` → `%40`） |
| `APP_SECRET_KEY` | 前後端**必須相同**（≥16 字元）。後端要靠它解開使用者存的交易所金鑰；更換後舊金鑰無法解密 |
| `DISCORD_WEBHOOK_URL` | 沒設定就不啟動通知服務，其他照常 |
| `ENABLE_SERVICES` | `fetcher,signals,trader,notifier`，可只開部分（例如拆到不同機器） |
| `OUTBOX_WRITER_USER` | 用哪個帳號的「AI 門檻/風格/回測天數」產生訊號，預設 `zeus` |
| `NOTIFY_MAX_AGE_MIN` | 超過幾分鐘的舊訊號不再通知（預設 120；0 = 不過期） |
| `HEALTH_HOST` / `HEALTH_PORT` | 健康檢查 `GET /health`，預設只聽 127.0.0.1:8080 |

## 四、從舊架構切換（順序很重要）
1. **先到 Supabase 重設資料庫密碼**（見下方安全提醒），把新連線字串放進 `.env` 與 Streamlit Secrets。
2. 部署並啟動新後端，看 log 確認 K 線在寫入、`✅ 回補完成`。
3. 部署新前端（`frontend/APP.py`）。
4. **停掉舊的** BTC/ETH/XAU fetcher 與 signal scanner 的 Streamlit 服務，以及它們的 UptimeRobot 監控。
   舊版 `APP.py` 若還在跑，它內建的下單/守護執行緒會和新後端同時運作，請不要並存。
5. 交易所 API 若有設 **IP 白名單**：下單改由伺服器發出，要把 VPS 的對外 IP 加進白名單。
6. 後端只跑**一個實例**（不要在兩台機器同時開 `trader`）。

## 五、監控
- `curl http://127.0.0.1:8080/health`：所有服務心跳正常回 200，任一服務停擺超過 3 分鐘回 503 並列出是哪一個。
- 要給 UptimeRobot 用：`HEALTH_HOST=0.0.0.0` 並開放該 port（建議前面再放反向代理或只允許其 IP）。

## ⚠️ 安全提醒
舊版 `okx_fetcher.py`、`eth.py` 把 Supabase 資料庫密碼**直接寫在程式碼裡**。只要這些檔案曾上傳到 GitHub（即使是私有 repo）或貼到任何地方，就應視為外洩：
請在 Supabase → Project Settings → Database 重設密碼，並確認 git 歷史裡不再需要保留舊密碼。新版一律只讀環境變數，`.env` 已列入 `.gitignore`。


## 衍生品資料升級（OI / Funding / CVD）

後端新增 `market_derivatives_metrics` 資料表，每個幣種約每 60 秒嘗試抓取 OKX 公開 OI、Funding Rate，並以當前 5 分鐘區間可取得的最多 500 筆成交計算主動買賣量差。指標會以時間向後合併至 5m K 線並成為 LightGBM 特徵。資料不存在或 API 暫時失敗時以中性缺值處理，不會單獨觸發交易。

注意：CVD 是可取得成交紀錄的區間近似值，最多 500 筆，不等於完整交易所歷史逐筆 CVD；若需要精確 CVD，應接 WebSocket 成交串流並持續落庫。新增特徵會令模型在歷史衍生品資料不足時回退為零值特徵，應先累積資料並進行樣本外回測。
