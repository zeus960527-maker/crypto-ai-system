"""背景服務共用：心跳紀錄 + 輕量健康檢查 HTTP 伺服器（給 UptimeRobot / Docker / systemd 監控用）。"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_beats = {}
_started = time.time()


def beat(name):
    """各服務每輪迴圈呼叫一次，表示「我還活著」。"""
    _beats[name] = time.time()


def snapshot():
    now = time.time()
    return {k: round(now - v, 1) for k, v in sorted(_beats.items())}


def start_health_server(host, port, stale_after=180):
    """GET /health：所有心跳都在 stale_after 秒內回 200，否則 503。"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] not in ("/", "/health"):
                self.send_response(404)
                self.end_headers()
                return
            ages = snapshot()
            stale = {k: v for k, v in ages.items() if v > stale_after}
            ok = bool(ages) and not stale
            body = json.dumps({
                "status": "healthy" if ok else "unhealthy",
                "uptime_sec": round(time.time() - _started),
                "last_beat_age_sec": ages,
                "stale": stale,
            }, ensure_ascii=False).encode("utf-8")
            self.send_response(200 if ok else 503)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # 不要每次請求都印 log
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="health-server").start()
    return server
