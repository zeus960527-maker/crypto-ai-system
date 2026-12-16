"""一次性補齊歷史 K 線：python backend/backfill_history.py [天數=60] [幣種…]

為什麼需要：fetcher 只會從資料庫「最後一根」往後補，不會往前補更早的歷史。
資料庫若只有幾天資料，候選訊號數量不足，AI 模型就無法訓練。
本程式從「現在往前 N 天」逐批抓 OKX K 線並 upsert（可重複執行，不會產生重複資料）。

Docker：
    docker compose run --rm backend python backend/backfill_history.py 60
只補指定幣種：... backfill_history.py 60 BTC ETH
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except Exception:
    pass


def fetch_range(fetch, since_ms, stop_ms, tf_ms, limit=100, sleep=lambda s: None):
    """逐批抓取 [since_ms, stop_ms] 的 K 線，回傳去重並排序後的 list。
    fetch(since, limit) -> ohlcv。每批以最後一根 +1 為下一批起點；沒有進展就停止，避免無窮迴圈。"""
    out, cursor = {}, int(since_ms)
    for _ in range(100000):
        batch = fetch(cursor, limit) or []
        if not batch:
            break
        for c in batch:
            out[int(c[0])] = c
        last = int(batch[-1][0])
        if last >= stop_ms - tf_ms or last + 1 <= cursor:
            break
        cursor = last + 1
        sleep(0.15)
    return [out[k] for k in sorted(out)]


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    import ccxt
    import fetcher
    from common.strategy_core import COINS

    wanted = [a.upper() for a in sys.argv[2:]] or list(COINS)
    exchange = ccxt.okx({"enableRateLimit": True})
    now_ms = exchange.milliseconds()
    since_ms = now_ms - days * 86_400_000
    for sym in wanted:
        if sym not in COINS:
            print(f"略過未知幣種：{sym}")
            continue
        table = COINS[sym].table
        as_ms = fetcher._detect_open_time_ms(table)
        for tf in fetcher.TIMEFRAMES:
            tf_ms = int(exchange.parse_timeframe(tf) * 1000)
            symbol = fetcher.CCXT_SYMBOLS[sym]
            t0 = time.time()
            rows = fetch_range(
                lambda since, lim: exchange.fetch_ohlcv(symbol, tf, since=since, limit=lim),
                since_ms, now_ms, tf_ms, sleep=time.sleep,
            )
            # 最後一根（進行中）也寫入，fetcher 之後會持續更新它
            for i in range(0, len(rows), 500):
                fetcher._write(table, fetcher._rows(tf, rows[i:i + 500], as_ms=as_ms))
            print(f"[backfill] {sym}-{tf}: 寫入 {len(rows)} 根（近 {days} 天），耗時 {time.time() - t0:.0f}s", flush=True)
    print("完成。")


if __name__ == "__main__":
    main()
