"""訊號掃描服務：24 小時為每個幣種計算 5m 訊號並寫入 strategy_signal_outbox。

舊版這件事是「zeus 帳號登入前端、且畫面開著」才會發生（APP.py 內的 _scan_coin_signals），
現在不依賴任何瀏覽器。策略參數（AI 信心門檻、交易風格、回測天數）取自 OUTBOX_WRITER_USER
（預設 zeus）在系統裡儲存的設定；找不到該帳號就用預設值。
"""
import os

from sqlalchemy import text
from common.db import get_engine
from datetime import datetime, timezone, timedelta

from common.accounts import DEFAULT_TRADE_SETTINGS, _acct_engine, _load_settings
from common.config import OUTBOX_WRITER_USER, get_config
from common.strategy_core import COINS, compute_signals, clamp_user_thresh
from runtime import beat

SIGNAL_INTERVAL_SEC = float(get_config("SIGNAL_INTERVAL_SEC", "20"))
SIGNAL_TF = "5m"


def _log(msg):
    import time
    print(f"[signals] {time.strftime('%m-%d %H:%M:%S')} {msg}", flush=True)


def _writer_settings():
    try:
        with _acct_engine().connect() as conn:
            row = conn.execute(
                text("SELECT settings_json FROM app_users WHERE username = :u"),
                {"u": OUTBOX_WRITER_USER},
            ).first()
        if row:
            return _load_settings(row[0])
    except Exception as e:
        _log(f"讀取 {OUTBOX_WRITER_USER} 設定失敗，改用預設值：{e}")
    return dict(DEFAULT_TRADE_SETTINGS)


def _latest_closed_bar(cfg):
    """讀取最新已收盤 5m K 線時間；同一根 K 線只觸發一次模型評估。

    open_time 可能是 BIGINT 毫秒或 TIMESTAMPTZ，兩種都要能處理。
    """
    engine = get_engine("strategy", pool_size=2, max_overflow=1)
    with engine.connect() as conn:
        value = conn.execute(text(f"""
            SELECT MAX(open_time) FROM {cfg.table}
            WHERE timeframe='5m'
        """)).scalar()
    if value is None:
        return None
    # BIGINT 毫秒
    if isinstance(value, (int, float)):
        ms = float(value)
        if ms < 10_000_000_000:  # 誤存成秒
            ms *= 1000
        bar_open = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    else:
        # datetime / Timestamp
        bar_open = value
        if getattr(bar_open, "tzinfo", None) is None:
            bar_open = bar_open.replace(tzinfo=timezone.utc)
        else:
            bar_open = bar_open.astimezone(timezone.utc)
    # 尚未收盤的當根不計（5m + 一點緩衝）
    if bar_open + timedelta(minutes=5, seconds=15) > datetime.now(timezone.utc):
        bar_open = bar_open - timedelta(minutes=5)
    return bar_open


def run(stop):
    _log(f"訊號掃描服務已啟動（每 {SIGNAL_INTERVAL_SEC:.0f} 秒輪詢；每根已收盤 K 線僅評估一次）")
    last_evaluated = {}
    beat("signals")  # 啟動當下先打一槍，避免訓練模型期間被 watchdog 誤殺
    while not stop.is_set():
        s = _writer_settings()
        thresh = clamp_user_thresh(s.get("ai_confidence_thresh", 70))
        style = s.get("trade_style", "保守 (高勝率)")
        try:
            days = int(s.get("backtest_days", 30))
        except Exception:
            days = 30
        for sym, cfg in COINS.items():
            if stop.is_set():
                break
            beat("signals")  # 每個幣種前後都打，長時間 train 不會被判定逾時
            try:
                closed_bar = _latest_closed_bar(cfg)
                if closed_bar is None or last_evaluated.get(sym) == closed_bar:
                    continue
                _log(f"{sym} 開始評估收盤 K 線：{closed_bar.isoformat()}")
                compute_signals(cfg, SIGNAL_TF, thresh, style, days=days,
                                save_outbox=True, apply_outbox_memory=False)
                last_evaluated[sym] = closed_bar
                _log(f"{sym} 已評估新收盤 K 線：{closed_bar.isoformat()}")
            except Exception as e:
                _log(f"{sym} 掃描失敗：{e!r}")
            beat("signals")
        beat("signals")
        stop.wait(SIGNAL_INTERVAL_SEC)
