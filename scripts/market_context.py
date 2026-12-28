"""
Market context for the daily Shazam market report.

Pulls free daily price history from Yahoo Finance (no API key) and computes,
with plain pandas:
  - trend & momentum per index (SMA 20/50/200, RSI, MACD, ADX/DI, ATR, Bollinger %B,
    distance from 52-week high, realized volatility)
  - breadth (sector ETFs above 50/200 DMA, equal-weight vs cap-weight, small vs large caps)
  - risk appetite (discretionary vs staples, high yield vs treasuries, sector leadership)
  - volatility (VIX level / 1-year percentile, VIX term structure)
  - rates & cross-asset (10Y yield, 10Y-3M curve, dollar, gold, long bonds)
  - a deterministic market regime score (-100 .. +100) with its components

Every block is optional: if a symbol cannot be fetched, the block that needs it is
skipped and the rest still works.
"""

import json
import math
import os
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

INDICES = {"SPY": "S&P 500", "QQQ": "Nasdaq 100", "IWM": "Russell 2000", "DIA": "Dow 30"}
SECTORS = {
    "XLK": "Technology",
    "XLF": "Financials",
    "XLE": "Energy",
    "XLV": "Health Care",
    "XLY": "Consumer Discretionary",
    "XLP": "Consumer Staples",
    "XLI": "Industrials",
    "XLU": "Utilities",
    "XLB": "Materials",
    "XLRE": "Real Estate",
    "XLC": "Communication Services",
}
OTHERS = ["RSP", "HYG", "IEF", "TLT", "GLD", "UUP", "^VIX", "^VIX3M", "^TNX", "^IRX"]


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

def fetch_history(symbol, range_="2y", retries=3):
    """Daily OHLCV from Yahoo's chart endpoint. Returns a DataFrame or None."""
    url = YAHOO_CHART_URL.format(symbol=requests.utils.quote(symbol))
    for attempt in range(retries):
        try:
            r = requests.get(
                url,
                params={"range": range_, "interval": "1d"},
                headers=HEADERS,
                timeout=20,
            )
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            result = r.json()["chart"]["result"][0]
            q = result["indicators"]["quote"][0]
            df = pd.DataFrame(
                {
                    "open": q.get("open"),
                    "high": q.get("high"),
                    "low": q.get("low"),
                    "close": q.get("close"),
                    "volume": q.get("volume"),
                },
                index=pd.to_datetime(result["timestamp"], unit="s").normalize(),
            )
            # Yahoo sometimes returns an empty bar for the current session
            df = df.dropna(subset=["close"])
            df = df[~df.index.duplicated(keep="last")]
            return df if len(df) > 30 else None
        except Exception as e:  # noqa: BLE001 - any failure just skips the symbol
            print(f"   ⚠️  {symbol}: fetch failed ({e}), attempt {attempt + 1}/{retries}")
            time.sleep(2 * (attempt + 1))
    return None


def fetch_all():
    symbols = list(INDICES) + list(SECTORS) + OTHERS
    print(f"📥 Fetching {len(symbols)} symbols from Yahoo Finance...")
    data = {}
    for s in symbols:
        df = fetch_history(s)
        if df is not None:
            data[s] = df
        time.sleep(0.3)
    print(f"   Got {len(data)}/{len(symbols)} symbols")
    return data


# --------------------------------------------------------------------------
# Indicators
# --------------------------------------------------------------------------

def _wilder(series, n):
    return series.ewm(alpha=1 / n, adjust=False).mean()


def rsi(close, n=14):
    delta = close.diff()
    gain = _wilder(delta.clip(lower=0), n)
    loss = _wilder(-delta.clip(upper=0), n)
    rs = gain / loss.replace(0, np.nan)
    return 100 - 100 / (1 + rs)


def macd(close, fast=12, slow=26, signal=9):
    line = close.ewm(span=fast, adjust=False).mean() - close.ewm(span=slow, adjust=False).mean()
    sig = line.ewm(span=signal, adjust=False).mean()
    return line, sig, line - sig


def atr(df, n=14):
    prev = df["close"].shift()
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1
    ).max(axis=1)
    return _wilder(tr, n)


def adx(df, n=14):
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = atr(df, 1)  # true range
    atr_n = _wilder(tr, n)
    plus_di = 100 * _wilder(pd.Series(plus_dm, index=df.index), n) / atr_n
    minus_di = 100 * _wilder(pd.Series(minus_dm, index=df.index), n) / atr_n
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return _wilder(dx, n), plus_di, minus_di


