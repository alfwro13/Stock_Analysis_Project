import plotly.graph_objects as go
from datetime import timezone
from html import escape
from plotly.subplots import make_subplots
from typing import Optional
import pandas as pd
import ta
import textwrap
from helpers.fundamentals_helpers import earnings_surprise
from quant.quant_signals import get_candlestick_patterns
from visuals.macro import apply_sentiment_chart_layout
import time_engine

EXCHANGE_DELAYS = {
    'GBp': 15, 'GBP': 15,  # LSE — Yahoo Finance free-tier delay
    'EUR': 15,              # Euronext and other European exchanges
}


def intraday_market_tz(ticker: str, currency: str) -> str:
    return time_engine.get_user_tz().key


def create_intraday_chart(df, ticker, s1=None, s2=None, live_pattern_name=None, live_pattern_tooltip=None, live_pattern_score=None, include_plotlyjs=False, market_tz=None, data_delay_minutes=0):
    # market_tz: parquet stores naive UTC; if provided the index is converted before plotting. data_delay_minutes > 0 adds amber warning.
    if market_tz and not df.empty:
        df = df.copy()
        df.index = df.index.tz_localize(timezone.utc).tz_convert(market_tz).tz_localize(None)

    last_date = df.index[-1].date().strftime('%d-%b-%Y') if not df.empty else 'Today'

    fig = go.Figure(data=[go.Candlestick(
        x=df.index, open=df['Open'], high=df['High'], low=df['Low'], close=df['Close'], name="Intraday"
    )])

    if s1 is not None:
        fig.add_hline(y=s1, line_dash="dash", line_color="#00ffcc", annotation_text="S1 Support", annotation_position="top left", annotation_font_color="#00ffcc")
    if s2 is not None:
        fig.add_hline(y=s2, line_dash="dash", line_color="#00ffcc", annotation_text="S2 Support", annotation_position="top left", annotation_font_color="#00ffcc")

    title_text = f"{last_date} Pulse (5-Minute Intervals) - {ticker}"
    if data_delay_minutes > 0:
        title_text += f"<br><span style='color:#ffaa00; font-size: 12px;'>⚠ Data may be delayed up to {data_delay_minutes} min (exchange policy)</span>"
    if live_pattern_name:
        title_text += f"<br><span style='color:#ffaa00; font-size: 13px;'><i>Live Formation: {live_pattern_name} (Hover over chart marker for details)</i></span>"

    if live_pattern_name and live_pattern_tooltip and not df.empty:
        last_row = df.iloc[-1]
        score = live_pattern_score if live_pattern_score is not None else 0

        wrapped_tooltip = "<br>".join(textwrap.wrap(live_pattern_tooltip, width=45))

        if score > 0:
            fig.add_annotation(x=last_row.name, y=last_row['Low'], yshift=-15, text="▲", hovertext=f"<b>{live_pattern_name}</b><br>{wrapped_tooltip}", showarrow=False, font=dict(color="#00ff00", size=18))
        elif score < 0:
            fig.add_annotation(x=last_row.name, y=last_row['High'], yshift=15, text="▼", hovertext=f"<b>{live_pattern_name}</b><br>{wrapped_tooltip}", showarrow=False, font=dict(color="#ff4d4d", size=18))
        else:
            fig.add_annotation(x=last_row.name, y=last_row['Low'], yshift=-15, text="◆", hovertext=f"<b>{live_pattern_name}</b><br>{wrapped_tooltip}", showarrow=False, font=dict(color="#ffaa00", size=16))

    fig.update_layout(
        template="plotly_dark",
        height=400,
        margin=dict(l=20, r=20, t=60, b=20),
        xaxis_rangeslider_visible=False,
        title=dict(text=title_text, x=0.5, xanchor='center'),
        showlegend=False,
        hovermode="x unified",
        hoverlabel=dict(align="left")
    )
    fig.update_yaxes(automargin=True)

    clean_config = {
        'responsive': True,
        'displaylogo': False
    }

    return fig.to_html(full_html=False, include_plotlyjs=include_plotlyjs, config=clean_config)


_CHART_CONFIG = {'responsive': True, 'displaylogo': False}
YIELD_HISTORY_YEARS = 2


