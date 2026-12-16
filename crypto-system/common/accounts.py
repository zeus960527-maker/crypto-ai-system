"""帳號、設定、API 金鑰加解密（無 Streamlit 相依；前端與後端共用）。

注意：前端與後端必須使用「相同的 APP_SECRET_KEY」，否則後端無法解開使用者存的交易所金鑰。
"""
import base64
import hashlib
import hmac
import json
import os
import secrets

from sqlalchemy import text

from .db import get_engine

try:
    from cryptography.fernet import Fernet, InvalidToken
except Exception:  # pragma: no cover
    Fernet = None
    InvalidToken = Exception


class ExchangeError(Exception):
    pass


class OrderSkip(Exception):
    pass


DEFAULT_TRADE_SETTINGS = {
    "auto_trade": False,
    "exchange": "OKX",
    "demo": False,
    "td_mode": "逐倉",
    "fund_amount": 100.0,
    "use_max_lever": True,
    "manual_lever": 10,
    "protect_sl": True,
    "trailing_stop": True,
    "ai_confidence_thresh": 70,   # 基準值 70：各型態實際門檻 = 型態基準 + (此值 - 70)，見 strategy_core.get_wave_thresholds
    "trade_style": "保守 (高勝率)",  # 預設採保守篩選
    "backtest_days": 30,
    "enabled_at": "",
}


def _acct_engine():
    return get_engine("accounts", pool_size=2, max_overflow=2)