def pct_change(close, n):
    if len(close) <= n:
        return None
    return float((close.iloc[-1] / close.iloc[-1 - n] - 1) * 100)


def _r(x, nd=2):
    if x is None:
        return None
    try:
        if math.isnan(x) or math.isinf(x):
            return None
    except TypeError:
        return x
    return round(float(x), nd)


def index_snapshot(df):
    close = df["close"]
    last = float(close.iloc[-1])
    sma20, sma50, sma200 = (close.rolling(n).mean() for n in (20, 50, 200))
    macd_line, macd_sig, macd_hist = macd(close)
    adx_v, pdi, mdi = adx(df)
    atr14 = atr(df)
    bb_mid = sma20
    bb_std = close.rolling(20).std()
    bb_pctb = (close - (bb_mid - 2 * bb_std)) / (4 * bb_std)
    hi52 = close.rolling(252, min_periods=120).max()
    lo52 = close.rolling(252, min_periods=120).min()
    rv20 = close.pct_change().rolling(20).std() * math.sqrt(252) * 100

    # Days since the last 50/200 cross
    above = (sma50 > sma200).dropna()
    cross_days = None
    if len(above) > 1:
        changes = above.ne(above.shift()).iloc[1:]
        if changes.any():
            last_cross = changes[changes].index[-1]
            cross_days = int((above.index > last_cross).sum())

    return {
        "last": _r(last),
        "date": close.index[-1].strftime("%Y-%m-%d"),
        "chg_1d_pct": _r(pct_change(close, 1)),
        "chg_5d_pct": _r(pct_change(close, 5)),
        "chg_21d_pct": _r(pct_change(close, 21)),
        "chg_63d_pct": _r(pct_change(close, 63)),
        "sma20": _r(sma20.iloc[-1]),
        "sma50": _r(sma50.iloc[-1]),
        "sma200": _r(sma200.iloc[-1]),
        "vs_sma50_pct": _r((last / sma50.iloc[-1] - 1) * 100),
        "vs_sma200_pct": _r((last / sma200.iloc[-1] - 1) * 100),
        "sma50_above_sma200": bool(sma50.iloc[-1] > sma200.iloc[-1]),
        "days_since_50_200_cross": cross_days,
        "sma50_slope_10d_pct": _r((sma50.iloc[-1] / sma50.iloc[-11] - 1) * 100),
        "rsi14": _r(rsi(close).iloc[-1], 1),
        "macd": _r(macd_line.iloc[-1], 3),
        "macd_signal": _r(macd_sig.iloc[-1], 3),
        "macd_hist": _r(macd_hist.iloc[-1], 3),
        "macd_hist_rising": bool(macd_hist.iloc[-1] > macd_hist.iloc[-2]),
        "adx14": _r(adx_v.iloc[-1], 1),
        "plus_di": _r(pdi.iloc[-1], 1),
        "minus_di": _r(mdi.iloc[-1], 1),
        "atr14_pct": _r(atr14.iloc[-1] / last * 100),
        "bollinger_pctb": _r(bb_pctb.iloc[-1]),
        "from_52w_high_pct": _r((last / hi52.iloc[-1] - 1) * 100),
        "from_52w_low_pct": _r((last / lo52.iloc[-1] - 1) * 100),
        "high_52w": _r(hi52.iloc[-1]),
        "realized_vol_20d_pct": _r(rv20.iloc[-1], 1),
    }


def _ratio_change(a, b, n=21):
    joined = pd.concat([a["close"], b["close"]], axis=1, join="inner").dropna()
    if len(joined) <= n:
        return None
    ratio = joined.iloc[:, 0] / joined.iloc[:, 1]
    return _r((ratio.iloc[-1] / ratio.iloc[-1 - n] - 1) * 100)


# --------------------------------------------------------------------------
# Context blocks
# --------------------------------------------------------------------------

