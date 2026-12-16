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

#### Compute Engine 上執行訊號診斷（不會下單）

在 Google Cloud Console → Compute Engine → SSH 連入後端 VM，進入放有 `docker-compose.yml` 與 `.env` 的專案目錄（以下假設為 `/opt/crypto-system`）：

```bash
cd /opt/crypto-system
# 先確認後端容器正在執行
docker compose ps
# 重新建置，確保診斷程式與最新策略程式一起進入映像
docker compose build backend
# 使用與正式後端相同的 .env、Docker image 與 Python 套件執行一次性診斷
docker compose --profile diagnostics run --build --rm diagnostics python diag_signals.py BTC
```

診斷 ETH / XAU 時，將最後的 `BTC` 改成 `ETH` / `XAU`。診斷服務不會隨 `docker compose up -d` 自動啟動，也不會開放額外連接埠；它只讀資料庫並在容器記憶體內訓練模型，不寫入訊號、不送出訂單。

補齊歷史 K 線（資料庫資料太少、AI 模型訓練不起來時；fetcher 只會往後補，不會往前補）：

```bash
docker compose run --rm backend python backend/backfill_history.py 60      # 近 60 天；可重複執行
```

查看正式後端的訊號錯誤：

```bash
docker compose logs --since=30m backend | grep -Ei 'signals|model|error|traceback|失敗'
```

完成程式更新後，才需要重建並重啟正式後端：`docker compose up -d --build backend`。若只執行診斷，無須重啟正在運作的後端。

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
| `TRADE_POLL_INTERVAL_SEC` | 後端下單服務讀取資料表訊號的間隔秒數（預設 5） |
| `TRADE_SIGNAL_MAX_AGE_MIN` | 訊號 K 線開盤時間超過幾分鐘就不再追單（預設 15） |
| `CAND_MIN_SCORE` / `CAND_MIN_MARGIN` / `CAND_HARD` | 候選訊號條件：9 項計分的最低分（預設 5）、多空分差（預設 2）、必須全過的條件（預設 `macro,ema,htf`；可用 macro,ema,htf,volume,close,chase） |
| `MODEL_MIN_LABELS` | 模型訓練所需最少有標註候選數（預設 150）；不足就不會有 AI 訊號 |
| `AI_THRESH_FLOOR` / `AI_THRESH_CEIL` / `AI_USER_THRESH_MIN` | AI 門檻下限（預設 45）、上限（90）、使用者可設的最小值（40）；前後端要一致 |
| `HEALTH_HOST` / `HEALTH_PORT` | 健康檢查 `GET /health`，預設只聽 127.0.0.1:8080 |

### 下單訊號資料流（重要）

`backend/signal_service.py` 產生並寫入 `strategy_signal_outbox`；`backend/trade_worker.py` 每隔 `TRADE_POLL_INTERVAL_SEC` 秒直接讀取該表最新的 5m 訊號，使用表內的 `entry_price`、`stop_loss`、`take_profit` 下單，不會在 trader 內重新計算訊號。

`strategy_signal_outbox.status` 是 Discord 通知佇列狀態（`pending/sent/expired/...`），不是交易狀態；下單服務不以它作為篩選條件，也不會修改它。因此即使 Discord 已把訊號標成 `sent`，只要訊號仍在有效時間內，交易服務仍能讀取。實際下單是否已執行，請查看 `exchange_order_log`；每筆紀錄會保存對應的 `signal_id`，並以使用者/交易所/幣種/週期/訊號時間做唯一防重。

Google Cloud 後端需設定 `SUPABASE_DB_URL`、`APP_SECRET_KEY`，並確認 `ENABLE_SERVICES` 包含 `fetcher,signals,trader`（需要 Discord 再加 `notifier`）。Streamlit Cloud 前端使用相同的 `SUPABASE_DB_URL` 與 `APP_SECRET_KEY`，只讀取資料庫及儲存使用者設定；不要在 Streamlit Cloud 再啟動第二個 `trader`。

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

## 區間震盪單（第三種波動類型）

除了原本的「小波動 / 大波動」趨勢單，系統現在會在**區間行情**的上下緣做「高拋低吸」均值回歸單，訊號類型記為 `區間震盪`（寫進 `strategy_signal_outbox.wave_size`，Discord 通知會多一欄「類型」）。

**怎麼判斷是區間**（全部只用當根 K 線及之前的資料）：最近 N 根（5m=48）高低點寬度在 2.5～9 ATR、效率比 ER ≤ 0.30、EMA21/EMA50 糾結（≤ 0.8 ATR）、收盤價穿越均線 ≥ 3 次。
**怎麼進場**：價格在區間最下 22% → 做多、最上 22% → 做空；收盤沒有明顯突破外緣；止盈方向至少還有 1.5 ATR 空間；再加 4 項加分（拒絕 K 線 / RSI 極端 / 量能沒暴增 / 掃過邊緣）至少成立 2 項，最後仍要通過 AI 機率門檻。
**止損 / 止盈**：止損放在區間外緣再外 0.35 ATR（至少 0.6 ATR）、止盈不超過區間另一端再往內 0.3 ATR；修正後盈虧比 < 1.2 的區間單直接捨棄。
**一波一單**：區間單自己獨立計算；同方向要間隔 ≥ 12 根 K 線才可再進場；出現反方向訊號時照舊重置。
**AI**：新增特徵 `is_range`，並有獨立的止損/止盈/進場回歸模型（觀察期為小波動的 0.5 倍）。

| 設定 | 說明 |
|---|---|
| `RANGE_SIGNALS` | 環境變數，`0` / `false` 整個關閉區間單（預設開） |
| `strategy_core.py` 的 `RANGE_*` 常數 | 寬度、效率比、邊緣比例、冷卻根數、止損止盈緩衝等，都集中在 `WAVE_CLIP` 下方 |
| `RANGE_OVERRIDE_TREND` | `True`：區間邊緣那根 K 線以區間訊號為準、取代同根的趨勢候選；`False`：只在沒有趨勢候選時才補區間單 |

⚠️ 區間單靠高勝率換小盈虧比（約 1.2～2.5R），**手續費、滑價對它影響比趨勢單大**；區間被突破時會連續停損。請先用模擬盤/獨立期間驗證，再決定要不要實盤。持倉守護的「止損保護 / 移動止損」（1R 保本、1R 追蹤）對區間單同樣生效。


## 分行情型態的 AI 進場門檻
目前策略將訊號分成小波動、大波動、區間震盪三類，AI 門檻與最低盈虧比分開設定。預設保守模式為 74% / 78% / 70%，最低 RR 為 1.6 / 2.0 / 1.5。可在 `.env` 設定 `TRADE_MIN_RR_SMALL`、`TRADE_MIN_RR_LARGE`、`TRADE_MIN_RR_RANGE`。區間單不要求趨勢單的高週期同向條件，但仍須滿足區間邊緣與反轉確認。這些是初始參數，不是勝率保證；上線前應按三種 wave 分別做樣本外回測。
