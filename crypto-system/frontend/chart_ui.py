"""前端圖表 UI（Streamlit + Plotly）。策略/AI 計算全部在 common/strategy_core.py。

K 線資料由後端 fetcher 寫入資料庫；訊號寫入 strategy_signal_outbox 由後端 signal_service 負責，
前端只負責「讀取並畫圖」。
"""
import numpy as np
import pandas as pd
import streamlit as st
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from datetime import datetime, timedelta  # noqa: F401

from common import strategy_core as core
from common.strategy_core import (
    OUTBOX_TABLE, TF_STEP, CoinConfig, COINS,
    load_historical_data, calculate_indicators, filter_single_signal_per_wave,
    remember_and_apply_signals, fill_missing_tp_sl,
)
from sqlalchemy import text


@st.cache_data(ttl=15, show_spinner=False)
def _cached_outbox_signals(symbol, tf, since_time):
    return core._load_outbox_signals(symbol, tf, since_time)


# 前端畫圖時，讀 outbox 走 15 秒快取，避免每次 rerun 都打資料庫
core.set_outbox_loader(_cached_outbox_signals)


@st.cache_data(ttl=8, show_spinner=False)
def _cached_historical_data(symbol, days):
    cfg = COINS[symbol]
    return load_historical_data(cfg, None, days=days)


@st.cache_data(ttl=10, show_spinner=False)
def _outbox_stamp(symbol, tf):
    try:
        with core._engine().connect() as conn:
            r = conn.execute(
                text(f"SELECT COUNT(*), MAX(id) FROM {OUTBOX_TABLE} "
                     "WHERE UPPER(symbol) LIKE :sym AND LOWER(timeframe) = :tf"),
                {"sym": symbol + "%", "tf": str(tf).lower()},
            ).fetchone()
        return (int(r[0]), str(r[1]))
    except Exception:
        return None


def is_mobile_client():
    try:
        ua = str(st.context.headers.get("User-Agent", "")).lower()
    except Exception:
        return False
    return any(k in ua for k in ("iphone", "android", "mobile", "ipad"))


