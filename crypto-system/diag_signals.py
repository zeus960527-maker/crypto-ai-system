"""只讀診斷後端訊號流程；不寫入 outbox、不下單。

Compute Engine / Docker：
    docker compose --profile diagnostics run --rm diagnostics BTC
本機：python diag_signals.py BTC
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    load_dotenv(ROOT / "backend" / ".env")
except Exception:
    pass

if not os.getenv("SUPABASE_DB_URL", "").strip():
    raise SystemExit("[設定錯誤] 缺少 SUPABASE_DB_URL；請確認 Compute Engine 專案目錄的 .env 與 docker-compose env_file。")

import numpy as np
import pandas as pd
from sqlalchemy import text

from common import strategy_core as sc
from common.accounts import DEFAULT_TRADE_SETTINGS, _acct_engine, _load_settings
from common.config import OUTBOX_WRITER_USER

sym = (sys.argv[1] if len(sys.argv) > 1 else "BTC").upper()
if sym not in sc.COINS:
    raise SystemExit(f"不支援的幣種：{sym}；可用：{', '.join(sc.COINS)}")
tf = "5m"
cfg = sc.COINS[sym]

print(f"=== {sym} 訊號診斷（{tf}）===")
print("安全提示：本工具只讀取資料庫並在本機記憶體訓練模型，不會寫入 outbox 或送出訂單。")
print(f"[0] SUPABASE_DB_URL：已設定；APP_SECRET_KEY：{'已設定' if len(os.getenv('APP_SECRET_KEY', '').strip()) >= 16 else '未設定/少於 16 字元（trader 解密 API 金鑰會受影響）'}")

# 連線預檢，避免 load_historical_data 將 SQL 例外轉成空 DataFrame 後誤判為無 K 線。
try:
    with sc._engine().connect() as conn:
        conn.execute(text("SELECT 1"))
    print("[DB] Supabase 連線：正常")
except Exception as e:
    raise SystemExit(f"[DB] Supabase 連線失敗：{e!r}")

# 1) 取得後端實際採用的 writer 設定。
s = dict(DEFAULT_TRADE_SETTINGS)
try:
    with _acct_engine().connect() as conn:
        row = conn.execute(
            text("SELECT settings_json FROM app_users WHERE username=:u"),
            {"u": OUTBOX_WRITER_USER},
        ).first()
    print(f"[1] OUTBOX_WRITER_USER={OUTBOX_WRITER_USER}；帳號存在={bool(row)}")
    if row:
        s = _load_settings(row[0])
except Exception as e:
    print(f"[1] 讀取帳號設定失敗，暫以程式預設值診斷：{e!r}")

thresh = float(sc.clamp_user_thresh(s.get("ai_confidence_thresh", 70)))
style = str(s.get("trade_style", "平衡"))
days = max(1, int(s.get("backtest_days", 30)))
wave_thresholds = sc.get_wave_thresholds(thresh, style)
effective_thresh = wave_thresholds.get(sc.WAVE_SMALL, 70.0)
print(f"    後端實際設定：使用者門檻={thresh:.1f}%；風格={style}；"
      f"AI門檻：小波動={wave_thresholds[sc.WAVE_SMALL]:.1f}% / "
      f"大波動={wave_thresholds[sc.WAVE_LARGE]:.1f}% / "
      f"區間={wave_thresholds[sc.WAVE_RANGE]:.1f}%；回測天數={days}")

# 2) outbox 狀態。
try:
    with sc._engine().connect() as conn:
        r = conn.execute(
            text(f"SELECT count(*), max(id), max(signal_time_taipei) FROM {sc.OUTBOX_TABLE} WHERE UPPER(symbol) LIKE :s"),
            {"s": sym + "%"},
        ).first()
    print(f"[2] outbox：筆數={r[0]}；最大 id={r[1]}；最新訊號時間={r[2]}")
except Exception as e:
    print(f"[2] 讀取 outbox 失敗：{e!r}")

# 3) K 線資料及新鮮度。
df_all = sc.load_historical_data(cfg, None, days=max(days + 5, 14))
if df_all.empty:
    raise SystemExit(f"[3] 沒有讀到任何 K 線；請確認 {cfg.table} 有資料、fetcher 正常，並查看 backend logs。")
df = df_all[df_all["timeframe"] == tf].sort_values("open_time").reset_index(drop=True)
if df.empty:
    raise SystemExit(f"[3] 資料庫有其他週期資料，但沒有 {tf} K 線；請檢查 fetcher。")
now_tw = pd.Timestamp(sc.datetime.now(sc.TAIWAN_TZ).replace(tzinfo=None))
lag_min = (now_tw - df["open_time"].iloc[-1]).total_seconds() / 60
print(f"[3] {tf} K 線={len(df)} 根；最新={df['open_time'].iloc[-1]}；落後={lag_min:.1f} 分鐘（超過 20 分鐘需先查行情抓取）")
df = df[df["open_time"] >= df["open_time"].max() - pd.Timedelta(days=days)].reset_index(drop=True)

# 4) 指標與候選訊號。
htf = {k: df_all[df_all["timeframe"] == k] for k in ("15m", "1h", "4h")}
df, _, _ = sc.calculate_indicators(df, tf)
df = sc.build_candidate_signals(df, tf, higher_tf_dfs=htf)
cand = int((df["Base_Long"] | df["Base_Short"]).sum())
print(f"[4] 候選訊號={cand}/{len(df)}（Long={int(df['Base_Long'].sum())}；Short={int(df['Base_Short'].sum())}）")
print(f"    模型至少需要約 {sc.MODEL_MIN_LABELS} 筆有標註的候選（目前 CAND_MIN_SCORE={sc.get_config('CAND_MIN_SCORE','5')}、"
      f"CAND_MIN_MARGIN={sc.get_config('CAND_MIN_MARGIN','2')}、CAND_HARD={sc.get_config('CAND_HARD','macro,ema,htf')}）")
if cand < sc.MODEL_MIN_LABELS:
    print("    ⚠️ 候選數低於模型最低需求：請放寬 CAND_* 設定，或把「回測天數」調大（60/90）。")

# 5) 使用後端同一個公開模型入口。
model, sl_m, tp_m, n_lab, wins = sc.train_or_get_ai_model(df, f"{sym}_{tf}")
if model is None:
    print(f"[5] AI 模型不可用；有效標註樣本 n={n_lab}、成功數={wins}。可能原因：候選樣本不足、時間序列切分後任一段缺少正/負樣本，或訓練失敗；請同時查看 [model] log。")
else:
    print(f"[5] AI 模型訓練成功；有效標註樣本 n={n_lab}；成功數={wins}")

df = sc.add_trade_signals(df, (model, sl_m, tp_m), user_thresh=thresh, trade_style=style)
p = df["AI_Prob"].dropna()
if len(p):
    threshold_series = pd.to_numeric(df.get("AI_Threshold", pd.Series(dtype=float)), errors="coerce")
    passed = int((df["AI_Prob"] >= threshold_series).fillna(False).sum()) if len(threshold_series) else 0
    print(f"[6] AI_Prob 有效值={len(p)}；min={p.min():.3f}；中位={p.median():.3f}；max={p.max():.3f}；達各型態門檻={passed} 根")
else:
    print("[6] AI_Prob 沒有有效值；請優先檢查模型是否成功、獨立測試段是否產生推論值。")
raw_l, raw_s = int(df["Long_Signal"].sum()), int(df["Short_Signal"].sum())
print(f"    AI 門檻過濾後：Long={raw_l}；Short={raw_s}")

# 6) 完整複製 compute_signals 的訊號後處理順序，不呼叫 save_outbox。
df = sc.clamp_range_signals(df)
df = sc.filter_single_signal_per_wave(df, tf)
df = sc.fill_missing_tp_sl(df, sl_m, tp_m)
df = sc.clamp_range_signals(df)
df = sc.filter_single_signal_per_wave(df, tf)
before_expectancy = int((df["Long_Signal"] | df["Short_Signal"]).sum())
df = sc.filter_signals_by_expectancy(df)
after_expectancy = int((df["Long_Signal"] | df["Short_Signal"]).sum())
print(f"[7] 後處理：期望值過濾前={before_expectancy}；過濾後={after_expectancy}")

# 7) 僅列出最新已收盤 K 線附近的結果。
cols = [c for c in ["open_time", "close_price", "Long_Score", "Short_Score", "Base_Long", "Base_Short", "AI_Prob", "Long_Signal", "Short_Signal", "Wave_Size"] if c in df.columns]
print("[8] 最近 6 根 K 線：")
print(df[cols].tail(6).to_string(index=False))

closed = df[df["open_time"].apply(lambda t: sc._is_bar_closed(t, tf))]
recent = closed.tail(3)
recent_signals = recent[recent["Long_Signal"] | recent["Short_Signal"]] if not recent.empty else recent
print(f"[9] 最近 3 根已收盤 K 線可寫入訊號數={len(recent_signals)}。正式服務只有符合已收盤條件的訊號才會寫入 outbox。")
print("=== 診斷結束（未寫入資料、未下單）===")
