# 2026-12-02 修正摘要

## 交易安全
- 市價下單前取得最新報價；偏離訊號 entry > 0.5 ATR 略過。
- 多單要求 SL < 現價 < TP；空單要求 TP < 現價 < SL。
- 訊號有效期預設 6 分鐘，從 5m K 線收盤時計算。
- 缺少 ATR 的舊訊號不允許自動下單。

## AI / 訊號
- 每根新收盤 K 線只評估一次；穩態只掃最新一根。
- 模型快取預設 6 小時。
- 使用與實際規則式 SL/TP 相同的標籤出場定義；停用會使勝率事件與實際 SL/TP 不一致的分位數回歸出場。
- 以最終 SL/TP 計算含成本期望值，低於 0.05R 略過。
- OI / Funding / CVD 不再作為模型輸入；避免資料可用性與時間高度相關造成資料漂移。

## 效能 / 可靠性
- K 線與衍生品查詢加上 since 篩選。
- 前端不再訓練模型，僅讀取 outbox；圖表不因即時 close 變化而重建。
- 帳戶餘額查詢快取 60 秒。
- 心跳逾時後後端程序主動退出，讓 Docker restart policy 接手重啟。

## 可調整環境變數
- `TRADE_SIGNAL_MAX_AGE_MIN=6`
- `TRADE_MAX_ENTRY_DRIFT_ATR=0.5`
- `TRADE_ROUNDTRIP_COST_PCT=0.0012`（往返費用/滑價比例，請按實際帳戶調整）
- `TRADE_MIN_EXPECTANCY_R=0.05`
- `MODEL_CACHE_TTL_SEC=21600`
- `HEARTBEAT_STALE_EXIT_SEC=240`

部署時需重新安裝 backend/frontend requirements，並重新部署及重啟 Google Cloud 後端與 Streamlit Cloud 前端。建議先使用模擬盤驗證。

\n## AI 即時操作面板修正（2026-12-02）
- 修正前端將最新 K 線缺少 `AI_Prob` 誤顯示為 `0.0%` 的問題；無已記錄 AI 機率時顯示「尚無資料」，不再把缺值偽裝成 0%。
- 面板改顯示 outbox 最近一筆有 AI 機率的訊號及其時間，並將門檻依交易風格調整後顯示（保守 +8、積極 -8，限制 5%～90%）。
- 移除未經即時計算驗證、固定顯示綠燈的「多週期共振」標籤，改為顯示評分時間。
- 未修改策略進場條件、模型訓練、下單或風險參數；WAIT 仍代表最新 K 線目前沒有有效進場訊號。


## Compute Engine / Docker 診斷與訊號修復
- 補上 `train_or_get_ai_model()` 公開入口，修復 `compute_signals()` 呼叫未定義函式造成 signals 服務持續失敗的問題。
- 依資料快照快取模型，避免同一根 K 線重複訓練；新 K 線到來時重新訓練。
- 將 `diag_signals.py` 納入兩種 Dockerfile，並新增僅手動啟用的 Compose `diagnostics` profile。
- 診斷流程同步正式訊號後處理順序，修正有效 AI 門檻顯示，並加入資料庫連線預檢。
