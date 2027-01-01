"""Pure, side-effect-free TA functions; callers must flatten yfinance MultiIndex columns before passing Series in."""
from __future__ import annotations

from datetime import timedelta
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import ta

from constants import DATA_SOURCE_BAR_SETTLE_MINUTES, DEAD_QUOTE_LOOKBACK_BARS, DEAD_QUOTE_MIN_BARS, WEEK52_MIN_BARS
from data_sources import outage
from time_engine import first_missing_session

RSI_WINDOW: int = 14
MACD_FAST: int = 12
MACD_SLOW: int = 26
MACD_SIGNAL_WINDOW: int = 9
ATR_WINDOW: int = 14
VOL_SMA_WINDOW: int = 20
VOLUME_SURGE_MULTIPLIER: float = 1.5


def dead_quote_start(df: pd.DataFrame) -> Optional[int]:
    """Position of the first bar of a dead quote (DEAD_QUOTE_MIN_BARS or more zero-volume bars at one close) that ended within the newest DEAD_QUOTE_LOOKBACK_BARS bars, else None. Any price after it, real or rebuilt by yfinance's repair, reads as a run of pure gains or losses, so such a history is not scored."""
    if "Volume" not in df.columns or len(df) < DEAD_QUOTE_MIN_BARS:
        return None
    close = df["Close"].to_numpy(float)
    untraded = df["Volume"].to_numpy(float) == 0
    same = np.concatenate(([False], untraded[1:] & untraded[:-1] & np.isclose(close[1:], close[:-1], rtol=1e-9, atol=0.0)))
    starts = np.flatnonzero(~same)
    ends = np.append(starts[1:], len(df))
    recent = ends >= len(df) - DEAD_QUOTE_LOOKBACK_BARS
    dead = np.flatnonzero(recent & (ends - starts >= DEAD_QUOTE_MIN_BARS))
    return int(starts[dead[-1]]) if dead.size else None


def compute_rsi(close: pd.Series, window: int = RSI_WINDOW) -> pd.Series:
    """RSI via the ta library (Wilder/RMA smoothing), default window 14."""
    return ta.momentum.RSIIndicator(close=close, window=window).rsi()


