"""OKX K 線抓取服務（取代原本 okx_fetcher.py / eth.py / xau.py 三支重複程式）。

每個「幣種 × 週期」一條執行緒（BTC/ETH/XAU × 5m/15m/1h/4h = 12 條），各自：
  1. 啟動時從資料庫最後一根 K 棒開始回補斷點
  2. 之後每 FETCH_INTERVAL_SEC 秒抓最新 10 根並 upsert

和舊版的差異：
  - 資料庫連線字串改讀環境變數 SUPABASE_DB_URL（舊版把密碼寫死在程式碼裡）
  - 使用連線池與重複使用的 ccxt 物件（舊版每 3 秒、每個週期都重新建立一次）
  - 回補改成逐批寫入，中途被中斷也不會白做
  - 修正舊版 BTC/ETH 日誌把「最低價」當成「最新收盤價」印出的小錯誤
"""
import threading
import time
from contextlib import contextmanager

import ccxt
import psycopg2
from psycopg2.pool import ThreadedConnectionPool

from common.config import get_config, raw_database_url
from common.strategy_core import COINS
from common.market_data import ensure_schema as ensure_market_schema, upsert_snapshot
from runtime import beat

TIMEFRAMES = ["5m", "15m", "1h", "4h"]
FETCH_INTERVAL_SEC = float(get_config("FETCH_INTERVAL_SEC", "3"))
LOG_EVERY_SEC = 60

# OKX 永續合約代號（ccxt 格式）
CCXT_SYMBOLS = {sym: f"{sym}/USDT:USDT" for sym in COINS}

_pool = None
_pool_lock = threading.Lock()


def _log(msg):
    print(f"[fetcher] {time.strftime('%m-%d %H:%M:%S')} {msg}", flush=True)


def _get_pool():
    global _pool
    with _pool_lock:
        if _pool is None:
            url = raw_database_url()
            if not url:
                raise RuntimeError("找不到環境變數 SUPABASE_DB_URL。")
            size = len(COINS) * len(TIMEFRAMES)
            _pool = ThreadedConnectionPool(
                1, size, dsn=url, connect_timeout=10,
                options="-c statement_timeout=15000",
            )
        return _pool


@contextmanager
def _conn():
    pool = _get_pool()
    c = pool.getconn()
    try:
        yield c
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
        raise
    finally:
        # 連線若已壞掉就直接丟棄，不放回池子
        pool.putconn(c, close=bool(getattr(c, "closed", 0)))


def _upsert_sql(table):
    return f"""
        INSERT INTO {table}
        (timeframe, open_time, open_price, high_price, low_price, close_price, volume)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (timeframe, open_time) DO UPDATE SET
        high_price = GREATEST({table}.high_price, EXCLUDED.high_price),
        low_price = LEAST({table}.low_price, EXCLUDED.low_price),
        close_price = EXCLUDED.close_price,
        volume = EXCLUDED.volume;
    """


# 各表 open_time 欄位型別快取：True=存毫秒整數，False=存 timestamptz
_open_time_is_ms = {}


def _detect_open_time_ms(table):
    """偵測資料表 open_time 是 BIGINT(ms) 還是 TIMESTAMPTZ。"""
    if table in _open_time_is_ms:
        return _open_time_is_ms[table]
    is_ms = True
    try:
        with _conn() as c, c.cursor() as cur:
            cur.execute(
                """
                SELECT data_type FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = %s AND column_name = 'open_time'
                """,
                (table,),
            )
            r = cur.fetchone()
            if r and r[0] in ("timestamp with time zone", "timestamp without time zone", "timestamp"):
                is_ms = False
    except Exception as e:
        _log(f"偵測 {table}.open_time 型別失敗，預設用毫秒：{e}")
    _open_time_is_ms[table] = is_ms
    _log(f"{table}.open_time 型別：{'BIGINT/ms' if is_ms else 'TIMESTAMPTZ'}")
    return is_ms


