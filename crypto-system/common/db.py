"""共用資料庫連線（SQLAlchemy engine，行程內單例）。"""
import threading

from sqlalchemy import create_engine

from .config import database_url

_lock = threading.Lock()
_engines = {}


def get_engine(name="default", pool_size=3, max_overflow=2):
    """同一個 name 在同一行程內只會建立一次。"""
    with _lock:
        eng = _engines.get(name)
        if eng is None:
            url = database_url()
            if not url:
                raise RuntimeError("找不到環境變數 SUPABASE_DB_URL。")
            eng = create_engine(
                url, pool_size=pool_size, max_overflow=max_overflow,
                pool_pre_ping=True, pool_recycle=300,
                connect_args={"connect_timeout": 10},
            )
            _engines[name] = eng
        return eng