def compute_macd(
    close: pd.Series,
    fast: int = MACD_FAST,
    slow: int = MACD_SLOW,
    signal: int = MACD_SIGNAL_WINDOW,
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """Returns (macd_line, signal_line, histogram) using ta defaults 12/26/9."""
    ind = ta.trend.MACD(
        close=close,
        window_fast=fast,
        window_slow=slow,
        window_sign=signal,
    )
    return ind.macd(), ind.macd_signal(), ind.macd_diff()


def compute_smas(close: pd.Series, windows: List[int]) -> Dict[int, pd.Series]:
    """SMA for each requested window via the ta library. Returns {window: Series}."""
    return {
        w: ta.trend.SMAIndicator(close=close, window=w).sma_indicator()
        for w in windows
    }


def compute_atr(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    window: int = ATR_WINDOW,
) -> pd.Series:
    """Average True Range (Wilder smoothing) via the ta library, default window 14."""
    return ta.volatility.AverageTrueRange(
        high=high, low=low, close=close, window=window
    ).average_true_range()


def compute_volume_sma(volume: pd.Series, window: int = VOL_SMA_WINDOW) -> pd.Series:
    """Simple 20-period rolling mean of volume (raw pandas — canonical Option A)."""
    return volume.rolling(window=window).mean()


def compute_volume_surge(
    volume: pd.Series,
    vol_sma: pd.Series,
    multiplier: float = VOLUME_SURGE_MULTIPLIER,
) -> pd.Series:
    """Returns int Series: 1 where volume exceeds vol_sma * multiplier, else 0."""
    return (volume > vol_sma * multiplier).astype(int)


def compute_bullish_cross(macd: pd.Series, signal: pd.Series) -> pd.Series:
    """Returns int Series: 1 on bars where MACD crosses above its signal line, else 0."""
    return (
        (macd > signal) & (macd.shift(1) <= signal.shift(1))
    ).astype(int)


def compute_volume_profile(
    df: pd.DataFrame,
    bins: int = 50,
    window: int = 180,
) -> Dict[str, object]:
    """Volume-at-Price distribution over the last `window` bars; returns {poc, val, vah, hvns, lvns, entry_zone, exit_zone}; entry_zone = highest support below price, exit_zone = lowest resistance above; all None when data is insufficient."""
    _empty: Dict[str, object] = {
        "poc": None, "val": None, "vah": None,
        "hvns": [], "lvns": [], "entry_zone": None, "exit_zone": None,
    }

    subset = df.tail(window)
    if len(subset) < 20:
        return _empty

    vol = subset["Volume"].fillna(0).values
    if vol.sum() == 0:
        return _empty

    lo = float(subset["Low"].min())
    hi = float(subset["High"].max())
    if hi <= lo:
        return _empty

    edges = np.linspace(lo, hi, bins + 1)
    centres = (edges[:-1] + edges[1:]) / 2.0

    indices = np.searchsorted(edges[1:], subset["Close"].values, side="left")
    indices = np.clip(indices, 0, bins - 1)

    bucket_vol = np.zeros(bins)
    for idx, v in zip(indices, vol):
        bucket_vol[idx] += v

    poc_idx = int(np.argmax(bucket_vol))
    poc = float(centres[poc_idx])

    # Value Area covers 70% of total volume, expanding outward from POC
    total_vol = bucket_vol.sum()
    target = 0.70 * total_vol
    lo_idx = hi_idx = poc_idx
    accumulated = bucket_vol[poc_idx]

    while accumulated < target and (lo_idx > 0 or hi_idx < bins - 1):
        can_lo = lo_idx > 0
        can_hi = hi_idx < bins - 1
        if can_lo and can_hi:
            if bucket_vol[lo_idx - 1] >= bucket_vol[hi_idx + 1]:
                lo_idx -= 1
                accumulated += bucket_vol[lo_idx]
            else:
                hi_idx += 1
                accumulated += bucket_vol[hi_idx]
        elif can_lo:
            lo_idx -= 1
            accumulated += bucket_vol[lo_idx]
        else:
            hi_idx += 1
            accumulated += bucket_vol[hi_idx]

    val = float(edges[lo_idx])
    vah = float(edges[hi_idx + 1])

    nonzero = bucket_vol[bucket_vol > 0]
    threshold = 1.5 * float(np.median(nonzero)) if len(nonzero) else 0.0

    hvns: List[float] = []
    lvns: List[float] = []
    for i in range(bins):
        left = bucket_vol[i - 1] if i > 0 else 0.0
        right = bucket_vol[i + 1] if i < bins - 1 else 0.0
        if bucket_vol[i] > left and bucket_vol[i] > right and bucket_vol[i] > threshold:
            hvns.append(float(centres[i]))
        elif bucket_vol[i] < left and bucket_vol[i] < right and bucket_vol[i] < threshold:
            lvns.append(float(centres[i]))

    current = float(subset["Close"].iloc[-1])

    below = [p for p in hvns + [val] if p < current]
    entry_zone: Optional[float] = float(max(below)) if below else None

    above = [p for p in hvns + [vah] if p > current]
    exit_zone: Optional[float] = float(min(above)) if above else None

    return {
        "poc": poc, "val": val, "vah": vah,
        "hvns": hvns, "lvns": lvns,
        "entry_zone": entry_zone, "exit_zone": exit_zone,
    }


def compute_true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """Wilder's True Range (gap-inclusive), unsmoothed: max(H-L, |H-PrevClose|, |L-PrevClose|).
    Used where the raw per-bar range is needed rather than compute_atr's smoothed average."""
    prev_close = close.shift(1)
    ranges = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1)
    return ranges.max(axis=1)


def compute_bollinger_bands(
    close: pd.Series,
    window: int = 20,
    num_std: float = 2.0,
) -> Dict[str, pd.Series]:
    """Bollinger Bands via the ta library: window-day SMA centre with +/- num_std standard
    deviation bands. Returns {upper, mid, lower} as full Series."""
    bb = ta.volatility.BollingerBands(close=close, window=window, window_dev=num_std)
    return {"upper": bb.bollinger_hband(), "mid": bb.bollinger_mavg(), "lower": bb.bollinger_lband()}


def compute_keltner_channel_series(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    ema_period: int = 20,
    atr_window: int = 20,
    multiplier: float = 1.5,
) -> Dict[str, pd.Series]:
    """Keltner Channel as full Series (non-original/EMA+ATR version): ema_period-day EMA centre
    with +/- multiplier*ATR(atr_window) bands. Distinct from compute_keltner_channel (last-bar-only,
    fixed EMA(21)/ATR(14)/2-3x convention used for z-score display) — this is the TTM Squeeze
    convention (EMA(20)/ATR(20)/1.5x) and needs the full history, not just the latest bar."""
    kc = ta.volatility.KeltnerChannel(
        high=high, low=low, close=close,
        window=ema_period, window_atr=atr_window,
        original_version=False, multiplier=multiplier,
    )
    return {
        "upper": kc.keltner_channel_hband(),
        "mid": kc.keltner_channel_mband(),
        "lower": kc.keltner_channel_lband(),
    }


