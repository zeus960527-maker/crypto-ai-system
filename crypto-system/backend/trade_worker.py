"""自動下單 + 持倉守護（原本藏在 APP.py 的背景執行緒，現在獨立跑在伺服器上）。

- 每 5 秒讀取所有「啟用自動下單」的使用者，直接從 strategy_signal_outbox 取近期訊號並下單
- 每 10 秒檢查持倉，執行止損保護 / 移動止損
前端 APP.py 只負責讓使用者設定參數與看紀錄，不再下單。
訊號產生由 signal_service 負責寫入 outbox；本 worker 不再重算策略，只讀資料表。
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
from common.config import TAIWAN_TZ
from common.db import get_engine
from common.exchanges import (
    _okx_request, _bitunix_request, _bingx_request, _bitunix_symbol, _bingx_symbol,
    _fmt_px, get_exchange_instrument, place_exchange_order,
)
from common.strategy_core import COINS, OUTBOX_TABLE
from runtime import beat


def _claim_order(user, exchange, symbol, tf, sig_time, direction):
    with _acct_engine().begin() as conn:
        row = conn.execute(
            text("""
                INSERT INTO exchange_order_log (username, exchange, symbol, timeframe, signal_time, direction, status)
                VALUES (:u, :ex, :s, :t, :st, :d, 'pending')
                ON CONFLICT (username, exchange, symbol, timeframe, signal_time) DO NOTHING
                RETURNING id
            """),
            {"u": user, "ex": exchange, "s": symbol, "t": tf, "st": sig_time, "d": direction},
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


# 只下「剛出來」的訊號：K 線收盤後最多再等這麼久（分鐘）
# 5m 策略：signal_time = 該根 K 開盤時間，收盤後約 0～6 分鐘內都算「剛出」
MAX_BAR_AGE_MIN = 6
TF = "5m"


def _collect_signals(user, s, enabled_at, now_tw, sig_cache=None):
    """直接從 strategy_signal_outbox 讀取「剛出現」的訊號，不再重算策略。

    只取最近 MAX_BAR_AGE_MIN 分鐘內的訊號；過期一律不下單。
    sig_cache：同一輪 worker 迴圈內跨使用者共用已查過的 outbox 列，避免重複打 DB。
    """
    if sig_cache is None:
        sig_cache = {}

    cache_key = "outbox_recent"
    if cache_key not in sig_cache:
        try:
            engine = get_engine("strategy", pool_size=2, max_overflow=1)
            cutoff = now_tw - timedelta(minutes=MAX_BAR_AGE_MIN)
            # signal_time_taipei 是 TIMESTAMPTZ；用台北時間比較即可
            cutoff_aware = cutoff.replace(tzinfo=TAIWAN_TZ) if cutoff.tzinfo is None else cutoff
            with engine.connect() as conn:
                rows = conn.execute(
                    text(f"""
                        SELECT symbol, timeframe, signal_time_taipei, direction,
                               entry_price, stop_loss, take_profit, created_at
                        FROM {OUTBOX_TABLE}
                        WHERE LOWER(timeframe) = :tf
                          AND signal_time_taipei >= :cutoff
                          AND stop_loss IS NOT NULL
                          AND take_profit IS NOT NULL
                          AND entry_price IS NOT NULL
                        ORDER BY signal_time_taipei DESC, created_at DESC
                        LIMIT 50
                    """),
                    {"tf": TF, "cutoff": cutoff_aware},
                ).mappings().all()
            sig_cache[cache_key] = [dict(r) for r in rows]
        except Exception as e:
            _tw_log(f"{user}: 讀取 outbox 失敗：{e}")
            sig_cache[cache_key] = []

    found = []
    seen_sym = set()  # 每個幣種本輪只取最新一筆有效訊號
    for r in sig_cache[cache_key]:
        try:
            sym_raw = str(r["symbol"] or "").strip().upper()
            # outbox 可能存 "BTC" 或 "BTC-USDT-SWAP" 等形式
            sym = None
            cfg = None
            for coin_sym, coin_cfg in COINS.items():
                if sym_raw == coin_sym or sym_raw.startswith(coin_sym) or coin_sym in sym_raw:
                    sym = coin_sym
                    cfg = coin_cfg
                    break
            if not sym or sym in seen_sym:
                continue

            direction = str(r["direction"] or "").strip().upper()
            if "LONG" in direction or "BUY" in direction or "多" in direction:
                direction = "LONG"
            elif "SHORT" in direction or "SELL" in direction or "空" in direction:
                direction = "SHORT"
            else:
                continue

            bar_t = pd.Timestamp(r["signal_time_taipei"])
            if getattr(bar_t, "tzinfo", None) is not None:
                bar_t = bar_t.tz_convert("Asia/Taipei").tz_localize(None)
            bar_t = bar_t.to_pydatetime()

            # 訊號時間 = K 線開盤時間；收盤後超過 MAX_BAR_AGE_MIN 就不下
            age_sec = (now_tw - bar_t).total_seconds()
            if age_sec > MAX_BAR_AGE_MIN * 60:
                continue
            # 尚未收盤的當根（理論上 outbox 不該寫，防呆）
            if age_sec < 0:
                continue
            if enabled_at and bar_t + timedelta(minutes=5) <= enabled_at:
                continue

            price = float(r["entry_price"])
            sl = float(r["stop_loss"])
            tp = float(r["take_profit"])
            if not (price > 0 and sl > 0 and tp > 0):
                continue

            found.append({
                "sym": sym,
                "pair": cfg.pair,
                "bar_t": bar_t,
                "direction": direction,
                "price": price,
                "sl": sl,
                "tp": tp,
            })
            seen_sym.add(sym)
        except Exception as e:
            _tw_log(f"{user}: 解析 outbox 列失敗：{e}")
    return found

def _execute_signals(user, exchange, creds, s, signals):
    claimed = []
    for sig in signals:
        try:
            oid = _claim_order(user, exchange, sig["sym"], TF, sig["bar_t"], sig["direction"])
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
    _tw_log("背景下單執行緒已啟動")
    while not stop.is_set():
        if stop.wait(5):
            break
        beat("trade_worker")
        try:
            with _acct_engine().connect() as conn:
                users = conn.execute(text("SELECT username, settings_json FROM app_users")).fetchall()

            now_tw = datetime.now(TAIWAN_TZ).replace(tzinfo=None)
            sig_cache = {}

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
                            continue
                    except Exception:
                        continue

                    enabled_at = None
                    try:
                        if s.get("enabled_at"):
                            enabled_at = datetime.fromisoformat(str(s["enabled_at"]))
                    except Exception:
                        enabled_at = None

                    signals = _collect_signals(user, s, enabled_at, now_tw, sig_cache)
                    if signals:
                        _execute_signals(user, exchange, creds, s, signals)
                except Exception as e:
                    _tw_log(f"{user}: 處理失敗：{e}")
        except Exception as e:
            _tw_log(f"worker 迴圈錯誤：{e}")

def _guard_loop(stop):
    _tw_log("持倉守護執行緒已啟動")
    while not stop.is_set():
        if stop.wait(GUARD_INTERVAL_SEC):
            break
        beat("position_guard")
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
