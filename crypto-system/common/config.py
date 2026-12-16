"""設定讀取（不依賴 Streamlit）。

後端：只讀環境變數（.env / systemd / Docker）。
前端：APP.py 啟動時會把 st.secrets 內的值灌進 os.environ，所以這裡一律只讀環境變數。
"""
import os
from zoneinfo import ZoneInfo

TAIWAN_TZ = ZoneInfo("Asia/Taipei")

# 只有這個帳號的「策略設定」會被後端訊號服務拿來產生並寫入 strategy_signal_outbox
OUTBOX_WRITER_USER = os.getenv("OUTBOX_WRITER_USER", "zeus").strip().lower() or "zeus"


def get_config(name, default=""):
    return os.getenv(name, default).strip()


def database_url():
    """回傳 SQLAlchemy 格式（postgresql+psycopg2://）的連線字串。"""
    url = get_config("SUPABASE_DB_URL")
    if not url:
        return None
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def raw_database_url():
    """回傳 psycopg2 可直接使用的 postgresql:// 連線字串。"""
    url = database_url()
    if not url:
        return None
    return url.replace("postgresql+psycopg2://", "postgresql://", 1)