def create_yield_history_chart(close: pd.Series, ticker: str) -> str:
    # Averages run on the full history first so the 200-day line is valid across the displayed window.
    averages = {window: close.rolling(window=window).mean() for window in (21, 50, 200)}
    shown = close.index >= close.index[-1] - pd.DateOffset(years=YIELD_HISTORY_YEARS)
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=close.index[shown], y=close[shown], line=dict(color='#4da6ff', width=2), name="Yield"))
    for window, color in ((21, '#00ffcc'), (50, 'yellow'), (200, 'white')):
        fig.add_trace(go.Scatter(x=close.index[shown], y=averages[window][shown], line=dict(color=color, width=1.5), name=f"{window}D MA"))
    apply_sentiment_chart_layout(fig, f"{ticker} Yield - {YIELD_HISTORY_YEARS}-Year Daily History")
    fig.update_yaxes(ticksuffix="%")
    return fig.to_html(full_html=False, include_plotlyjs=False, config=_CHART_CONFIG)


def create_reading_line_chart(points: list, title: str, market_tz: str) -> str:
    """points is [[unix_ts, value], ...] oldest first; timestamps are UTC and shown in market_tz."""
    stamps = pd.to_datetime([p[0] for p in points], unit='s', utc=True).tz_convert(market_tz).tz_localize(None)
    fig = go.Figure(go.Scatter(x=stamps, y=[p[1] for p in points], mode='lines+markers', line=dict(color='#4da6ff', width=2), name="Reading"))
    apply_sentiment_chart_layout(fig, title)
    fig.update_layout(showlegend=False)
    fig.update_yaxes(ticksuffix="%")
    return fig.to_html(full_html=False, include_plotlyjs=False, config=_CHART_CONFIG)