def ensure_schema():
    """建立帳號 / 下單紀錄 / 持倉守護資料表（可重複呼叫）。前後端啟動時各呼叫一次。"""
    engine = _acct_engine()
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS app_users (
                username TEXT PRIMARY KEY,
                pw_salt TEXT NOT NULL,
                pw_hash TEXT NOT NULL,
                okx_key_enc TEXT NOT NULL DEFAULT '',
                okx_secret_enc TEXT NOT NULL DEFAULT '',
                okx_pass_enc TEXT NOT NULL DEFAULT '',
                bitunix_key_enc TEXT NOT NULL DEFAULT '',
                bitunix_secret_enc TEXT NOT NULL DEFAULT '',
                bingx_key_enc TEXT NOT NULL DEFAULT '',
                bingx_secret_enc TEXT NOT NULL DEFAULT '',
                settings_json TEXT NOT NULL DEFAULT '{}',
                fingerprint_token TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """))
        for col_def in [
            ("bitunix_key_enc", "TEXT NOT NULL DEFAULT ''"),
            ("bitunix_secret_enc", "TEXT NOT NULL DEFAULT ''"),
            ("bingx_key_enc", "TEXT NOT NULL DEFAULT ''"),
            ("bingx_secret_enc", "TEXT NOT NULL DEFAULT ''"),
            ("fingerprint_token", "TEXT"),
        ]:
            try:
                conn.execute(text(f"ALTER TABLE app_users ADD COLUMN IF NOT EXISTS {col_def[0]} {col_def[1]};"))
            except Exception:
                pass

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS exchange_order_log (
                id BIGSERIAL PRIMARY KEY,
                username TEXT NOT NULL,
                exchange TEXT NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                signal_time TIMESTAMP NOT NULL,
                direction TEXT NOT NULL,
                signal_id BIGINT,
                status TEXT NOT NULL DEFAULT 'pending',
                detail TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (username, exchange, symbol, timeframe, signal_time)
            )
        """))
        # 既有資料庫升級：記錄這筆下單對應的 strategy_signal_outbox.id。
        conn.execute(text(
            "ALTER TABLE exchange_order_log ADD COLUMN IF NOT EXISTS signal_id BIGINT"
        ))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS position_guard (
                id BIGSERIAL PRIMARY KEY,
                username TEXT NOT NULL,
                exchange TEXT NOT NULL,
                pair TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry DOUBLE PRECISION NOT NULL,
                init_sl DOUBLE PRECISION NOT NULL,
                cur_sl DOUBLE PRECISION NOT NULL,
                tp DOUBLE PRECISION,
                best DOUBLE PRECISION NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """))


def _secret_key_raw():
    return os.getenv("APP_SECRET_KEY", "").strip()


def _fernet():
    if Fernet is None:
        raise RuntimeError("缺少 cryptography 套件。")
    raw = _secret_key_raw()
    if len(raw) < 16:
        raise RuntimeError("請先設定環境變數 APP_SECRET_KEY（至少 16 個字元）。")
    key = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest())
    return Fernet(key)


def _enc(plain):
    if not plain:
        return ""
    return _fernet().encrypt(plain.encode("utf-8")).decode("utf-8")


def _dec(token):
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""


def _hash_pw(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return salt.hex(), h.hex()


def _verify_pw(password, salt_hex, hash_hex):
    _, h = _hash_pw(password, bytes.fromhex(salt_hex))
    return hmac.compare_digest(h, hash_hex)


def _load_settings(raw_json):
    s = dict(DEFAULT_TRADE_SETTINGS)
    try:
        s.update(json.loads(raw_json or "{}"))
    except Exception:
        pass
    if "fund_ratio" in s and "fund_amount" not in s:
        s["fund_amount"] = 100.0
    if "td_mode" in s:
        if s["td_mode"] == "isolated":
            s["td_mode"] = "逐倉"
        elif s["td_mode"] == "cross":
            s["td_mode"] = "全倉"
    return s


def register_user(username, password):
    u = username.strip().lower()
    if not u or not password:
        return None, "請填寫帳號與密碼。"
    try:
        salt, h = _hash_pw(password)
        with _acct_engine().begin() as conn:
            row = conn.execute(
                text("""
                    INSERT INTO app_users
                        (username, pw_salt, pw_hash, okx_key_enc, okx_secret_enc, okx_pass_enc,
                         bitunix_key_enc, bitunix_secret_enc, bingx_key_enc, bingx_secret_enc, settings_json)
                    VALUES (:u, :salt, :h, '', '', '', '', '', '', '', :j)
                    ON CONFLICT (username) DO NOTHING
                    RETURNING username
                """),
                {"u": u, "salt": salt, "h": h, "j": json.dumps(DEFAULT_TRADE_SETTINGS)},
            ).first()
        if row is None:
            return None, "此系統帳號已被使用，請換一個。"
    except Exception as e:
        return None, f"註冊失敗：{e}"
    return u, ""


def save_user_settings(username, settings):
    with _acct_engine().begin() as conn:
        conn.execute(
            text("UPDATE app_users SET settings_json = :j, updated_at = now() WHERE username = :u"),
            {"j": json.dumps(settings), "u": username},
        )


def update_exchange_credentials(username, exchange, k="", s="", p=""):
    with _acct_engine().begin() as conn:
        curr = conn.execute(
            text("SELECT okx_key_enc, okx_secret_enc, okx_pass_enc, bitunix_key_enc, bitunix_secret_enc, bingx_key_enc, bingx_secret_enc FROM app_users WHERE username = :u"),
            {"u": username}
        ).first()

        ok_k, ok_s, ok_p = _dec(curr[0]), _dec(curr[1]), _dec(curr[2])
        bx_k, bx_s = _dec(curr[3]), _dec(curr[4])
        bg_k, bg_s = _dec(curr[5]), _dec(curr[6])

        if exchange == "OKX":
            ok_k = k.strip() if k.strip() else ok_k
            ok_s = s.strip() if s.strip() else ok_s
            ok_p = p.strip() if p.strip() else ok_p
        elif exchange == "Bitunix":
            bx_k = k.strip() if k.strip() else bx_k
            bx_s = s.strip() if s.strip() else bx_s
        elif exchange == "BingX":
            bg_k = k.strip() if k.strip() else bg_k
            bg_s = s.strip() if s.strip() else bg_s

        conn.execute(
            text("""
                UPDATE app_users
                SET okx_key_enc = :ok_k, okx_secret_enc = :ok_s, okx_pass_enc = :ok_p,
                    bitunix_key_enc = :bx_k, bitunix_secret_enc = :bx_s,
                    bingx_key_enc = :bg_k, bingx_secret_enc = :bg_s,
                    updated_at = now()
                WHERE username = :u
            """),
            {
                "ok_k": _enc(ok_k), "ok_s": _enc(ok_s), "ok_p": _enc(ok_p),
                "bx_k": _enc(bx_k), "bx_s": _enc(bx_s),
                "bg_k": _enc(bg_k), "bg_s": _enc(bg_s),
                "u": username
            }
        )


def _get_exchange_creds(username, exchange):
    with _acct_engine().connect() as conn:
        row = conn.execute(
            text("SELECT okx_key_enc, okx_secret_enc, okx_pass_enc, bitunix_key_enc, bitunix_secret_enc, bingx_key_enc, bingx_secret_enc FROM app_users WHERE username = :u"),
            {"u": username},
        ).first()
    if row is None:
        raise ExchangeError("找不到使用者帳號資料。")

    if exchange == "OKX":
        if not row[0]:
            raise ExchangeError("尚未設定 OKX API 金鑰，請至設定填寫。")
        return {"key": _dec(row[0]), "secret": _dec(row[1]), "passphrase": _dec(row[2])}
    elif exchange == "Bitunix":
        if not row[3]:
            raise ExchangeError("尚未設定 Bitunix API 金鑰，請至設定填寫。")
        return {"key": _dec(row[3]), "secret": _dec(row[4])}
    elif exchange == "BingX":
        if not row[5]:
            raise ExchangeError("尚未設定 BingX API 金鑰，請至設定填寫。")
        return {"key": _dec(row[5]), "secret": _dec(row[6])}
    else:
        raise ExchangeError(f"不支援的交易所：{exchange}")
