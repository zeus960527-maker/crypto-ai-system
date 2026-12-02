"""自動下單 + 持倉守護（原本藏在 APP.py 的背景執行緒，現在獨立跑在伺服器上）。

- 每隔數秒直接讀取 strategy_signal_outbox 的最新 5m 訊號，再依使用者設定下單
- 每 10 秒檢查持倉，執行止損保護 / 移動止損
前端 APP.py 只負責讓使用者設定參數與看紀錄，不再下單。

注意：strategy_signal_outbox.status 是 Discord 通知佇列狀態，不是交易狀態。
下單服務不讀取、不更新該欄位，避免 Discord 先把訊號標成 sent/expired 後，交易服務就漏單。
"""
import threading
import time
from datetime import datetime, timedelta, timezone  # noqa: F401
from decimal import Decimal

import pandas as pd
from sqlalchemy import text

from common.accounts import (
    ExchangeError, OrderSkip, _acct_engine, _get_exchange_creds, _load_settings,
)
from common.config import TAIWAN_TZ, get_config
from common.db import get_engine
from common.exchanges import (
    _okx_request, _bitunix_request, _bingx_request, _bitunix_symbol, _bingx_symbol,
    _fmt_px, get_exchange_instrument, place_exchange_order,
)
from common.strategy_core import COINS
from runtime import beat


def _claim_order(user, exchange, symbol, tf, sig_time, direction, signal_id=None):
    with _acct_engine().begin() as conn:
        row = conn.execute(
            text("""
                INSERT INTO exchange_order_log
                    (username, exchange, symbol, timeframe, signal_time, direction, signal_id, status)
                VALUES (:u, :ex, :s, :t, :st, :d, :signal_id, 'pending')
                ON CONFLICT (username, exchange, symbol, timeframe, signal_time) DO NOTHING
                RETURNING id
            """),
            {"u": user, "ex": exchange, "s": symbol, "t": tf, "st": sig_time,
             "d": direction, "signal_id": signal_id},
        ).first()
    return row[0] if row else None


def _finish_order(order_id, status, detail):
    try:
        with _acct_engine().begin() as conn:
            conn.execute(
                text("UPDATE exchange_order_log SET status = :st, detail = :d WHERE id = :i"),
                {"st": status, "d": detail[:480], "i": order_id},
            )
    except Exception:
        pass


# ======================================================================
#  持倉守護：止損保護 (protect_sl) / 移動止損 (trailing_stop)
#  - 下單成功後登記到 position_guard，由背景執行緒定期檢查並調整交易所上的止損單
#  - 開關每個週期都會重新讀取使用者設定，開／關立即對「已持有的倉位」生效
# ======================================================================
PROTECT_TRIGGER_R = 1.0     # 浮盈達 1R 時，止損保護把 SL 移到進場價（保本）
PROTECT_BUFFER_PCT = 0.0010  # 保本價再多留 0.10%，用來覆蓋手續費
TRAIL_ACTIVATE_R = 1.0      # 浮盈達 1R 後，移動止損開始啟動
TRAIL_DISTANCE_R = 1.0      # 移動止損與最佳價格保持 1R 的距離
MIN_SL_GAP_PCT = 0.0005     # 新 SL 與現價至少相距 0.05%，避免交易所因「觸發價已越過」而拒單
GUARD_INTERVAL_SEC = 10     # 守護檢查週期（秒）
GUARD_CLOSE_GRACE_SEC = 60  # 剛下單後這段時間內查不到持倉，不視為已平倉


def _guard_register(user, exchange, pair, direction, entry, sl, tp):
    with _acct_engine().begin() as conn:
        conn.execute(
            text("""
                INSERT INTO position_guard (username, exchange, pair, direction, entry, init_sl, cur_sl, tp, best)
                VALUES (:u, :ex, :p, :d, :e, :sl, :sl, :tp, :e)
            """),
            {"u": user, "ex": exchange, "p": pair, "d": direction,
             "e": float(entry), "sl": float(sl), "tp": float(tp)},
        )


def _guard_open_rows():
    with _acct_engine().connect() as conn:
        rows = conn.execute(text("""
            SELECT g.id, g.username, g.exchange, g.pair, g.direction, g.entry, g.init_sl,
                   g.cur_sl, g.tp, g.best, g.created_at, u.settings_json
            FROM position_guard g JOIN app_users u ON u.username = g.username
            WHERE g.status = 'open'
        """)).mappings().all()
    return [dict(r) for r in rows]


