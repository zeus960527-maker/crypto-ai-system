"""策略核心（無 Streamlit 相依）：讀 K 線 → 指標 → 交易型態 → 候選訊號 → AI(LightGBM) 過濾
→ AI 智慧止損/止盈 → 訊號寫入 strategy_signal_outbox。

後端（backend/）與前端（frontend/chart_ui.py）共用同一份程式，BTC / ETH / XAU 只差 CoinConfig。
原本三個 *_chart.py 各複製了一份 1200 行，現在只剩這一份。

【大小波動】每個候選訊號會依「趨勢強度」分成 小波動 / 大波動 兩種：
  小波動：短線快進快出（止損窄、止盈近、觀察期短）
  大波動：順勢大波段（止損寬、止盈遠、觀察期長、趨勢延伸止盈）
兩種各自有獨立的 AI 止損/止盈/進場模型，各自獨立「一波一單」，所以大波段進行中仍可出現小波動訊號。

【區間震盪】第三種類型（WAVE_RANGE）：行情在上下沿之間來回、沒有趨勢時，改做「高拋低吸」均值回歸單——
  下緣附近出現拒絕下跌的 K 線 → 做多；上緣附近出現拒絕上漲的 K 線 → 做空；止盈在區間另一端之前、止損放在區間外側。
  有自己獨立的 AI 止損/止盈/進場模型與「一波一單」計數（同方向可在冷卻 K 線數之後再進場）。
  只在偵測到區間行情、且價格位於上/下緣時才取代原本的趨勢候選訊號；其餘 K 線的趨勢訊號邏輯完全不變。
  【已拿掉】預設關閉（RANGE_SIGNALS 預設 0）；不再產生區間單。要重新啟用才設 RANGE_SIGNALS=1。

【ICT 確認】在上述所有候選訊號（小波動 / 大波動 / 區間）之上，再要求 ICT 條件達到最低分數：
  流動性掃蕩、結構轉換（MSS/BOS + 位移）、FVG 回測、Order Block 回測、折價/溢價區。
  只會「刪掉」不符合的候選，不會新增訊號；止損止盈、AI 門檻、下單流程不變。
  環境變數 ICT_ENABLED=0 可整個關閉（行為與加入 ICT 前相同）。
"""
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import lightgbm as lgb
from sqlalchemy import text

from .config import TAIWAN_TZ, OUTBOX_WRITER_USER, get_config  # noqa: F401  (OUTBOX_WRITER_USER 供外部匯入)
from .db import get_engine


@dataclass(frozen=True)
class CoinConfig:
    symbol: str          # 例如 "BTC"
    pair: str            # OKX 合約代號，例如 "BTC-USDT-SWAP"
    table: str           # K 線資料表，例如 "btc_contract_klines"
    y_scale: float = 1.0  # 圖表 Y 軸留白倍率（越大 K 棒越矮）


COINS = {
    "BTC": CoinConfig("BTC", "BTC-USDT-SWAP", "btc_contract_klines"),
    "ETH": CoinConfig("ETH", "ETH-USDT-SWAP", "eth_contract_klines"),
    "XAU": CoinConfig("XAU", "XAU-USDT-SWAP", "xau_contract_klines"),
}

TF_STEP = {"5m": "5min", "15m": "15min", "1h": "1h", "4h": "4h"}
OUTBOX_TABLE = "strategy_signal_outbox"
FEATURE_COLS = ["RSI", "vol_ratio", "body_ratio", "atr_ratio", "ema_diff", "macro_trend_bias", "macro_sentiment", "pattern_bullish_score", "pattern_bearish_score", "dir_sign", "ret_1", "ret_3", "ret_6", "ret_12", "realized_vol_20", "upper_wick_ratio", "lower_wick_ratio", "close_position", "ema21_distance_atr", "ema50_distance_atr", "channel_position", "trend_slope_atr", "volume_zscore", "rsi_change_3", "hour_sin", "hour_cos", "is_range"]

# ===== ICT 設定（皆可用環境變數覆寫；前後端要設成一致）=====
ICT_ENABLED = get_config("ICT_ENABLED", "1").lower() not in ("0", "false", "off", "no")
ICT_MIN_SCORE = int(float(get_config("ICT_MIN_SCORE", "1")))           # 5 項 ICT 條件至少成立幾項
ICT_KILLZONE_ONLY = get_config("ICT_KILLZONE_ONLY", "0").lower() in ("1", "true", "on", "yes")  # 只在 Killzone 出訊號
ICT_SWING_BARS = 2            # 擺動點：左右各幾根 K 線（右側幾根收完才算確認）
ICT_LIQUIDITY_LOOKBACK = 20   # 流動性：前幾根 K 線的最高/最低
ICT_EVENT_WINDOW = 12         # 掃蕩 / 結構轉換發生後，幾根 K 線內仍有效
ICT_DISPLACEMENT_ATR = 0.8    # 位移 K 線：實體至少幾 ATR
ICT_FVG_MIN_ATR = 0.10        # FVG 缺口至少幾 ATR
ICT_ZONE_MAX_AGE = 48         # FVG / Order Block 最多保留幾根 K 線
ICT_OB_SEARCH = 10            # 結構突破前，往回幾根找最後一根反向 K 線當 Order Block
ICT_DEALING_RANGE = 48        # 折價/溢價區：前幾根 K 線的高低點中線
ICT_KILLZONES_NY = ((2, 5), (7, 10))   # 紐約時間：倫敦 02:00-05:00、紐約上午 07:00-10:00

if ICT_ENABLED:
    FEATURE_COLS += ["ict_score", "ict_killzone"]

# ===== 大小波動設定（可自行調整）=====
WAVE_SMALL = "小波動"
WAVE_LARGE = "大波動"
BIG_WAVE_STRENGTH = 0.55   # 趨勢強度 >= 此值 → 大波動；略降讓更多單被歸為大波動、享受更遠止盈
LARGE_HORIZON_MULT = 2     # 大波動的觀察期 = 小波動的幾倍
# 學習用的固定止損/止盈（ATR 倍數）：用來判斷該候選單「成功/未達標」，訓練 AI 過濾器
WAVE_RANGE = "區間震盪"
WAVE_LABEL_RES = {WAVE_SMALL: (1.1, 2.4), WAVE_LARGE: (1.8, 6.0), WAVE_RANGE: (1.0, 1.5)}
_WAVES = (WAVE_SMALL, WAVE_LARGE, WAVE_RANGE)   # outbox 的 wave_size 欄位允許的值

# 依行情型態分開設定 AI 門檻與最低盈虧比。
# 基準值對應「使用者門檻 = 70」；使用者門檻每增減 1 點，各型態門檻同步平移 1 點。
# 注意：模型輸出的是校準後機率，而標籤事件（TP 先於 SL，RR 約 1.6~2.2）的基準勝率只有三成左右，
# 損益兩平機率約 35~41%。含成本期望值檢查（TRADE_MIN_EXPECTANCY_R）本身已擋掉負期望單，
# 所以 AI 門檻只需高於損益兩平並留安全邊際，不必設到 70% 以上。
_WAVE_THRESHOLDS = {
    "保守": {WAVE_SMALL: 44.0, WAVE_LARGE: 49.0, WAVE_RANGE: 42.0},
    "平衡": {WAVE_SMALL: 42.0, WAVE_LARGE: 46.0, WAVE_RANGE: 40.0},
    "積極": {WAVE_SMALL: 40.0, WAVE_LARGE: 43.0, WAVE_RANGE: 38.0},
}
_WAVE_MIN_RR = {WAVE_SMALL: 1.6, WAVE_LARGE: 2.0, WAVE_RANGE: 1.5}

# 門檻上下限與使用者可設定的最小值（皆可用環境變數覆寫；前後端要設成一致）
AI_THRESH_FLOOR = float(get_config("AI_THRESH_FLOOR", "35"))      # 任何型態的 AI 門檻最低值（%）
AI_THRESH_CEIL = float(get_config("AI_THRESH_CEIL", "90"))
USER_THRESH_MIN = int(float(get_config("AI_USER_THRESH_MIN", "30")))  # 使用者門檻設定的最小值（%）


def clamp_user_thresh(value, default=70):
    """把使用者儲存的門檻限制在 [USER_THRESH_MIN, 90]。"""
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        v = int(default)
    return max(USER_THRESH_MIN, min(90, v))


def get_wave_thresholds(user_thresh=70, trade_style="保守"):
    """回傳各行情型態 AI 門檻；使用者設定相對 70% 平移，並限制在 [AI_THRESH_FLOOR, AI_THRESH_CEIL]。"""
    style = str(trade_style or "保守")
    if "保守" in style:
        key = "保守"
    elif "積極" in style:
        key = "積極"
    else:
        key = "平衡"
    delta = float(user_thresh) - 70.0
    return {wave: max(AI_THRESH_FLOOR, min(AI_THRESH_CEIL, base + delta))
            for wave, base in _WAVE_THRESHOLDS[key].items()}
# 各波動大小的 AI 輸出範圍：stop=止損(ATR倍)、tp=止盈距離(ATR倍)、rr=盈虧比、pb=進場回檔(ATR倍)
# 調整：止損上限略降（更貼近結構）、止盈與 RR 上限提高（更積極止盈）
WAVE_CLIP = {
    WAVE_SMALL: {"stop": (1.2, 2.2), "tp": (1.2, 5.0), "rr": (1.4, 3.5), "pb": (0.0, 1.5)},
    WAVE_LARGE: {"stop": (1.8, 3.5), "tp": (3.5, 14.0), "rr": (2.0, 7.0), "pb": (0.0, 3.0)},
    WAVE_RANGE: {"stop": (1.0, 1.8), "tp": (0.8, 3.0), "rr": (1.0, 2.5), "pb": (0.0, 1.0)},
}

# ===== 止損不要太近（可自行調整；也可用環境變數 MIN_STOP_ATR_SMALL / _LARGE / _RANGE、STRUCT_SL_BUFFER_ATR 覆寫）=====
# 止損距離最少幾 ATR：低於這個距離很容易被一根針掃到。結構止損（swing 高低點）外側再留的緩衝也加大。
_MIN_STOP_ATR_DEFAULT = {WAVE_SMALL: 1.2, WAVE_LARGE: 1.8, WAVE_RANGE: 1.0}
STRUCT_SL_BUFFER_ATR = float(get_config("STRUCT_SL_BUFFER_ATR", "0.3"))
MAX_STOP_ATR = float(get_config("MAX_STOP_ATR", "3.5"))


def _min_stop_atr(wave):
    w = wave if wave in _MIN_STOP_ATR_DEFAULT else WAVE_SMALL
    key = {WAVE_SMALL: "SMALL", WAVE_LARGE: "LARGE", WAVE_RANGE: "RANGE"}[w]
    return float(get_config(f"MIN_STOP_ATR_{key}", str(_MIN_STOP_ATR_DEFAULT[w])))


# ===== 區間震盪設定（可自行調整）=====
RANGE_ENABLED = get_config("RANGE_SIGNALS", "0").lower() not in ("0", "false", "off", "no")
RANGE_LOOKBACK = {"5m": 48, "15m": 32, "1h": 24, "4h": 18}   # 區間上下緣取最近幾根 K 線的最高/最低（不含當根）
RANGE_WIDTH_ATR = (2.5, 9.0)      # 區間寬度（ATR 倍數）：太窄沒空間賺、太寬不像區間
RANGE_MAX_ER = 0.30               # 效率比 |淨位移|/路徑長：越低越是來回震盪；>此值視為有趨勢
RANGE_MAX_EMA_GAP_ATR = 0.8       # EMA21 與 EMA50 距離（ATR 倍數）：均線糾結才算區間
RANGE_MIN_CROSSES = 3             # 觀察期內收盤價穿越均線至少幾次
RANGE_EDGE_ZONE = 0.22            # 價格位於區間下緣/上緣多少比例以內才考慮進場（0.22 = 最下/最上 22%）
RANGE_BREAK_TOL_ATR = 0.30        # 收盤價最多可以超出區間外緣幾 ATR（超過視為突破，不接刀）
RANGE_MIN_SCORE = 3               # 嚴格模式：4 項區間確認至少成立 3 項
RANGE_OVERRIDE_TREND = True       # 區間邊緣的 K 線：區間訊號優先，取代同一根的趨勢候選（False = 只在沒有趨勢候選時才補區間單）
RANGE_HORIZON_MULT = 0.5          # 區間單的觀察期 = 小波動的幾倍（區間單應該很快見分曉）
RANGE_FALLBACK_RR = 1.8           # 區間單目標設為較容易到達的區間內側，不追求過遠止盈
RANGE_SL_BUFFER_ATR = 0.5         # 止損放在區間外緣再外側幾 ATR
RANGE_MIN_STOP_ATR = 1.0          # 止損距離最少幾 ATR（避免被雜訊洗掉）
RANGE_TP_BUFFER_ATR = 0.30        # 止盈不超過區間另一端再往內幾 ATR（碰不到的止盈沒意義）
RANGE_MIN_ROOM_ATR = 1.5          # 進場價離止盈目標至少要有幾 ATR 的空間，否則不出單
RANGE_MIN_RR = 1.5                # 區間單最低盈虧比；仍須通過含成本期望值檢查
RANGE_REENTRY_BARS = 12           # 同方向的區間單，距離上一張至少幾根 K 線才允許再進場（5m = 1 小時）