def _build_chart_bundle(cfg, df_all_tf, tf, user_thresh=70, trade_style="保守 (高勝率)", bt_days=30):
    df_tf = df_all_tf.get(tf, pd.DataFrame()).copy()
    if df_tf.empty:
        return None

    if bt_days:
        max_t = df_tf["open_time"].max()
        df_tf = df_tf[df_tf["open_time"] >= max_t - pd.Timedelta(days=bt_days)].reset_index(drop=True)

    higher_tf_dfs = {
        "15m": df_all_tf.get("15m", pd.DataFrame()),
        "1h": df_all_tf.get("1h", pd.DataFrame()),
        "4h": df_all_tf.get("4h", pd.DataFrame()),
    }

    # 前端只計算繪圖指標；AI 訊號與 SL/TP 一律以後端 outbox 為唯一來源。
    df_tf, win, dev = calculate_indicators(df_tf, tf)
    df_tf["AI_Prob"] = np.nan
    training_count = winning_count = 0
    model_sl_reg = model_tp_reg = None
    view_df = df_tf.copy()
    if view_df.empty:
        return None

    view_df = filter_single_signal_per_wave(view_df, tf)
    view_df = fill_missing_tp_sl(view_df, model_sl_reg, model_tp_reg)
    view_df = filter_single_signal_per_wave(view_df, tf)

    # ============================================================
    # 關鍵修改：圖上只顯示資料庫 outbox 已記錄的訊號
    # 1. 先把前端即時算出的 AI 進場點全部清掉
    # 2. 再只套用 strategy_signal_outbox 裡的訊號
    # 資料庫是空的 → 圖上就不會出現任何 LONG/SHORT 標記
    # ============================================================
    view_df = view_df.copy()
    view_df["Long_Signal"] = False
    view_df["Short_Signal"] = False
    view_df["Sig_Price"] = np.nan
    view_df["Stop_Loss"] = np.nan
    view_df["Take_Profit"] = np.nan
    if "Trade_Result" in view_df.columns:
        view_df["Trade_Result"] = "非訊號"

    view_df = remember_and_apply_signals(view_df, tf, cfg.symbol)

    latest = view_df.iloc[-1]
    latest_close = float(latest["close_price"])

    # AI_Prob 只會隨已寫入 outbox 的訊號回填；沒有訊號不代表模型信心為 0。
    # 面板改顯示最近一筆「有實際 AI 機率紀錄」的訊號，並保留其時間。
    scored_rows = view_df[pd.to_numeric(view_df["AI_Prob"], errors="coerce").notna()]
    if not scored_rows.empty:
        latest_scored = scored_rows.iloc[-1]
        ai_score = float(latest_scored["AI_Prob"]) * 100.0
        ai_score_time = latest_scored["open_time"]
    else:
        ai_score = None
        ai_score_time = None

    # 顯示與後端一致的分行情型態門檻。
    wave_thresholds = core.get_wave_thresholds(user_thresh, trade_style)
    effective_thresh = wave_thresholds.get(core.WAVE_SMALL, 70.0)
    effective_thresh_label = (
        f"小波動 {wave_thresholds[core.WAVE_SMALL]:.0f}% / "
        f"大波動 {wave_thresholds[core.WAVE_LARGE]:.0f}% / "
        f"區間 {wave_thresholds[core.WAVE_RANGE]:.0f}%"
    )

    full_view_df = view_df
    symbol, pair = cfg.symbol, cfg.pair

    mobile = is_mobile_client()
    display_len = 40 if mobile else 85
    plot_df = view_df.iloc[-300:] if mobile else view_df
    if len(view_df) > display_len:
        start_time = view_df["open_time"].iloc[-display_len]
        end_time = view_df["open_time"].iloc[-1] + pd.Timedelta(minutes=75 if tf in ['5m', '15m'] else 300)
    else:
        start_time = view_df["open_time"].iloc[0]
        end_time = view_df["open_time"].iloc[-1] + pd.Timedelta(minutes=75 if tf in ['5m', '15m'] else 300)

    visible_df = view_df[(view_df["open_time"] >= start_time) & (view_df["open_time"] <= end_time)]
    if visible_df.empty:
        visible_df = view_df

    low, high = visible_df["low_price"].min(), visible_df["high_price"].max()
    span = max(high - low, abs(high) * 0.001, 1e-8)
    center_y = (high + low) / 2  # 以可見範圍的高低點置中，K 線整體位於圖表正中
    half = max(span / 2, abs(high) * 0.0005) * cfg.y_scale
    y_range = [center_y - half, center_y + half]
    change_pct = ((latest_close - latest["open_price"]) / latest["open_price"] * 100) if latest["open_price"] else 0
    status_color = "#0ECB81" if latest["close_price"] >= latest["open_price"] else "#F6465D"
    latest_rsi = float(latest["RSI"]) if pd.notna(latest["RSI"]) else 50.0

    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.015, row_heights=[0.80, 0.20])

    fig.add_trace(go.Candlestick(
        x=plot_df["open_time"], open=plot_df["open_price"], high=plot_df["high_price"],
        low=plot_df["low_price"], close=plot_df["close_price"], name=symbol,
        line=dict(width=2.2 if mobile else 1.3),
        increasing_line_color="#0ECB81", increasing_fillcolor="#0ECB81",
        decreasing_line_color="#F6465D", decreasing_fillcolor="#F6465D",
        hoverinfo="none",
        xaxis="x", yaxis="y",
    ), row=1, col=1)

    for ema, color, width in [("EMA_21", "#2962FF", 1.5), ("EMA_50", "#FFFFFF", 1.5), ("EMA_100", "#FF5252", 1.8)]:
        fig.add_trace(go.Scatter(
            x=plot_df["open_time"], y=plot_df[ema], mode="lines", name=ema.replace("_", ""),
            line=dict(color=color, width=width), hoverinfo="none",
            xaxis="x", yaxis="y",
        ), row=1, col=1)

    fig.add_trace(go.Scatter(
        x=plot_df["open_time"], y=plot_df["Trend_Resistance"], mode="lines", name="壓力趨勢線",
        line=dict(color="rgba(246,70,93,.7)", width=1.5, dash="dash"), hoverinfo="none",
        xaxis="x", yaxis="y",
    ), row=1, col=1)

    fig.add_trace(go.Scatter(
        x=plot_df["open_time"], y=plot_df["Trend_Support"], mode="lines", name="支撐趨勢線",
        line=dict(color="rgba(14,203,129,.7)", width=1.5, dash="dash"), hoverinfo="none",
        xaxis="x", yaxis="y",
    ), row=1, col=1)

    long_df = plot_df[plot_df["Long_Signal"]].copy()
    if not long_df.empty:
        long_y = long_df["low_price"] - span * 0.08
        _lx, _ly = [], []
        for t, low_p, ly in zip(long_df["open_time"], long_df["low_price"], long_y):
            _lx += [t, t, None]
            _ly += [low_p, ly, None]
        fig.add_trace(go.Scatter(x=_lx, y=_ly, mode="lines", line=dict(color="#848e9c", width=1, dash="dot"), showlegend=False, hoverinfo="none", xaxis="x", yaxis="y"), row=1, col=1)
        fig.add_trace(go.Scatter(
            x=long_df["open_time"], y=long_y, mode="markers+text", name="LONG 多單進場",
            marker=dict(symbol="triangle-up", size=13, color="rgba(11, 14, 17, 0.95)", line=dict(width=2, color="#00E676")),
            text=[f"LONG<br>{(sp if pd.notna(sp) else cp):,.2f}" for sp, cp in zip(long_df["Sig_Price"], long_df["close_price"])],
            textposition="bottom center", textfont=dict(color="#00E676", size=10, family="Arial Black"), hoverinfo="none",
            xaxis="x", yaxis="y",
        ), row=1, col=1)

    short_df = plot_df[plot_df["Short_Signal"]].copy()
    if not short_df.empty:
        short_y = short_df["high_price"] + span * 0.08
        _sx, _sy = [], []
        for t, high_p, sy in zip(short_df["open_time"], short_df["high_price"], short_y):
            _sx += [t, t, None]
            _sy += [high_p, sy, None]
        fig.add_trace(go.Scatter(x=_sx, y=_sy, mode="lines", line=dict(color="#848e9c", width=1, dash="dot"), showlegend=False, hoverinfo="none", xaxis="x", yaxis="y"), row=1, col=1)
        fig.add_trace(go.Scatter(
            x=short_df["open_time"], y=short_y, mode="markers+text", name="SHORT 空單進場",
            marker=dict(symbol="triangle-down", size=13, color="rgba(11, 14, 17, 0.95)", line=dict(width=2, color="#FF1744")),
            text=[f"SHORT<br>{(sp if pd.notna(sp) else cp):,.2f}" for sp, cp in zip(short_df["Sig_Price"], short_df["close_price"])],
            textposition="top center", textfont=dict(color="#FF1744", size=10, family="Arial Black"), hoverinfo="none",
            xaxis="x", yaxis="y",
        ), row=1, col=1)

    volume_colors = ["rgba(14,203,129,.7)" if close >= open_ else "rgba(246,70,93,.7)" for close, open_ in zip(plot_df["close_price"], plot_df["open_price"])]
    fig.add_trace(go.Bar(x=plot_df["open_time"], y=plot_df["volume"], name="VOL", marker_color=volume_colors, hoverinfo="none", xaxis="x2", yaxis="y2"), row=2, col=1)

    fig.add_hline(
        y=latest_close, line_dash="dot", line_width=1, line_color=status_color,
        annotation_text=f" {latest_close:,.2f} ", annotation_position="right",
        annotation_font=dict(color="white", size=11, family="Arial Black"),
        annotation_bgcolor=status_color, annotation_bordercolor=status_color,
        annotation_borderwidth=1, annotation_borderpad=3, row=1, col=1,
    )

    mode = "🎯 5m 精準進場 (多週期共振)" if tf == "5m" else f"🌊 {tf} 週期分析"
    ai_score_display = f"{ai_score:.1f}%" if ai_score is not None else "N/A"
    annotation = (
        f"<b>{pair} · {tf} ({mode}) [風格: {trade_style} | AI門檻: {effective_thresh_label}]</b><br>"
        f"<b>RSI：</b>{latest_rsi:.1f} | <b>最近訊號 AI 信心：</b><span style='color:#f0b90b'>{ai_score_display}</span> | "
        f"收盤：<span style='color:{status_color}'>{latest_close:,.2f} ({change_pct:+.2f}%)</span>"
    )
    fig.add_annotation(text=annotation, xref="paper", yref="paper", x=0.01, y=0.99, xanchor="left", yanchor="top", showarrow=False, align="left", font=dict(size=11, color="#c2c8d0"))

    fig.update_layout(
        template="plotly_dark", paper_bgcolor="rgba(11,14,17,.6)", plot_bgcolor="rgba(11,14,17,.6)",
        hovermode=(False if mobile else "x unified"), hoverdistance=100, spikedistance=1000, xaxis_rangeslider_visible=False,
        dragmode="pan", height=(520 if mobile else 860), bargap=0.08, showlegend=True,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0, font=dict(size=10)),
        margin=dict(l=10, r=85, t=65, b=30), uirevision=f"{symbol}_{tf}_{user_thresh}_{trade_style}",
        hoverlabel=dict(bgcolor="rgba(30,35,41,.95)", font_size=12, font_color="white", bordercolor="#f0b90b"),
    )
    fig.update_layout(xaxis=dict(range=[start_time, end_time], autorange=False))
    fig.update_xaxes(showline=True, linewidth=2, linecolor="#434c5e", mirror=True, row=2, col=1, fixedrange=False)
    fig.update_yaxes(side="right", gridcolor="#1e2329", zeroline=False, linecolor="#2b313a", tickformat=",.2f", showspikes=(not mobile), spikemode="across+toaxis", spikesnap="cursor", spikethickness=1, spikedash="dash", spikecolor="#a0a6b2", showline=True, row=1, col=1, range=y_range, fixedrange=False)
    fig.update_yaxes(side="right", gridcolor="#1e2329", zeroline=False, linecolor="#2b313a", tickformat=",.2f", showspikes=(not mobile), spikemode="across", spikesnap="cursor", spikethickness=1, spikedash="dash", spikecolor="#a0a6b2", row=2, col=1, range=[0, float(visible_df["volume"].max()) * 1.05], fixedrange=False)

    return {
        "view_df": full_view_df, "fig": fig, "latest": latest, "x_range": [start_time, end_time],
        "y_range": list(y_range), "latest_close": latest_close, "ai_score": ai_score,
        "ai_score_time": ai_score_time, "effective_thresh": effective_thresh,
        "effective_thresh_label": effective_thresh_label,
        "training_count": training_count, "winning_count": winning_count,
    }


