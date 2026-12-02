"""Discord 訊號通知服務（取代原本 okx_signal_scanner.py，不再需要 Streamlit / UptimeRobot 保活）。

流程：領取 pending 訊號 → 發送 Discord → 標記 sent。
  - 429 會依 retry_after 等待後重試一次
  - 4xx（非 429）視為永久失敗，標成 failed，不再重試（避免壞資料卡住整個佇列）
  - 訊號時間超過 NOTIFY_MAX_AGE_MIN 分鐘的舊訊號（例如後端停機很久之後才恢復、或一次回補大量歷史訊號）標成 expired，不再通知；設 0 代表不過期
  - signal_time_taipei 欄位若是 TEXT 型別（舊版資料表），在程式端解析時間，不在資料庫做時間比較
"""
import time
from datetime import datetime, timedelta

import pandas as pd
import requests
from sqlalchemy import text

from common.config import TAIWAN_TZ, get_config
from common.db import get_engine
from runtime import beat

POLL_INTERVAL_SECONDS = float(get_config("NOTIFY_POLL_SEC", "10"))
BATCH_SIZE = 10
# 訊號時間超過此分鐘數的 pending 一律標 expired，不再發 Discord（安全網，防止歷史訊號漏網）
MAX_AGE_MIN = float(get_config("NOTIFY_MAX_AGE_MIN", "60"))


def _log(msg):
    print(f"[notifier] {time.strftime('%m-%d %H:%M:%S')} {msg}", flush=True)