def build_breadth(data):
    rows = []
    for sym, name in SECTORS.items():
        df = data.get(sym)
        if df is None or len(df) < 200:
            continue
        c = df["close"]
        rows.append(
            {
                "symbol": sym,
                "name": name,
                "chg_21d_pct": _r(pct_change(c, 21)),
                "chg_63d_pct": _r(pct_change(c, 63)),
                "above_sma50": bool(c.iloc[-1] > c.rolling(50).mean().iloc[-1]),
                "above_sma200": bool(c.iloc[-1] > c.rolling(200).mean().iloc[-1]),
            }
        )
    if not rows:
        return None
    rows.sort(key=lambda r: r["chg_21d_pct"] if r["chg_21d_pct"] is not None else -999, reverse=True)
    n = len(rows)
    out = {
        "sectors_counted": n,
        "pct_sectors_above_sma50": _r(100 * sum(r["above_sma50"] for r in rows) / n, 0),
        "pct_sectors_above_sma200": _r(100 * sum(r["above_sma200"] for r in rows) / n, 0),
        "leaders_21d": [f"{r['name']} ({r['chg_21d_pct']}%)" for r in rows[:3]],
        "laggards_21d": [f"{r['name']} ({r['chg_21d_pct']}%)" for r in rows[-3:]],
        "sectors": rows,
    }
    if "RSP" in data and "SPY" in data:
        out["equal_vs_cap_weight_21d_pct"] = _ratio_change(data["RSP"], data["SPY"])
    if "IWM" in data and "SPY" in data:
        out["small_vs_large_cap_21d_pct"] = _ratio_change(data["IWM"], data["SPY"])
    return out


def build_risk_appetite(data):
    out = {}
    if "XLY" in data and "XLP" in data:
        out["discretionary_vs_staples_21d_pct"] = _ratio_change(data["XLY"], data["XLP"])
    if "HYG" in data and "IEF" in data:
        out["high_yield_vs_treasuries_21d_pct"] = _ratio_change(data["HYG"], data["IEF"])
    if "SPY" in data and "TLT" in data:
        out["stocks_vs_long_bonds_21d_pct"] = _ratio_change(data["SPY"], data["TLT"])
    return out or None


def build_volatility(data):
    vix = data.get("^VIX")
    if vix is None:
        return None
    c = vix["close"]
    last = float(c.iloc[-1])
    year = c.iloc[-252:]
    out = {
        "vix": _r(last),
        "vix_5d_change": _r(last - float(c.iloc[-6])) if len(c) > 6 else None,
        "vix_1y_percentile": _r(100 * (year < last).mean(), 0),
        "vix_1y_low": _r(year.min()),
        "vix_1y_high": _r(year.max()),
    }
    vix3m = data.get("^VIX3M")
    if vix3m is not None:
        ratio = last / float(vix3m["close"].iloc[-1])
        out["vix_to_vix3m"] = _r(ratio, 3)
        out["term_structure"] = "backwardation (stress)" if ratio > 1 else "contango (normal)"
    if "SPY" in data:
        out["spy_realized_vol_20d_pct"] = _r(
            data["SPY"]["close"].pct_change().rolling(20).std().iloc[-1] * math.sqrt(252) * 100, 1
        )
    return out


def build_rates_cross_asset(data):
    out = {}
    tnx, irx = data.get("^TNX"), data.get("^IRX")
    if tnx is not None:
        t = tnx["close"]
        out["us10y_yield_pct"] = _r(t.iloc[-1])
        out["us10y_21d_change_bp"] = _r((t.iloc[-1] - t.iloc[-22]) * 100, 0) if len(t) > 22 else None
    if tnx is not None and irx is not None:
        curve = float(tnx["close"].iloc[-1]) - float(irx["close"].iloc[-1])
        out["curve_10y_minus_3m_pct"] = _r(curve)
        out["curve_inverted"] = curve < 0
    for sym, key in (("UUP", "dollar_21d_pct"), ("GLD", "gold_21d_pct"), ("TLT", "long_bonds_21d_pct")):
        if sym in data:
            out[key] = _r(pct_change(data[sym]["close"], 21))
    return out or None


# --------------------------------------------------------------------------
# Regime score
# --------------------------------------------------------------------------