def compute_keltner_channel(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    ema_period: int = 21,
) -> Dict[str, Optional[float]]:
    """Last-bar Keltner Channel: EMA(ema_period) centre with ±2/±3 ATR(14) bands; z_score = (Close − EMA)/ATR; all None when ATR is unavailable or zero."""
    if len(close) < ATR_WINDOW + 1:
        return {
            "ema_21": None, "upper_2": None, "upper_3": None,
            "lower_2": None, "lower_3": None, "z_score": None,
        }

    ema = close.ewm(span=ema_period, adjust=False).mean()
    atr = compute_atr(high, low, close)

    last_ema = ema.iloc[-1]
    last_atr = atr.iloc[-1]
    last_close = close.iloc[-1]

    if pd.isna(last_ema) or pd.isna(last_atr) or last_atr == 0:
        return {
            "ema_21": None if pd.isna(last_ema) else float(last_ema),
            "upper_2": None, "upper_3": None,
            "lower_2": None, "lower_3": None,
            "z_score": None,
        }

    e = float(last_ema)
    a = float(last_atr)
    return {
        "ema_21": e,
        "upper_2": e + 2.0 * a,
        "upper_3": e + 3.0 * a,
        "lower_2": e - 2.0 * a,
        "lower_3": e - 3.0 * a,
        "z_score": (float(last_close) - e) / a,
    }


PRICE_JUMP_RATIO = 3.0
PRICE_JUMP_LASTING_RATIO = 2.5
MOMENTUM_LOOKBACK_BARS = 252
# A jump this far back still lies between the two closes of mom_12m_skip1m on the newest bar.
PRICE_JUMP_WINDOW_BARS = MOMENTUM_LOOKBACK_BARS + 1
SPLIT_CERTAIN_RATIO = 20.0