def create_macro_chart(df, df_baseline, ticker):
    # Compute long-window indicators on the full history before truncating so
    # MA_200 (needs 200 rows) and OBV (cumulative, benefits from full context)
    # always have valid values in the 126-day display window.
    df['MA_200'] = df['Close'].rolling(window=200).mean()
    df['OBV'] = ta.volume.OnBalanceVolumeIndicator(close=df['Close'], volume=df['Volume']).on_balance_volume()

    df = df.tail(126).copy()

    df['MA_21'] = df['Close'].rolling(window=21).mean()
    df['MA_50'] = df['Close'].rolling(window=50).mean()

    indicator_bb = ta.volatility.BollingerBands(close=df["Close"], window=20, window_dev=2)
    df['BB_High'] = indicator_bb.bollinger_hband()
    df['BB_Low'] = indicator_bb.bollinger_lband()

    if df_baseline is not None:
        baseline_aligned = df_baseline['Close'].reindex(df.index, method='ffill')
        df['RS_Line'] = df['Close'] / baseline_aligned
        normalization_factor = df['Close'].iloc[0] / df['RS_Line'].iloc[0]
        df['RS_Normalized'] = df['RS_Line'] * normalization_factor

    df['RSI'] = ta.momentum.RSIIndicator(close=df['Close'], window=14).rsi()

    macd = ta.trend.MACD(close=df['Close'])
    df['MACD_Line'] = macd.macd()
    df['MACD_Signal'] = macd.macd_signal()
    df['MACD_Hist'] = macd.macd_diff()

    fig = make_subplots(
        rows=5, cols=1, shared_xaxes=True,
        row_heights=[0.4, 0.15, 0.15, 0.15, 0.15],
        vertical_spacing=0.03,
        subplot_titles=(f"{ticker} Macro Trend", "Volume", "RSI (14)", "MACD (Trend Reversals)", "On-Balance Volume")
    )

    fig.add_trace(go.Candlestick(x=df.index, open=df['Open'], high=df['High'], low=df['Low'], close=df['Close'], name="Price"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df['MA_21'], line=dict(color='#00ffcc', width=1.5), name="21D MA"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df['MA_50'], line=dict(color='yellow', width=1.5), name="50D MA"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df['MA_200'], line=dict(color='white', width=2), name="200D MA"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df['BB_High'], line=dict(color='gray', dash='dash'), name="BB Upper"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df['BB_Low'], line=dict(color='gray', dash='dash'), name="BB Lower"), row=1, col=1)

    if df_baseline is not None:
        fig.add_trace(go.Scatter(x=df.index, y=df['RS_Normalized'], line=dict(color='cyan', width=2), name="RS vs Benchmark"), row=1, col=1)

    if len(df) >= 16:
        last_14_days = df.tail(16)
        for i in range(2, len(last_14_days)):
            prev2_row = last_14_days.iloc[i-2]
            prev1_row = last_14_days.iloc[i-1]
            curr_row = last_14_days.iloc[i]

            patterns = get_candlestick_patterns(prev2_row, prev1_row, curr_row)
            for p in patterns:
                wrapped_tooltip = "<br>".join(textwrap.wrap(p['tooltip'], width=45))
                if p["score"] > 0:
                    fig.add_annotation(row=1, col=1, x=curr_row.name, y=curr_row['Low'], yshift=-15, text="▲", hovertext=f"<b>{p['name']}</b><br>{wrapped_tooltip}", showarrow=False, font=dict(color="#00ff00", size=14))
                elif p["score"] < 0:
                    fig.add_annotation(row=1, col=1, x=curr_row.name, y=curr_row['High'], yshift=15, text="▼", hovertext=f"<b>{p['name']}</b><br>{wrapped_tooltip}", showarrow=False, font=dict(color="#ff4d4d", size=14))
                else:
                    fig.add_annotation(row=1, col=1, x=curr_row.name, y=curr_row['Low'], yshift=-15, text="◆", hovertext=f"<b>{p['name']}</b><br>{wrapped_tooltip}", showarrow=False, font=dict(color="#ffaa00", size=12))

    colors = ['green' if row['Close'] >= row['Open'] else 'red' for _, row in df.iterrows()]
    fig.add_trace(go.Bar(x=df.index, y=df['Volume'], marker_color=colors, name="Volume"), row=2, col=1)

    fig.add_trace(go.Scatter(x=df.index, y=df['RSI'], line=dict(color='purple', width=2), name="RSI"), row=3, col=1)
    fig.add_hline(y=70, line_dash="dot", line_color="red", row=3, col=1)
    fig.add_hline(y=30, line_dash="dot", line_color="green", row=3, col=1)
    fig.add_annotation(row=3, col=1, x=df.index[0], y=70, text="Overbought (70)", showarrow=False, font=dict(color="red", size=10), xanchor="left", yshift=8)
    fig.add_annotation(row=3, col=1, x=df.index[0], y=30, text="Oversold (30)", showarrow=False, font=dict(color="green", size=10), xanchor="left", yshift=-8)

    fig.add_trace(go.Scatter(x=df.index, y=df['MACD_Line'], line=dict(color='blue', width=1.5), name="MACD"), row=4, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df['MACD_Signal'], line=dict(color='orange', width=1.5), name="Signal"), row=4, col=1)
    macd_colors = ['green' if val >= 0 else 'red' for val in df['MACD_Hist']]
    fig.add_trace(go.Bar(x=df.index, y=df['MACD_Hist'], marker_color=macd_colors, name="Histogram"), row=4, col=1)

    fig.add_trace(go.Scatter(x=df.index, y=df['OBV'], line=dict(color='lightblue', width=2), name="OBV"), row=5, col=1)

    fig.update_layout(
        template="plotly_dark",
        height=1200,
        margin=dict(l=20, r=20, t=80, b=100),
        xaxis_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="top", y=-0.06, xanchor="center", x=0.5),
        hovermode="x unified",
        hoverlabel=dict(align="left")
    )
    fig.update_yaxes(automargin=True)

    clean_config = {
        'responsive': True,
        'displaylogo': False
    }

    return fig.to_html(full_html=False, include_plotlyjs=False, config=clean_config)


