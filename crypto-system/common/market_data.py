"""衍生品市場資料：OI、Funding Rate、CVD（以 OKX 公開成交紀錄計算）。

CVD 是目前 5 分鐘 K 線內可取得成交紀錄的主動買賣量差；若交易所回傳筆數受限，
它是近似值而非完整交易所逐筆歷史。資料缺失時以 NaN 保留，策略採中性回退。
"""
from datetime import datetime, timezone
import numpy as np
import pandas as pd
from sqlalchemy import text
from .db import get_engine

TABLE = "market_derivatives_metrics"


def ensure_schema():
    engine = get_engine("strategy", pool_size=2, max_overflow=2)
    with engine.begin() as conn:
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL DEFAULT '5m',
                open_time TIMESTAMPTZ NOT NULL,
                open_interest DOUBLE PRECISION,
                funding_rate DOUBLE PRECISION,
                cvd_delta DOUBLE PRECISION,
                cvd_ratio DOUBLE PRECISION,
                trade_count INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (symbol, timeframe, open_time)
            )
        """))
        conn.execute(text(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_time ON {TABLE}(symbol, timeframe, open_time DESC)"))


def upsert_snapshot(symbol, open_time, open_interest=None, funding_rate=None,
                    cvd_delta=None, cvd_ratio=None, trade_count=0):
    engine = get_engine("strategy", pool_size=2, max_overflow=2)
    with engine.begin() as conn:
        conn.execute(text(f"""
            INSERT INTO {TABLE}
              (symbol,timeframe,open_time,open_interest,funding_rate,cvd_delta,cvd_ratio,trade_count,updated_at)
            VALUES (:symbol,'5m',:open_time,:oi,:funding,:cvd,:ratio,:count,now())
            ON CONFLICT (symbol,timeframe,open_time) DO UPDATE SET
              open_interest=COALESCE(EXCLUDED.open_interest,{TABLE}.open_interest),
              funding_rate=COALESCE(EXCLUDED.funding_rate,{TABLE}.funding_rate),
              cvd_delta=COALESCE(EXCLUDED.cvd_delta,{TABLE}.cvd_delta),
              cvd_ratio=COALESCE(EXCLUDED.cvd_ratio,{TABLE}.cvd_ratio),
              trade_count=GREATEST(EXCLUDED.trade_count,{TABLE}.trade_count),
              updated_at=now()
        """), {"symbol":symbol,"open_time":open_time,"oi":open_interest,
                "funding":funding_rate,"cvd":cvd_delta,"ratio":cvd_ratio,"count":int(trade_count or 0)})


def load_metrics(symbol, since=None):
    engine = get_engine("strategy", pool_size=2, max_overflow=2)
    q = f"SELECT open_time,open_interest,funding_rate,cvd_delta,cvd_ratio,trade_count FROM {TABLE} WHERE symbol=:s AND timeframe='5m'"
    params = {"s":symbol}
    if since is not None:
        q += " AND open_time >= :since"
        params["since"] = since
    q += " ORDER BY open_time"
    with engine.connect() as conn:
        df = pd.read_sql(text(q), conn, params=params)
    if df.empty:
        return df
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True).dt.tz_convert("Asia/Taipei").dt.tz_localize(None)
    return df
