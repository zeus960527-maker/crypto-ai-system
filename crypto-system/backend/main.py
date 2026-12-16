"""後端統一入口：python backend/main.py

在同一個行程內啟動（可用 ENABLE_SERVICES 選擇要啟動哪些）：
  fetcher  - OKX K 線抓取（BTC / ETH / XAU）
  signals  - 5m 訊號掃描，寫入 strategy_signal_outbox
  trader   - 多使用者自動下單 + 持倉守護（止損保護 / 移動止損）
  notifier - Discord 通知

每個服務都由 supervisor 監督：發生未捕捉的例外會自動重啟；收到 SIGTERM / Ctrl+C 會優雅停止。
"""
import os
import signal
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:  # 本機開發可用 .env；正式環境用 systemd / Docker 注入環境變數即可
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    load_dotenv(Path(__file__).resolve().parent / ".env")
except Exception:
    pass

from common.config import get_config  # noqa: E402
import runtime  # noqa: E402

ALL_SERVICES = ("fetcher", "signals", "trader", "notifier")


def log(msg):
    print(f"[main] {time.strftime('%m-%d %H:%M:%S')} {msg}", flush=True)


def _load(name):
    if name == "fetcher":
        import fetcher
        return fetcher.run
    if name == "signals":
        import signal_service
        return signal_service.run
    if name == "trader":
        import trade_worker

        def run_trader(stop):
            trade_worker.run(stop)
            while not stop.wait(5):
                pass
        return run_trader
    if name == "notifier":
        import notifier
        return notifier.run
    raise ValueError(name)


def supervise(name, stop):
    """服務拋出例外就等幾秒重啟；正常 return 代表服務自行結束（例如未設定 webhook）。"""
    delay = 5
    while not stop.is_set():
        started = time.time()
        try:
            fn = _load(name)
            log(f"▶ 啟動服務：{name}")
            fn(stop)
            log(f"■ 服務結束：{name}")
            return
        except Exception as e:
            log(f"❌ 服務 {name} 崩潰：{e!r}；{delay}s 後重啟")
        # 跑得夠久才算穩定，重置退避時間
        delay = 5 if time.time() - started > 300 else min(delay * 2, 60)
        stop.wait(delay)


def main():
    if not get_config("SUPABASE_DB_URL"):
        log("❌ 缺少環境變數 SUPABASE_DB_URL，無法啟動")
        sys.exit(1)

    wanted = [s.strip().lower() for s in get_config("ENABLE_SERVICES", ",".join(ALL_SERVICES)).split(",") if s.strip()]
    unknown = [s for s in wanted if s not in ALL_SERVICES]
    if unknown:
        log(f"❌ ENABLE_SERVICES 含未知服務：{unknown}（可用：{', '.join(ALL_SERVICES)}）")
        sys.exit(1)

    if "trader" in wanted and len(get_config("APP_SECRET_KEY")) < 16:
        log("⚠️ APP_SECRET_KEY 未設定或少於 16 字元：自動下單無法解開使用者的交易所金鑰，trader 不啟動")
        wanted.remove("trader")

    if "notifier" in wanted and not get_config("DISCORD_WEBHOOK_URL"):
        log("ℹ️ 未設定 DISCORD_WEBHOOK_URL：略過 notifier，不列入健康檢查")
        wanted.remove("notifier")

    stop = threading.Event()

    def _shutdown(signum, _frame):
        log(f"收到訊號 {signum}，準備停止…")
        stop.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    # 建立資料表（可重複執行）
    from common import accounts, strategy_core
    for attempt in range(1, 6):
        try:
            accounts.ensure_schema()
            strategy_core.ensure_schema()
            from common.market_data import ensure_schema as ensure_market_schema
            ensure_market_schema()
            break
        except Exception as e:
            log(f"資料表初始化失敗（第 {attempt}/5 次）：{e}")
            if attempt == 5:
                sys.exit(1)
            time.sleep(5)

    health_port = int(get_config("HEALTH_PORT", "8080") or 0)
    if health_port:
        host = get_config("HEALTH_HOST", "127.0.0.1")
        runtime.start_health_server(host, health_port)
        log(f"健康檢查：http://{host}:{health_port}/health")

    threads = [threading.Thread(target=supervise, args=(n, stop), name=f"svc-{n}", daemon=True) for n in wanted]
    for t in threads:
        t.start()
    log(f"後端已啟動，服務：{', '.join(wanted)}")

    # signals 首次訓練模型可能超過數分鐘；fetcher 回補也可能較久。
    # 預設放寬到 15 分鐘，並接受服務名前綴／別名，避免誤殺仍在工作的行程。
    watchdog_after = max(300, int(get_config("HEARTBEAT_STALE_EXIT_SEC", "900")))
    # 啟動寬限期：服務剛起來時允許較長時間還沒有心跳
    startup_grace_sec = max(120, int(get_config("HEARTBEAT_STARTUP_GRACE_SEC", "300")))
    started_at = time.time()
    required = set(wanted)
    service_aliases = {
        "fetcher": ("fetcher",),
        "signals": ("signals",),
        "trader": ("trader", "trade_worker", "position_guard"),
        "notifier": ("notifier",),
    }

    def _service_age(ages, service):
        """回傳該服務目前最「年輕」的心跳年齡（秒）；沒有任何相關心跳則回 None。"""
        aliases = service_aliases.get(service, (service,))
        candidates = []
        for key, age in ages.items():
            if key == service or key in aliases or key.startswith(service + ":"):
                candidates.append(age)
        return min(candidates) if candidates else None

    while not stop.wait(5):
        ages = runtime.snapshot()
        uptime = time.time() - started_at
        missing_or_stale = []
        for name in required:
            age = _service_age(ages, name)
            if age is None:
                # 啟動寬限期內尚無心跳：只跳過、不退出
                if uptime < startup_grace_sec:
                    continue
                missing_or_stale.append(name)
            elif age > watchdog_after:
                missing_or_stale.append(name)
        if missing_or_stale:
            log(f"❌ 心跳逾時 {missing_or_stale}；{watchdog_after}s 未更新，主程序退出以觸發容器重啟")
            log(f"   目前心跳快照：{ages}")
            os._exit(1)
    for t in threads:
        t.join(timeout=10)
    log("已停止")


if __name__ == "__main__":
    main()