def create_anomaly_score_chart(df: pd.DataFrame, ticker: str, min_percentile: float) -> str:
    # df must have ['anomaly_score', 'close_price'] with DatetimeIndex; uses one continuous line with per-point marker colours so the series is never visually split.
    fig = make_subplots(
        rows=2, cols=1,
        shared_xaxes=True,
        row_heights=[0.6, 0.4],
        vertical_spacing=0.06,
        subplot_titles=(f"{ticker} — Anomaly Score (90d)", "Close Price"),
    )

    fig.add_hrect(
        y0=min_percentile * 100, y1=101,
        fillcolor="#ff4d4d", opacity=0.08,
        line_width=0,
        row=1, col=1,
    )

    marker_colors = [
        '#ff4d4d' if s >= min_percentile else '#00ffcc'
        for s in df['anomaly_score']
    ]
    fig.add_trace(
        go.Scatter(
            x=df.index,
            y=df['anomaly_score'] * 100,
            hovertemplate='More unusual than %{y:.0f}% of earlier days<extra></extra>',
            mode='lines+markers',
            name='Anomaly Score',
            line=dict(color='#888888', width=1.5),
            marker=dict(color=marker_colors, size=5),
        ),
        row=1, col=1,
    )

    fig.add_hline(
        y=min_percentile * 100,
        line_dash="dot",
        line_color="#ffaa00",
        annotation_text=f"Alert level ({min_percentile * 100:g}%)",
        annotation_position="top right",
        annotation_font_color="#ffaa00",
        row=1, col=1,
    )

    fig.add_trace(
        go.Scatter(
            x=df.index, y=df['close_price'],
            mode='lines',
            name='Close',
            line=dict(color='white', width=1.5),
            showlegend=False,
        ),
        row=2, col=1,
    )

    fig.update_layout(
        template="plotly_dark",
        height=500,
        margin=dict(l=20, r=20, t=60, b=60),
        hovermode="x unified",
        hoverlabel=dict(align="left"),
        legend=dict(orientation="h", yanchor="top", y=-0.1, xanchor="center", x=0.5),
    )
    fig.update_yaxes(title_text="Less unusual days (%)", range=[0, 101], automargin=True, row=1, col=1)
    fig.update_yaxes(title_text="Close Price", automargin=True, row=2, col=1)
    fig.update_xaxes(rangeslider_visible=False)

    return fig.to_html(full_html=False, include_plotlyjs=False, config={'responsive': True, 'displaylogo': False})


def create_reverse_dcf_chart(implied: float, terminal: float, long_term: Optional[tuple], recent: Optional[tuple]) -> str:
    # Inputs are fractions (0.07 = 7%), long_term and recent (label, fraction); one marker per expectation on a shared growth axis.
    points = [("Terminal growth", terminal, "#4da6ff", "diamond")]
    if long_term is not None:
        points.append((*long_term, "#b388ff", "triangle-up"))
    if recent is not None:
        points.append((*recent, "#ffaa00", "square"))
    points.append(("Market-implied growth", implied, "#00ffcc", "circle"))

    fig = go.Figure()
    values = [p[1] * 100 for p in points]
    fig.add_trace(go.Scatter(
        x=[min(values), max(values)], y=[0, 0], mode="lines",
        line=dict(color="#555555", width=6), hoverinfo="skip", showlegend=False,
    ))
    # Value order, so the labels of neighbours on the axis alternate above and below.
    for index, (name, value, color, symbol) in enumerate(sorted(points, key=lambda p: p[1])):
        fig.add_trace(go.Scatter(
            x=[value * 100], y=[0], mode="markers+text", name=name,
            marker=dict(color=color, size=22, symbol=symbol, line=dict(color="white", width=1)),
            text=[f"{value * 100:.1f}%"], textposition="top center" if index % 2 == 0 else "bottom center",
            hovertemplate=f"{name}: %{{x:.1f}}%<extra></extra>",
        ))
    pad = max((max(values) - min(values)) * 0.15, 2.0)
    fig.update_layout(
        template="plotly_dark",
        title=dict(text="Expectations vs Reality (annual growth)", x=0.5, xanchor="center"),
        height=400,
        margin=dict(l=20, r=20, t=60, b=80),
        legend=dict(orientation="h", yanchor="top", y=-0.15, xanchor="center", x=0.5),
    )
    fig.update_xaxes(title_text="Annual growth (%)", range=[min(values) - pad, max(values) + pad], ticksuffix="%", zeroline=True)
    fig.update_yaxes(visible=False, range=[-1, 1], automargin=True)
    return fig.to_html(full_html=False, include_plotlyjs=False, config={'responsive': True, 'displaylogo': False})


_ACTUAL_BEAT, _ACTUAL_MISS, _ESTIMATE = "#00cc66", "#ff4d4d", "#aaaaaa"


