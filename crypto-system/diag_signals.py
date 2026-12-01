"""訊號診斷：逐關顯示「為什麼沒有訊號」。

放在 crypto-system/ 根目錄（和 common/、backend/ 同一層），用後端相同的環境變數執行：
    python diag_signals.py BTC
只讀取資料庫，不會寫入任何資料。
"""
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

import numpy as np
import pandas as pd
from sqlalchemy import text

from common import strategy_core as sc
from common.accounts import DEFAULT_TRADE_SETTINGS, _acct_engine, _load_settings
from common.config import OUTBOX_WRITER_USER

sym = (sys.argv[1] if len(sys.argv) > 1 else "BTC").upper()
tf = "5m"
cfg = sc.COINS[sym]

# 1) 後端實際使用的設定（和 signal_service 相同來源）
s = dict(DEFAULT_TRADE_SETTINGS)
try:
    with _acct_engine().connect() as conn:
        row = conn.execute(text("SELECT settings_json FROM app_users WHERE username=:u"),
                           {"u": OUTBOX_WRITER_USER}).first()
    print(f"[1] OUTBOX_WRITER_USER = {OUTBOX_WRITER_USER}，找到帳號：{bool(row)}")
    if row:
        s = _load_settings(row[0])
except Exception as e:
    print(f"[1] 讀取設定失敗，改用預設值：{e!r}")
thresh = s.get("ai_confidence_thresh", 25)
style = s.get("trade_style", "平衡")
days = int(s.get("backtest_days", 30))
print(f"    後端使用：門檻={thresh} 風格={style} 回測天數={days}")

# 2) outbox 現況
try:
    with sc._engine().connect() as conn:
        r = conn.execute(text(f"SELECT count(*), max(id), max(signal_time_taipei) FROM {sc.OUTBOX_TABLE} "
                              f"WHERE UPPER(symbol) LIKE :s"), {"s": sym + "%"}).first()
    print(f"[2] outbox（{sym}）：筆數={r[0]} 最大id={r[1]} 最新訊號時間={r[2]}")
except Exception as e:
    print(f"[2] 讀取 outbox 失敗：{e!r}")

# 3) K 線資料
df_all = sc.load_historical_data(cfg, None, days=max(days + 5, 14))
df = df_all[df_all["timeframe"] == tf].sort_values("open_time").reset_index(drop=True)
if df.empty:
    sys.exit("[3] 資料庫沒有 5m K 線")
now_tw = pd.Timestamp(sc.datetime.now(sc.TAIWAN_TZ).replace(tzinfo=None))
print(f"[3] 5m K 線 {len(df)} 根，最新 open_time={df['open_time'].iloc[-1]}，現在={now_tw}，"
      f"落後 {(now_tw - df['open_time'].iloc[-1]).total_seconds() / 60:.0f} 分鐘（>20 分鐘會被『資料過期』整批擋掉）")
df = df[df["open_time"] >= df["open_time"].max() - pd.Timedelta(days=days)].reset_index(drop=True)

# 4) 指標 → 候選 → 模型
htf = {k: df_all[df_all["timeframe"] == k] for k in ("15m", "1h", "4h")}
df, _, _ = sc.calculate_indicators(df, tf)
df = sc.build_candidate_signals(df, tf, higher_tf_dfs=htf)
cand = int((df["Base_Long"] | df["Base_Short"]).sum())
print(f"[4] 候選訊號（計分制）：{cand} 根 / {len(df)} 根（Long={int(df['Base_Long'].sum())} Short={int(df['Base_Short'].sum())}）")

model, sl_m, tp_m, n_lab, wins = sc.train_or_get_ai_model(df, f"{sym}_{tf}")
print(f"[5] 模型：{'已訓練' if model is not None else '❌ 沒有模型（樣本不足或切分失敗 → 完全不會出訊號）'}"
      f"｜有答案的候選樣本 n={n_lab}（需要 >=約 630 才切得出校準/測試段），成功數={wins}")

df = sc.add_trade_signals(df, (model, sl_m, tp_m), user_thresh=thresh, trade_style=style)
p = df["AI_Prob"].dropna()
if len(p):
    print(f"[6] AI_Prob（只存在於獨立測試段）：{len(p)} 根；min={p.min():.3f} 中位={p.median():.3f} "
          f"max={p.max():.3f}；>=25% 的有 {(p >= 0.25).sum()} 根")
else:
    print("[6] AI_Prob 全部是 NaN（沒有模型或推論失敗）")
raw_l, raw_s = int(df["Long_Signal"].sum()), int(df["Short_Signal"].sum())
print(f"    候選 ∩ 機率>=門檻：Long={raw_l} Short={raw_s}")

# 5) 區間修正 + 一波一單
df = sc.clamp_range_signals(df)
before = df[df["Long_Signal"] | df["Short_Signal"]][["open_time", "Long_Signal", "Wave_Size", "AI_Prob"]]
df = sc.filter_single_signal_per_wave(df)
after = df[df["Long_Signal"] | df["Short_Signal"]][["open_time", "Long_Signal", "Wave_Size", "AI_Prob"]]
print(f"[7] 區間修正後 {len(before)} 個 → 一波一單後 {len(after)} 個")
if len(before):
    print("    一波一單之前最後 5 個：")
    print(before.tail(5).to_string(index=False))
if len(after):
    print("    最終訊號最後 5 個（這些才會被寫進 outbox，且只有在最新 3 根已收盤 K 線內才寫）：")
    print(after.tail(5).to_string(index=False))

# 6) 最近 6 根
cols = ["open_time", "close_price", "Long_Score", "Short_Score", "Base_Long", "Base_Short", "AI_Prob", "Wave_Size"]
print("[8] 最近 6 根 K 線：")
print(df[cols].tail(6).to_string(index=False))