def _guard_update(guard_id, **fields):
    if not fields:
        return
    allowed = {"entry", "cur_sl", "best", "status"}
    sets = ", ".join(f"{k} = :{k}" for k in fields if k in allowed)
    params = {k: v for k, v in fields.items() if k in allowed}
    params["i"] = guard_id
    with _acct_engine().begin() as conn:
        conn.execute(text(f"UPDATE position_guard SET {sets}, updated_at = now() WHERE id = :i"), params)


def _calc_guard_sl(is_long, entry, init_sl, best, protect, trailing):
    """依兩個開關計算「理想止損價」；沒有達到啟動條件時回傳 None。"""
    r = abs(entry - init_sl)
    if r <= 0:
        return None
    sign = 1 if is_long else -1
    gain_r = sign * (best - entry) / r
    cands = []
    if protect and gain_r >= PROTECT_TRIGGER_R:
        cands.append(entry + sign * entry * PROTECT_BUFFER_PCT)
    if trailing and gain_r >= TRAIL_ACTIVATE_R:
        cands.append(best - sign * r * TRAIL_DISTANCE_R)
    if not cands:
        return None
    return max(cands) if is_long else min(cands)


def get_open_position(exchange, creds, demo, pair):
    """回傳 {'is_long','entry','qty','id'}；查詢成功但沒有持倉時回傳 None。"""
    if exchange == "OKX":
        data = _okx_request("GET", "/api/v5/account/positions", creds,
                            params={"instType": "SWAP", "instId": pair}, demo=demo)
        for p in data:
            pos = float(p.get("pos") or 0)
            if abs(pos) > 0:
                ps = p.get("posSide")
                is_long = (ps == "long") if ps in ("long", "short") else pos > 0
                return {"is_long": is_long, "entry": float(p.get("avgPx") or 0), "qty": abs(pos), "id": None}
        return None
    elif exchange == "Bitunix":
        data = _bitunix_request("GET", "/api/v1/futures/position/get_pending_positions", creds,
                                params={"symbol": _bitunix_symbol(pair)})
        if isinstance(data, dict):
            data = data.get("positionList") or data.get("list") or ([data] if data else [])
        for p in data or []:
            qty = float(p.get("qty") or 0)
            if abs(qty) > 0:
                entry = float(p.get("avgOpenPrice") or p.get("entryPrice") or 0)
                return {"is_long": str(p.get("side", "")).upper() == "BUY", "entry": entry,
                        "qty": abs(qty), "id": p.get("positionId")}
        return None
    elif exchange == "BingX":
        data = _bingx_request("GET", "/openApi/swap/v2/user/positions", creds,
                              params={"symbol": _bingx_symbol(pair)})
        if isinstance(data, dict):
            data = data.get("positions") or []
        for p in data or []:
            amt = float(p.get("positionAmt") or 0)
            if abs(amt) > 0:
                is_long = str(p.get("positionSide", "")).upper() == "LONG" if p.get("positionSide") in ("LONG", "SHORT") else amt > 0
                return {"is_long": is_long, "entry": float(p.get("avgPrice") or 0),
                        "qty": abs(amt), "id": p.get("positionId")}
        return None
    raise ExchangeError(f"未知的交易所：{exchange}")


def get_last_price(exchange, creds, demo, pair):
    if exchange == "OKX":
        data = _okx_request("GET", "/api/v5/market/ticker", params={"instId": pair})
        return float(data[0]["last"])
    elif exchange == "Bitunix":
        data = _bitunix_request("GET", "/api/v1/futures/market/tickers", params={"symbols": _bitunix_symbol(pair)})
        row = data[0] if isinstance(data, list) and data else data
        return float(row.get("lastPrice") or row.get("last") or row.get("markPrice"))
    elif exchange == "BingX":
        data = _bingx_request("GET", "/openApi/swap/v2/quote/price", params={"symbol": _bingx_symbol(pair)})
        row = data[0] if isinstance(data, list) and data else data
        return float(row.get("price"))
    raise ExchangeError(f"未知的交易所：{exchange}")