def create_eps_estimates_chart(points: list, currency: Optional[str]) -> str:
    # points oldest first: {label, detail (hover lines), estimate, actual}; label and detail may hold a source's own text.
    labels = [escape(p["label"]) for p in points]
    unit = f" {escape(currency)}" if currency else ""

    def hover(point):
        lines = [f"<b>{escape(point['label'])}</b>", *(escape(line) for line in point["detail"])]
        for name, value in (("EPS estimate", point["estimate"]), ("EPS actual", point["actual"])):
            if value is not None:
                lines.append(f"{name}: {value:,.2f}{unit}")
        surprise = earnings_surprise(point["actual"], point["estimate"])
        if surprise is not None:
            lines.append(f"Surprise: {surprise * 100:+.1f}%")
        return "<br>".join(lines)

    def missed(point):
        return point["estimate"] is not None and point["actual"] < point["estimate"]

    reported = [i for i, p in enumerate(points) if p["actual"] is not None]
    series = (
        ("Estimate", [i for i, p in enumerate(points) if p["estimate"] is not None], "estimate", dict(symbol="circle-open", size=20, color=_ESTIMATE, line=dict(width=2))),
        ("Actual", [i for i in reported if not missed(points[i])], "actual", dict(symbol="circle", size=18, color=_ACTUAL_BEAT)),
        ("Actual, below estimate", [i for i in reported if missed(points[i])], "actual", dict(symbol="x", size=16, color=_ACTUAL_MISS)),
    )
    fig = go.Figure()
    for name, rows, key, marker in series:
        if rows:
            fig.add_trace(go.Scatter(x=rows, y=[points[i][key] for i in rows], mode="markers", name=name, marker=marker,
                                     hovertext=[hover(points[i]) for i in rows], hoverinfo="text"))
    fig.update_layout(
        template="plotly_dark",
        title=dict(text="EPS estimates", x=0.5, xanchor="center"),
        height=400,
        margin=dict(l=20, r=20, t=60, b=80),
        hoverlabel=dict(align="left"),
        legend=dict(orientation="h", yanchor="top", y=-0.15, xanchor="center", x=0.5, itemsizing="trace"),
    )
    # Positions, not labels, on the axis: two reports of a half-yearly source can share a label.
    fig.update_xaxes(tickmode="array", tickvals=list(range(len(points))), ticktext=labels, range=[-0.5, len(points) - 0.5], showgrid=False, zeroline=False)
    fig.update_yaxes(title_text=f"EPS{f' ({unit.strip()})' if unit else ''}", tickformat=",.2f", automargin=True, zeroline=False)
    return fig.to_html(full_html=False, include_plotlyjs=False, config={'responsive': True, 'displaylogo': False})


def create_analyst_ratings_chart(counts: dict) -> str:
    # counts: {strong_buy, buy, hold, sell, strong_sell}, at least one above zero.
    total = sum(counts.values())
    groups = [
        ("Favourable", _ACTUAL_BEAT, (("Strong buy", "strong_buy"), ("Buy", "buy"))),
        ("Neutral", "#ffaa00", (("Hold", "hold"),)),
        ("Unfavourable", _ACTUAL_MISS, (("Sell", "sell"), ("Strong sell", "strong_sell"))),
    ]
    fig = go.Figure()
    for position, (name, color, parts) in enumerate(groups):
        share = sum(counts[key] for _, key in parts) / total * 100
        text = f"<b>{name}</b><br>" + "<br>".join(f"{label}: {counts[key]}" for label, key in parts)
        fig.add_trace(go.Bar(x=[100], y=[position], orientation="h", width=0.3, marker=dict(color=color, opacity=0.18, line_width=0), hovertext=text, hoverinfo="text"))
        fig.add_trace(go.Bar(x=[share], y=[position], orientation="h", width=0.3, marker=dict(color=color, line_width=0), hovertext=text, hoverinfo="text"))
        fig.add_annotation(x=104, y=position, text=f"{share:.0f}% {name}", showarrow=False, xanchor="left", font=dict(size=15))
    fig.update_layout(
        template="plotly_dark",
        title=dict(text="Analyst ratings", x=0.5, xanchor="center"),
        height=300,
        margin=dict(l=20, r=20, t=60, b=60),
        barmode="overlay",
        showlegend=False,
    )
    fig.update_xaxes(visible=False, range=[0, 160], fixedrange=True)
    fig.update_yaxes(visible=False, range=[2.5, -0.5], fixedrange=True, automargin=True)
    return fig.to_html(full_html=False, include_plotlyjs=False, config={'responsive': True, 'displaylogo': False})