def _clip(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


def build_regime(ctx):
    """Weighted score in [-100, 100]. Each component is in [-1, 1]."""
    comps = []

    # Trend: graded by distance from the 50/200-day averages and the 50-day slope,
    # so an index sitting right on its averages scores near 0, not +100.
    def trend_of(s):
        return (
            0.4 * math.tanh(s["vs_sma200_pct"] / 4)
            + 0.3 * math.tanh(s["vs_sma50_pct"] / 3)
            + 0.3 * math.tanh(s["sma50_slope_10d_pct"] / 1)
        )

    trend_weights = {"SPY": 0.5, "QQQ": 0.3, "IWM": 0.2}
    present = {k: w for k, w in trend_weights.items() if k in ctx["indices"]}
    if present:
        total = sum(present.values())
        trend = sum(w * trend_of(ctx["indices"][k]) for k, w in present.items()) / total
        comps.append(("Trend (SPY/QQQ/IWM vs 50/200-day averages)", 25, _clip(trend)))

    spy = ctx["indices"].get("SPY")
    if spy:
        r = spy["rsi14"]
        rsi_part = 1 if 50 <= r <= 70 else 0.3 if r > 70 else -0.3 if r >= 40 else -1
        macd_part = (1 if spy["macd_hist"] > 0 else -1) * (1 if spy["macd_hist_rising"] else 0.5)
        comps.append(("Momentum (RSI, MACD)", 15, 0.5 * rsi_part + 0.5 * macd_part))

    br = ctx.get("breadth")
    if br:
        b = (br["pct_sectors_above_sma50"] - 50) / 50 * 0.6 + (br["pct_sectors_above_sma200"] - 50) / 50 * 0.4
        comps.append(("Breadth (sectors above 50/200-day)", 20, _clip(b)))

    vol = ctx.get("volatility")
    if vol:
        v = vol["vix"]
        lvl = 1 if v < 15 else 0.5 if v < 20 else -0.25 if v < 25 else -0.75 if v < 30 else -1
        ts = vol.get("vix_to_vix3m")
        ts_part = 0 if ts is None else (-1 if ts > 1 else 0.5 if ts < 0.9 else 0)
        comps.append(("Volatility (VIX level, term structure)", 20, _clip(0.6 * lvl + 0.4 * ts_part)))

    ra = ctx.get("risk_appetite")
    if ra:
        parts = [
            math.tanh(x / 3)
            for x in (
                ra.get("discretionary_vs_staples_21d_pct"),
                ra.get("high_yield_vs_treasuries_21d_pct"),
            )
            if x is not None
        ]
        if parts:
            comps.append(("Risk appetite (XLY/XLP, HYG/IEF)", 15, sum(parts) / len(parts)))

    rates = ctx.get("rates_cross_asset")
    if rates and rates.get("curve_10y_minus_3m_pct") is not None:
        c = rates["curve_10y_minus_3m_pct"]
        comps.append(("Yield curve (10Y - 3M)", 5, _clip(c / 1.0)))

    if not comps:
        return None
    total_w = sum(w for _, w, _ in comps)
    score = round(100 * sum(w * s for _, w, s in comps) / total_w)
    label = (
        "Strong Risk-On" if score >= 40
        else "Risk-On" if score >= 15
        else "Neutral" if score > -15
        else "Risk-Off" if score > -40
        else "Strong Risk-Off"
    )
    return {
        "score": score,
        "label": label,
        "components": [
            {"name": n, "weight": w, "score": round(100 * s)} for n, w, s in comps
        ],
    }


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def build_market_context():
    data = fetch_all()
    ctx = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "source": "Yahoo Finance daily data, indicators computed by Shazam",
        "indices": {},
    }
    for sym, name in INDICES.items():
        df = data.get(sym)
        if df is not None and len(df) >= 200:
            snap = index_snapshot(df)
            snap["name"] = name
            ctx["indices"][sym] = snap
    ctx["breadth"] = build_breadth(data)
    ctx["risk_appetite"] = build_risk_appetite(data)
    ctx["volatility"] = build_volatility(data)
    ctx["rates_cross_asset"] = build_rates_cross_asset(data)
    ctx["regime"] = build_regime(ctx)
    return ctx


def context_for_prompt(ctx):
    """Compact JSON for the Gemini prompt (drops the per-sector table)."""
    slim = json.loads(json.dumps(ctx))
    if slim.get("breadth"):
        slim["breadth"].pop("sectors", None)
    return json.dumps(slim, indent=1)


def save_context(ctx, output_dir="data"):
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, "Shazam-market-context.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ctx, f, indent=2)
    print(f"✅ Market context saved: {path}")
    return path


if __name__ == "__main__":
    c = build_market_context()
    print(context_for_prompt(c))