# 只有「已收盤」的 K 線上的訊號才允許寫入資料庫（避免未收盤K線的訊號跳出後又消失，卻已被永久記錄）
CONFIRM_DELAY_SEC = 15  # 收盤後多等幾秒，讓資料源把該根 K 線的最終值寫完


def _is_bar_closed(open_time, tf):
    """該根 K 線（以 open_time 表示）是否已經收盤。open_time 為台北時間、無時區。"""
    step = pd.Timedelta(TF_STEP.get(str(tf).lower(), "5min"))
    now_tw = pd.Timestamp(datetime.now(TAIWAN_TZ).replace(tzinfo=None))
    return pd.Timestamp(open_time) + step + pd.Timedelta(seconds=CONFIRM_DELAY_SEC) <= now_tw


def _log(msg, tag="core"):
    try:
        print(f"[{tag}] {datetime.now(TAIWAN_TZ).strftime('%m-%d %H:%M:%S')} {msg}", flush=True)
    except Exception:
        pass


def _engine():
    return get_engine("strategy", pool_size=3, max_overflow=2)


def ensure_schema():
    """建立 outbox 資料表與索引（可重複呼叫）。後端啟動時呼叫一次。"""
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS {OUTBOX_TABLE} (
                id BIGSERIAL PRIMARY KEY,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                signal_time_taipei TIMESTAMPTZ NOT NULL,
                direction TEXT NOT NULL,
                entry_price DOUBLE PRECISION,
                stop_loss DOUBLE PRECISION,
                take_profit DOUBLE PRECISION,
                status TEXT NOT NULL DEFAULT 'pending',
                sent_at TIMESTAMPTZ,
                error_message TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """))
        # 舊表補欄位（Discord 通知用）。
        # 若 status 欄位是這次才新增，把既有的歷史訊號標成 sent，避免第一次啟動把舊訊號全部重發到 Discord。
        has_status = conn.execute(text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :t AND column_name = 'status'"
        ), {"t": OUTBOX_TABLE}).first() is not None
        for col, ddl in (("status", "TEXT NOT NULL DEFAULT 'pending'"),
                         ("sent_at", "TIMESTAMPTZ"),
                         ("error_message", "TEXT"),
                         ("wave_size", "TEXT"),
                         ("candle_open_time", "TIMESTAMPTZ"),
                         ("atr_value", "DOUBLE PRECISION"),
                         ("ai_prob", "DOUBLE PRECISION"),
                         ("ai_threshold", "DOUBLE PRECISION"),
                         ("model_version", "TEXT"),
                         ("tradeable", "BOOLEAN NOT NULL DEFAULT TRUE")):
            conn.execute(text(f"ALTER TABLE {OUTBOX_TABLE} ADD COLUMN IF NOT EXISTS {col} {ddl}"))
        if not has_status:
            conn.execute(text(f"UPDATE {OUTBOX_TABLE} SET status = 'sent', sent_at = COALESCE(sent_at, now())"))
        # 舊版資料庫 CHECK constraint 未包含 expired，會令 notifier 重複 CheckViolation。
        conn.execute(text(f"ALTER TABLE {OUTBOX_TABLE} DROP CONSTRAINT IF EXISTS strategy_signal_outbox_status_check"))
        conn.execute(text(f"""
            ALTER TABLE {OUTBOX_TABLE}
            ADD CONSTRAINT strategy_signal_outbox_status_check
            CHECK (status IN ('pending','processing','sent','failed','expired'))
        """))
    for cfg in COINS.values():
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    f"CREATE INDEX IF NOT EXISTS idx_{cfg.symbol.lower()}_klines_tf_time "
                    f"ON {cfg.table} (timeframe, open_time DESC);"
                ))
        except Exception as e:
            _log(f"建立 {cfg.table} 索引略過：{e}")
    try:
        with engine.begin() as conn:
            conn.execute(text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_sym_tf_time "
                f"ON {OUTBOX_TABLE} (symbol, timeframe, signal_time_taipei);"
            ))
    except Exception as e:
        _log(f"建立 outbox 唯一索引略過：{e}")
    try:
        with engine.begin() as conn:
            # 下單服務依週期與新增 ID 讀取最新訊號；兼容舊資料庫的 TEXT 訊號時間欄位。
            conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS idx_outbox_trade_id "
                f"ON {OUTBOX_TABLE} (timeframe, id DESC);"
            ))
    except Exception as e:
        _log(f"建立 outbox 下單查詢索引略過：{e}")


_SAVED_CACHE = set()
_SAVED_LOCK = threading.Lock()


# 寫入 outbox 規則：
#   - 只掃描「最新 OUTBOX_SCAN_BARS 根已收盤 K 線」，其中出現的訊號 → status='pending'（發 Discord / 可下單）
#   - 更早的歷史 K 線一律不寫入、不通知、不下單
#   - 若這幾根 K 線已過期（代表 K 線資料沒有更新），整批不寫入，避免用舊資料觸發通知/下單
OUTBOX_SCAN_BARS = 1  # 穩態只處理最新已收盤 K 線


def save_all_signals_to_outbox(symbol, tf, view_df):
    """只檢查最新 OUTBOX_SCAN_BARS 根「已收盤」K 線有沒有訊號，有就寫入 outbox（pending）。
    已存在的列不重複寫（ON CONFLICT DO NOTHING）。
    """
    try:
        if view_df is None or view_df.empty:
            return
        tf_l = str(tf).lower()
        step = pd.Timedelta(TF_STEP.get(tf_l, "5min"))

        df_sorted = view_df.sort_values("open_time")
        # 只需檢查尾端幾根：先剔除尚未收盤的那一根，再取最新 N 根
        tail = df_sorted.tail(OUTBOX_SCAN_BARS + 2)
        closed_mask = [_is_bar_closed(t, tf_l) for t in tail["open_time"]]
        latest = tail[closed_mask].tail(OUTBOX_SCAN_BARS).copy()
        if latest.empty:
            return

        # 資料過期保護：最新一根已收盤 K 線應該就在「現在」附近
        now_tw = pd.Timestamp(datetime.now(TAIWAN_TZ).replace(tzinfo=None))
        newest_open = pd.Timestamp(latest["open_time"].iloc[-1])
        if getattr(newest_open, "tzinfo", None) is not None:
            newest_open = newest_open.tz_convert("Asia/Taipei").tz_localize(None)
        if newest_open < now_tw - step * (OUTBOX_SCAN_BARS + 1):
            _log(f"K 線資料過期：{symbol} {tf_l} 最新已收盤 K 線為 {newest_open}，略過本輪訊號寫入",
                 tag=symbol.lower())
            return

        sigs = latest[latest["Long_Signal"] | latest["Short_Signal"]]
        sigs = sigs[sigs["Stop_Loss"].notna() & sigs["Take_Profit"].notna()]
        if sigs.empty:
            return

        with _SAVED_LOCK:
            if len(_SAVED_CACHE) > 10000:
                _SAVED_CACHE.clear()

        rows, keys = [], []
        for _, r in sigs.iterrows():
            t0 = pd.Timestamp(r["open_time"])
            if getattr(t0, "tzinfo", None) is not None:
                t0 = t0.tz_convert("Asia/Taipei").tz_localize(None)
            cache_key = (symbol, tf_l, t0, "pending")
            if cache_key in _SAVED_CACHE:
                continue
            price = r["Sig_Price"] if pd.notna(r.get("Sig_Price")) else r["close_price"]
            wave = r.get("Wave_Size")
            t0_aware = t0.to_pydatetime().replace(tzinfo=TAIWAN_TZ)
            rows.append({
                "sym": symbol, "tf": tf_l,
                "t0": t0_aware,
                "cot": t0_aware,
                "d": "LONG" if bool(r["Long_Signal"]) else "SHORT",
                "e": float(price), "sl": float(r["Stop_Loss"]), "tp": float(r["Take_Profit"]),
                "w": wave if wave in _WAVES else None,
                "atr": float(r.get("ATR")) if pd.notna(r.get("ATR")) else None,
                "prob": float(r.get("AI_Prob")) if pd.notna(r.get("AI_Prob")) else None,
                "threshold": float(r.get("AI_Threshold")) if pd.notna(r.get("AI_Threshold")) else None,
                "version": str(r.get("Model_Version") or "lgbm-cal-v2"),
                "st": "pending",
            })
            keys.append(cache_key)
        if not rows:
            return

        with _engine().begin() as conn:
            conn.execute(
                text(f"""
                    INSERT INTO {OUTBOX_TABLE}
                        (symbol, timeframe, signal_time_taipei, candle_open_time,
                         direction, entry_price, stop_loss, take_profit, wave_size, status,
                         atr_value, ai_prob, ai_threshold, model_version, tradeable)
                    VALUES (:sym, :tf, :t0, :cot, :d, :e, :sl, :tp, :w, :st,
                            :atr, :prob, :threshold, :version, TRUE)
                    ON CONFLICT DO NOTHING
                """),
                rows,
            )
        with _SAVED_LOCK:
            _SAVED_CACHE.update(keys)
        _log(f"outbox 寫入 {symbol}: 最新 {OUTBOX_SCAN_BARS} 根 K 線內新增 pending={len(rows)}",
             tag=symbol.lower())
    except Exception as e:
        _log(f"寫入 {OUTBOX_TABLE} 失敗：{e}", tag=symbol.lower())


def _load_outbox_signals(symbol, tf, since_time):
    """回傳 {時間: (方向, 進場, 止損, 止盈, 波動大小)}。舊欄位不存在時自動退回不含 wave_size 的查詢。"""
    try:
        params = {"sym": symbol + "%", "tf": str(tf).lower()}
        df = None
        with _engine().connect() as conn:
            for cols in ("signal_time_taipei, direction, entry_price, stop_loss, take_profit, wave_size, ai_prob",
                         "signal_time_taipei, direction, entry_price, stop_loss, take_profit, wave_size"):
                try:
                    df = pd.read_sql(
                        text(f"""
                            SELECT {cols}
                            FROM {OUTBOX_TABLE}
                            WHERE UPPER(symbol) LIKE :sym AND LOWER(timeframe) = :tf
                            ORDER BY id DESC LIMIT 500
                        """),
                        con=conn, params=params,
                    )
                    break
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    df = None
        if df is None or df.empty:
            return {}
        if "wave_size" not in df.columns:
            df["wave_size"] = None
        if "ai_prob" not in df.columns:
            df["ai_prob"] = np.nan
        t = pd.to_datetime(df["signal_time_taipei"], errors="coerce")
        if getattr(t.dt, "tz", None) is not None:
            t = t.dt.tz_convert("Asia/Taipei").dt.tz_localize(None)
        ep = pd.to_numeric(df["entry_price"], errors="coerce")
        sl = pd.to_numeric(df["stop_loss"], errors="coerce")
        tp = pd.to_numeric(df["take_profit"], errors="coerce")
        since = pd.Timestamp(since_time)
        out = {}
        for ts, d, e, l, p_, w, prob in zip(t, df["direction"].astype(str).str.strip().str.upper(), ep, sl, tp, df["wave_size"], pd.to_numeric(df["ai_prob"], errors="coerce")):
            if pd.isna(ts) or ts < since:
                continue
            w = w if w in _WAVES else None
            if "LONG" in d or "BUY" in d or "多" in d:
                out[ts] = ("LONG", e, l, p_, w, prob)
            elif "SHORT" in d or "SELL" in d or "空" in d:
                out[ts] = ("SHORT", e, l, p_, w, prob)
        return out
    except Exception:
        return {}


# 前端可以用 set_outbox_loader() 換成帶 st.cache_data 的版本；後端直接讀資料庫
outbox_loader = _load_outbox_signals


def set_outbox_loader(fn):
    global outbox_loader
    outbox_loader = fn


def load_historical_data(cfg, tf=None, days=95):
    try:
        cols = "timeframe, open_time, open_price, high_price, low_price, close_price, volume"
        tfs = [tf] if tf else ["5m", "15m", "1h", "4h"]
        dfs = []
        # 不用 open_time >= since_ms：欄位可能是 BIGINT(ms) 或 TIMESTAMPTZ，
        # 與整數毫秒比較在 Postgres 會型別轉換錯誤或濾掉全部資料。
        # 改為只依 LIMIT 取最新 N 根，再在 pandas 端依天數裁切。
        with _engine().connect() as conn:
            for t_item in tfs:
                limit_rows = max(500, int(max(1, days) * {"5m": 288, "15m": 96, "1h": 24, "4h": 6}[t_item] * 1.25))
                sql = text(f"""
                    SELECT {cols} FROM {cfg.table}
                    WHERE timeframe = :tf
                    ORDER BY open_time DESC
                    LIMIT :lim
                """)
                part = pd.read_sql(sql, con=conn, params={"tf": t_item, "lim": limit_rows})
                if not part.empty:
                    dfs.append(part)
        if not dfs:
            _log(f"load_historical_data({cfg.symbol}): 資料表無資料", tag="data")
            return pd.DataFrame()
        raw = pd.concat(dfs, ignore_index=True)
        df = raw.drop_duplicates(subset=["timeframe", "open_time"], keep="last").sort_values("open_time").reset_index(drop=True)
    except Exception as e:
        _log(f"load_historical_data({cfg.symbol}) 失敗：{e!r}", tag="data")
        return pd.DataFrame()

    df["symbol"] = cfg.symbol
    if pd.api.types.is_numeric_dtype(df["open_time"]):
        sample_value = df["open_time"].iloc[0] if not df["open_time"].empty else 0
        unit = "ms" if sample_value > 10_000_000_000 else "s"
        df["open_time"] = pd.to_datetime(df["open_time"], unit=unit, errors="coerce", utc=True)
    else:
        df["open_time"] = pd.to_datetime(df["open_time"], errors="coerce", utc=True)
    df["open_time"] = df["open_time"].dt.tz_convert("Asia/Taipei").dt.tz_localize(None)
    # 依天數裁切（在時間型別轉換之後）
    if days and not df.empty:
        cutoff = df["open_time"].max() - pd.Timedelta(days=max(1, int(days)))
        df = df[df["open_time"] >= cutoff].reset_index(drop=True)
    # 僅將衍生品快照向後合併到 5m K 線；絕不使用未來時間的 OI/Funding/CVD。
    try:
        from .market_data import load_metrics
        metric = load_metrics(cfg.symbol, since=pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=max(1, int(days)) + 2))
        if not metric.empty:
            metric = metric.sort_values("open_time").copy()
            oi_series = pd.to_numeric(metric["open_interest"], errors="coerce")
            metric["oi_change_pct"] = ((oi_series - oi_series.shift(1)) / oi_series.shift(1).replace(0, np.nan) * 100.0).clip(-100, 100)
            df = df.sort_values("open_time")
            df = pd.merge_asof(df, metric, on="open_time", by=None, direction="backward", tolerance=pd.Timedelta("15min"))
            # 市場指標只對 5m K 線有效，其他週期不假裝有衍生品資料。
            mask_non_5m = df["timeframe"].astype(str).str.lower() != "5m"
            for col in ("open_interest", "funding_rate", "cvd_delta", "cvd_ratio", "trade_count"):
                if col in df.columns:
                    df.loc[mask_non_5m, col] = np.nan
        else:
            for col in ("funding_rate", "cvd_delta", "cvd_ratio"):
                df[col] = np.nan
            df["oi_change_pct"] = np.nan
    except Exception as e:
        _log(f"讀取衍生品資料失敗，使用中性特徵：{e!r}", tag="market")
        for col in ("oi_change_pct", "funding_rate", "cvd_delta", "cvd_ratio"):
            df[col] = np.nan
    for col in ["open_price", "high_price", "low_price", "close_price", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.dropna(subset=["open_time", "open_price", "high_price", "low_price", "close_price", "volume"])


def detect_chart_patterns(df):
    """以 scipy 擺動高低點 + 頸線突破確認 W/M 與頭肩型態；其他型態保留簡化判斷。"""
    from scipy.signal import find_peaks
    df = df.copy()
    n = len(df)
    w_bottom = np.zeros(n); m_top = np.zeros(n)
    hs_bottom = np.zeros(n); hs_top = np.zeros(n)
    triangle = np.zeros(n); bull_flag = np.zeros(n); bear_flag = np.zeros(n)
    if n >= 35:
        highs = pd.to_numeric(df["high_price"], errors="coerce").to_numpy()
        lows = pd.to_numeric(df["low_price"], errors="coerce").to_numpy()
        closes = pd.to_numeric(df["close_price"], errors="coerce").to_numpy()
        atr = pd.to_numeric(df.get("ATR", pd.Series(np.nan, index=df.index)), errors="coerce").to_numpy()
        # prominence 以局部 ATR 為尺度，避免把微小抖動當成轉折點。
        med_atr = np.nanmedian(atr) if np.isfinite(atr).any() else np.nanmedian(highs-lows)
        prominence = max(float(med_atr) * 0.35 if np.isfinite(med_atr) else 0.0, 1e-12)
        troughs, _ = find_peaks(-lows, prominence=prominence, distance=3)
        peaks, _ = find_peaks(highs, prominence=prominence, distance=3)
        trough_set, peak_set = set(map(int, troughs)), set(map(int, peaks))
        for i in range(30, n):
            lo = max(0, i - 30)
            t = [x for x in troughs if lo <= x < i]
            h = [x for x in peaks if lo <= x < i]
            if len(t) >= 2:
                x1, x2 = t[-2], t[-1]
                base = max(min(lows[x1], lows[x2]), 1e-12)
                neckline = np.max(highs[x1:x2+1]) if x2 > x1 else 0
                similar = abs(lows[x1]-lows[x2]) / base < 0.008
                if similar and closes[i] > neckline:
                    w_bottom[i] = 1.0
                if len(t) >= 3:
                    l_sh, l_head, l_sh2 = t[-3:]
                    if lows[l_head] < min(lows[l_sh], lows[l_sh2]) and abs(lows[l_sh]-lows[l_sh2])/max(lows[l_sh],1e-12) < 0.012:
                        neck = max(np.max(highs[l_sh:l_head+1]), np.max(highs[l_head:l_sh2+1]))
                        if closes[i] > neck: hs_bottom[i] = 1.0
            if len(h) >= 2:
                x1, x2 = h[-2], h[-1]
                top = max(min(highs[x1], highs[x2]), 1e-12)
                neckline = np.min(lows[x1:x2+1]) if x2 > x1 else np.inf
                similar = abs(highs[x1]-highs[x2]) / top < 0.008
                if similar and closes[i] < neckline: m_top[i] = 1.0
                if len(h) >= 3:
                    r_sh, head, r_sh2 = h[-3:]
                    if highs[head] > max(highs[r_sh], highs[r_sh2]) and abs(highs[r_sh]-highs[r_sh2])/max(highs[r_sh],1e-12) < 0.012:
                        neck = min(np.min(lows[r_sh:head+1]), np.min(lows[head:r_sh2+1]))
                        if closes[i] < neck: hs_top[i] = 1.0
            h_sub, l_sub, c_sub = highs[i-30:i+1], lows[i-30:i+1], closes[i-30:i+1]
            if np.std(h_sub[-15:]) < np.std(h_sub[:15]) * 0.7 and np.std(l_sub[-15:]) < np.std(l_sub[:15]) * 0.7:
                triangle[i] = 1.0
            if c_sub[0] > 0:
                impulse = (c_sub[10] - c_sub[0]) / c_sub[0]
                if impulse > 0.02 and np.std(c_sub[10:]) < np.std(c_sub[:10]) * 0.8: bull_flag[i] = 1.0
                elif impulse < -0.02 and np.std(c_sub[10:]) < np.std(c_sub[:10]) * 0.8: bear_flag[i] = 1.0
    df["pattern_W_Bottom"] = w_bottom
    df["pattern_M_Top"] = m_top
    df["pattern_HS_Bottom"] = hs_bottom
    df["pattern_HS_Top"] = hs_top
    df["pattern_Triangle"] = triangle
    df["pattern_Bull_Flag"] = bull_flag
    df["pattern_Bear_Flag"] = bear_flag
    df["pattern_bullish_score"] = w_bottom + hs_bottom + triangle * 0.5 + bull_flag
    df["pattern_bearish_score"] = m_top + hs_top + triangle * 0.5 + bear_flag
    return df


def calculate_trendline_channel(df, window=30, num_dev=1.8):
    df = df.copy()
    close = df["close_price"].astype(float).values
    n = len(close)
    mid = np.full(n, np.nan)
    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)
    if n >= window:
        x = np.arange(window, dtype=float)
        xc = x - x.mean()
        sxx = float((xc ** 2).sum())
        wins = np.lib.stride_tricks.sliding_window_view(close, window)
        ym = wins.mean(axis=1)
        yc = wins - ym[:, None]
        slope = (yc @ xc) / sxx
        intercept = ym - slope * x.mean()
        center = slope * (window - 1) + intercept
        resid = yc - slope[:, None] * xc[None, :]
        std = resid.std(axis=1)
        mid[window - 1:] = center
        upper[window - 1:] = center + num_dev * std
        lower[window - 1:] = center - num_dev * std
    df["Trend_Mid"] = mid
    df["Trend_Resistance"] = upper
    df["Trend_Support"] = lower
    return df


def calculate_indicators(df, tf):
    df = df.copy()
    df["EMA_21"] = df["close_price"].ewm(span=21, adjust=False).mean()
    df["EMA_50"] = df["close_price"].ewm(span=50, adjust=False).mean()
    df["EMA_100"] = df["close_price"].ewm(span=100, adjust=False).mean()

    win = 20 if tf in ["5m", "15m"] else 40
    dev = 1.5 if tf in ["5m", "15m"] else 2.0
    df = calculate_trendline_channel(df, win, dev)
    df = detect_chart_patterns(df)

    delta = df["close_price"].diff()
    gain = delta.where(delta > 0, 0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    df["RSI"] = (100 - 100 / (1 + rs)).fillna(50)

    high_low = df["high_price"] - df["low_price"]
    high_close = (df["high_price"] - df["close_price"].shift()).abs()
    low_close = (df["low_price"] - df["close_price"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df["ATR"] = tr.rolling(14).mean()
    df["Vol_SMA20"] = df["volume"].rolling(20).mean()

    body = (df["close_price"] - df["open_price"]).abs()
    candle_range = df["high_price"] - df["low_price"]
    df["Body_Ratio"] = (body / candle_range.replace(0, np.nan)).fillna(0)

    df["price_sma50"] = df["close_price"].rolling(50).mean()
    df["macro_trend_bias"] = (df["close_price"] - df["price_sma50"]) / df["price_sma50"].replace(0, np.nan)
    df["volume_liquidity_score"] = df["volume"] / df["volume"].rolling(50).mean().replace(0, np.nan)
    df["macro_sentiment"] = np.where(df["macro_trend_bias"] > 0, 1.0, -1.0) * df["volume_liquidity_score"].fillna(1.0)
    close = df["close_price"].replace(0, np.nan)
    candle_range = (df["high_price"] - df["low_price"]).replace(0, np.nan)
    df["ret_1"], df["ret_3"] = close.pct_change(1), close.pct_change(3)
    df["ret_6"], df["ret_12"] = close.pct_change(6), close.pct_change(12)
    df["realized_vol_20"] = df["ret_1"].rolling(20).std()
    df["upper_wick_ratio"] = (df["high_price"] - df[["open_price", "close_price"]].max(axis=1)) / candle_range
    df["lower_wick_ratio"] = (df[["open_price", "close_price"]].min(axis=1) - df["low_price"]) / candle_range
    df["close_position"] = (df["close_price"] - df["low_price"]) / candle_range
    atr_safe = df["ATR"].replace(0, np.nan)
    df["ema21_distance_atr"] = (df["close_price"] - df["EMA_21"]) / atr_safe
    df["ema50_distance_atr"] = (df["close_price"] - df["EMA_50"]) / atr_safe
    width = (df["Trend_Resistance"] - df["Trend_Support"]).replace(0, np.nan)
    df["channel_position"] = (df["close_price"] - df["Trend_Support"]) / width
    df["trend_slope_atr"] = (df["Trend_Mid"] - df["Trend_Mid"].shift(5)) / (atr_safe * 5)
    vol_std = df["volume"].rolling(50).std().replace(0, np.nan)
    df["volume_zscore"] = (df["volume"] - df["volume"].rolling(50).mean()) / vol_std
    df["rsi_change_3"] = df["RSI"].diff(3)
    minute = df["open_time"].dt.hour * 60 + df["open_time"].dt.minute
    df["hour_sin"] = np.sin(2 * np.pi * minute / 1440.0)
    df["hour_cos"] = np.cos(2 * np.pi * minute / 1440.0)
    # 衍生品資料缺失時保持 NaN，模型輸入才中性填 0；不因 API 失敗阻斷整個策略。
    for col in ("oi_change_pct", "funding_rate", "cvd_delta", "cvd_ratio"):
        if col not in df.columns:
            df[col] = np.nan
    df["derivatives_available"] = df[["oi_change_pct", "funding_rate", "cvd_delta", "cvd_ratio"]].notna().any(axis=1).astype(float)
    return df, win, dev


def _row_features(row):
    """取出模型特徵。row 內含字串欄位（Trade_Result、Wave_Size…）時型別會變成 object，LightGBM 不吃，所以先轉 float。"""
    return pd.DataFrame([row[FEATURE_COLS].astype(float).fillna(0)])


def _calculate_ai_tp_sl_base(row, is_long, ai_prob, model_sl_reg=None, model_tp_reg=None):
    """【AI 判斷止盈止損】透過 AI 回歸模型與信心機率動態預測最佳止損倍數與盈虧比
    調整：基礎 RR 提高、信心越高止損越緊、止盈更積極。"""
    atr = row.get('ATR', 0)
    if pd.isna(atr) or atr <= 0:
        return 1.3, 2.8

    if model_sl_reg is not None and model_tp_reg is not None:
        try:
            feats = _row_features(row)
            pred_stop = float(model_sl_reg.predict(feats)[0])
            pred_rr = float(model_tp_reg.predict(feats)[0])
            stop_mult = max(0.9, min(2.8, pred_stop))
            rr_ratio = max(1.6, min(5.5, pred_rr))
            return stop_mult, rr_ratio
        except Exception:
            pass

    # 分類器機率不再反過來改變它自己要預測的 TP/SL 事件，避免標籤定義循環。
    return 1.3, 2.8


# ===== 趨勢延伸止盈：趨勢強時把止盈拉遠，讓順勢單多跑一段（可自行調整這三個數字）=====
TREND_RR_BOOST = 2.0      # 趨勢最強時，盈虧比最多放大到原本的幾倍（更積極）
TREND_RR_MAX = 8.0        # 放大後盈虧比的上限
TREND_GAP_RANGE = (0.25, 1.4)  # EMA21 與 EMA50 的距離（以 ATR 為單位）：<=0.25 不延伸，>=1.4 延伸到最大


def _heuristic_tp_sl(row, is_long, ai_prob, model_sl_reg=None, model_tp_reg=None):
    """規則式止損/盈虧比。小波動：窄止損、近止盈、不延伸；大波動：寬止損、趨勢延伸止盈。"""
    wave = row.get("Wave_Size", WAVE_SMALL)
    stop_mult, rr_ratio = _calculate_ai_tp_sl_base(row, is_long, ai_prob, model_sl_reg, model_tp_reg)
    try:
        atr = float(row.get("ATR", 0))
        gap = float(row.get("EMA_21")) - float(row.get("EMA_50"))
        macro = float(row.get("macro_trend_bias", 0))
        d = 1.0 if is_long else -1.0
        if wave == WAVE_LARGE and atr > 0 and np.isfinite(atr) and np.isfinite(gap) and d * macro > 0:
            lo, hi = TREND_GAP_RANGE
            strength = min(max((d * gap / atr - lo) / (hi - lo), 0.0), 1.0)
            rr_ratio = min(rr_ratio * (1.0 + strength * (TREND_RR_BOOST - 1.0)), max(TREND_RR_MAX, rr_ratio))
    except Exception:
        pass
    clip = WAVE_CLIP.get(wave, WAVE_CLIP[WAVE_SMALL])
    if wave == WAVE_RANGE:
        rr_ratio = min(rr_ratio, RANGE_FALLBACK_RR)   # 區間單目標在區間另一端附近，不追大盈虧比
    if wave == WAVE_LARGE:
        rr_ratio = max(rr_ratio, 3.5)   # 大波段至少要有 3.5 倍盈虧比才有意義（更積極）
    stop_mult = float(np.clip(stop_mult, *clip["stop"]))
    rr_ratio = float(np.clip(rr_ratio, *clip["rr"]))
    return stop_mult, rr_ratio


def calculate_ai_tp_sl(row, is_long, ai_prob, model_sl_reg=None, model_tp_reg=None):
    """以固定、可重現的波動類型規則產生 SL/TP；與分類器標籤使用同一套出場定義。"""
    stop_mult, rr_ratio = _heuristic_tp_sl(row, is_long, ai_prob, None, None)
    return stop_mult, rr_ratio, 0.0, False


# ===== 止盈距離上限（ATR 倍數）：止盈距離 = 止損距離 × RR，結構止損一寬、RR 一放大就會遠到碰不到，
# 所以另外限制「止盈離進場價最多幾 ATR」。可用環境變數 TP_MAX_ATR_SMALL / _LARGE / _RANGE 覆寫。=====
_TP_MAX_ATR_DEFAULT = {WAVE_SMALL: 3.0, WAVE_LARGE: 6.0, WAVE_RANGE: 2.5}
_TP_MAX_ATR_ENV = {WAVE_SMALL: "SMALL", WAVE_LARGE: "LARGE", WAVE_RANGE: "RANGE"}


def _tp_max_atr(wave):
    w = wave if wave in _TP_MAX_ATR_DEFAULT else WAVE_SMALL
    return float(get_config(f"TP_MAX_ATR_{_TP_MAX_ATR_ENV[w]}", str(_TP_MAX_ATR_DEFAULT[w])))


def _cap_rr(wave, risk, atr, rr):
    """把盈虧比壓低到「止盈距離 <= 該波動類型的 TP_MAX_ATR × ATR」；被壓低後 RR 若不足最低 RR，訊號會被後面的過濾擋掉。"""
    try:
        if np.isfinite(risk) and risk > 0 and np.isfinite(atr) and atr > 0:
            return float(min(rr, _tp_max_atr(wave) * atr / risk))
    except Exception:
        pass
    return rr


def _wave_at(df, i):
    return df["Wave_Size"].iloc[i] if "Wave_Size" in df.columns else WAVE_SMALL


def judge_tp_sl(direction, sl, tp, high_arr, low_arr, start):
    h = high_arr[start:]
    l = low_arr[start:]
    if len(h) == 0:
        return "觀察中"
    if direction == "LONG":
        hit_sl, hit_tp = l <= sl, h >= tp
    else:
        hit_sl, hit_tp = h >= sl, l <= tp
    sl_pos = np.flatnonzero(hit_sl)
    tp_pos = np.flatnonzero(hit_tp)
    if sl_pos.size == 0 and tp_pos.size == 0:
        return "觀察中"
    if tp_pos.size == 0:
        return "未達標"
    if sl_pos.size == 0:
        return "成功"
    return "成功" if tp_pos[0] < sl_pos[0] else "未達標"


def _ict_zone_retests(df, new_zones, is_long):
    """追蹤多方（支撐）或空方（壓力）區域，回傳每根 K 線是否回測到仍有效的區域。
    new_zones: {形成位置: [(下緣, 上緣), ...]}。形成當根不算回測；收盤穿越區域或超過保留根數即失效。"""
    high, low, close = df["high_price"].values, df["low_price"].values, df["close_price"].values
    hit = np.zeros(len(df), dtype=bool)
    active = []   # (形成位置, 下緣, 上緣)
    for i in range(len(df)):
        kept = []
        for born, bottom, top in active:
            broken = close[i] < bottom if is_long else close[i] > top
            if broken or i - born > ICT_ZONE_MAX_AGE:
                continue
            kept.append((born, bottom, top))
            if low[i] <= top and high[i] >= bottom:
                hit[i] = True
        active = kept + [(i, b, t) for b, t in new_zones.get(i, [])]
    return hit


def add_ict_features(df):
    """計算 ICT 條件（全部只用當根 K 線及之前的資料，沒有未來資訊）。
    輸出 ICT_Long_Score / ICT_Short_Score（0~5）與 ict_killzone。"""
    df = df.copy()
    o, h, l, c = df["open_price"], df["high_price"], df["low_price"], df["close_price"]
    atr = df["ATR"].replace(0, np.nan)
    k, win = ICT_SWING_BARS, ICT_EVENT_WINDOW

    def _recent(event):
        return event.fillna(False).astype(float).rolling(win, min_periods=1).max().astype(bool)

    # 1. 流動性掃蕩：刺穿前低/前高後，收盤收回
    prior_low = l.rolling(ICT_LIQUIDITY_LOOKBACK).min().shift(1)
    prior_high = h.rolling(ICT_LIQUIDITY_LOOKBACK).max().shift(1)
    sweep_long = _recent((l < prior_low) & (c > prior_low))
    sweep_short = _recent((h > prior_high) & (c < prior_high))

    # 2. 結構轉換 MSS/BOS：帶位移的 K 線收盤突破最近一個「已確認」的擺動點
    pivot_high = h.shift(k) == h.rolling(2 * k + 1).max()
    pivot_low = l.shift(k) == l.rolling(2 * k + 1).min()
    swing_high = h.shift(k).where(pivot_high).ffill().shift(1)
    swing_low = l.shift(k).where(pivot_low).ffill().shift(1)
    displaced = (c - o).abs() >= ICT_DISPLACEMENT_ATR * atr
    bos_up = (c > swing_high) & (c.shift(1) <= swing_high) & (c > o) & displaced
    bos_down = (c < swing_low) & (c.shift(1) >= swing_low) & (c < o) & displaced
    mss_long, mss_short = _recent(bos_up), _recent(bos_down)

    # 3. FVG：三根 K 線之間的缺口，之後價格回到缺口
    min_gap = ICT_FVG_MIN_ATR * atr
    fvg_up = ((l - h.shift(2)) >= min_gap) & (c.shift(1) > o.shift(1))
    fvg_down = ((l.shift(2) - h) >= min_gap) & (c.shift(1) < o.shift(1))
    zones_up = {int(i): [(h.iat[i - 2], l.iat[i])] for i in np.flatnonzero(fvg_up.values)}
    zones_down = {int(i): [(h.iat[i], l.iat[i - 2])] for i in np.flatnonzero(fvg_down.values)}
    fvg_long = _ict_zone_retests(df, zones_up, True)
    fvg_short = _ict_zone_retests(df, zones_down, False)

    # 4. Order Block：造成結構突破前的最後一根反向 K 線，之後價格回測
    def _order_blocks(breaks, bullish):
        zones = {}
        for i in np.flatnonzero(breaks.fillna(False).values):
            for j in range(i - 1, max(-1, i - 1 - ICT_OB_SEARCH), -1):
                opposite = c.iat[j] < o.iat[j] if bullish else c.iat[j] > o.iat[j]
                if opposite:
                    zones[int(i)] = [(l.iat[j], h.iat[j])]
                    break
        return zones

    ob_long = _ict_zone_retests(df, _order_blocks(bos_up, True), True)
    ob_short = _ict_zone_retests(df, _order_blocks(bos_down, False), False)

    # 5. 折價區做多、溢價區做空
    equilibrium = (h.rolling(ICT_DEALING_RANGE).max().shift(1) + l.rolling(ICT_DEALING_RANGE).min().shift(1)) / 2.0
    discount, premium = c < equilibrium, c > equilibrium

    long_parts = (sweep_long, mss_long, fvg_long, ob_long, discount)
    short_parts = (sweep_short, mss_short, fvg_short, ob_short, premium)
    df["ICT_Long_Score"] = sum(np.asarray(x, dtype=int) for x in long_parts)
    df["ICT_Short_Score"] = sum(np.asarray(x, dtype=int) for x in short_parts)

    # Killzone：資料庫時間為台北時間，轉成紐約時間判斷（自動處理夏令時間）
    ny_hour = df["open_time"].dt.tz_localize("Asia/Taipei").dt.tz_convert("America/New_York").dt.hour
    in_zone = np.zeros(len(df), dtype=bool)
    for start, end in ICT_KILLZONES_NY:
        in_zone |= ((ny_hour >= start) & (ny_hour < end)).values
    df["ict_killzone"] = in_zone.astype(float)
    return df


def apply_ict_filter(df):
    """用 ICT 分數過濾既有候選訊號（只刪不增）。"""
    if not ICT_ENABLED:
        return df
    df = add_ict_features(df)
    long_ok = df["ICT_Long_Score"] >= ICT_MIN_SCORE
    short_ok = df["ICT_Short_Score"] >= ICT_MIN_SCORE
    if ICT_KILLZONE_ONLY:
        in_zone = df["ict_killzone"] > 0
        long_ok, short_ok = long_ok & in_zone, short_ok & in_zone
    df["Base_Long"] = df["Base_Long"].astype(bool) & long_ok
    df["Base_Short"] = df["Base_Short"].astype(bool) & short_ok
    df["dir_sign"] = np.where(df["Base_Short"] & ~df["Base_Long"], -1.0, 1.0)
    df["ict_score"] = np.where(df["dir_sign"] > 0, df["ICT_Long_Score"], df["ICT_Short_Score"]).astype(float)
    return df


def build_candidate_signals(df, tf, higher_tf_dfs=None):
    """候選訊號改為「計分制」：以下 9 項條件各計 1 分，總分 >= 1 即出 Base 訊號。
    1. 結構/型態/突破  2. 實體比例  3. RSI 區間  4. 量能放大
    5. 宏觀方向  6. 均線排列  7. 大週期同向  8. 收盤位置  9. 不追高/低
    之後仍會再經 AI 機率過濾。
    """
    df = df.copy()
    rolling_high = df["high_price"].rolling(20).max()
    rolling_low = df["low_price"].rolling(20).min()
    df["SNR_Resistance"] = rolling_high
    df["SNR_Support"] = rolling_low

    macro_long_filter = df["macro_trend_bias"] > -0.008
    macro_short_filter = df["macro_trend_bias"] < 0.008

    # 均線多頭/空頭排列（允許價格稍微回測 EMA21）
    ema_long_ok = (df["EMA_21"] >= df["EMA_50"]) & (df["close_price"] > df["EMA_21"] * 0.992)
    ema_short_ok = (df["EMA_21"] <= df["EMA_50"]) & (df["close_price"] < df["EMA_21"] * 1.008)

    candle_rng = (df["high_price"] - df["low_price"]).replace(0, np.nan)
    close_pos = (df["close_price"] - df["low_price"]) / candle_rng
    # 嚴格收盤確認：多單收在 K 線上方 65%，空單收在下方 35%。
    close_strong_long = close_pos >= 0.55   # 放寬：原 0.65
    close_strong_short = close_pos <= 0.45   # 放寬：原 0.35

    # 距離通道的計算（用於「接近上軌」與「不追高」）
    dist_to_res = df["close_price"] - df["Trend_Resistance"]
    dist_to_sup = df["Trend_Support"] - df["close_price"]

    # 提前進場：價格在通道上軌下方 1.3 ATR 內（接近但尚未大幅突破）
    approaching_resistance = (dist_to_res >= -df["ATR"] * 1.3) & (dist_to_res <= df["ATR"] * 0.35)
    approaching_support = (dist_to_sup >= -df["ATR"] * 1.3) & (dist_to_sup <= df["ATR"] * 0.35)

    # 嚴格避免追價：距離通道阻力/支撐不可超過 0.8 ATR。
    not_chasing_long = dist_to_res <= df["ATR"] * 0.8
    not_chasing_short = dist_to_sup <= df["ATR"] * 0.8

    # 嚴格模式要求 15m、1h、4h 三個高週期資料都存在且方向一致；缺資料時不放行。
    htf_long_ok = pd.Series(True, index=df.index)
    htf_short_ok = pd.Series(True, index=df.index)
    required_htfs = ("15m", "1h", "4h")
    for required_tf in required_htfs:
        required_df = (higher_tf_dfs or {}).get(required_tf)
        if required_df is None or required_df.empty:
            htf_long_ok &= False
            htf_short_ok &= False
    if higher_tf_dfs:
        for htf_name, htf_df in higher_tf_dfs.items():
            if htf_df is not None and not htf_df.empty:
                htf_df = htf_df.copy()
                htf_df["HTF_EMA21"] = htf_df["close_price"].ewm(span=21, adjust=False).mean()
                htf_df["HTF_EMA50"] = htf_df["close_price"].ewm(span=50, adjust=False).mean()
                htf_df = htf_df.sort_values("open_time").drop_duplicates(subset=["open_time"])

                # 僅採用已收盤的高週期 K 線，避免 HTF close/EMA 未來資訊洩漏。
                htf_minutes = {"5m": 5, "15m": 15, "1h": 60, "4h": 240}.get(str(htf_name), 15)
                htf_df["_available_at"] = htf_df["open_time"] + pd.Timedelta(minutes=htf_minutes)
                left = df[["open_time"]].copy()
                left["_row_order"] = np.arange(len(left))
                merged_htf = pd.merge_asof(
                    left.sort_values("open_time"),
                    htf_df[["_available_at", "close_price", "HTF_EMA21", "HTF_EMA50"]].sort_values("_available_at"),
                    left_on="open_time", right_on="_available_at", direction="backward"
                ).sort_values("_row_order")
                l_ok = (merged_htf["close_price"] >= merged_htf["HTF_EMA50"] * 0.993) & (merged_htf["HTF_EMA21"] >= merged_htf["HTF_EMA50"])
                s_ok = (merged_htf["close_price"] <= merged_htf["HTF_EMA50"] * 1.007) & (merged_htf["HTF_EMA21"] <= merged_htf["HTF_EMA50"])
                htf_long_ok = htf_long_ok & l_ok.fillna(False).values
                htf_short_ok = htf_short_ok & s_ok.fillna(False).values

    is_5m = (tf == "5m")
    # 嚴格動能區間，避開 RSI 過熱/過弱位置。
    rsi_l_min, rsi_l_max = (50, 68) if is_5m else (48, 70)
    rsi_s_min, rsi_s_max = (32, 50) if is_5m else (30, 52)
    # 要求量能高於 20 根均量 1.30 倍，且 K 線實體夠明確。
    vol_mult = 1.10   # 放寬：原 1.30
    body_min = 0.35   # 放寬：原 0.45

    df["atr_ratio"] = df["ATR"] / df["close_price"].replace(0, np.nan)
    df["vol_ratio"] = df["volume"] / df["Vol_SMA20"].replace(0, np.nan)
    df["body_ratio"] = df["Body_Ratio"]
    df["ema_diff"] = (df["EMA_21"] - df["EMA_50"]) / df["close_price"].replace(0, np.nan)

    # 突破確認（保留，但權重下降）
    df["Rule1_Long_Break"] = (df["close_price"] > df["Trend_Resistance"] * 0.998) & (df["close_price"] > df["open_price"])
    df["Rule1_Short_Break"] = (df["close_price"] < df["Trend_Support"] * 1.002) & (df["close_price"] < df["open_price"])

    # 提前進場核心條件：接近通道上軌 + 多頭結構，或已有型態/站上均線
    pre_break_long = (
        approaching_resistance
        & (df["close_price"] > df["EMA_21"])
        & (df["volume"] > df["Vol_SMA20"] * 0.95)          # 量能開始轉強即可
    )
    pre_break_short = (
        approaching_support
        & (df["close_price"] < df["EMA_21"])
        & (df["volume"] > df["Vol_SMA20"] * 0.95)
    )

    # ===== 計分制候選：總分門檻、多空分差、硬性條件皆可用環境變數調整 =====
    # AI 模型至少要有約 MODEL_MIN_LABELS 筆候選才能訓練；候選太少會完全沒有 AI 訊號。
    #   CAND_MIN_SCORE   總分至少幾分（滿分 9，預設 4）
    #   CAND_MIN_MARGIN  多空分數至少差幾分（預設 2）
    #   CAND_HARD        必須「全部通過」的條件，逗號分隔，可用：macro,ema,htf,volume,close,chase
    #                    預設只要求 macro,ema（趨勢方向、均線排列）；高週期共振/量能/收盤位置/不追價只計分。
    #                    候選仍不足時，可改成 CAND_HARD=macro,ema 再放寬。
    #                    設成 macro,ema,htf,volume,close,chase 即還原舊的高篩選模式（並搭配 CAND_MIN_SCORE=6、CAND_MIN_MARGIN=2）。
    MIN_SCORE = int(float(get_config("CAND_MIN_SCORE", "3")))
    MIN_SCORE_MARGIN = int(float(get_config("CAND_MIN_MARGIN", "1")))
    hard = {x.strip().lower() for x in get_config("CAND_HARD", "macro,ema").split(",") if x.strip()}

    # --- 多單條件 ---
    long_c1 = pre_break_long | df["Rule1_Long_Break"] | (df["pattern_bullish_score"] > 0) | (df["close_price"] > df["EMA_21"])
    long_c2 = df["Body_Ratio"] > body_min
    long_c3 = df["RSI"].between(rsi_l_min, rsi_l_max)
    long_c4 = df["volume"] > df["Vol_SMA20"] * vol_mult
    long_c5 = macro_long_filter
    long_c6 = ema_long_ok
    long_c7 = htf_long_ok
    long_c8 = close_strong_long
    long_c9 = not_chasing_long

    long_score = (
        long_c1.astype(int) + long_c2.astype(int) + long_c3.astype(int) +
        long_c4.astype(int) + long_c5.astype(int) + long_c6.astype(int) +
        long_c7.astype(int) + long_c8.astype(int) + long_c9.astype(int)
    )
    df["Long_Score"] = long_score

    # --- 空單條件 ---
    short_c1 = pre_break_short | df["Rule1_Short_Break"] | (df["pattern_bearish_score"] > 0) | (df["close_price"] < df["EMA_21"])
    short_c2 = df["Body_Ratio"] > body_min
    short_c3 = df["RSI"].between(rsi_s_min, rsi_s_max)
    short_c4 = df["volume"] > df["Vol_SMA20"] * vol_mult
    short_c5 = macro_short_filter
    short_c6 = ema_short_ok
    short_c7 = htf_short_ok
    short_c8 = close_strong_short
    short_c9 = not_chasing_short

    short_score = (
        short_c1.astype(int) + short_c2.astype(int) + short_c3.astype(int) +
        short_c4.astype(int) + short_c5.astype(int) + short_c6.astype(int) +
        short_c7.astype(int) + short_c8.astype(int) + short_c9.astype(int)
    )
    df["Short_Score"] = short_score

    def _hard_gate(macro, ema, htf, vol, close_ok, chase):
        gate = pd.Series(True, index=df.index)
        for name, cond in (("macro", macro), ("ema", ema), ("htf", htf),
                           ("volume", vol), ("close", close_ok), ("chase", chase)):
            if name in hard:
                gate = gate & pd.Series(cond, index=df.index).fillna(False).astype(bool)
        return gate

    df["Base_Long"] = (
        (long_score >= MIN_SCORE) & ((long_score - short_score) >= MIN_SCORE_MARGIN)
        & _hard_gate(macro_long_filter, ema_long_ok, htf_long_ok, long_c4, close_strong_long, not_chasing_long)
    )
    df["Base_Short"] = (
        (short_score >= MIN_SCORE) & ((short_score - long_score) >= MIN_SCORE_MARGIN)
        & _hard_gate(macro_short_filter, ema_short_ok, htf_short_ok, short_c4, close_strong_short, not_chasing_short)
    )

    df["dir_sign"] = np.where(df["Base_Short"] & ~df["Base_Long"], -1.0, 1.0)

    # ===== 大小波動分類：趨勢越強（EMA 間距大、通道斜率陡、大週期與大方向同向）→ 大波動 =====
    d = df["dir_sign"]
    atr_safe = df["ATR"].replace(0, np.nan)
    g_lo, g_hi = TREND_GAP_RANGE
    gap_s = (((d * (df["EMA_21"] - df["EMA_50"]) / atr_safe) - g_lo) / (g_hi - g_lo)).clip(0, 1)
    slope_s = ((d * (df["Trend_Mid"] - df["Trend_Mid"].shift(10)) / atr_safe) / 3.0).clip(0, 1)
    macro_s = ((d * df["macro_trend_bias"]) > 0).astype(float)
    htf_s = pd.Series(np.where(d > 0, htf_long_ok, htf_short_ok), index=df.index).astype(float)
    df["Trend_Strength"] = (0.50 * gap_s + 0.25 * slope_s + 0.15 * macro_s + 0.10 * htf_s).fillna(0.0)
    df["Wave_Size"] = np.where(df["Trend_Strength"] >= BIG_WAVE_STRENGTH, WAVE_LARGE, WAVE_SMALL)

    df["Trade_Result"] = "非訊號"
    df["Stop_Loss"] = np.nan
    df["Take_Profit"] = np.nan
    df = add_range_candidates(df, tf)   # 區間震盪候選（偵測不到區間時只多一欄 is_range=0，其餘完全不變）
    df = apply_ict_filter(df)           # ICT 確認：套用在趨勢與區間候選之上
    return df


def add_range_candidates(df, tf):
    """【區間震盪】偵測區間行情，並在區間上/下緣產生「高拋低吸」候選訊號（Base_Long / Base_Short）。

    區間成立條件（全部用「當根 K 線及之前」的資料，沒有未來資訊）：
      1. 區間寬度（最近 N 根最高-最低，不含當根）在 RANGE_WIDTH_ATR 範圍內
      2. 效率比 ER <= RANGE_MAX_ER（來回震盪，不是單邊走）
      3. EMA21 與 EMA50 糾結（距離 <= RANGE_MAX_EMA_GAP_ATR 個 ATR）
      4. 收盤價在觀察期內穿越均線至少 RANGE_MIN_CROSSES 次
    進場：價格在區間最下/最上 RANGE_EDGE_ZONE 以內、沒有明顯突破外緣、止盈方向還有 RANGE_MIN_ROOM_ATR 的空間，
    再加上 4 項加分條件至少 RANGE_MIN_SCORE 項（拒絕K線 / RSI 極端 / 量能沒暴增 / 掃過邊緣）。
    """
    df = df.copy()
    df["is_range"] = 0.0
    df["Range_High"] = np.nan
    df["Range_Low"] = np.nan
    if not RANGE_ENABLED or len(df) < 60:
        return df

    n_look = int(RANGE_LOOKBACK.get(str(tf).lower(), 48))
    high, low = df["high_price"], df["low_price"]
    close, open_ = df["close_price"], df["open_price"]
    atr = df["ATR"].replace(0, np.nan)

    r_high = high.rolling(n_look).max().shift(1)
    r_low = low.rolling(n_look).min().shift(1)
    width = (r_high - r_low).replace(0, np.nan)
    width_atr = width / atr
    net = (close - close.shift(n_look)).abs()
    path = close.diff().abs().rolling(n_look).sum().replace(0, np.nan)
    er = net / path
    ema_gap = (df["EMA_21"] - df["EMA_50"]).abs() / atr
    side = np.sign(close - close.rolling(n_look).mean())
    crosses = (side != side.shift(1)).astype(float).rolling(n_look).sum()

    regime = (
        width_atr.between(*RANGE_WIDTH_ATR)
        & (er <= RANGE_MAX_ER)
        & (ema_gap <= RANGE_MAX_EMA_GAP_ATR)
        & (crosses >= RANGE_MIN_CROSSES)
    )

    pos = (close - r_low) / width    # 0 = 區間下緣、1 = 區間上緣
    tol = RANGE_BREAK_TOL_ATR * atr
    vol_calm = df["vol_ratio"] < 1.8   # 量能暴增通常是突破，不是反轉

    long_gate = (
        regime & (pos <= RANGE_EDGE_ZONE) & (close >= r_low - tol)
        & ((r_high - RANGE_TP_BUFFER_ATR * atr - close) >= RANGE_MIN_ROOM_ATR * atr)
    )
    short_gate = (
        regime & (pos >= 1.0 - RANGE_EDGE_ZONE) & (close <= r_high + tol)
        & ((close - (r_low + RANGE_TP_BUFFER_ATR * atr)) >= RANGE_MIN_ROOM_ATR * atr)
    )

    long_score = (
        ((df["lower_wick_ratio"] >= 0.30) | ((close > open_) & (df["Body_Ratio"] >= 0.30))).astype(int)
        + (df["RSI"] <= 42).astype(int)
        + vol_calm.astype(int)
        + (low <= r_low + 0.10 * atr).astype(int)
    )
    short_score = (
        ((df["upper_wick_ratio"] >= 0.30) | ((close < open_) & (df["Body_Ratio"] >= 0.30))).astype(int)
        + (df["RSI"] >= 58).astype(int)
        + vol_calm.astype(int)
        + (high >= r_high - 0.10 * atr).astype(int)
    )

    r_long = (long_gate & (long_score >= RANGE_MIN_SCORE)).fillna(False)
    r_short = (short_gate & (short_score >= RANGE_MIN_SCORE)).fillna(False)
    if not RANGE_OVERRIDE_TREND:
        no_trend = ~(df["Base_Long"] | df["Base_Short"])
        r_long, r_short = r_long & no_trend, r_short & no_trend
    is_range = r_long | r_short
    if not is_range.any():
        return df

    df["Base_Long"] = np.where(is_range, r_long, df["Base_Long"]).astype(bool)
    df["Base_Short"] = np.where(is_range, r_short, df["Base_Short"]).astype(bool)
    df["Wave_Size"] = np.where(is_range, WAVE_RANGE, df["Wave_Size"])
    df["dir_sign"] = np.where(df["Base_Short"] & ~df["Base_Long"], -1.0, 1.0)
    df["is_range"] = is_range.astype(float)
    df["Range_High"] = r_high
    df["Range_Low"] = r_low
    return df


def clamp_range_signals(df):
    """區間單的止損/止盈用區間結構修正：止損放在區間外緣之外、止盈不超過區間另一端；
    修正後盈虧比低於 RANGE_MIN_RR 的區間單直接捨棄（Long/Short_Signal 設為 False）。可重複呼叫（結果不變）。"""
    if df is None or df.empty or "Wave_Size" not in df.columns or "Range_High" not in df.columns:
        return df
    if "Long_Signal" not in df.columns or "Short_Signal" not in df.columns:
        return df
    sig = (df["Long_Signal"].fillna(False).astype(bool) | df["Short_Signal"].fillna(False).astype(bool))
    todo = np.flatnonzero((sig & (df["Wave_Size"] == WAVE_RANGE)).values)
    if todo.size == 0:
        return df
    df = df.copy()
    ci = df.columns.get_loc
    high_arr, low_arr = df["high_price"].values, df["low_price"].values
    for i in todo:
        is_l = bool(df["Long_Signal"].iloc[i])
        atr = df["ATR"].iloc[i]
        r_hi, r_lo = df["Range_High"].iloc[i], df["Range_Low"].iloc[i]
        sl0, tp0 = df["Stop_Loss"].iloc[i], df["Take_Profit"].iloc[i]
        sp = df["Sig_Price"].iloc[i] if "Sig_Price" in df.columns else np.nan
        entry = float(sp) if pd.notna(sp) else float(df["close_price"].iloc[i])
        if not (pd.notna(atr) and atr > 0 and pd.notna(r_hi) and pd.notna(r_lo)):
            continue   # 沒有區間資料（例如來自 outbox 的舊訊號）：維持原本的止損/止盈
        if pd.isna(sl0) or pd.isna(tp0):
            continue
        d = 1.0 if is_l else -1.0
        edge_sl = (r_lo - RANGE_SL_BUFFER_ATR * atr) if is_l else (r_hi + RANGE_SL_BUFFER_ATR * atr)
        tp_cap = (r_hi - RANGE_TP_BUFFER_ATR * atr) if is_l else (r_lo + RANGE_TP_BUFFER_ATR * atr)
        risk = max(min(d * (entry - sl0), d * (entry - edge_sl)), RANGE_MIN_STOP_ATR * atr)
        reward = min(d * (tp0 - entry), d * (tp_cap - entry))
        if reward < RANGE_MIN_RR * risk:
            df.iloc[i, ci("Long_Signal")] = False
            df.iloc[i, ci("Short_Signal")] = False
            df.iloc[i, ci("Stop_Loss")] = np.nan
            df.iloc[i, ci("Take_Profit")] = np.nan
            df.iloc[i, ci("Trade_Result")] = "非訊號"
            if "AI_Entry" in df.columns:
                df.iloc[i, ci("AI_Entry")] = np.nan
            continue
        sl, tp = entry - d * risk, entry + d * reward
        df.iloc[i, ci("Stop_Loss")] = sl
        df.iloc[i, ci("Take_Profit")] = tp
        df.iloc[i, ci("Trade_Result")] = judge_tp_sl("LONG" if is_l else "SHORT", sl, tp, high_arr, low_arr, i + 1)
    return df


def fill_missing_tp_sl(df, model_sl_reg=None, model_tp_reg=None):
    df = df.copy()
    if "Long_Signal" not in df.columns or "Short_Signal" not in df.columns:
        return df
    need = (df["Long_Signal"] | df["Short_Signal"]) & (df["Stop_Loss"].isna() | df["Take_Profit"].isna())
    if not need.any():
        return df
    close_arr = df["close_price"].values
    high_arr = df["high_price"].values
    low_arr = df["low_price"].values
    atr_arr = df["ATR"].values
    swing_low_arr = df["low_price"].rolling(10).min().values
    swing_high_arr = df["high_price"].rolling(10).max().values
    ci = df.columns.get_loc

    for i in np.flatnonzero(need.values):
        is_l = bool(df["Long_Signal"].iloc[i])
        sp = df["Sig_Price"].iloc[i] if "Sig_Price" in df.columns else np.nan
        entry = float(sp) if pd.notna(sp) else float(close_arr[i])
        atr = atr_arr[i]
        ai_prob = float(df["AI_Prob"].iloc[i]) if "AI_Prob" in df.columns else 0.8
        if pd.isna(atr) or atr <= 0 or entry <= 0:
            continue
        dyn_stop_mult, dyn_rr, dyn_pb, ai_driven = calculate_ai_tp_sl(df.iloc[i], is_l, ai_prob, model_sl_reg, model_tp_reg)
        if is_l:
            sw = swing_low_arr[i]
            # 結構止損：最近 swing low 再往下只留一點點緩衝（0.08 ATR），更貼近結構
            struct_sl = (sw - atr * STRUCT_SL_BUFFER_ATR) if pd.notna(sw) else entry - atr * dyn_stop_mult
            struct_risk = entry - struct_sl
            ai_risk = dyn_stop_mult * atr
            min_risk = _min_stop_atr(_wave_at(df, i)) * atr
            if ai_driven:
                # AI 有模型時：取「結構風險」與「AI 風險」的較大者（避免止損太近被掃），並套用最小止損距離
                risk = min(max(struct_risk, ai_risk, min_risk), atr * MAX_STOP_ATR)
            else:
                risk = min(max(struct_risk, min_risk), atr * MAX_STOP_ATR)
            dyn_rr = _cap_rr(_wave_at(df, i), risk, atr, dyn_rr)
            sl, tp, direction = entry - risk, entry + risk * dyn_rr, "LONG"
        else:
            sw = swing_high_arr[i]
            struct_sl = (sw + atr * STRUCT_SL_BUFFER_ATR) if pd.notna(sw) else entry + atr * dyn_stop_mult
            struct_risk = struct_sl - entry
            ai_risk = dyn_stop_mult * atr
            min_risk = _min_stop_atr(_wave_at(df, i)) * atr
            if ai_driven:
                risk = min(max(struct_risk, ai_risk, min_risk), atr * MAX_STOP_ATR)
            else:
                risk = min(max(struct_risk, min_risk), atr * MAX_STOP_ATR)
            dyn_rr = _cap_rr(_wave_at(df, i), risk, atr, dyn_rr)
            sl, tp, direction = entry + risk, entry - risk * dyn_rr, "SHORT"
        df.iloc[i, ci("Stop_Loss")] = sl
        df.iloc[i, ci("Take_Profit")] = tp
        df.iloc[i, ci("Trade_Result")] = judge_tp_sl(direction, sl, tp, high_arr, low_arr, i + 1)
    return df

# ============================================================
# AI 進場 / 止損 / 止盈：用候選訊號「往後真實發生的走勢」當答案來學習
# （小波動、大波動各學各的）
# ============================================================
LEVEL_HORIZON = {"5m": 48, "15m": 32, "1h": 24, "4h": 18}  # 小波動：往後觀察幾根 K 線（大波動 × LARGE_HORIZON_MULT）
ENTRY_WAIT_BARS = 6        # 進場點位：最多等幾根 K 線的回檔
MIN_LEVEL_SAMPLES = 40     # 該波動大小的有效樣本少於此數，改用規則式止損止盈（避免用太少資料亂學）
STOP_QUANTILE = 0.70       # 止損：改為 70 分位，讓止損更貼近實際結構回撤（原本 0.80 偏寬）
TP_QUANTILE = {WAVE_SMALL: 0.60, WAVE_LARGE: 0.65, WAVE_RANGE: 0.55}   # 止盈：提高分位數，讓止盈更積極、單子多跑
ENTRY_QUANTILE = 0.35      # 進場：回檔深度的 35 分位數 → 約 65% 的機率會被成交
WORKED_MFE = {WAVE_SMALL: 1.0, WAVE_LARGE: 2.5, WAVE_RANGE: 0.8}      # 「後來真的走對」的門檻（最大有利幅度，ATR 倍數）

class _LevelModels:
    """LightGBM 分位數回歸模型：by_size[波動大小] = (止損距離, 止盈距離, 進場回檔深度)，單位皆為 ATR 倍數。"""

    def __init__(self):
        self.by_size = {}


def _label_candidates(df, tf):
    """對每根候選 K 線，依「多/空方向」看它之後真實走勢，回傳（單位：ATR 倍數）：
    res = 該波動大小對應的固定止損/止盈（WAVE_LABEL_RES）的實際結果；
    mfe = 之後最大有利幅度；mae = 到達該高（低）點之前承受的最大回撤；pb = 前幾根內的回檔深度；
    wave = 小波動 / 大波動（大波動的觀察期較長）。"""
    H0 = LEVEL_HORIZON.get(str(tf).lower(), 48)
    high, low, close = df["high_price"].values, df["low_price"].values, df["close_price"].values
    atr = df["ATR"].values
    wave_arr = df["Wave_Size"].values if "Wave_Size" in df.columns else np.full(len(df), WAVE_SMALL)
    c_long = df["Base_Long"].values.astype(bool)
    c_short = df["Base_Short"].values.astype(bool)
    n = len(df)
    rows = []
    for p in np.flatnonzero(c_long ^ c_short):
        w = wave_arr[p] if wave_arr[p] in WAVE_CLIP else WAVE_SMALL
        if w == WAVE_LARGE:
            H = H0 * LARGE_HORIZON_MULT
        elif w == WAVE_RANGE:
            H = max(8, int(H0 * RANGE_HORIZON_MULT))
        else:
            H = H0
        # 標籤改用與實際出場相同的波動類型規則止損/RR，而非固定全域倍數。
        label_row = df.iloc[p].copy()
        label_row["Wave_Size"] = w
        sl_m, rr_m = _heuristic_tp_sl(label_row, bool(c_long[p]), 0.5, None, None)
        a, e = atr[p], close[p]
        if c_long[p]:
            struct_sl = np.nanmin(low[max(0, p-9):p+1]) - a * 0.15
            risk = min(max(e - struct_sl, a * 0.8), a * 3.5)
        else:
            struct_sl = np.nanmax(high[max(0, p-9):p+1]) + a * 0.15
            risk = min(max(struct_sl - e, a * 0.8), a * 3.5)
        sl_m = risk / a
        rr_m = _cap_rr(w, risk, a, rr_m)   # 與實際出場同一套止盈距離上限
        tp_m = sl_m * rr_m
        if not (np.isfinite(a) and a > 0) or p + H >= n:   # 後面資料不夠長的K線沒有答案，不拿來學
            continue
        h, l = high[p + 1:p + 1 + H], low[p + 1:p + 1 + H]
        if c_long[p]:
            pk = int(np.argmax(h))
            mfe, mae = (h[pk] - e) / a, (e - l[:pk + 1].min()) / a
            pb = (e - l[:ENTRY_WAIT_BARS].min()) / a
            res = judge_tp_sl("LONG", e - sl_m * a, e + tp_m * a, high[:p + 1 + H], low[:p + 1 + H], p + 1)
        else:
            pk = int(np.argmin(l))
            mfe, mae = (e - l[pk]) / a, (h[:pk + 1].max() - e) / a
            pb = (h[:ENTRY_WAIT_BARS].max() - e) / a
            res = judge_tp_sl("SHORT", e + sl_m * a, e - tp_m * a, high[:p + 1 + H], low[:p + 1 + H], p + 1)
        # 觀察期內未觸及 TP 的樣本也保留為 0，避免只選已結算交易造成偏差。
        rows.append((p, res, int(res == "成功"), max(mfe, 0.0), max(mae, 0.0), max(pb, 0.0), w))
    return pd.DataFrame(rows, columns=["pos", "res", "target", "mfe", "mae", "pb", "wave"])


class _CalibratedClassifier:
    def __init__(self, base_model, calibrator, valid_from_pos=0):
        self.base_model, self.calibrator = base_model, calibrator
        self.valid_from_pos = int(valid_from_pos)

    def predict_proba(self, X):
        raw = np.clip(self.base_model.predict_proba(X)[:, 1], 1e-5, 1 - 1e-5)
        logits = np.log(raw / (1 - raw)).reshape(-1, 1)
        p = np.clip(self.calibrator.predict_proba(logits)[:, 1], 0.0, 1.0)
        return np.column_stack([1.0 - p, p])


# 模型訓練的最低樣本需求（可用環境變數調整）。
MODEL_MIN_LABELS = int(float(get_config("MODEL_MIN_LABELS", "150")))  # 有效標註樣本總數
MODEL_MIN_TRAIN = int(float(get_config("MODEL_MIN_TRAIN", "60")))
MODEL_MIN_CAL = int(float(get_config("MODEL_MIN_CAL", "30")))
MODEL_MIN_TEST = int(float(get_config("MODEL_MIN_TEST", "30")))


def _train_ai_model_uncached(df, key):
    """時間序列切分 + horizon purge + 時間外 sigmoid 校準。"""
    tf = str(key).split("_")[-1]
    lab = _label_candidates(df, tf)
    if lab.empty:
        return None, None, None, 0, 0
    y = lab["target"].astype(int).to_numpy()
    wins, n = int(y.sum()), len(lab)
    if n < MODEL_MIN_LABELS or len(np.unique(y)) < 2:
        _log(f"{key} 有效標註樣本不足：n={n}（至少 {MODEL_MIN_LABELS}）wins={wins}", tag="model")
        return None, None, None, n, wins

    X = (df.iloc[lab["pos"].to_numpy()][FEATURE_COLS]
         .replace([np.inf, -np.inf], np.nan).fillna(0.0))
    pos = lab["pos"].to_numpy()
    cal_start, test_start = int(n * 0.60), int(n * 0.80)
    if test_start >= n or cal_start < 1:
        return None, None, None, n, wins
    # purge 以「K 線根數」計：某樣本的標籤要看未來 purge 根 K 線，
    # 所以訓練段只取 K 線位置早於校準段起點 purge 根以前的樣本；校準段同理。
    # （舊版把 purge 當成「樣本列數」，候選稀疏時會把樣本吃光。）
    purge_bars = LEVEL_HORIZON.get(tf, 48) * LARGE_HORIZON_MULT
    cal_pos0, test_pos0 = int(pos[cal_start]), int(pos[test_start])
    train_end = int(np.searchsorted(pos, cal_pos0 - purge_bars, side="left"))
    cal_end = int(np.searchsorted(pos, test_pos0 - purge_bars, side="left"))
    cal_end = max(cal_end, cal_start)
    if train_end < MODEL_MIN_TRAIN or cal_end - cal_start < MODEL_MIN_CAL or n - test_start < MODEL_MIN_TEST:
        _log(f"{key} 樣本切分後不足：n={n} train={train_end} cal={cal_end - cal_start} test={n - test_start}"
             f"（至少 {MODEL_MIN_TRAIN}/{MODEL_MIN_CAL}/{MODEL_MIN_TEST}）", tag="model")
        return None, None, None, n, wins
    X_train, y_train = X.iloc[:train_end], y[:train_end]
    X_cal, y_cal = X.iloc[cal_start:cal_end], y[cal_start:cal_end]
    X_test, y_test = X.iloc[test_start:], y[test_start:]
    if (len(np.unique(y_train)) < 2 or len(np.unique(y_cal)) < 2
            or len(np.unique(y_test)) < 2):
        _log(f"{key} 某一段只有單一類別（train/cal/test 缺正或負樣本），無法訓練；n={n} wins={wins}", tag="model")
        return None, None, None, n, wins

    try:
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import brier_score_loss, log_loss
        base = lgb.LGBMClassifier(
            n_estimators=int(float(get_config("MODEL_N_ESTIMATORS", "240"))),
            learning_rate=float(get_config("MODEL_LEARNING_RATE", "0.04")),
            max_depth=4, num_leaves=9,
            min_child_samples=int(float(get_config("MODEL_MIN_CHILD", "20"))),
            subsample=0.80, colsample_bytree=0.80,
            reg_lambda=2.0, class_weight=None, random_state=42, verbose=-1
        )
        # 多空樣本嚴重失衡時（例如空 2684 / 多 178），模型只學到「多數方向、多數會輸」而對所有 K 線給出
        # 幾乎相同的機率。這裡讓多、空兩個方向在訓練時的總權重相等；MODEL_BALANCE_DIR=0 可關閉。
        fit_kwargs = {}
        if get_config("MODEL_BALANCE_DIR", "1") != "0" and "dir_sign" in X_train.columns:
            d = np.sign(X_train["dir_sign"].to_numpy(dtype=float))
            n_l, n_s = int((d > 0).sum()), int((d < 0).sum())
            if n_l >= 10 and n_s >= 10:
                fit_kwargs["sample_weight"] = np.where(d > 0, len(d) / (2.0 * n_l), len(d) / (2.0 * n_s))
                _log(f"{key} 多空權重平衡：train 多={n_l} 空={n_s}", tag="model")
        base.fit(X_train, y_train, **fit_kwargs)
        raw = np.clip(base.predict_proba(X_cal)[:, 1], 1e-5, 1 - 1e-5)
        logits = np.log(raw / (1 - raw)).reshape(-1, 1)
        calibrator = LogisticRegression(C=1.0, max_iter=500)
        calibrator.fit(logits, y_cal)
        calibrated = calibrator.predict_proba(logits)[:, 1]
        raw_test = np.clip(base.predict_proba(X_test)[:, 1], 1e-5, 1 - 1e-5)
        test_logits = np.log(raw_test / (1 - raw_test)).reshape(-1, 1)
        test_prob = calibrator.predict_proba(test_logits)[:, 1]
        _log(f"{key} 獨立測試 n={len(y_test)} base_rate={y_test.mean():.3f} "
             f"brier={brier_score_loss(y_test, test_prob):.4f} "
             f"logloss={log_loss(y_test, np.clip(test_prob, 1e-6, 1-1e-6)):.4f}", tag="model")
        model_clf = _CalibratedClassifier(base, calibrator, valid_from_pos=int(lab.iloc[test_start]["pos"]))
    except Exception as e:
        _log(f"{key} 訓練/校準失敗：{e!r}", tag="model")
        return None, None, None, n, wins

    # SL/TP 固定為與標籤一致的規則式出場，不再訓練另一套分位數回歸。
    return model_clf, None, None, n, wins


# 後端與診斷工具共用的模型入口。每根新 K 線才重新訓練；同一資料快照
# 在重試/同一輪診斷時重用結果，避免 signal_service 每次輪詢重複訓練。
_AI_MODEL_CACHE = {}
_AI_MODEL_CACHE_LOCK = threading.Lock()
_AI_MODEL_CACHE_MAX = 12

def train_or_get_ai_model(df, key):
    if df is None or df.empty:
        return None, None, None, 0, 0
    last_bar = str(df["open_time"].iloc[-1]) if "open_time" in df.columns else ""
    cache_key = (str(key), len(df), last_bar)
    with _AI_MODEL_CACHE_LOCK:
        cached = _AI_MODEL_CACHE.get(cache_key)
        if cached is not None:
            return cached
        result = _train_ai_model_uncached(df, key)
        _AI_MODEL_CACHE[cache_key] = result
        while len(_AI_MODEL_CACHE) > _AI_MODEL_CACHE_MAX:
            _AI_MODEL_CACHE.pop(next(iter(_AI_MODEL_CACHE)))
        return result


def add_trade_signals(df, model_bundle, user_thresh=35, trade_style="積極"):
    df = df.copy()
    model, model_sl_reg, model_tp_reg = model_bundle if isinstance(model_bundle, tuple) else (model_bundle, None, None)

    # 依行情型態使用不同 AI 門檻：大波動最嚴格、區間使用獨立門檻。
    # 避免單一高門檻把區間反轉與短線小波動全部擋掉。
    wave_thresholds = get_wave_thresholds(user_thresh, trade_style)
    wave_values = df["Wave_Size"] if "Wave_Size" in df.columns else pd.Series(WAVE_SMALL, index=df.index)
    threshold_pct = wave_values.map(wave_thresholds).fillna(wave_thresholds[WAVE_SMALL])
    threshold_values = threshold_pct.to_numpy(dtype=float) / 100.0

    # 只使用經時間外資料校準的機率；模型不可用時不產生訊號。
    df["AI_Threshold"] = threshold_values
    df["Model_Version"] = "lgbm-cal-ev-v2-ict" if ICT_ENABLED else "lgbm-cal-ev-v2"
    df["AI_Prob"] = np.nan
    df["Long_Signal"] = False
    df["Short_Signal"] = False
    if model is not None and len(df) > 0:
        try:
            sub = df[FEATURE_COLS].replace([np.inf, -np.inf], np.nan).fillna(0.0)
            probs = model.predict_proba(sub)[:, 1]
            # 歷史圖表只顯示獨立測試區間的 OOS 訊號，避免訓練/校準區間的回看偏差。
            valid_from = getattr(model, "valid_from_pos", 0)
            probs[:valid_from] = np.nan
            df["AI_Prob"] = probs
            mask = (probs >= threshold_values) & np.isfinite(probs)
            df["Long_Signal"] = df["Base_Long"] & mask
            df["Short_Signal"] = df["Base_Short"] & mask
        except Exception as e:
            _log(f"AI 推論失敗，停止產生新訊號：{e!r}", tag="model")

    close_arr = df["close_price"].values
    high_arr = df["high_price"].values
    low_arr = df["low_price"].values
    atr_arr = df["ATR"].values
    swing_low_arr = df["low_price"].rolling(10).min().values
    swing_high_arr = df["high_price"].rolling(10).max().values
    
    stop_losses, take_profits, trade_results = [], [], []
    ai_entries = []
    for i in range(len(df)):
        is_l = bool(df["Long_Signal"].iloc[i])
        is_s = bool(df["Short_Signal"].iloc[i])
        if not (is_l or is_s):
            stop_losses.append(np.nan)
            take_profits.append(np.nan)
            trade_results.append("非訊號")
            ai_entries.append(np.nan)
            continue
            
        entry = close_arr[i]
        atr = atr_arr[i]
        ai_prob = float(df["AI_Prob"].iloc[i])
        
        dyn_stop_mult, dyn_rr, dyn_pb, ai_driven = calculate_ai_tp_sl(df.iloc[i], is_l, ai_prob, model_sl_reg, model_tp_reg)
        sw_low, sw_high = swing_low_arr[i], swing_high_arr[i]
        
        if is_l:
            struct_sl = (sw_low - atr * STRUCT_SL_BUFFER_ATR) if pd.notna(sw_low) else entry - atr * dyn_stop_mult
            min_risk = _min_stop_atr(_wave_at(df, i)) * atr
            risk = max(dyn_stop_mult * atr, min_risk) if ai_driven else min(max(entry - struct_sl, min_risk), atr * MAX_STOP_ATR)
            dyn_rr = _cap_rr(_wave_at(df, i), risk, atr, dyn_rr)
            sl, tp, direction = entry - risk, entry + risk * dyn_rr, 'LONG'
        else:
            struct_sl = (sw_high + atr * STRUCT_SL_BUFFER_ATR) if pd.notna(sw_high) else entry + atr * dyn_stop_mult
            min_risk = _min_stop_atr(_wave_at(df, i)) * atr
            risk = max(dyn_stop_mult * atr, min_risk) if ai_driven else min(max(struct_sl - entry, min_risk), atr * MAX_STOP_ATR)
            dyn_rr = _cap_rr(_wave_at(df, i), risk, atr, dyn_rr)
            sl, tp, direction = entry + risk, entry - risk * dyn_rr, 'SHORT'
            
        stop_losses.append(sl)
        take_profits.append(tp)
        ai_entries.append((entry - dyn_pb * atr if is_l else entry + dyn_pb * atr) if ai_driven else np.nan)
        trade_results.append(judge_tp_sl(direction, sl, tp, high_arr, low_arr, i + 1))
        
    df["AI_Entry"] = ai_entries
    df["Stop_Loss"] = stop_losses
    df["Take_Profit"] = take_profits
    df["Trade_Result"] = trade_results

    # 依「這張單實際使用的 SL/TP」與所屬行情型態檢查最低 RR，再計算含成本期望值。
    # 成本為往返手續費+滑價的保守預設，可由 TRADE_ROUNDTRIP_COST_PCT 覆寫。
    cost_pct = max(0.0, float(get_config("TRADE_ROUNDTRIP_COST_PCT", "0.0012")))
    min_ev_r = max(0.0, float(get_config("TRADE_MIN_EXPECTANCY_R", "0.0")))
    for i in range(len(df)):
        if not (bool(df["Long_Signal"].iloc[i]) or bool(df["Short_Signal"].iloc[i])):
            continue
        entry_i = float(close_arr[i])
        sl_i, tp_i = stop_losses[i], take_profits[i]
        prob_i = float(df["AI_Prob"].iloc[i])
        risk_i = abs(entry_i - sl_i) if np.isfinite(sl_i) else 0.0
        reward_i = abs(tp_i - entry_i) if np.isfinite(tp_i) else 0.0
        wave_i = df["Wave_Size"].iloc[i] if "Wave_Size" in df.columns else WAVE_SMALL
        min_rr = float(get_config(f"TRADE_MIN_RR_{'RANGE' if wave_i == WAVE_RANGE else 'LARGE' if wave_i == WAVE_LARGE else 'SMALL'}",
                                  str(_WAVE_MIN_RR.get(wave_i, 1.6))))
        if entry_i <= 0 or risk_i <= 0 or reward_i <= 0:
            keep = False
        else:
            realized_rr = reward_i / risk_i
            cost_r = (cost_pct * entry_i) / risk_i
            ev_r = prob_i * realized_rr - (1.0 - prob_i) - cost_r
            keep = (realized_rr >= min_rr) and (ev_r > min_ev_r)
        if not keep:
            df.iloc[i, df.columns.get_loc("Long_Signal")] = False
            df.iloc[i, df.columns.get_loc("Short_Signal")] = False
            stop_losses[i] = np.nan
            take_profits[i] = np.nan
            ai_entries[i] = np.nan
            trade_results[i] = "非訊號"
    df["AI_Entry"] = ai_entries
    df["Stop_Loss"] = stop_losses
    df["Take_Profit"] = take_profits
    df["Trade_Result"] = trade_results
    return df


# 一波一單的「結束」條件：同方向、同波動大小的上一張單，只要符合下列任一項就視為結束，可以再出新單。
#   1. 該單的止盈或止損已被後續 K 線觸及
#   2. 距離該單已超過觀察期（小波動 = LEVEL_HORIZON、大波動 = ×LARGE_HORIZON_MULT、區間 = ×RANGE_HORIZON_MULT）
# 沒有這個規則時，單邊行情只能出第一張，之後要等反方向訊號才會重置（可能好幾個小時完全沒訊號）。
# 環境變數 WAVE_EXPIRE=0 可還原成舊行為（只靠反方向訊號重置）。
WAVE_EXPIRE = get_config("WAVE_EXPIRE", "1").lower() not in ("0", "false", "off", "no")


def filter_single_signal_per_wave(df, tf="5m"):
    """一波一單；小波動、大波動、區間各自獨立計算（大波段進行中，仍可出現同方向的小波動訊號）。
    「這一波」在下列情況結束：出現反方向訊號、該單止盈/止損已被觸及、或超過觀察期（見 WAVE_EXPIRE）。"""
    if df is None or df.empty:
        return df
    df = df.copy()
    if "Long_Signal" not in df.columns or "Short_Signal" not in df.columns:
        return df

    n = len(df)
    has_px = "high_price" in df.columns and "low_price" in df.columns
    high = df["high_price"].values if has_px else None
    low = df["low_price"].values if has_px else None
    sl_arr = pd.to_numeric(df["Stop_Loss"], errors="coerce").values if "Stop_Loss" in df.columns else np.full(n, np.nan)
    tp_arr = pd.to_numeric(df["Take_Profit"], errors="coerce").values if "Take_Profit" in df.columns else np.full(n, np.nan)
    h0 = LEVEL_HORIZON.get(str(tf).lower(), 48)
    horizon = {WAVE_SMALL: h0, WAVE_LARGE: h0 * LARGE_HORIZON_MULT,
               WAVE_RANGE: max(8, int(h0 * RANGE_HORIZON_MULT))}

    long_signals = []
    short_signals = []
    cur = {WAVE_SMALL: None, WAVE_LARGE: None, WAVE_RANGE: None}
    info = {}   # 波動大小 -> (起始位置, 方向, 止損, 止盈)，供判斷該單是否已結束
    waves = df["Wave_Size"].values if "Wave_Size" in df.columns else [WAVE_SMALL] * n
    last_range_i = -10 ** 9   # 上一張區間單的位置：區間單可在冷卻 K 線數之後同方向再進場（價格會一再回到同一邊）

    def _expired(w, i):
        st = info.get(w)
        if st is None:
            return True
        start, d, sl, tp = st
        if i - start >= horizon[w]:
            return True
        if not has_px or not (np.isfinite(sl) and np.isfinite(tp)):
            return False
        h, l = high[start + 1:i + 1], low[start + 1:i + 1]
        if h.size == 0:
            return False
        if d == "LONG":
            return bool((l <= sl).any() or (h >= tp).any())
        return bool((h >= sl).any() or (l <= tp).any())

    for i, (is_l, is_s, w) in enumerate(zip(df["Long_Signal"].fillna(False).astype(bool).values,
                                            df["Short_Signal"].fillna(False).astype(bool).values, waves)):
        w = w if w in cur else WAVE_SMALL

        if is_s:   # 反方向出現 → 原本多方的「這一波」結束
            cur = {k: (None if v == "LONG" else v) for k, v in cur.items()}
        if is_l:
            cur = {k: (None if v == "SHORT" else v) for k, v in cur.items()}

        valid_l = False
        valid_s = False

        if WAVE_EXPIRE and (is_l or is_s) and cur[w] is not None and _expired(w, i):
            cur[w] = None   # 上一張單已觸及止盈/止損或超過觀察期：視為已結束

        if w == WAVE_RANGE and (is_l or is_s) and i - last_range_i >= RANGE_REENTRY_BARS:
            cur[WAVE_RANGE] = None   # 冷卻時間已過：上一張區間單視為已結束

        if is_l and cur[w] != "LONG":
            valid_l = True
            cur[w] = "LONG"
            info[w] = (i, "LONG", sl_arr[i], tp_arr[i])

        if is_s and cur[w] != "SHORT":
            valid_s = True
            cur[w] = "SHORT"
            info[w] = (i, "SHORT", sl_arr[i], tp_arr[i])

        if w == WAVE_RANGE and (valid_l or valid_s):
            last_range_i = i

        long_signals.append(valid_l)
        short_signals.append(valid_s)

    df["Long_Signal"] = long_signals
    df["Short_Signal"] = short_signals
    return df


def remember_and_apply_signals(view_df, tf, symbol):
    view_df = view_df.copy()
    for col, default in (("Long_Signal", False), ("Short_Signal", False), ("Sig_Price", np.nan),
                         ("Stop_Loss", np.nan), ("Take_Profit", np.nan),
                         ("Trade_Result", "非訊號")):
        if col not in view_df.columns:
            view_df[col] = default
    if "Wave_Size" not in view_df.columns:
        view_df["Wave_Size"] = WAVE_SMALL

    since_time = view_df["open_time"].iloc[0] if not view_df.empty else datetime.now() - timedelta(days=30)
    db_sigs = outbox_loader(symbol, tf, since_time)
    if not db_sigs:
        return view_df

    step = pd.Timedelta(TF_STEP.get(tf, "5min"))
    times = view_df["open_time"].values
    high_arr = view_df["high_price"].values
    low_arr = view_df["low_price"].values
    ci = view_df.columns.get_loc

    for t, rec in db_sigs.items():
        # 相容舊版（4 欄）與新版（5 欄，多一個波動大小）的 outbox_loader 回傳格式
        direction, e_price, sl, tp = rec[:4]
        wave_db = rec[4] if len(rec) > 4 else None
        ai_prob_db = rec[5] if len(rec) > 5 else np.nan
        idx = int(np.searchsorted(times, np.datetime64(t), side="right")) - 1
        if idx < 0 or idx >= len(view_df):
            continue
        bar_t = view_df["open_time"].iloc[idx]
        if not (bar_t <= t < bar_t + step):
            continue

        view_df.iloc[idx, ci("Long_Signal")] = (direction == "LONG")
        view_df.iloc[idx, ci("Short_Signal")] = (direction == "SHORT")
        if wave_db in _WAVES:
            view_df.iloc[idx, ci("Wave_Size")] = wave_db
        if "AI_Prob" in view_df.columns and pd.notna(ai_prob_db):
            view_df.iloc[idx, ci("AI_Prob")] = float(ai_prob_db)
        if pd.notna(e_price):
            view_df.iloc[idx, ci("Sig_Price")] = e_price
        if pd.notna(sl):
            view_df.iloc[idx, ci("Stop_Loss")] = sl
        if pd.notna(tp):
            view_df.iloc[idx, ci("Take_Profit")] = tp

        sl_v = view_df.iloc[idx, ci("Stop_Loss")]
        tp_v = view_df.iloc[idx, ci("Take_Profit")]
        if pd.notna(sl_v) and pd.notna(tp_v) and ((sl_v < tp_v) == (direction == "LONG")):
            view_df.iloc[idx, ci("Trade_Result")] = judge_tp_sl(direction, sl_v, tp_v, high_arr, low_arr, idx + 1)
        elif view_df.iloc[idx, ci("Trade_Result")] == "非訊號":
            view_df.iloc[idx, ci("Trade_Result")] = "觀察中"

    return view_df


def filter_signals_by_expectancy(df):
    """在所有結構止損/區間修正完成後，再用最終 SL/TP 做含成本期望值檢查。"""
    if df is None or df.empty:
        return df
    df = df.copy()
    cost_pct = max(0.0, float(get_config("TRADE_ROUNDTRIP_COST_PCT", "0.0012")))
    min_ev_r = max(0.0, float(get_config("TRADE_MIN_EXPECTANCY_R", "0.0")))
    for i in range(len(df)):
        is_long = bool(df["Long_Signal"].iloc[i])
        is_short = bool(df["Short_Signal"].iloc[i])
        if not (is_long or is_short):
            continue
        entry = df["Sig_Price"].iloc[i] if "Sig_Price" in df.columns and pd.notna(df["Sig_Price"].iloc[i]) else df["close_price"].iloc[i]
        sl, tp = df["Stop_Loss"].iloc[i], df["Take_Profit"].iloc[i]
        prob = df["AI_Prob"].iloc[i]
        try:
            entry, sl, tp, prob = map(float, (entry, sl, tp, prob))
            risk, reward = abs(entry - sl), abs(tp - entry)
            cost_r = cost_pct * entry / risk if risk > 0 else float("inf")
            ev_r = prob * (reward / risk) - (1.0 - prob) - cost_r if risk > 0 else float("-inf")
            keep = np.isfinite(ev_r) and ev_r > min_ev_r
        except (TypeError, ValueError):
            keep = False
        if not keep:
            df.iloc[i, df.columns.get_loc("Long_Signal")] = False
            df.iloc[i, df.columns.get_loc("Short_Signal")] = False
            df.iloc[i, df.columns.get_loc("Stop_Loss")] = np.nan
            df.iloc[i, df.columns.get_loc("Take_Profit")] = np.nan
            if "AI_Entry" in df.columns:
                df.iloc[i, df.columns.get_loc("AI_Entry")] = np.nan
            if "Trade_Result" in df.columns:
                df.iloc[i, df.columns.get_loc("Trade_Result")] = "非訊號"
    return df


def compute_signals(cfg, tf="5m", user_thresh=45, trade_style="平衡", days=30, save_outbox=False,
                    apply_outbox_memory=True):
    days = int(days)
    df_all = load_historical_data(cfg, None, days=max(days + 5, 14))
    if df_all.empty:
        return pd.DataFrame()
    df_tf = df_all[df_all["timeframe"] == tf].sort_values("open_time").reset_index(drop=True)
    if df_tf.empty:
        return pd.DataFrame()
    if days:
        max_t = df_tf["open_time"].max()
        df_tf = df_tf[df_tf["open_time"] >= max_t - pd.Timedelta(days=days)].reset_index(drop=True)
    higher_tf_dfs = {
        "15m": df_all[df_all["timeframe"] == "15m"],
        "1h": df_all[df_all["timeframe"] == "1h"],
        "4h": df_all[df_all["timeframe"] == "4h"],
    }
    df_tf, _, _ = calculate_indicators(df_tf, tf)
    df_tf = build_candidate_signals(df_tf, tf, higher_tf_dfs=higher_tf_dfs)
    model, model_sl_reg, model_tp_reg, _, _ = train_or_get_ai_model(df_tf, f"{cfg.symbol}_{tf}")
    df_tf = add_trade_signals(df_tf, (model, model_sl_reg, model_tp_reg), user_thresh=user_thresh, trade_style=trade_style)
    df_tf = clamp_range_signals(df_tf)
    df_tf = filter_single_signal_per_wave(df_tf, tf)
    if apply_outbox_memory:
        df_tf = remember_and_apply_signals(df_tf, tf, cfg.symbol)
    df_tf = fill_missing_tp_sl(df_tf, model_sl_reg, model_tp_reg)
    df_tf = clamp_range_signals(df_tf)
    df_tf = filter_single_signal_per_wave(df_tf, tf)
    df_tf = filter_signals_by_expectancy(df_tf)
    if save_outbox:
        # 以最終出現在 K 線上的訊號為準，且只寫已收盤的 K 線
        save_all_signals_to_outbox(cfg.symbol, tf, df_tf)
    return df_tf