def _target_row(price: float, high: float, median: float, low: float) -> float:
    # Row of the price among the evenly spaced targets (high 2, median 1, low 0): a true price scale would print close targets over each other.
    if price >= high:
        return 2.0 if price == high else 2.5
    if price <= low:
        return 0.0 if price == low else -0.5
    return 1 + (price - median) / (high - median) if price >= median else (price - low) / (median - low)


def create_price_targets_chart(price: float, high: float, median: float, low: float, money) -> str:
    # money formats a price in the listing's quote currency.
    start = _target_row(price, high, median, low)
    fig = go.Figure()
    for row, name, target in ((2, "Highest", high), (1, "Median", median), (0, "Lowest", low)):
        change = (target / price - 1) * 100
        color = _ACTUAL_BEAT if change >= 0 else _ACTUAL_MISS
        text = f"{name} target: {money(target)} ({change:+.1f}%)"
        fig.add_trace(go.Scatter(x=[0, 1], y=[start, row], mode="lines", line=dict(color=_ESTIMATE, width=2, dash="dash"), hoverinfo="skip"))
        fig.add_trace(go.Scatter(x=[1], y=[row], mode="markers", marker=dict(color=_ESTIMATE, size=10), hovertext=[text], hoverinfo="text"))
        fig.add_annotation(x=1.04, y=row, showarrow=False, xanchor="left", align="left", font=dict(size=14),
                           text=f"{name}<br><b>{money(target)}</b><br><span style='color:{color}'>{change:+.1f}%</span>")
    fig.add_trace(go.Scatter(x=[0], y=[start], mode="markers", marker=dict(color="#b388ff", size=12), hovertext=[f"Current price: {money(price)}"], hoverinfo="text"))
    fig.add_annotation(x=0, y=start, showarrow=False, xanchor="left", yshift=20, text=f"<b>{money(price)}</b>", font=dict(size=16, color="#b388ff"))
    fig.update_layout(
        template="plotly_dark",
        title=dict(text="Analyst price targets", x=0.5, xanchor="center"),
        height=400,
        margin=dict(l=20, r=20, t=60, b=60),
        showlegend=False,
    )
    fig.update_xaxes(visible=False, range=[-0.05, 1.5], fixedrange=True)
    fig.update_yaxes(visible=False, range=[-0.8, 2.9], fixedrange=True, automargin=True)
    return fig.to_html(full_html=False, include_plotlyjs=False, config={'responsive': True, 'displaylogo': False})


def create_anomaly_feature_radar(features: dict, ticker: str) -> Optional[str]:
    # features: any of volume_ratio, rsi_14, daily_return_pct, sma50_dist_pct, hist_vol_20, normalised to [0, 1] against typical market bounds; None when too few are known to draw an area.
    AXES = [
        ('Volume Ratio',   'volume_ratio',     0.0,   3.0),
        ('RSI (14)',       'rsi_14',           0.0, 100.0),
        ('Daily Return %', 'daily_return_pct', -10.0, 10.0),
        ('SMA50 Dist %',   'sma50_dist_pct',  -20.0, 20.0),
        ('Hist Vol 20d',   'hist_vol_20',       0.0,   0.8),
    ]
    known = [axis for axis in AXES if features.get(axis[1]) is not None]
    if len(known) < 3:
        return None

    labels, norm_vals, hover = [], [], []
    for label, key, lo, hi in known:
        raw = float(features[key])
        labels.append(label)
        norm_vals.append(round(max(0.0, min(1.0, (raw - lo) / (hi - lo))), 3))
        hover.append(f"{label}: {raw:.3f}")

    labels += [labels[0]]
    norm_vals += [norm_vals[0]]
    hover += [hover[0]]

    fig = go.Figure(go.Scatterpolar(
        r=norm_vals,
        theta=labels,
        fill='toself',
        fillcolor='rgba(0, 255, 204, 0.12)',
        line=dict(color='#00ffcc', width=2),
        text=hover,
        hovertemplate='%{text}<extra></extra>',
    ))
    fig.update_layout(
        template='plotly_dark',
        polar=dict(
            radialaxis=dict(
                visible=True, range=[0, 1],
                tickvals=[0.25, 0.5, 0.75, 1.0],
                tickfont=dict(size=9),
            ),
            angularaxis=dict(tickfont=dict(size=11)),
        ),
        height=300,
        margin=dict(l=100, r=80, t=50, b=20),
        title=dict(text=f"{ticker} — Feature Snapshot", font=dict(size=13, color='#ccc'), x=0.5),
        showlegend=False,
    )
    return fig.to_html(
        full_html=False, include_plotlyjs=False,
        config={'responsive': True, 'displaylogo': False},
    )