def render_backtest_analytics(cfg, view_df):
    st.markdown("---")
    st.markdown("### 📊 功能 3：進階策略績效與風險回測分析報表")
    closed_trades = view_df[view_df["Trade_Result"].isin(["成功", "未達標"])].copy()
    if closed_trades.empty:
        st.info("目前尚無足夠的已結算歷史交易訊號可供回測分析。")
        return

    cum_pnl, equity_curve, trade_returns = 0.0, [100.0], []
    wins, losses, total_win_pnl, total_loss_pnl = 0, 0, 0.0, 0.0

    for _, row in closed_trades.iterrows():
        entry = row["Sig_Price"] if pd.notna(row.get("Sig_Price")) else row["close_price"]
        sl, tp, result = row["Stop_Loss"], row["Take_Profit"], row["Trade_Result"]
        if pd.isna(sl) or pd.isna(tp) or entry <= 0:
            continue
        if result == "成功":
            pct = abs(tp - entry) / entry * 100
            wins += 1
            total_win_pnl += pct
        else:
            pct = -abs(entry - sl) / entry * 100
            losses += 1
            total_loss_pnl += abs(pct)
        cum_pnl += pct
        equity_curve.append(100.0 + cum_pnl)
        trade_returns.append(pct)

    total_trades = wins + losses
    win_rate = (wins / total_trades * 100) if total_trades > 0 else 0.0
    profit_factor = (total_win_pnl / total_loss_pnl) if total_loss_pnl > 0 else (99.0 if total_win_pnl > 0 else 0.0)

    eq_arr = np.array(equity_curve)
    peak = np.maximum.accumulate(eq_arr)
    max_dd = float(np.min((eq_arr - peak) / peak * 100)) if len(eq_arr) > 0 else 0.0

    ret_arr = np.array(trade_returns)
    sharpe = float(np.mean(ret_arr) / (np.std(ret_arr) + 1e-6) * np.sqrt(365)) if len(ret_arr) > 1 else 0.0

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("總已結算交易", f"{total_trades} 筆")
    m2.metric("策略勝率", f"{win_rate:.1f}%", f"{wins}勝/{losses}敗")
    m3.metric("獲利因子", f"{profit_factor:.2f}")
    m4.metric("夏普比率", f"{sharpe:.2f}")
    m5.metric("總報酬率", f"{cum_pnl:+.2f}%")
    m6.metric("最大回撤 (MDD)", f"{max_dd:.2f}%", delta_color="inverse")

    fig_eq = go.Figure()
    fig_eq.add_trace(go.Scatter(
        y=equity_curve, mode="lines+markers", name="策略淨值曲線",
        line=dict(color="#f0b90b", width=2.5),
        marker=dict(size=4)
    ))
    fig_eq.update_layout(
        template="plotly_dark", paper_bgcolor="rgba(11,14,17,.6)", plot_bgcolor="rgba(11,14,17,.6)",
        height=280, margin=dict(l=10, r=10, t=30, b=10),
        title="📈 累積資金淨值成長曲線 (初始 100%)",
        xaxis=dict(title="交易序號", gridcolor="#1e2329"),
        yaxis=dict(title="資金淨值", gridcolor="#1e2329", tickformat=",.1f")
    )
    st.plotly_chart(fig_eq, width="stretch", config={"staticPlot": False, "responsive": True},
                    key=f"{cfg.symbol.lower()}_equity_chart")


