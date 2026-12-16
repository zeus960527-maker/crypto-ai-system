"""OKX / Bitunix / BingX 的 REST 封裝與下單邏輯（無 Streamlit 相依；前端查餘額、後端下單共用）。"""
import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

from .accounts import ExchangeError, OrderSkip  # noqa: F401

EXCHANGE_URLS = {
    "OKX": "https://www.okx.com",
    "Bitunix": "https://fapi.bitunix.com",
    "BingX": "https://open-api.bingx.com",
}


def _okx_request(method, path, creds=None, params=None, body=None, demo=False):
    query = ("?" + urllib.parse.urlencode(params)) if params else ""
    req_path = path + query
    body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    if creds:
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        prehash = ts + method.upper() + req_path + body_str
        sign = base64.b64encode(
            hmac.new(creds["secret"].encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).digest()
        ).decode("utf-8")
        headers.update({
            "OK-ACCESS-KEY": creds["key"],
            "OK-ACCESS-SIGN": sign,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": creds["passphrase"],
        })
        if demo:
            headers["x-simulated-trading"] = "1"
    req = urllib.request.Request(
        EXCHANGE_URLS["OKX"] + req_path,
        data=body_str.encode("utf-8") if body_str else None,
        headers=headers,
        method=method.upper(),
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    code = str(payload.get("code", ""))
    data = payload.get("data") or []
    if code != "0":
        msg = payload.get("msg") or ""
        raise ExchangeError(f"OKX {code}: {msg}")
    return data


def _http_json(req):
    """送出請求並解析 JSON；HTTP 錯誤時把交易所回傳的內容一併帶出，方便除錯。"""
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8")[:300]
        except Exception:
            detail = ""
        raise ExchangeError(f"HTTP {e.code} {detail}")


def _bitunix_request(method, path, creds=None, params=None, body=None):
    params = {k: str(v) for k, v in (params or {}).items()}
    body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0", "language": "en-US"}
    if creds:
        timestamp = str(int(time.time() * 1000))
        nonce = secrets.token_hex(16)
        query_for_sign = "".join(k + params[k] for k in sorted(params))
        digest = hashlib.sha256(
            (nonce + timestamp + creds["key"] + query_for_sign + body_str).encode("utf-8")
        ).hexdigest()
        sign = hashlib.sha256((digest + creds["secret"]).encode("utf-8")).hexdigest()
        headers.update({"api-key": creds["key"], "timestamp": timestamp, "nonce": nonce, "sign": sign})
    query_str = urllib.parse.urlencode(params)
    req_url = f"{EXCHANGE_URLS['Bitunix']}{path}" + (f"?{query_str}" if query_str else "")
    req = urllib.request.Request(
        req_url,
        data=body_str.encode("utf-8") if body_str else None,
        headers=headers,
        method=method.upper(),
    )
    payload = _http_json(req)
    if str(payload.get("code")) not in ("0", "200", "SUCCESS"):
        raise ExchangeError(f"Bitunix Error {payload.get('code')}: {payload.get('msg') or payload}")
    data = payload.get("data")
    return data if data is not None else {}


def _bingx_request(method, path, creds=None, params=None, body=None):
    p = {k: str(v) for k, v in (params or {}).items()}
    if body:
        p.update({k: str(v) for k, v in body.items()})
    p["timestamp"] = str(int(time.time() * 1000))
    items = sorted(p.items())
    raw = "&".join(f"{k}={v}" for k, v in items)
    enc = "&".join(f"{k}={urllib.parse.quote(v, safe='')}" for k, v in items)
    headers = {"User-Agent": "Mozilla/5.0"}
    if creds:
        sig = hmac.new(creds["secret"].encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
        enc += f"&signature={sig}"
        headers["X-BX-APIKEY"] = creds["key"]
    method = method.upper()
    req = urllib.request.Request(
        f"{EXCHANGE_URLS['BingX']}{path}?{enc}",
        data=b"" if method == "POST" else None,
        headers=headers,
        method=method,
    )
    payload = _http_json(req)
    if int(payload.get("code", -1)) != 0:
        raise ExchangeError(f"BingX Error {payload.get('code')}: {payload.get('msg')}")
    data = payload.get("data")
    return data if data is not None else {}


def _bitunix_symbol(pair):
    return pair.replace("-USDT-SWAP", "USDT")


def _bingx_symbol(pair):
    return pair.replace("-USDT-SWAP", "-USDT")


def get_exchange_balance(exchange, creds, demo):
    if exchange == "OKX":
        data = _okx_request("GET", "/api/v5/account/balance", creds, params={"ccy": "USDT"}, demo=demo)
        details = (data[0].get("details") or []) if data else []
        for d in details:
            if d.get("ccy") == "USDT":
                try:
                    return max(float(d.get("availBal") or d.get("availEq") or d.get("eq") or 0.0), 0.0)
                except (TypeError, ValueError):
                    pass
        return 0.0
    elif exchange == "Bitunix":
        data = _bitunix_request("GET", "/api/v1/futures/account", creds, params={"marginCoin": "USDT"})
        if isinstance(data, list):
            data = next((x for x in data if x.get("marginCoin") == "USDT"), data[0] if data else {})
        try:
            return max(float(data.get("available")), 0.0)
        except (TypeError, ValueError):
            raise ExchangeError(f"Bitunix 無法取得可用餘額：{data}")
    elif exchange == "BingX":
        data = _bingx_request("GET", "/openApi/swap/v2/user/balance", creds)
        bal = data.get("balance", {}) if isinstance(data, dict) else {}
        if isinstance(bal, list):
            bal = next((x for x in bal if x.get("asset") == "USDT"), bal[0] if bal else {})
        try:
            return max(float(bal.get("availableMargin") if bal.get("availableMargin") not in (None, "") else bal.get("balance")), 0.0)
        except (TypeError, ValueError):
            raise ExchangeError(f"BingX 無法取得可用餘額：{data}")
    return 0.0


def check_exchange_position(exchange, creds, demo, inst_id):
    if exchange == "OKX":
        data = _okx_request("GET", "/api/v5/account/positions", creds, params={"instType": "SWAP", "instId": inst_id}, demo=demo)
        for p in data:
            try:
                if abs(float(p.get("pos") or 0)) > 0:
                    return True
            except ValueError:
                pass
        return False
    elif exchange == "Bitunix":
        data = _bitunix_request("GET", "/api/v1/futures/position/get_pending_positions", creds,
                                params={"symbol": _bitunix_symbol(inst_id)})
        if isinstance(data, dict):
            data = data.get("positionList") or data.get("list") or ([data] if data else [])
        for p in data or []:
            try:
                if abs(float(p.get("qty") or 0)) > 0:
                    return True
            except (TypeError, ValueError):
                pass
        return False
    elif exchange == "BingX":
        data = _bingx_request("GET", "/openApi/swap/v2/user/positions", creds,
                              params={"symbol": _bingx_symbol(inst_id)})
        if isinstance(data, dict):
            data = data.get("positions") or []
        for p in data or []:
            try:
                if abs(float(p.get("positionAmt") or 0)) > 0:
                    return True
            except (TypeError, ValueError):
                pass
        return False
    return False


_INST_CACHE = {}
_INST_TTL = 3600


def get_exchange_instrument(exchange, inst_id):
    """合約規格（快取 1 小時；原本是 st.cache_data）。"""
    key = (exchange, inst_id)
    hit = _INST_CACHE.get(key)
    if hit and time.time() - hit[0] < _INST_TTL:
        return dict(hit[1])
    data = _fetch_exchange_instrument(exchange, inst_id)
    _INST_CACHE[key] = (time.time(), data)
    return dict(data)


def _fetch_exchange_instrument(exchange, inst_id):
    if exchange == "OKX":
        data = _okx_request("GET", "/api/v5/public/instruments", params={"instType": "SWAP", "instId": inst_id})
        if not data:
            raise ExchangeError(f"找不到合約規格：{inst_id}")
        return dict(data[0])
    elif exchange == "Bitunix":
        sym = _bitunix_symbol(inst_id)
        data = _bitunix_request("GET", "/api/v1/futures/market/trading_pairs", params={"symbols": sym})
        row = next((x for x in (data or []) if x.get("symbol") == sym), None)
        if not row:
            raise ExchangeError(f"Bitunix 找不到合約規格：{sym}")
        return {
            "ctVal": "1", "ctMult": "1",
            "minSz": str(row.get("minTradeVolume") or "0.001"),
            "lotSz": format(Decimal(1).scaleb(-int(row.get("basePrecision") or 3)), "f"),
            "tickSz": format(Decimal(1).scaleb(-int(row.get("quotePrecision") or 1)), "f"),
            "lever": int(float(row.get("maxLeverage") or 20)),
        }
    elif exchange == "BingX":
        sym = _bingx_symbol(inst_id)
        data = _bingx_request("GET", "/openApi/swap/v2/quote/contracts")
        row = next((x for x in (data or []) if x.get("symbol") == sym), None)
        if not row:
            raise ExchangeError(f"BingX 找不到合約規格：{sym}")
        return {
            "ctVal": "1", "ctMult": "1",
            "minSz": str(row.get("tradeMinQuantity") or "0.001"),
            "lotSz": format(Decimal(1).scaleb(-int(row.get("quantityPrecision") or 3)), "f"),
            "tickSz": format(Decimal(1).scaleb(-int(row.get("pricePrecision") or 1)), "f"),
            "lever": 10,
        }
    return {"ctVal": "1", "ctMult": "1", "minSz": "1", "lotSz": "1", "tickSz": "0.1", "lever": 10}


def okx_account_config(creds, demo):
    data = _okx_request("GET", "/api/v5/account/config", creds, demo=demo)
    return data[0] if data else {}


def _floor_step(x, step):
    return (x / step).to_integral_value(rounding=ROUND_DOWN) * step


def _fmt_px(price, tick):
    t = Decimal(str(tick))
    p = (Decimal(str(price)) / t).quantize(Decimal(1), rounding=ROUND_HALF_UP) * t
    return format(p.normalize(), "f")


def _calc_order(inst, s, avail, price, slots):
    max_lev = max(1, int(float(inst.get("lever") or 1)))
    lever = max_lev if s.get("use_max_lever") else max(1, min(int(s.get("manual_lever", 10)), max_lev))
    ct = Decimal(str(inst.get("ctVal") or "1")) * Decimal(str(inst.get("ctMult") or "1"))
    lot = Decimal(str(inst["lotSz"]))
    min_sz = Decimal(str(inst["minSz"]))

    slots = max(int(slots), 1)
    avail_d = Decimal(str(avail))
    share = avail_d * Decimal("0.98") / slots if slots > 1 else avail_d
    amount = min(Decimal(str(s.get("fund_amount", 100.0))), share)
    qty = _floor_step(amount * Decimal(lever) / (Decimal(str(price)) * ct), lot)
    if qty < min_sz:
        raise ExchangeError("可用資金或設定金額不足以下最小單位。")
    return lever, qty, amount


def place_exchange_order(exchange, creds, s, pair, direction, price, sl, tp, clord_seed, slots=1):
    demo = bool(s.get("demo"))
    is_long = direction == "LONG"
    cl_id = "ai" + hashlib.sha1(clord_seed.encode("utf-8")).hexdigest()[:24]

    if exchange == "OKX":
        cfg = okx_account_config(creds, demo)
        if str(cfg.get("acctLv")) == "1":
            raise ExchangeError("OKX 帳戶目前為現貨模式，請切換為合約模式。")
        pos_mode = cfg.get("posMode") or "net_mode"
        if check_exchange_position(exchange, creds, demo, pair):
            raise OrderSkip("該合約已有持倉，略過此訊號。")

        inst = get_exchange_instrument(exchange, pair)
        avail = get_exchange_balance(exchange, creds, demo)
        if avail <= 0:
            raise ExchangeError("可用 USDT 餘額為 0。")
        lever, contracts, _ = _calc_order(inst, s, avail, price, slots)

        td_mode_raw = "isolated" if s.get("td_mode", "逐倉") == "逐倉" else "cross"
        lev_body = {"instId": pair, "lever": str(lever), "mgnMode": td_mode_raw}
        if td_mode_raw == "isolated" and pos_mode == "long_short_mode":
            lev_body["posSide"] = "long" if is_long else "short"
        _okx_request("POST", "/api/v5/account/set-leverage", creds, body=lev_body, demo=demo)

        tick = inst.get("tickSz") or "0.1"
        sl_s, tp_s = _fmt_px(sl, tick), _fmt_px(tp, tick)
        body = {
            "instId": pair, "tdMode": td_mode_raw, "side": "buy" if is_long else "sell",
            "ordType": "market", "sz": format(contracts.normalize(), "f"),
            "clOrdId": cl_id,
            "attachAlgoOrds": [{
                "tpTriggerPx": tp_s, "tpOrdPx": "-1", "tpTriggerPxType": "last",
                "slTriggerPx": sl_s, "slOrdPx": "-1", "slTriggerPxType": "last",
            }],
        }
        if pos_mode == "long_short_mode":
            body["posSide"] = "long" if is_long else "short"
        data = _okx_request("POST", "/api/v5/trade/order", creds, body=body, demo=demo)
        ord_id = data[0].get("ordId", "") if data else ""
        return f"OKX ordId={ord_id} ｜ {contracts} 張 ｜ 槓桿 {lever}x"

    elif exchange == "Bitunix":
        symbol = _bitunix_symbol(pair)
        if check_exchange_position(exchange, creds, demo, pair):
            raise OrderSkip("該合約已有持倉，略過此訊號。")
        inst = get_exchange_instrument(exchange, pair)
        avail = get_exchange_balance(exchange, creds, demo)
        if avail <= 0:
            raise ExchangeError("可用 USDT 餘額為 0。")
        lever, qty, _ = _calc_order(inst, s, avail, price, slots)

        try:
            _bitunix_request("POST", "/api/v1/futures/account/change_margin_mode", creds, body={
                "symbol": symbol, "marginCoin": "USDT",
                "marginMode": "ISOLATION" if s.get("td_mode", "逐倉") == "逐倉" else "CROSS",
            })
        except Exception:
            pass
        _bitunix_request("POST", "/api/v1/futures/account/change_leverage", creds, body={
            "symbol": symbol, "marginCoin": "USDT", "leverage": lever,
        })

        tick = inst.get("tickSz") or "0.1"
        body = {
            "symbol": symbol,
            "qty": format(qty.normalize(), "f"),
            "side": "BUY" if is_long else "SELL",
            "tradeSide": "OPEN",
            "orderType": "MARKET",
            "clientId": cl_id,
            "tpPrice": _fmt_px(tp, tick), "tpStopType": "LAST_PRICE", "tpOrderType": "MARKET",
            "slPrice": _fmt_px(sl, tick), "slStopType": "LAST_PRICE", "slOrderType": "MARKET",
        }
        data = _bitunix_request("POST", "/api/v1/futures/trade/place_order", creds, body=body)
        oid = data.get("orderId", "") if isinstance(data, dict) else ""
        return f"Bitunix orderId={oid} ｜ 數量 {body['qty']} ｜ 槓桿 {lever}x"

    elif exchange == "BingX":
        symbol = _bingx_symbol(pair)
        if check_exchange_position(exchange, creds, demo, pair):
            raise OrderSkip("該合約已有持倉，略過此訊號。")
        inst = get_exchange_instrument(exchange, pair)
        avail = get_exchange_balance(exchange, creds, demo)
        if avail <= 0:
            raise ExchangeError("可用 USDT 餘額為 0。")
        lever, qty, _ = _calc_order(inst, s, avail, price, slots)

        try:
            _bingx_request("POST", "/openApi/swap/v2/trade/marginType", creds, body={
                "symbol": symbol,
                "marginType": "ISOLATED" if s.get("td_mode", "逐倉") == "逐倉" else "CROSSED",
            })
        except Exception:
            pass
        side_str = "LONG" if is_long else "SHORT"
        _bingx_request("POST", "/openApi/swap/v2/trade/leverage", creds, body={
            "symbol": symbol, "side": side_str, "leverage": lever,
        })

        tick = inst.get("tickSz") or "0.1"
        body = {
            "symbol": symbol,
            "side": "BUY" if is_long else "SELL",
            "positionSide": side_str,
            "type": "MARKET",
            "quantity": format(qty.normalize(), "f"),
            "clientOrderId": cl_id,
            "takeProfit": json.dumps({"type": "TAKE_PROFIT_MARKET", "stopPrice": float(_fmt_px(tp, tick)), "workingType": "MARK_PRICE"}, separators=(",", ":")),
            "stopLoss": json.dumps({"type": "STOP_MARKET", "stopPrice": float(_fmt_px(sl, tick)), "workingType": "MARK_PRICE"}, separators=(",", ":")),
        }
        data = _bingx_request("POST", "/openApi/swap/v2/trade/order", creds, body=body)
        oid = (data.get("order") or {}).get("orderId", "") if isinstance(data, dict) else ""
        return f"BingX orderId={oid} ｜ 數量 {body['quantity']} ｜ 槓桿 {lever}x"

    raise ExchangeError(f"未知的交易所：{exchange}")