def modify_stop_loss(exchange, creds, demo, pair, is_long, new_sl, tp, tick, pos):
    """把交易所上該持倉的止損單改成 new_sl（止盈維持不變）。"""
    sl_s = _fmt_px(new_sl, tick)

    if exchange == "OKX":
        algos = []
        for ord_type in ("oco", "conditional"):
            try:
                algos += _okx_request("GET", "/api/v5/trade/orders-algo-pending", creds,
                                      params={"ordType": ord_type, "instType": "SWAP", "instId": pair}, demo=demo)
            except ExchangeError:
                pass
        want = "long" if is_long else "short"
        done = 0
        for a in algos:
            if not a.get("slTriggerPx"):
                continue
            if a.get("posSide") in ("long", "short") and a.get("posSide") != want:
                continue
            _okx_request("POST", "/api/v5/trade/amend-algos", creds, demo=demo, body={
                "instId": pair, "algoId": a["algoId"],
                "newSlTriggerPx": sl_s, "newSlOrdPx": "-1", "newSlTriggerPxType": "last",
            })
            done += 1
        if not done:
            raise ExchangeError("OKX 找不到該持倉的止損單，無法調整。")

    elif exchange == "Bitunix":
        symbol = _bitunix_symbol(pair)
        body = {"symbol": symbol, "positionId": pos.get("id"),
                "slPrice": sl_s, "slStopType": "LAST_PRICE"}
        if tp:
            body.update({"tpPrice": _fmt_px(tp, tick), "tpStopType": "LAST_PRICE"})
        try:
            _bitunix_request("POST", "/api/v1/futures/tpsl/position/modify_order", creds, body=body)
        except ExchangeError:
            _bitunix_request("POST", "/api/v1/futures/tpsl/position/place_order", creds, body=body)

    elif exchange == "BingX":
        symbol = _bingx_symbol(pair)
        side_str = "LONG" if is_long else "SHORT"
        data = _bingx_request("GET", "/openApi/swap/v2/trade/openOrders", creds, params={"symbol": symbol})
        orders = data.get("orders", []) if isinstance(data, dict) else (data or [])
        old = [o for o in orders
               if str(o.get("type", "")).upper().startswith("STOP")
               and str(o.get("positionSide", "")).upper() == side_str]
        # 先掛新的、再撤舊的：中間不會出現沒有止損的空窗
        _bingx_request("POST", "/openApi/swap/v2/trade/order", creds, body={
            "symbol": symbol, "side": "SELL" if is_long else "BUY", "positionSide": side_str,
            "type": "STOP_MARKET", "quantity": format(Decimal(str(pos["qty"])).normalize(), "f"),
            "stopPrice": float(sl_s), "workingType": "MARK_PRICE",
        })
        for o in old:
            try:
                _bingx_request("DELETE", "/openApi/swap/v2/trade/order", creds,
                               params={"symbol": symbol, "orderId": o.get("orderId")})
            except Exception as e:
                _tw_log(f"BingX 撤銷舊止損單失敗 {o.get('orderId')}：{e}")
    else:
        raise ExchangeError(f"未知的交易所：{exchange}")


def _guard_tick(g, s, creds):
    """處理單一守護紀錄：回報價格、必要時上調止損。"""
    ex, pair = g["exchange"], g["pair"]
    demo = bool(s.get("demo")) and ex == "OKX"
    is_long = g["direction"] == "LONG"

    pos = get_open_position(ex, creds, demo, pair)
    if pos is None:
        age = (datetime.now(timezone.utc) - g["created_at"]).total_seconds()
        if age > GUARD_CLOSE_GRACE_SEC:
            _guard_update(g["id"], status="closed")
            _tw_log(f"{g['username']} {ex} {pair} 持倉已結束，停止守護")
        return
    if pos["is_long"] != is_long:
        return  # 目前持倉方向與紀錄不同，不是這張單

    entry = pos["entry"] or g["entry"]
    price = get_last_price(ex, creds, demo, pair)
    best = max(g["best"], price) if is_long else min(g["best"], price)

    target = _calc_guard_sl(
        is_long, entry, g["init_sl"], best,
        bool(s.get("protect_sl")), bool(s.get("trailing_stop")),
    )
    if target is None:
        if best != g["best"] or abs(entry - g["entry"]) > 0:
            _guard_update(g["id"], best=best, entry=entry)
        return

    inst = get_exchange_instrument(ex, pair)
    tick = float(inst.get("tickSz") or 0.1)
    r = abs(entry - g["init_sl"])

    gap = price * MIN_SL_GAP_PCT
    target = min(target, price - gap) if is_long else max(target, price + gap)

    cur = g["cur_sl"]
    step = max(tick, r * 0.1)
    improved = (target - cur >= step) if is_long else (cur - target >= step)
    if not improved:
        _guard_update(g["id"], best=best, entry=entry)
        return

    modify_stop_loss(ex, creds, demo, pair, is_long, target, g["tp"], tick, pos)
    new_sl = float(_fmt_px(target, tick))
    _guard_update(g["id"], best=best, entry=entry, cur_sl=new_sl)
    _tw_log(f"{g['username']} {ex} {pair} {g['direction']} 止損 {cur} → {new_sl}（現價 {price}）")