def _render_live_kline_chart(cfg, tf, trade_panel=None):
    s = st.session_state.get("auth_settings") or {}
    user_thresh = core.clamp_user_thresh(s.get("ai_confidence_thresh", 70))
    trade_style = s.get("trade_style", "保守 (高勝率)")
    bt_days = s.get("backtest_days", 30)

    df = _cached_historical_data(cfg.symbol, max(int(bt_days) + 5, 14))
    if df.empty:
        st.warning("目前無法取得歷史 K 線資料。")
        return

    df_all_tf = {t_val: df[df["timeframe"] == t_val].sort_values("open_time").copy().reset_index(drop=True) for t_val in ["5m", "15m", "1h", "4h"]}
    df_tf = df_all_tf.get(tf, pd.DataFrame())
    if df_tf.empty:
        st.warning(f"目前無 {tf} 週期的 K 線資料。")
        return

    last_row = df_tf.iloc[-1]
    # 簽名包含最新一根的 OHLC（收盤價四捨五入到合理精度），讓進行中 K 線也會刷新。
    # 新開的 K 線會改變 open_time / len，同樣觸發重建。
    _px_prec = 2 if float(last_row["close_price"]) >= 100 else 4
    sig = (
        len(df_tf),
        str(df_tf["open_time"].iloc[0]),
        str(df_tf["open_time"].iloc[-1]),
        round(float(last_row["close_price"]), _px_prec),
        round(float(last_row["high_price"]), _px_prec),
        round(float(last_row["low_price"]), _px_prec),
        _outbox_stamp(cfg.symbol, tf),
        user_thresh,
        trade_style,
        bt_days,
    )
    bundle_key = f"_bundle_{cfg.table}_{tf}"
    cached_bundle = st.session_state.get(bundle_key)
    if cached_bundle is not None and cached_bundle["sig"] == sig:
        bundle = cached_bundle["bundle"]
    else:
        bundle = _build_chart_bundle(cfg, df_all_tf, tf, user_thresh=user_thresh, trade_style=trade_style, bt_days=bt_days)
        if bundle is None:
            st.warning("資料不足，無法產生圖表與策略分析。")
            return
        st.session_state[bundle_key] = {"sig": sig, "bundle": bundle}

    view_df, fig, latest, latest_close, ai_score, ai_score_time, effective_thresh = (
        bundle["view_df"], bundle["fig"], bundle["latest"], bundle["latest_close"],
        bundle["ai_score"], bundle["ai_score_time"], bundle["effective_thresh"]
    )

    fig.update_layout(xaxis=dict(range=list(bundle["x_range"]), autorange=False), yaxis=dict(range=list(bundle["y_range"])))

    chart_col, panel_col = st.columns([3.6, 1.2])
    with chart_col:
        st.plotly_chart(
            fig,
            width="stretch",
            config={
                "scrollZoom": True,
                "displayModeBar": True,
                "displaylogo": False,
                "toImageButtonOptions": {"format": "png", "filename": "chart"}
            },
            key=f"{cfg.symbol.lower()}_{tf}_chart"
        )

    with panel_col:
        st.markdown("### 🎯 AI 即時操作建議")
        # 防禦性地從 bundle 取值，避免舊版/快取 bundle 或部署版本不一致時
        # 因區域變數未初始化而讓 Streamlit fragment 整個當機。
        ai_score = bundle.get("ai_score")
        ai_score_time = bundle.get("ai_score_time")
        effective_thresh = bundle.get("effective_thresh", user_thresh)
        effective_thresh_label = bundle.get("effective_thresh_label", f"{effective_thresh:.0f}%")
        _score_text = f"{float(ai_score):.1f}%" if ai_score is not None else "尚無資料"
        _score_width = min(max(ai_score or 0.0, 0.0), 100.0)
        _score_time = ai_score_time.strftime("%m/%d %H:%M") if ai_score_time is not None else "尚無已記錄訊號"
        st.markdown(f"""
        <div class="conf-card">
            <div class="conf-label">最近已記錄訊號 AI 信心分數（分型門檻：{effective_thresh_label}）</div>
            <div class="conf-value">{_score_text}</div>
            <div class="conf-bar"><span style="width:{_score_width:.1f}%;"></span></div>
            <div class="conf-foot"><span>模式：{trade_style}</span><span>評分時間：{_score_time}</span></div>
        </div>
        """, unsafe_allow_html=True)

        if bool(latest["Long_Signal"]):
            st.success("🟢 LONG 多單進場訊號")
            st.metric("參考進場價格", f"{latest_close:,.2f}")
        elif bool(latest["Short_Signal"]):
            st.error("🔴 SHORT 空單進場訊號")
            st.metric("參考進場價格", f"{latest_close:,.2f}")
        else:
            st.warning("⏳ WAIT 目前沒有進場訊號")

        if trade_panel is not None:
            trade_panel(cfg.symbol, cfg.pair, tf, latest, latest_close)

        st.markdown("---")
        st.markdown("#### 📌 最近進場訊號")
        # 診斷資訊（確認無誤後可刪除這段）：頁面實際連到哪個專案、outbox 有幾筆、最新 K 線是幾點
        try:
            _db_user = core._engine().url.username  # 只含「postgres.專案代碼」，不含密碼
        except Exception:
            _db_user = "?"
        try:
            _last_bar = view_df["open_time"].iloc[-1].strftime("%m/%d %H:%M")
        except Exception:
            _last_bar = "?"
        st.caption(f"🔎 連線專案：{_db_user}｜outbox（筆數, 最大id）：{_outbox_stamp(cfg.symbol, tf)}｜最新K線：{_last_bar}")
        recent_signals = view_df[view_df["Long_Signal"] | view_df["Short_Signal"]].copy()
        if not recent_signals.empty:
            _mobile_ui = is_mobile_client()
            if _mobile_ui:
                st.caption("僅顯示最新 20 筆")
            with st.container(height=420):
                cards = []
                _sig_iter = recent_signals.iloc[::-1]
                if _mobile_ui:
                    _sig_iter = _sig_iter.head(20)
                for _, signal in _sig_iter.iterrows():
                    signal_time = signal["open_time"].strftime("%m/%d %H:%M")
                    signal_price = float(signal["Sig_Price"]) if pd.notna(signal["Sig_Price"]) else float(signal["close_price"])
                    is_long_sig = bool(signal["Long_Signal"])
                    _sl, _tp, _ae = signal.get("Stop_Loss"), signal.get("Take_Profit"), signal.get("AI_Entry")
                    _extra = ""
                    if pd.notna(_sl) and pd.notna(_tp):
                        _extra += f'<div style="font-size:11px;opacity:.75;">止損 {float(_sl):,.2f} ｜ 止盈 {float(_tp):,.2f}</div>'
                    if pd.notna(_ae):
                        _extra += f'<div style="font-size:11px;opacity:.75;">AI 建議進場價 {float(_ae):,.2f}</div>'
                    cards.append(
                        f'<div class="sig-card {"long" if is_long_sig else "short"}">'
                        f'<div><div class="sig-dir">{"🟢 LONG" if is_long_sig else "🔴 SHORT"}</div>'
                        f'<div class="sig-time">{signal_time}</div></div>'
                        f'<div><div class="sig-price">{signal_price:,.2f}</div>{_extra}</div>'
                        f'</div>'
                    )
                st.markdown("".join(cards), unsafe_allow_html=True)

    if is_mobile_client():
        if st.toggle("📊 顯示進階策略績效回測報表", value=False, key=f"{cfg.symbol.lower()}_show_backtest"):
            render_backtest_analytics(cfg, view_df)
    else:
        render_backtest_analytics(cfg, view_df)


def _live_fragment(cfg, tf, trade_panel):
    interval = 30 if is_mobile_client() else 15

    @st.fragment(run_every=interval)
    def _inner():
        _render_live_kline_chart(cfg, tf, trade_panel)

    _inner()


class CoinChart:
    """單一幣種的圖表元件。主程式：COIN_MODULES[sym].render(tf, trade_panel=...)"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.SYMBOL = cfg.symbol
        self.PAIR = cfg.pair

    def render(self, tf, trade_panel=None):
        _live_fragment(self.cfg, tf, trade_panel)