def lasting_price_jumps(close: pd.Series, window: Optional[int] = PRICE_JUMP_WINDOW_BARS) -> List[Tuple[int, float]]:
    """(position, ratio) of each close in the newest `window` bars (None: the whole series) at PRICE_JUMP_RATIO or more times the one before it, where the median of five closes on each side confirms the new level."""
    values = close.to_numpy(float)
    first = 1 if window is None else max(1, len(values) - window + 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratios = values[first:] / values[first - 1:-1]
    found = []
    for i in np.flatnonzero(np.isfinite(ratios) & (ratios >= PRICE_JUMP_RATIO)) + first:
        before = np.median(values[max(0, i - 5):i])
        if before > 0 and np.median(values[i:i + 5]) / before >= PRICE_JUMP_LASTING_RATIO:
            found.append((int(i), float(ratios[i - first])))
    return found


def looks_like_unadjusted_split(df: pd.DataFrame) -> bool:
    """True when a lasting price jump looks like a reverse split whose older bars Yahoo never adjusted: the volume falls with it (a real move of this size draws volume), or it is SPLIT_CERTAIN_RATIO or more. Every momentum value over such a jump is an artefact, so rankings leave the ticker out."""
    volume = df["Volume"].to_numpy(float)
    return any(
        ratio >= SPLIT_CERTAIN_RATIO or np.median(volume[i:i + 20]) < np.median(volume[max(0, i - 20):i])
        for i, ratio in lasting_price_jumps(df["Close"])
    )


QUANT_HISTORY_COLUMNS: Tuple[str, ...] = (
    "rsi_14", "macd", "macd_signal", "macd_hist", "sma_50", "sma_200", "volume_surge", "bullish_cross",
    "mom_1m", "mom_3m", "mom_6m", "mom_12m_skip1m", "atr_pct", "hist_vol_20", "rel_strength_5d", "rel_strength_20d",
)


NEWEST_BAR_COLUMNS: Tuple[str, ...] = (
    "vp_poc", "vp_val", "vp_vah", "vp_entry_zone", "vp_exit_zone", "kc_z_score", "kc_entry_signal", "kc_exit_signal",
)


def compute_newest_bar_levels(df: pd.DataFrame, close_price: float, sma_200: Optional[float], rsi_14: Optional[float]) -> Dict[str, object]:
    """NEWEST_BAR_COLUMNS for the newest bar of a cleaned OHLCV frame: volume profile and Keltner are measured over the history as of that bar, so only its quant_signals row carries them."""
    vp = compute_volume_profile(df)
    kc_z_score = compute_keltner_channel(df["High"], df["Low"], df["Close"])["z_score"]
    return {
        "vp_poc": vp["poc"], "vp_val": vp["val"], "vp_vah": vp["vah"],
        "vp_entry_zone": vp["entry_zone"], "vp_exit_zone": vp["exit_zone"],
        "kc_z_score": kc_z_score,
        "kc_entry_signal": int(
            kc_z_score is not None and -3.0 < kc_z_score < -2.0 and sma_200 is not None and close_price > sma_200
        ),
        "kc_exit_signal": int(kc_z_score is not None and kc_z_score > 3.0 and rsi_14 is not None and rsi_14 > 75),
    }


def compute_quant_indicator_frame(df: pd.DataFrame, spy_df: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """Per-date quant_signals indicator columns (QUANT_HISTORY_COLUMNS plus week52_pct) for a cleaned OHLCV frame; NaN where history is too short. spy_df carries spy_ret_5d/20d."""
    close = df["Close"]
    macd, macd_signal, macd_hist = compute_macd(close)
    smas = compute_smas(close, [50, 200])
    log_returns = np.log(close / close.shift(1))
    close_safe = close.replace(0, np.nan)
    low_52w = close_safe.rolling(252, min_periods=WEEK52_MIN_BARS).min()
    range_52w = (close_safe.rolling(252, min_periods=WEEK52_MIN_BARS).max() - low_52w).replace(0, np.nan)
    if spy_df is not None:
        # ffill: on a New York holiday, or before its close, the last SPY bar is the right one for another market's row.
        rel_strength_5d = close.pct_change(5) - spy_df["spy_ret_5d"].reindex(df.index, method="ffill")
        rel_strength_20d = close.pct_change(20) - spy_df["spy_ret_20d"].reindex(df.index, method="ffill")
        # One late SPY download keeps its stand-in value, since a blank would cost every ticker its ML scores that night; in an outage SPY can be days behind, so those days stay blank.
        missing = first_missing_session("NYSE", spy_df.index[-1].date(), df.index[-1].date(), timedelta(minutes=DATA_SOURCE_BAR_SETTLE_MINUTES)) if len(df) else None
        if missing is not None and outage.current() is not None:
            behind = df.index >= pd.Timestamp(missing)
            rel_strength_5d[behind] = rel_strength_20d[behind] = np.nan
    else:
        rel_strength_5d = rel_strength_20d = np.nan
    return pd.DataFrame({
        "rsi_14": compute_rsi(close),
        "macd": macd, "macd_signal": macd_signal, "macd_hist": macd_hist,
        "sma_50": smas[50], "sma_200": smas[200],
        "volume_surge": compute_volume_surge(df["Volume"], compute_volume_sma(df["Volume"])),
        "bullish_cross": compute_bullish_cross(macd, macd_signal),
        "mom_1m": close.pct_change(21), "mom_3m": close.pct_change(63), "mom_6m": close.pct_change(126),
        "mom_12m_skip1m": close.shift(21) / close.shift(MOMENTUM_LOOKBACK_BARS) - 1,
        "atr_pct": compute_atr(df["High"], df["Low"], close) / close_safe,
        "hist_vol_20": log_returns.rolling(window=20).std() * np.sqrt(252),
        "rel_strength_5d": rel_strength_5d, "rel_strength_20d": rel_strength_20d,
        "week52_pct": (close_safe - low_52w) / range_52w,
    }, index=df.index)


CLOSE_ONLY_INDICATORS: Tuple[str, ...] = (
    "rsi_14", "macd", "macd_signal", "macd_hist", "sma_50", "sma_200",
    "mom_1m", "mom_3m", "mom_6m", "mom_12m_skip1m", "hist_vol_20",
)


def compute_close_only_indicators(close: pd.Series) -> pd.DataFrame:
    """Close-derived subset of compute_quant_indicator_frame for a series with no High/Low/Volume (a yield); the range- and volume-based columns are meaningless there and are not returned."""
    flat = pd.DataFrame({"Close": close, "High": close, "Low": close, "Volume": 0.0})
    return compute_quant_indicator_frame(flat)[list(CLOSE_ONLY_INDICATORS)]