def create_pension_unit_price_chart(df: pd.DataFrame) -> str:
    # df indexed by price_date (DatetimeIndex) with a 'price' column from account_price_history.
    fig = go.Figure()
    if not df.empty and 'price' in df.columns:
        fig.add_trace(go.Scatter(x=df.index, y=df['price'], name="Unit Price", line=dict(color="#00ffcc", width=2), connectgaps=True))

    fig.update_layout(
        title=dict(text="Pension Unit Price Over Time", x=0.5, xanchor='center'),
        template="plotly_dark", height=350,
        margin=dict(l=20, r=20, t=50, b=60), hovermode="x unified",
        legend=dict(orientation="h", yanchor="top", y=-0.15, xanchor="center", x=0.5),
    )
    fig.update_yaxes(title_text="Unit Price", showgrid=True, gridcolor="#333333", automargin=True)
    return fig.to_html(full_html=False, include_plotlyjs=False, config={'responsive': True, 'displaylogo': False})


def create_house_value_chart(df: pd.DataFrame) -> str:
    # df indexed by price_date (DatetimeIndex) with a 'price' column from account_price_history —
    # the raw scraped/imported/purchase points are the House's value directly (no units/shares).
    fig = go.Figure()
    if not df.empty and 'price' in df.columns:
        fig.add_trace(go.Scatter(x=df.index, y=df['price'], name="House Value", line=dict(color="#00ffcc", width=2), connectgaps=True))

    fig.update_layout(
        title=dict(text="House Value Over Time", x=0.5, xanchor='center'),
        template="plotly_dark", height=350,
        margin=dict(l=20, r=20, t=50, b=20), hovermode="x unified",
        showlegend=False,
    )
    fig.update_yaxes(title_text="Value", showgrid=True, gridcolor="#333333", rangemode="normal", autorange=True, automargin=True)
    return fig.to_html(full_html=False, include_plotlyjs=False, config={'responsive': True, 'displaylogo': False})


_BENCHMARK_LINE_COLORS = ("#ffaa00", "#ff66cc", "#66aaff", "#cc99ff", "#99ff66")


def create_pension_value_chart(df: pd.DataFrame, benchmark_series: Optional[dict] = None) -> str:
    # df indexed by snapshot_date (DatetimeIndex) with a 'total_value' column from account_value_history.
    # Cash/Net Contributions are omitted (always ~0 for Pension, no cash sub-ledger) so the y-axis
    # autoranges to the actual value range instead of being dragged down to include a flat 0 line.
    fig = go.Figure()
    if not df.empty and 'total_value' in df.columns:
        fig.add_trace(go.Scatter(x=df.index, y=df['total_value'], name="Pension Value", line=dict(color="#00ffcc", width=2), connectgaps=True))

    has_benchmarks = bool(benchmark_series)
    for i, (label, series) in enumerate(sorted((benchmark_series or {}).items())):
        color = _BENCHMARK_LINE_COLORS[i % len(_BENCHMARK_LINE_COLORS)]
        fig.add_trace(go.Scatter(x=series.index, y=series.values, name=label, line=dict(color=color, width=1.5, dash="dot"), connectgaps=True))

    fig.update_layout(
        title=dict(text="Pension Value Over Time", x=0.5, xanchor='center'),
        template="plotly_dark", height=350,
        margin=dict(l=20, r=20, t=50, b=60 if has_benchmarks else 20), hovermode="x unified",
        showlegend=has_benchmarks,
        legend=dict(orientation="h", yanchor="top", y=-0.15, xanchor="center", x=0.5),
    )
    fig.update_yaxes(title_text="Value", showgrid=True, gridcolor="#333333", rangemode="normal", autorange=True, automargin=True)
    return fig.to_html(full_html=False, include_plotlyjs=False, config={'responsive': True, 'displaylogo': False})