def _as_ms(value):
    """把 DB 回傳的 open_time（可能是 int ms 或 datetime）轉成 ccxt 可用的毫秒。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        v = int(value)
        # 若誤存成秒級時間戳，放大成毫秒
        return v if v > 10_000_000_000 else v * 1000
    if hasattr(value, "timestamp"):
        return int(value.timestamp() * 1000)
    return None


def _rows(tf, ohlcv, as_ms=True):
    # (timeframe, open_time, open, high, low, close, volume)
    from datetime import datetime, timezone
    rows = []
    for c in ohlcv:
        ot = c[0]
        if not as_ms:
            ot = datetime.fromtimestamp(int(c[0]) / 1000.0, tz=timezone.utc)
        rows.append((tf, ot, c[1], c[2], c[3], c[4], c[5]))
    return rows


def _last_open_time(table, tf):
    with _conn() as c, c.cursor() as cur:
        cur.execute(f"SELECT MAX(open_time) FROM {table} WHERE timeframe = %s", (tf,))
        r = cur.fetchone()
        return r[0] if r and r[0] is not None else None


def _write(table, rows):
    with _conn() as c, c.cursor() as cur:
        cur.executemany(_upsert_sql(table), rows)
        c.commit()


def _catch_up(exchange, ccxt_symbol, table, label, tf, stop):
    """歷史斷點回補：從資料庫最後一根往後抓到最新，逐批寫入。回傳最後一根 open_time（毫秒）。"""
    as_ms = _detect_open_time_ms(table)
    since_raw = _last_open_time(table, tf)
    since = _as_ms(since_raw)
    last_seen = since
    total = 0
    _log(f"[{label}-{tf}] 開始回補，起點: {since_raw} (ms={since})")
    while not stop.is_set():
        params = {"symbol": ccxt_symbol, "timeframe": tf, "limit": 300}
        if since:
            params["since"] = since
        try:
            ohlcv = exchange.fetch_ohlcv(**params)
        except Exception as e:
            _log(f"[{label}-{tf}] 回補 API 錯誤: {e}")
            break
        if not ohlcv:
            break
        rows = _rows(tf, ohlcv, as_ms=as_ms)
        _write(table, rows)
        total += len(rows)
        last_seen = ohlcv[-1][0]
        # OKX 歷史端點單次最多回 100 根（< limit），所以不能用「回傳筆數不足」判斷已追上；
        # 改成最後一根已接近現在才結束，否則繼續往後抓（舊版長時間斷線只會補到 100 根）。
        try:
            tf_ms = int(exchange.parse_timeframe(tf) * 1000)
            if last_seen >= exchange.milliseconds() - 2 * tf_ms:
                break
        except Exception:
            if len(ohlcv) < params["limit"]:
                break
        nxt = ohlcv[-1][0] + 1
        if since and nxt <= since:
            break
        since = nxt
        stop.wait(0.2)
    if total:
        _log(f"[{label}-{tf}] ✅ 回補完成，共寫入 {total} 筆")
    return last_seen


def _pair_loop(sym, tf, stop):
    cfg = COINS[sym]
    ccxt_symbol, table = CCXT_SYMBOLS[sym], cfg.table
    name = f"fetcher:{sym}:{tf}"
    exchange = ccxt.okx({"enableRateLimit": True})
    last_open = None
    last_log = 0.0
    fail = 0
    caught_up = False
    as_ms = True

    while not stop.is_set():
        try:
            if not caught_up:
                as_ms = _detect_open_time_ms(table)
                last_open = _catch_up(exchange, ccxt_symbol, table, sym, tf, stop)
                caught_up = True
            params = {"symbol": ccxt_symbol, "timeframe": tf, "limit": 10}
            if last_open:
                params["since"] = _as_ms(last_open)
            ohlcv = exchange.fetch_ohlcv(**params)
            if ohlcv:
                _write(table, _rows(tf, ohlcv, as_ms=as_ms))
                last_open = ohlcv[-1][0]
                if time.time() - last_log >= LOG_EVERY_SEC:
                    _log(f"[{sym}-{tf}] 同步中 | 最新收盤價: {ohlcv[-1][4]:,.2f} | open_time={ohlcv[-1][0]}")
                    last_log = time.time()
            fail = 0
            beat(name)
            wait = FETCH_INTERVAL_SEC
        except (psycopg2.Error, ccxt.BaseError, OSError) as e:
            fail += 1
            wait = min(5 * fail, 60)  # 連續失敗就退避，最多 60 秒
            if fail in (1, 5) or fail % 20 == 0:
                _log(f"[{sym}-{tf}] ⚠️ 同步失敗（第 {fail} 次）: {e}")
            if isinstance(e, psycopg2.Error):
                caught_up = False  # DB 出事後重新從資料庫確認起點
                _open_time_is_ms.pop(table, None)
        except Exception as e:
            fail += 1
            wait = min(5 * fail, 60)
            _log(f"[{sym}-{tf}] ❌ 未預期錯誤: {e!r}")
        stop.wait(wait)



def _derivatives_loop(sym, stop):
    """每分鐘抓取 OKX OI/Funding 與目前 5m K 線成交主動買賣差。"""
    ccxt_symbol = CCXT_SYMBOLS[sym]
    exchange = ccxt.okx({"enableRateLimit": True})
    name = f"market-data:{sym}"
    failures = 0
    while not stop.is_set():
        try:
            now_ms = exchange.milliseconds()
            bucket_ms = (now_ms // 300_000) * 300_000
            oi = funding = cvd = ratio = None
            trade_count = 0
            try:
                item = exchange.fetch_open_interest(ccxt_symbol)
                oi = float(item.get("openInterestAmount") or item.get("openInterestValue") or item.get("openInterest") or 0) or None
            except Exception as e:
                _log(f"[{sym}] OI 暫不可用：{e}")
            try:
                item = exchange.fetch_funding_rate(ccxt_symbol)
                funding = float(item.get("fundingRate")) if item.get("fundingRate") is not None else None
            except Exception as e:
                _log(f"[{sym}] Funding 暫不可用：{e}")
            try:
                # 分頁拉取本根 5m K 線成交；避免單次 limit=500 只涵蓋 BTC 的短暫片段。
                all_trades, seen = [], set()
                cursor = bucket_ms
                complete = False
                for _page in range(20):
                    batch = exchange.fetch_trades(ccxt_symbol, since=cursor, limit=500) or []
                    if not batch:
                        complete = True
                        break
                    fresh = []
                    for tr in batch:
                        tid = tr.get("id") or f"{tr.get('timestamp')}:{tr.get('side')}:{tr.get('amount')}"
                        if tid not in seen:
                            seen.add(tid); fresh.append(tr)
                    all_trades.extend(fresh)
                    last_ts = max(int(t.get("timestamp") or cursor) for t in batch)
                    if len(batch) < 500 or last_ts >= now_ms - 1000:
                        complete = True
                        break
                    if last_ts <= cursor:
                        break
                    cursor = last_ts + 1
                # 如果 20 頁仍未追到現在，標記缺值，不把不完整片段當成完整 CVD。
                if all_trades and complete:
                    buy = sell = 0.0
                    for tr in all_trades:
                        amount = float(tr.get("amount") or 0)
                        side = str(tr.get("side") or "").lower()
                        if side == "buy": buy += amount
                        elif side == "sell": sell += amount
                    trade_count = len(all_trades)
                    cvd = buy - sell
                    total = buy + sell
                    ratio = cvd / total if total > 0 else 0.0
                elif all_trades:
                    _log(f"[{sym}] CVD 本根成交超過分頁上限，略過不完整樣本")
            except Exception as e:
                _log(f"[{sym}] CVD 成交資料暫不可用：{e}")
            from datetime import datetime, timezone
            bucket_time = datetime.fromtimestamp(bucket_ms / 1000.0, tz=timezone.utc)
            upsert_snapshot(sym, bucket_time, oi, funding, cvd, ratio, trade_count)
            beat(name)
            failures = 0
            wait = 60
        except Exception as e:
            failures += 1
            wait = min(30 * failures, 300)
            if failures in (1, 5) or failures % 20 == 0:
                _log(f"[{sym}] 衍生品資料同步失敗（第 {failures} 次）：{e!r}")
        stop.wait(wait)

def run(stop):
    try:
        ensure_market_schema()
    except Exception as e:
        _log(f"衍生品資料表初始化失敗，K 線抓取仍會繼續：{e!r}")
    threads = []
    for sym in COINS:
        t = threading.Thread(target=_derivatives_loop, args=(sym, stop), daemon=True, name=f"market-{sym}")
        t.start()
        threads.append(t)
        stop.wait(0.2)
    for sym in COINS:
        for tf in TIMEFRAMES:
            t = threading.Thread(target=_pair_loop, args=(sym, tf, stop), daemon=True, name=f"fetch-{sym}-{tf}")
            t.start()
            threads.append(t)
            stop.wait(0.3)  # 錯開啟動，避免瞬間同時打 OKX
    _log(f"K 線抓取服務已啟動：{len(threads)} 條執行緒")
    # 服務級心跳：啟動當下先打一槍，之後每 5 秒一次（與各週期回補/同步無關）
    beat("fetcher")
    while not stop.wait(5):
        beat("fetcher")