def _tw_log(msg):
    try:
        print(f"[trade-worker] {datetime.now(TAIWAN_TZ).strftime('%m-%d %H:%M:%S')} {msg}", flush=True)
    except Exception:
        pass


TF = "5m"
TRADE_POLL_INTERVAL_SEC = max(1.0, float(get_config("TRADE_POLL_INTERVAL_SEC", "5")))
MAX_BAR_AGE_MIN = max(1.0, float(get_config("TRADE_SIGNAL_MAX_AGE_MIN", "6")))
MAX_ENTRY_DRIFT_ATR = max(0.1, float(get_config("TRADE_MAX_ENTRY_DRIFT_ATR", "0.5")))
_credential_warnings = set()
_credential_warning_lock = threading.Lock()

def _signal_engine():
    return get_engine("trade_signals", pool_size=2, max_overflow=1)


def _as_taipei_datetime(value):
    """把資料庫時間統一轉成帶 Asia/Taipei 時區的 datetime。"""
    if value is None:
        return None
    try:
        ts = pd.Timestamp(value)
        if pd.isna(ts):
            return None
        if ts.tzinfo is None:
            ts = ts.tz_localize(TAIWAN_TZ)
        else:
            ts = ts.tz_convert(TAIWAN_TZ)
        return ts.to_pydatetime()
    except Exception:
        return None