def _now_text():
    return datetime.now(TAIWAN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _to_taipei(v):
    """把資料庫的時間（datetime 或 TEXT）轉成台北時區 datetime；解析不了回傳 None。"""
    try:
        ts = pd.to_datetime(v, errors="coerce")
    except Exception:
        return None
    if ts is None or pd.isna(ts):
        return None
    ts = ts.tz_localize(TAIWAN_TZ) if ts.tzinfo is None else ts.tz_convert(TAIWAN_TZ)
    return ts.to_pydatetime()


def _px(v):
    try:
        return f"`{float(v):,.2f}`"
    except (TypeError, ValueError):
        return "`—`"


def build_payload(symbol, tf, direction, sig_time, entry, sl, tp, wave=None):
    emoji = "🟢" if direction == "LONG" else "🔴"
    if isinstance(sig_time, datetime):
        # 資料庫是 TIMESTAMPTZ，轉成台北時間顯示
        if sig_time.tzinfo is None:
            sig_time = sig_time.replace(tzinfo=TAIWAN_TZ)
        sig_time = sig_time.astimezone(TAIWAN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "content": "🚨 **加密貨幣技術分析 AI 策略新訊號** 🚨",
        "embeds": [{
            "title": f"{emoji} {symbol} ({tf}) - {direction}",
            "color": 3066993 if direction == "LONG" else 15158332,
            "fields": [
                {"name": "⏰ 訊號時間 (TAIPEI)", "value": str(sig_time), "inline": False},
                {"name": "💰 參考進場價", "value": _px(entry), "inline": True},
                {"name": "🛡️ 建議止損價 (SL)", "value": _px(sl), "inline": True},
                {"name": "🎯 建議止盈價 (TP)", "value": _px(tp), "inline": True},
            ] + ([{"name": "📊 類型", "value": str(wave), "inline": True}] if wave else []),
            "footer": {"text": f"OKX Strategy Scanner Bot | {_now_text()}"},
        }],
    }


def send_to_discord(webhook_url, payload):
    """回傳 (成功與否, 錯誤訊息, 是否為永久性錯誤)。"""
    for attempt in range(2):
        try:
            res = requests.post(webhook_url, json=payload, timeout=10)
        except requests.RequestException as e:
            return False, f"request error: {e}", False
        if res.status_code in (200, 204):
            return True, None, False
        if res.status_code == 429 and attempt == 0:
            try:
                wait = float(res.json().get("retry_after", 1))
            except Exception:
                wait = 1.0
            time.sleep(min(wait, 10))
            continue
        permanent = 400 <= res.status_code < 500 and res.status_code != 429
        return False, f"HTTP {res.status_code}: {res.text[:200]}", permanent
    return False, "rate limited", False


def reset_stuck_rows(engine):
    """程式重啟時，把上次中斷而卡在 processing 的訊號放回 pending。"""
    with engine.begin() as conn:
        conn.execute(text("UPDATE strategy_signal_outbox SET status = 'pending' WHERE status = 'processing'"))


def expire_old_rows(engine):
    """以「訊號時間」判斷是否太舊；時間解析不了的標成 failed。
    即使 NOTIFY_MAX_AGE_MIN=0，仍強制把超過 24 小時的舊訊號標 expired，防止歷史訊號被發出。
    """
    # 硬下限：再怎麼設也不會通知超過 24 小時的訊號
    effective_min = MAX_AGE_MIN if MAX_AGE_MIN > 0 else 24 * 60
    effective_min = min(effective_min, 24 * 60)  # 上限也卡在 24h
    cutoff = datetime.now(TAIWAN_TZ) - timedelta(minutes=effective_min)
    with engine.begin() as conn:
        pending = conn.execute(text(
            "SELECT id, signal_time_taipei FROM strategy_signal_outbox WHERE status = 'pending'"
        )).fetchall()
        old_ids, bad_ids = [], []
        for sid, st in pending:
            ts = _to_taipei(st)
            if ts is None:
                bad_ids.append(sid)
            elif ts < cutoff:
                old_ids.append(sid)
        if old_ids:
            conn.execute(text("""
                UPDATE strategy_signal_outbox
                SET status = 'expired', error_message = 'too old to notify'
                WHERE id = ANY(:ids)
            """), {"ids": old_ids})
        if bad_ids:
            conn.execute(text("""
                UPDATE strategy_signal_outbox
                SET status = 'failed', error_message = 'bad signal time'
                WHERE id = ANY(:ids)
            """), {"ids": bad_ids})
    if old_ids:
        _log(f"{len(old_ids)} 筆訊號時間超過 {effective_min:.0f} 分鐘的舊訊號已略過通知")
    if bad_ids:
        _log(f"{len(bad_ids)} 筆訊號時間無法解析，已標成 failed")


def process_outbox(engine, webhook_url):
    expire_old_rows(engine)
    with engine.begin() as conn:
        rows = conn.execute(text("""
            UPDATE strategy_signal_outbox
            SET status = 'processing'
            WHERE id IN (
                SELECT id FROM strategy_signal_outbox
                WHERE status = 'pending'
                ORDER BY created_at ASC
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
            )
            RETURNING id, symbol, timeframe, direction, signal_time_taipei,
                      entry_price, stop_loss, take_profit, created_at, wave_size
        """), {"limit": BATCH_SIZE}).fetchall()

    rows = sorted(rows, key=lambda r: (r[8], r[0]))
    sent = 0
    for sig_id, symbol, tf, direction, sig_time, entry, sl, tp, _, wave in rows:
        try:
            ok, err, permanent = send_to_discord(
                webhook_url,
                build_payload(symbol, tf, direction, _to_taipei(sig_time) or sig_time, entry, sl, tp, wave))
        except Exception as e:  # 組訊息出錯也不能讓列卡在 processing
            ok, err, permanent = False, f"build error: {e!r}", True
        with engine.begin() as conn:
            if ok:
                conn.execute(text("""
                    UPDATE strategy_signal_outbox
                    SET status = 'sent', sent_at = NOW(), error_message = NULL WHERE id = :id
                """), {"id": sig_id})
                sent += 1
                _log(f"✅ 訊號 {sig_id} ({symbol} {tf} {direction}) 已發送")
            else:
                conn.execute(text("""
                    UPDATE strategy_signal_outbox SET status = :st, error_message = :err WHERE id = :id
                """), {"id": sig_id, "err": err, "st": "failed" if permanent else "pending"})
                _log(f"⚠️ 訊號 {sig_id} 發送失敗（{'不再重試' if permanent else '稍後重試'}）: {err}")
        time.sleep(0.5)  # 避免觸發 Discord 速率限制
    return sent


def run(stop):
    webhook = get_config("DISCORD_WEBHOOK_URL")
    if not webhook:
        _log("未設定 DISCORD_WEBHOOK_URL，通知服務不啟動")
        return
    engine = get_engine("notifier", pool_size=1, max_overflow=0)
    _log("Discord 通知服務已啟動")
    first = True
    while not stop.is_set():
        try:
            if first:
                reset_stuck_rows(engine)
                first = False
            process_outbox(engine, webhook)
            beat("notifier")
        except Exception as e:
            _log(f"❌ 迴圈異常: {e!r}")
        stop.wait(POLL_INTERVAL_SECONDS)