def _parse_enabled_at(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
        return dt.replace(tzinfo=TAIWAN_TZ) if dt.tzinfo is None else dt.astimezone(TAIWAN_TZ)
    except Exception:
        return None


def _load_outbox_signals(now_tw):
    """只從 strategy_signal_outbox 取最新有效訊號，不重算策略、不依賴 Discord status。

    每個幣種只取最新一筆，避免後端重啟時把最近幾根 K 線內的多筆訊號一次補成多張單。
    訊號時間以 candle_open_time 為準；舊資料沒有值時回退 signal_time_taipei。
    """
    with _signal_engine().connect() as conn:
        rows = conn.execute(text("""
            SELECT id, symbol, timeframe, candle_open_time, signal_time_taipei,
                   direction, entry_price, stop_loss, take_profit, wave_size,
                   atr_value, tradeable
            FROM strategy_signal_outbox
            WHERE LOWER(timeframe) = :tf
              AND entry_price IS NOT NULL
              AND stop_loss IS NOT NULL
              AND take_profit IS NOT NULL
              AND COALESCE(tradeable, TRUE) = TRUE
            ORDER BY id DESC
            LIMIT 200
        """), {"tf": TF}).mappings().all()

    latest_by_symbol = {}
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        if symbol not in COINS or symbol in latest_by_symbol:
            continue

        # 先標記已看過該幣種；若最新訊號資料不合法，也不回頭執行更舊的訊號。
        bar_t = _as_taipei_datetime(row.get("candle_open_time"))
        if bar_t is None:
            # 舊版資料表的 signal_time_taipei 可能是 TEXT，因此在 Python 端解析，
            # 不在 SQL 中拿 TEXT 和 TIMESTAMPTZ 比較。
            bar_t = _as_taipei_datetime(row.get("signal_time_taipei"))
        if bar_t is None:
            _tw_log(f"outbox 訊號 {row.get('id')} 時間格式錯誤，略過")
            latest_by_symbol[symbol] = None
            continue
        signal_ready_t = bar_t + timedelta(minutes=5)  # K 線收盤才可交易，年齡從收盤時計算
        age_sec = (now_tw - signal_ready_t).total_seconds()
        if age_sec < -60 or age_sec > MAX_BAR_AGE_MIN * 60:
            latest_by_symbol[symbol] = None
            continue

        direction = str(row.get("direction") or "").strip().upper()
        if direction not in ("LONG", "SHORT"):
            _tw_log(f"outbox 訊號 {row.get('id')} 方向無效：{direction}")
            latest_by_symbol[symbol] = None
            continue
        try:
            price = float(row["entry_price"])
            sl = float(row["stop_loss"])
            tp = float(row["take_profit"])
        except (TypeError, ValueError):
            latest_by_symbol[symbol] = None
            continue
        if not all(map(lambda x: x > 0 and x < float("inf"), (price, sl, tp))):
            latest_by_symbol[symbol] = None
            continue
        # 防止資料表中的止損/止盈方向顛倒時送出危險訂單。
        if (direction == "LONG" and not (sl < price < tp)) or \
           (direction == "SHORT" and not (tp < price < sl)):
            _tw_log(f"outbox 訊號 {row.get('id')} 價格關係不合理，略過：{direction} entry={price} SL={sl} TP={tp}")
            latest_by_symbol[symbol] = None
            continue

        latest_by_symbol[symbol] = {
            "signal_id": int(row["id"]),
            "sym": symbol,
            "pair": COINS[symbol].pair,
            "bar_t_aware": bar_t,
            # exchange_order_log.signal_time 是舊版 TIMESTAMP（無時區），沿用台北時間 naive 格式。
            "bar_t": bar_t.replace(tzinfo=None),
            "direction": direction,
            "price": price,
            "sl": sl,
            "tp": tp,
            "atr": float(row.get("atr_value") or 0),
            "wave_size": row.get("wave_size"),
        }

    return [sig for sig in latest_by_symbol.values() if sig is not None]


def _collect_signals(enabled_at, now_tw, outbox_signals):
    """從已載入的資料表訊號中，篩出該使用者啟用自動下單後可執行的訊號。"""
    found = []
    for sig in outbox_signals:
        bar_t = sig["bar_t_aware"]
        if (now_tw - (bar_t + timedelta(minutes=5))).total_seconds() > MAX_BAR_AGE_MIN * 60:
            continue
        # 開啟自動下單前已收盤的 K 線不補單。
        if enabled_at and bar_t + timedelta(minutes=5) <= enabled_at:
            continue
        found.append(sig)
    return found

def _execute_signals(user, exchange, creds, s, signals):
    claimed = []
    for sig in signals:
        try:
            # 下單前即時報價檢查：不追價、不在現價已穿越 SL/TP 時進場。
            demo = bool(s.get("demo", s.get("demo_trading", False)))
            current = get_last_price(exchange, creds, demo, sig["pair"])
            atr = float(sig.get("atr") or 0)
            if not (current > 0 and atr > 0):
                _tw_log(f"{user} {sig['sym']} 略過：缺少有效現價/ATR，避免無法估算追價距離")
                continue
            drift_atr = abs(current - float(sig["price"])) / atr
            if drift_atr > MAX_ENTRY_DRIFT_ATR:
                _tw_log(f"{user} {sig['sym']} 略過：現價偏離訊號 entry {drift_atr:.2f} ATR（上限 {MAX_ENTRY_DRIFT_ATR:.2f}）")
                continue
            if sig["direction"] == "LONG" and not (sig["sl"] < current < sig["tp"]):
                _tw_log(f"{user} {sig['sym']} 略過：多單現價 {current} 不在 SL/TP 之間")
                continue
            if sig["direction"] == "SHORT" and not (sig["tp"] < current < sig["sl"]):
                _tw_log(f"{user} {sig['sym']} 略過：空單現價 {current} 不在 TP/SL 之間")
                continue
            sig = dict(sig)
            sig["price"] = current  # 以實際下單前現價作為新倉參考 entry
            oid = _claim_order(
                user, exchange, sig["sym"], TF, sig["bar_t"], sig["direction"],
                signal_id=sig.get("signal_id"),
            )
        except Exception as e:
            _tw_log(f"{user} {sig['sym']}: 登記訂單失敗：{e}")
            continue
        if oid:
            claimed.append((oid, sig))

    total = len(claimed)
    for idx, (order_id, sig) in enumerate(claimed):
        slots_left = total - idx
        try:
            seed = f"{user}|{exchange}|{sig['sym']}|{TF}|{sig['bar_t'].isoformat()}"
            detail = place_exchange_order(
                exchange, creds, s, sig["pair"], sig["direction"],
                sig["price"], sig["sl"], sig["tp"], seed, slots=slots_left,
            )
            _finish_order(order_id, "success", detail)
            _tw_log(f"{user} {exchange} {sig['sym']} {sig['direction']} 成功：{detail}")
            try:
                _guard_register(user, exchange, sig["pair"], sig["direction"],
                                sig["price"], sig["sl"], sig["tp"])
            except Exception as e:
                _tw_log(f"{user} {sig['sym']}: 登記持倉守護失敗（止損保護/移動止損不會生效）：{e}")
        except OrderSkip as e:
            _finish_order(order_id, "skipped", str(e))
            _tw_log(f"{user} {exchange} {sig['sym']} 略過：{e}")
        except Exception as e:
            _finish_order(order_id, "failed", str(e))
            _tw_log(f"{user} {exchange} {sig['sym']} 失敗：{e}")

def _worker_loop(stop):
    _tw_log(
        f"背景下單執行緒已啟動：直接讀取 strategy_signal_outbox，"
        f"每 {TRADE_POLL_INTERVAL_SEC:g} 秒檢查一次，訊號最長 {MAX_BAR_AGE_MIN:g} 分鐘"
    )
    beat("trader")
    beat("trade_worker")
    while not stop.is_set():
        if stop.wait(TRADE_POLL_INTERVAL_SEC):
            break
        beat("trader")          # 服務級心跳，給 main.py watchdog 使用
        beat("trade_worker")    # 細項心跳，給 /health 診斷
        try:
            with _acct_engine().connect() as conn:
                users = conn.execute(text("SELECT username, settings_json FROM app_users")).fetchall()

            now_tw = datetime.now(TAIWAN_TZ)
            try:
                # 全部使用者共用同一批 DB 訊號；不在 trader 內重算策略。
                outbox_signals = _load_outbox_signals(now_tw)
            except Exception as e:
                _tw_log(f"讀取 strategy_signal_outbox 失敗：{e!r}")
                outbox_signals = []

            for row in users:
                user = row[0]
                try:
                    s = _load_settings(row[1])
                    if not s.get("auto_trade"):
                        continue

                    exchange = s.get("exchange", "OKX")
                    try:
                        creds = _get_exchange_creds(user, exchange)
                        if not creds.get("key") or not creds.get("secret"):
                            warn_key = (user, exchange)
                            with _credential_warning_lock:
                                should_warn = warn_key not in _credential_warnings
                                _credential_warnings.add(warn_key)
                            if should_warn:
                                _tw_log(f"{user}: 自動下單已開啟，但 {exchange} API Key/Secret 未設定或無法解密，暫不下單")
                            continue
                    except Exception as e:
                        warn_key = (user, exchange)
                        with _credential_warning_lock:
                            should_warn = warn_key not in _credential_warnings
                            _credential_warnings.add(warn_key)
                        if should_warn:
                            _tw_log(f"{user}: 讀取 {exchange} API 金鑰失敗：{e}")
                        continue
                    with _credential_warning_lock:
                        _credential_warnings.discard((user, exchange))

                    enabled_at = _parse_enabled_at(s.get("enabled_at"))
                    signals = _collect_signals(enabled_at, now_tw, outbox_signals)
                    if signals:
                        _execute_signals(user, exchange, creds, s, signals)
                except Exception as e:
                    _tw_log(f"{user}: 處理失敗：{e}")
        except Exception as e:
            _tw_log(f"worker 迴圈錯誤：{e}")

def _guard_loop(stop):
    _tw_log("持倉守護執行緒已啟動")
    beat("trader")
    beat("position_guard")
    while not stop.is_set():
        if stop.wait(GUARD_INTERVAL_SEC):
            break
        beat("trader")            # 服務級心跳，給 main.py watchdog 使用
        beat("position_guard")    # 細項心跳，給 /health 診斷
        try:
            rows = _guard_open_rows()
            cred_cache = {}
            for g in rows:
                try:
                    s = _load_settings(g["settings_json"])
                    if not (s.get("protect_sl") or s.get("trailing_stop")):
                        continue
                    ck = (g["username"], g["exchange"])
                    if ck not in cred_cache:
                        try:
                            cred_cache[ck] = _get_exchange_creds(g["username"], g["exchange"])
                        except Exception:
                            cred_cache[ck] = {}
                    creds = cred_cache[ck]
                    if not creds.get("key") or not creds.get("secret"):
                        continue
                    _guard_tick(g, s, creds)
                except Exception as e:
                    _tw_log(f"{g['username']} {g['pair']}: 持倉守護失敗：{e}")
        except Exception as e:
            _tw_log(f"guard 迴圈錯誤：{e}")


def run(stop):
    """啟動下單與守護兩條執行緒，回傳 Thread 列表。"""
    threads = [
        threading.Thread(target=_worker_loop, args=(stop,), daemon=True, name="background-trade-worker"),
        threading.Thread(target=_guard_loop, args=(stop,), daemon=True, name="position-guard-worker"),
    ]
    for t in threads:
        t.start()
    return threads
